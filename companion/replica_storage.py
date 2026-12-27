"""Read-only S3 development source -> create-only, loopback MinIO target."""
import base64
import binascii
from contextlib import closing, contextmanager
import hashlib
import json
import os
import random
import re
import time
from urllib.parse import urlsplit

from replica_policy import Failure, digest, read_json, write_json


BLOCK = 4 * 1024 * 1024
HEADERS = ('ContentType', 'ContentLanguage', 'ContentEncoding', 'ContentDisposition',
           'CacheControl', 'Expires', 'Metadata')
ATTENTION = 'Unconfirmed object creation. Inspect local storage and the private pending record before continuing.'


def _endpoint(config, local):
    url = config.get('endpoint')
    try:
        parsed = urlsplit(url)
        host, port = parsed.hostname, parsed.port
    except (ValueError, TypeError, AttributeError):
        raise Failure('endpoint_denied', 'Invalid storage endpoint.') from None
    if local:
        valid = host in ('127.0.0.1', '::1') and parsed.scheme in ('http', 'https')
    else:
        valid = (parsed.scheme == 'https' and host and len(host) <= 253 and
                 all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label)
                     for label in host.split('.')))
    authority = '[::1]' if host == '::1' else host
    if port:
        authority = f'{authority}:{port}'
    if not valid or url != f'{parsed.scheme}://{authority}' or port == 0:
        raise Failure('endpoint_denied', 'Require exact HTTPS source and literal loopback target origins.')
    bucket, region = config.get('bucket'), config.get('region')
    if (not isinstance(bucket, str) or not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', bucket)
            or '..' in bucket or not isinstance(region, str) or not re.fullmatch(r'[a-z0-9-]{1,64}', region)):
        raise Failure('storage_config', 'Configure a single bucket and region per storage endpoint.')
    return host, port or (443 if parsed.scheme == 'https' else 80), bucket


def _safe_path(value):
    return (isinstance(value, str) and len(value.encode()) <= 1024 and not value.startswith('/') and
            not re.search(r'[\x00-\x1f\x7f\\]', value) and not {'.', '..'}.intersection(value.split('/')))


def _scope(source, args, action):
    prefixes = source.get('prefixes')
    size = source.get('max_object_bytes')
    if (not isinstance(prefixes, list) or not prefixes or not all(map(_safe_path, prefixes)) or
            type(size) is not int or not 0 < size <= 5 * 1024**3):
        raise Failure('storage_config', 'Require approved prefixes and a positive object limit up to 5 GiB.')
    if args.prefix is not None:
        if args.prefix not in prefixes:
            raise Failure('scope_denied', 'Select a configured storage prefix.')
        prefixes = [args.prefix]
    if action == 'fetch':
        if not args.key or not _safe_path(args.key) or not args.key.startswith(tuple(prefixes)):
            raise Failure('scope_denied', 'Fetch requires one object within the selected scope.')
    elif args.key is not None or action not in ('status', 'pull'):
        raise Failure('invalid_options', 'Only storage fetch accepts an object key.')
    # Collapse nested scopes for a whole-profile pull; never broaden a selected prefix.
    selected = []
    for prefix in sorted(set(prefixes)):
        if not selected or not prefix.startswith(selected[-1]):
            selected.append(prefix)
    return selected


@contextmanager
def _sdk():
    import botocore.exceptions as exc
    try:
        yield
    except exc.ClientError as error:
        status = error.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
        code = {401: 'storage_auth', 403: 'storage_auth', 404: 'not_found', 409: 'conflict',
                412: 'source_changed', 416: 'source_changed'}.get(status, 'storage_request')
        transient = status in (408, 429, 500, 502, 503, 504)
        raise Failure(code, 'Storage request failed. Check permissions, scope and object identity.', transient) from None
    except exc.SSLError:
        raise Failure('storage_tls', 'Storage TLS verification failed.') from None
    except (exc.EndpointConnectionError, exc.ConnectionClosedError, exc.ConnectTimeoutError,
            exc.ReadTimeoutError, exc.ResponseStreamingError, exc.IncompleteReadError):
        raise Failure('storage_transport', 'Storage transfer interrupted; retry with resume.', True) from None
    except (exc.FlexibleChecksumError, exc.ChecksumError):
        raise Failure('integrity', 'Storage checksum validation failed.') from None
    except exc.BotoCoreError:
        raise Failure('storage_request', 'Storage SDK rejected the operation.') from None


def _client(ctx, config, local):
    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError
        if not (1, 36) <= tuple(map(int, boto3.__version__.split('.')[:2])) < (2, 0):
            raise ImportError
    except ImportError:
        raise Failure('dependency', 'Install boto3[crt]>=1.36,<2 in the data runner.') from None
    creds = read_json(ctx.secret(config.get('credentials')), None)
    if (not isinstance(creds, dict) or creds.keys() - {'access_key', 'secret_key', 'session_token'} or
            not {'access_key', 'secret_key'} <= creds.keys() or
            not all(isinstance(v, str) and v.strip() for v in creds.values())):
        raise Failure('storage_auth', 'Invalid private storage credential record.')
    verify = str(ctx.secret(config['ca_bundle'])) if 'ca_bundle' in config else True
    endpoint = config['endpoint']
    bucket_path = '/' + config['bucket']

    def guard(request, **kwargs):
        # Enforce origin after SDK endpoint selection, including region redirects.
        url = urlsplit(request.url)
        if (f'{url.scheme}://{url.netloc}' != endpoint or
                not (url.path == bucket_path or url.path.startswith(bucket_path + '/')) or
                (request.method not in ('HEAD', 'GET') and not
                 (local and request.method == 'PUT' and request.headers.get('If-None-Match') in ('*', b'*')))):
            raise Failure('endpoint_denied', 'Storage request escaped the approved origin or operation.')
        ctx.check()

    def reject_redirect(response, operation, **kwargs):
        # A redirector can replay even a conditional PUT independently of SDK retry limits.
        if response is not None and response[0].status_code >= 300:
            raise ClientError(response[1], operation.name)

    with _sdk():
        client = boto3.session.Session().client(
            's3', endpoint_url=endpoint, region_name=config['region'], verify=verify,
            aws_access_key_id=creds['access_key'], aws_secret_access_key=creds['secret_key'],
            aws_session_token=creds.get('session_token'),
            config=Config(signature_version='s3v4', s3={'addressing_style': 'path'},
                          ignore_configured_endpoint_urls=True, proxies={}, connect_timeout=5,
                          read_timeout=20, request_checksum_calculation='when_required',
                          response_checksum_validation='when_required',
                          retries={'mode': 'standard', 'total_max_attempts': 1}))
        client.meta.events.register('before-send.s3', guard)
        client.meta.events.register_first('needs-retry.s3', reject_redirect)
        return client


def _read(ctx, operation, **kwargs):
    for attempt in range(3):
        ctx.check()
        try:
            with _sdk():
                return operation(**kwargs)
        except Failure as error:
            if not error.retryable or attempt == 2:
                raise
            ctx.progress('storage_retry', attempt=attempt + 1)
            deadline = time.monotonic() + random.uniform(.2, .5) * 2**attempt
            while (remaining := deadline - time.monotonic()) > 0:
                ctx.check()
                time.sleep(min(.1, remaining))


def _keys(ctx, client, bucket, prefixes, key):
    if key is not None:
        yield key
        return
    for prefix in prefixes:
        params = dict(Bucket=bucket, Prefix=prefix)
        while True:
            page = _read(ctx, client.list_objects_v2, **params)
            for item in page.get('Contents', []):
                key = item.get('Key')
                if not key or not _safe_path(key) or not key.startswith(prefix):
                    raise Failure('scope_denied', 'Storage returned an invalid or out-of-scope key.')
                yield key
            if not page.get('IsTruncated'):
                break
            token = page.get('NextContinuationToken')
            if not token or token == params.get('ContinuationToken'):
                raise Failure('storage_list', 'Storage listing did not advance.')
            params['ContinuationToken'] = token


def _head(ctx, client, bucket, key, optional=False):
    try:
        head = _read(ctx, client.head_object, Bucket=bucket, Key=key, ChecksumMode='ENABLED')
    except Failure as error:
        if optional and error.code == 'not_found':
            return None
        raise
    etag = head.get('ETag')
    if (type(head.get('ContentLength')) is not int or head['ContentLength'] < 0 or
            (etag and not re.fullmatch(r'"[!#-~]+"', etag)) or
            (not etag and head.get('VersionId') in ('null', '', None))):
        raise Failure('storage_identity', 'Require a length and a stable object validator.')
    return head


def _metadata(head):
    return {k: head[k] for k in HEADERS if k in head}


def _identity(head):
    fields = ('ETag', 'VersionId', 'LastModified', 'ContentLength', *HEADERS)
    info = {k: v for k, v in head.items() if k in fields or k.startswith('Checksum')}
    return hashlib.sha256(json.dumps(info, default=str, sort_keys=True).encode()).hexdigest()


def _b64(raw):
    return base64.b64encode(raw).decode('ascii')


class _Checksums:
    """Rebuild the digest over the verified prefix before appending a Range response."""
    def __init__(self, head):
        self.sha = hashlib.sha256()
        self.head = head
        self.extra = None
        self.crc = 0
        # Multipart composite checksums are checksums of parts, not of the payload.
        if head.get('ChecksumType') == 'COMPOSITE':
            return
        for name in ('SHA256', 'SHA1', 'CRC32', 'CRC32C', 'CRC64NVME'):
            expected = head.get('Checksum' + name)
            if expected and not re.search(r'-\d+$', expected):
                self.extra = name
                if name == 'SHA1':
                    self.sha1 = hashlib.sha1()
                if name == 'CRC32':
                    self.update_crc = binascii.crc32
                if name in ('CRC32C', 'CRC64NVME'):
                    try:
                        from awscrt import checksums
                        self.update_crc = getattr(checksums, name.lower())
                    except (ImportError, AttributeError):
                        raise Failure('dependency', 'Install boto3[crt] for this storage checksum.') from None
                break

    def update(self, block):
        self.sha.update(block)
        if self.extra == 'SHA1':
            self.sha1.update(block)
        elif self.extra and self.extra.startswith('CRC'):
            self.crc = self.update_crc(block, self.crc)

    def verify(self):
        if self.extra:
            if self.extra == 'SHA256':
                raw = self.sha.digest()
            elif self.extra == 'SHA1':
                raw = self.sha1.digest()
            else:
                raw = self.crc.to_bytes(8 if self.extra == 'CRC64NVME' else 4, 'big')
            if _b64(raw) != self.head['Checksum' + self.extra]:
                raise Failure('integrity', 'Source object checksum mismatch.')
        return self.sha.hexdigest()


def _stream(ctx, client, bucket, key, head, offset, consume):
    size = head['ContentLength']
    params = dict(Bucket=bucket, Key=key)
    if head.get('VersionId') not in (None, '', 'null'):
        params['VersionId'] = head['VersionId']
    if head.get('ETag'):
        params['IfMatch'] = head['ETag']
    if offset:
        params['Range'] = f'bytes={offset}-'
    else:
        params['ChecksumMode'] = 'ENABLED'
    response = client.get_object(**params)
    with closing(response['Body']) as body:
        if (response.get('ContentLength') != size - offset or
                response.get('ETag') != head.get('ETag') or
                ('VersionId' in params and response.get('VersionId') != params['VersionId']) or
                (offset and response.get('ContentRange') != f'bytes {offset}-{size - 1}/{size}')):
            raise Failure('source_changed', 'Storage object or range changed during transfer.')
        while True:
            ctx.check()
            block = body.read(BLOCK)
            if not block:
                break
            offset += len(block)
            if offset > size:
                raise Failure('integrity', 'Storage returned excess data.')
            consume(block)
        if offset != size:
            raise Failure('storage_transport', 'Incomplete storage download; retry with resume.', True)


def _matches(ctx, client, bucket, key, head, record):
    if not head or head['ContentLength'] != record['size'] or _identity(_metadata(head)) != record['metadata']:
        return False
    if head.get('ChecksumSHA256') and head.get('ChecksumType') != 'COMPOSITE':
        return head['ChecksumSHA256'] == _b64(bytes.fromhex(record['sha256']))

    def verify():
        sha = hashlib.sha256()
        _stream(ctx, client, bucket, key, head, 0, sha.update)
        return sha.hexdigest() == record['sha256']

    return _read(ctx, verify)


def _download(ctx, client, bucket, key, head, part, manifest, record, resume):
    size = head['ContentLength']
    hashes = _Checksums(head)
    prior = read_json(manifest, {}) if resume else {}
    with open(part, 'a+b', opener=lambda path, flags: os.open(path, flags | os.O_NOFOLLOW, 0o600)) as staging:
        offset = 0
        if prior.get('state') == 'copying':
            if prior['source'] != record['source']:
                raise Failure('source_changed', 'Checkpoint is stale. Start a fresh storage pull.')
            offset = prior['offset']
            if not 0 <= offset <= size or staging.tell() < offset:
                raise Failure('integrity', 'Invalid storage checkpoint length.')
            staging.seek(0)
            while staging.tell() < offset:
                ctx.check()
                hashes.update(staging.read(min(BLOCK, offset - staging.tell())))
            if hashes.sha.hexdigest() != prior['sha256']:
                raise Failure('integrity', 'Damaged storage checkpoint. Start a fresh pull.')
        staging.truncate(offset)
        staging.seek(offset)

        def checkpoint():
            staging.flush()
            os.fsync(staging.fileno())
            write_json(manifest, dict(record, state='copying', offset=staging.tell(), sha256=hashes.sha.hexdigest()))

        def consume(block):
            staging.write(block)
            hashes.update(block)
            if staging.tell() < size:
                checkpoint()
                ctx.progress('storage_download', bytes_staged=staging.tell(), object_bytes=size)

        def transfer():
            if staging.tell() == size:
                # A disconnect after the last block but before SDK end-of-stream
                # validation must not turn a retry into an unverified success.
                raise Failure('integrity', 'Storage stream ended before integrity verification.')
            _stream(ctx, client, bucket, key, head, staging.tell(), consume)

        if offset < size:
            _read(ctx, transfer)
        record['sha256'] = hashes.verify()
        checkpoint()
    if _identity(_head(ctx, client, bucket, key)) != record['source']:
        raise Failure('source_changed', 'Source changed before local publication. Start a fresh pull.')


def _reconcile(ctx, client, bucket, pending, entry, root):
    key, record = entry['key'], entry['record']
    local = _head(ctx, client, bucket, key, optional=True)
    if not _matches(ctx, client, bucket, key, local, record):
        raise Failure('needs_attention', ATTENTION)
    write_json(root / (digest(key) + '.json'), dict(record, state='complete'))
    (root / (digest(key) + '.part')).unlink(missing_ok=True)
    pending.unlink()


def _publish(ctx, client, bucket, key, head, part, record, pending, root):
    entry = dict(key=key, record=record, scope=root.name)
    ctx.check()
    with part.open('rb') as body:
        write_json(pending, entry)
        try:
            with _sdk():
                client.put_object(Bucket=bucket, Key=key, Body=body, IfNoneMatch='*',
                                  ChecksumSHA256=_b64(bytes.fromhex(record['sha256'])), **_metadata(head))
        except Failure as error:
            if error.code in ('source_changed', 'conflict', 'storage_auth', 'not_found'):
                pending.unlink()
                if error.code in ('source_changed', 'conflict'):
                    return False
                raise
            if not error.retryable:
                raise
            # A lost response is not permission to PUT again. Verify actual local state.
    _reconcile(ctx, client, bucket, pending, entry, root)
    return True


def command(ctx, action, args):
    source = ctx.source('storage', args.source)
    target = ctx.target('storage', args.target)
    origin, destination = _endpoint(source, False), _endpoint(target, True)
    if origin == destination:
        raise Failure('endpoint_denied', 'Storage source and destination must be distinct.')
    prefixes = _scope(source, args, action)
    dry = action == 'status' or args.dry_run
    bucket, local_bucket = source['bucket'], target['bucket']
    base = ctx.state / 'storage' / digest(destination)
    root = base / digest([source['alias'], source['endpoint'], bucket, target['alias'], target['endpoint']])
    pending = base / 'pending.json'
    results = dict(checked=0, planned=0, copied=0, unchanged=0, conflicts=0, oversized=0,
                   bytes_planned=0, bytes_copied=0, dry_run=dry, pending=pending.exists())
    with closing(_client(ctx, source, False)) as remote, closing(_client(ctx, target, True)) as local:
        _read(ctx, local.list_objects_v2, Bucket=local_bucket, Prefix=args.key or prefixes[0], MaxKeys=1)
        if results['pending'] and not dry:
            entry = read_json(pending, {})
            if (entry.get('scope') != root.name or not _safe_path(entry.get('key')) or
                    not entry['key'].startswith(tuple(prefixes)) or (args.key and args.key != entry['key']) or
                    entry['record']['size'] > source['max_object_bytes']):
                raise Failure('needs_attention', ATTENTION)
            _reconcile(ctx, local, local_bucket, pending, entry, root)
            results['pending'] = False
        for key in _keys(ctx, remote, bucket, prefixes, args.key):
            head = _head(ctx, remote, bucket, key)
            size = head['ContentLength']
            results['checked'] += 1
            if size > source['max_object_bytes']:
                if args.key:
                    raise Failure('size_limit', 'Requested object exceeds the storage size limit.')
                results['oversized'] += 1
                continue
            part = root / (digest(key) + '.part')
            manifest = part.with_suffix('.json')
            record = dict(source=_identity(head), size=size, metadata=_identity(_metadata(head)),
                          operation_id=ctx.operation_id)
            current = _head(ctx, local, local_bucket, key, optional=True)
            if current:
                prior = read_json(manifest, {})
                unchanged = (prior.get('state') == 'complete' and prior['source'] == record['source']
                             and _matches(ctx, local, local_bucket, key, current, prior))
                results['unchanged' if unchanged else 'conflicts'] += 1
                continue
            results['planned'] += 1
            results['bytes_planned'] += size
            if dry:
                continue
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                _download(ctx, remote, bucket, key, head, part, manifest, record, args.resume)
            except Failure as error:
                if error.code in ('source_changed', 'integrity', 'not_found'):
                    part.unlink(missing_ok=True)
                    manifest.unlink(missing_ok=True)
                raise
            if _publish(ctx, local, local_bucket, key, head, part, record, pending, root):
                results['copied'] += 1
                results['bytes_copied'] += size
                ctx.progress('storage_copied', copied=results['copied'], bytes_copied=results['bytes_copied'])
            else:
                results['conflicts'] += 1
                part.unlink(missing_ok=True)
                manifest.unlink(missing_ok=True)
    return results
