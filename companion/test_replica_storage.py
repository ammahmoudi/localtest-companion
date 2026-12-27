"""Storage safety checks; LOCALTEST_TEST_MINIO is an optional MinIO executable, never a server URL."""
import argparse
import base64
from contextlib import nullcontext
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from replica_policy import Failure, OPTIONS
import replica_storage as storage


KEY = 'uploads/private asset+#.bin'
DATA = b'nonpublic-synthetic-test-data'


def args(**values):
    return argparse.Namespace(**(OPTIONS | values))


def checksum(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


class Context:
    def __init__(self, path):
        self.state = Path(path) / 'state'
        self.operation_id = 'a' * 32
        self.src = dict(endpoint='https://s3.example.test', alias='dev', bucket='dev-store',
                        prefixes=['uploads/'], max_object_bytes=1024, region='auto')
        self.dst = dict(endpoint='http://127.0.0.1:9000', alias='local', bucket='local-store', region='us-east-1')
        self.events = []
        self.interrupt = None

    def source(self, kind, alias):
        return self.src

    def target(self, kind, alias):
        return self.dst

    def check(self):
        if self.interrupt:
            self.interrupt()

    def progress(self, stage, **fields):
        self.events.append((stage, fields))

    def secret(self, name):
        return self.state.parent / name


class Objects:
    def __init__(self, remote):
        self.data = {KEY: DATA, 'private/other': DATA} if remote else {}
        self.version = 'opaque-multipart-2'
        self.reads = []
        self.puts = 0
        self.after_put = None
        self.expected = None
        self.ignore_range = False

    def list_objects_v2(self, Prefix, **params):
        return {'Contents': [{'Key': k} for k in self.data if k.startswith(Prefix)]}

    def head_object(self, Key, **params):
        if Key not in self.data:
            raise Failure('not_found', 'Not found.')
        value = self.data[Key]
        return dict(ETag='"opaque-2"', VersionId=self.version, ContentLength=len(value),
                    ContentType='application/x-private', Metadata={'fixture': 'sensitive'},
                    ChecksumSHA256=self.expected or checksum(value))

    def get_object(self, Key, IfMatch, VersionId=None, Range=None, **params):
        result = self.head_object(Key)
        if VersionId != self.version or IfMatch != result['ETag']:
            raise Failure('source_changed', 'Version changed.')
        self.reads.append((Key, Range))
        data = self.data[Key]
        if Range and not self.ignore_range:
            start = int(Range[6:-1])
            result['ContentRange'] = f'bytes {start}-{len(data)-1}/{len(data)}'
            data = data[start:]
        return dict(result, Body=io.BytesIO(data), ContentLength=len(data))

    def put_object(self, Key, Body, IfNoneMatch, ChecksumSHA256, **params):
        self.puts += 1
        if IfNoneMatch != '*' or Key in self.data:
            raise Failure('source_changed', 'Precondition failed.')
        data = Body.read()
        if ChecksumSHA256 != checksum(data):
            raise Failure('integrity', 'Corrupt put.')
        self.data[Key] = data
        if self.after_put:
            self.after_put()

    def close(self):
        pass


class Storage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ctx = Context(temp.name)
        self.src, self.dst = Objects(True), Objects(False)
        for name, value in [('_client', lambda ctx, config, local: self.dst if local else self.src),
                            ('_sdk', nullcontext), ('BLOCK', 8)]:
            mock = patch.object(storage, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def pull(self, action='pull', **options):
        return storage.command(self.ctx, action, args(**options))

    def test_scoped_plan_and_lazy_fetch_do_not_leak_or_publish_other_keys(self):
        self.src.data.update({'uploads/huge': b'x' * 1025, 'uploads/empty': b''})
        for result in (self.pull('status'), self.pull(dry_run=True)):
            self.assertEqual((result['planned'], result['oversized']), (2, 1))
        self.assertFalse(self.ctx.state.exists())
        self.assertEqual(self.src.reads, [])
        with self.assertRaises(Failure):
            self.pull('fetch', key='uploads/huge')
        result = self.pull('fetch', key=KEY)
        self.assertEqual(self.dst.data, {KEY: DATA})
        self.assertEqual(self.src.puts, 0)
        for private in (KEY, 'sensitive', DATA.decode(), 's3.example.test', 'opaque-multipart-2'):
            self.assertNotIn(private, repr((result, self.ctx.events)))
        self.assertEqual(self.pull()['copied'], 1)
        self.assertEqual(self.dst.data['uploads/empty'], b'')

    def test_rejects_bad_origins_scopes_and_untrusted_list_results(self):
        for entry, bad in [(self.ctx.src, 'http://s3.example.test'), (self.ctx.src, 'https://bad@host'),
                           (self.ctx.src, 'https://s3.example.test/?q=1'), (self.ctx.dst, 'http://localhost:9000'),
                           (self.ctx.dst, 'https://127.0.0.1.example.org'), (self.ctx.dst, 'http://127.0.0.1:0')]:
            with self.subTest(bad=bad), patch.dict(entry, endpoint=bad), self.assertRaises(Failure):
                self.pull()
        for key in ('private/other', 'uploads/../private', 'uploads/./two', 'uploads/bad\nheader', ''):
            with self.subTest(key=key), self.assertRaises(Failure):
                self.pull('fetch', key=key)
        with self.assertRaises(Failure):
            self.pull(prefix='')
        with patch.object(self.src, 'list_objects_v2', return_value={'Contents': [{'Key': 'private/other'}]}):
            with self.assertRaises(Failure):
                self.pull()
        self.assertEqual(self.src.reads, [])
        self.assertEqual(self.dst.data, {})

    def test_incremental_rechecks_local_data_and_preserves_every_conflict(self):
        self.pull()
        self.assertEqual(self.pull()['unchanged'], 1)
        self.dst.data[KEY] = b'X' * len(DATA)
        self.assertEqual(self.pull()['conflicts'], 1)
        self.assertEqual(self.dst.data[KEY], b'X' * len(DATA))
        del self.dst.data[KEY]
        self.pull()
        self.assertEqual(self.dst.data[KEY], DATA)
        self.src.version = 'next'
        self.src.data[KEY] = b'new'
        self.assertEqual(self.pull()['conflicts'], 1)
        self.assertEqual(self.dst.data[KEY], DATA)
        self.assertEqual(self.dst.puts, 2)

    def interrupt(self):
        def stop():
            if self.ctx.events:
                raise Failure('cancelled', 'Cancelled.')
        self.ctx.interrupt = stop
        with self.assertRaisesRegex(Failure, 'Cancelled'):
            self.pull()
        self.ctx.interrupt = None
        self.assertEqual(self.dst.data, {})
        return next(self.ctx.state.rglob('*.part'))

    def test_verified_checkpoint_resumes_exact_range_and_discards_uncommitted_tail(self):
        part = self.interrupt()
        with part.open('ab') as stream:
            stream.write(b'unverified')
        self.pull(resume=True)
        self.assertEqual(self.src.reads[-1], (KEY, 'bytes=8-'))
        self.assertEqual(self.dst.data, {KEY: DATA})
        self.assertFalse(part.exists())

    def test_unversioned_without_checksum_uses_conditional_get_and_checks_local_bytes(self):
        self.src.version = self.dst.version = None
        original = Objects.head_object

        def without_checksum(store, Key, **params):
            result = original(store, Key, **params)
            del result['ChecksumSHA256']
            return result

        with patch.object(Objects, 'head_object', without_checksum):
            self.interrupt()
            self.assertEqual(self.pull(resume=True)['copied'], 1)
            self.assertEqual(self.src.reads[-1], (KEY, 'bytes=8-'))
            self.dst.data[KEY] = b'X' * len(DATA)
            self.assertEqual(self.pull()['conflicts'], 1)
            self.assertEqual(self.dst.data[KEY], b'X' * len(DATA))

    def test_weak_or_wildcard_etag_is_not_a_stable_checkpoint(self):
        for etag in ('*', 'W/"weak"', '"one", "two"'):
            head = dict(self.src.head_object(KEY), VersionId='null', ETag=etag)
            with self.subTest(etag=etag), patch.object(self.src, 'head_object', return_value=head):
                with self.assertRaises(Failure):
                    self.pull()
        self.assertFalse(self.src.reads)
        self.assertFalse(self.dst.puts)

    def test_corrupt_checkpoint_never_appends_or_publishes(self):
        part = self.interrupt()
        part.write_bytes(b'corrupt!')
        with self.assertRaises(Failure):
            self.pull(resume=True)
        self.assertFalse(part.exists())
        self.assertEqual(len(self.src.reads), 1)
        self.assertFalse(self.dst.puts)

    def test_changed_version_invalidates_partial_before_get(self):
        part = self.interrupt()
        self.src.version = 'changed'
        with self.assertRaises(Failure):
            self.pull(resume=True)
        self.assertFalse(part.exists())
        self.assertEqual(len(self.src.reads), 1)
        self.assertFalse(self.dst.puts)

    def test_refuses_ignored_range_and_bad_checksum(self):
        self.interrupt()
        self.src.ignore_range = True
        with self.assertRaises(Failure):
            self.pull(resume=True)
        self.src.expected = checksum(b'not the payload')
        with self.assertRaises(Failure):
            self.pull()
        self.assertEqual(self.dst.data, {})

    def test_conflict_between_head_and_put_never_overwrites(self):
        put = self.dst.put_object
        def race(**params):
            self.dst.data[KEY] = b'local'
            return put(**params)
        with patch.object(self.dst, 'put_object', race):
            self.assertEqual(self.pull()['conflicts'], 1)
        self.assertEqual(self.dst.data[KEY], b'local')

    def test_lost_ack_reconciles_without_second_put(self):
        def lost():
            raise Failure('storage_transport', 'Disconnected.', True)
        self.dst.after_put = lost
        self.assertEqual(self.pull()['copied'], 1)
        self.assertEqual(self.pull(resume=True)['unchanged'], 1)
        self.assertEqual(self.dst.puts, 1)

    def test_unknown_outcome_blocks_replay_until_verified(self):
        def lost():
            del self.dst.data[KEY]
            raise Failure('storage_transport', 'Disconnected.', True)
        self.dst.after_put = lost
        for resume in (False, True):
            with self.assertRaises(Failure) as raised:
                self.pull(resume=resume)
            self.assertEqual(raised.exception.code, 'needs_attention')
        self.assertTrue(self.pull('status')['pending'])
        self.dst.data[KEY] = DATA
        self.assertEqual(self.pull(resume=True)['unchanged'], 1)
        self.assertEqual(self.dst.puts, 1)

    def test_permanent_failure_and_cancellation_during_backoff_are_not_retried(self):
        for transient in (False, True):
            def stop():
                if self.ctx.events:
                    raise Failure('cancelled', 'Cancelled.')
            self.ctx.interrupt = stop
            failure = Failure('storage_transport' if transient else 'storage_auth', 'Failed.', transient)
            with patch.object(self.src, 'head_object', side_effect=failure) as request:
                with self.assertRaises(Failure) as raised:
                    self.pull()
                self.assertEqual(raised.exception.code, 'cancelled' if transient else 'storage_auth')
                self.assertEqual(request.call_count, 1)


@unittest.skipUnless(os.environ.get('LOCALTEST_TEST_MINIO'), 'Set LOCALTEST_TEST_MINIO to a disposable server executable')
class Minio(unittest.TestCase):
    def test_tls_disconnect_resume_metadata_and_conflict(self):
        import boto3
        from botocore.config import Config
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        ctx = Context(root)
        certs = root / 'certs'
        certs.mkdir()
        cert = certs / 'public.crt'
        subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
                        '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                        '-keyout', certs / 'private.key', '-out', cert], check=True, stderr=subprocess.DEVNULL)
        access, secret = secrets.token_hex(8), secrets.token_hex(24)
        ctx.secret('s3.json').write_text(json.dumps(dict(access_key=access, secret_key=secret)))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        endpoint = f'https://127.0.0.1:{port}'
        for config in (ctx.src, ctx.dst):
            config.update(endpoint=endpoint, region='us-east-1', credentials='s3.json', ca_bundle='certs/public.crt')
        ctx.src['max_object_bytes'] = 32 * 1024**2
        tls = ssl.create_default_context(cafile=str(cert))

        def stop(proc):
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        def start():
            proc = subprocess.Popen([os.environ['LOCALTEST_TEST_MINIO'], 'server', '--certs-dir', certs,
                                     '--address', f'127.0.0.1:{port}', root / 'data'], cwd=root,
                                    env=dict(HOME=str(root), PATH=os.defpath, MINIO_BROWSER='off', MINIO_UPDATE='off',
                                             MINIO_ROOT_USER=access, MINIO_ROOT_PASSWORD=secret),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(stop, proc)
            deadline = time.monotonic() + 15
            while proc.poll() is None and time.monotonic() < deadline:
                conn = http.client.HTTPSConnection('127.0.0.1', port, context=tls, timeout=.5)
                try:
                    conn.request('GET', '/minio/health/cluster')
                    if conn.getresponse().status == 200:
                        return proc
                except (OSError, http.client.HTTPException):
                    pass
                finally:
                    conn.close()
                time.sleep(.1)
            self.fail('Temporary loopback MinIO failed to start.')

        proc = start()
        client = boto3.client('s3', region_name='us-east-1', endpoint_url=endpoint, verify=str(cert),
                              aws_access_key_id=access, aws_secret_access_key=secret,
                              config=Config(proxies={}, s3={'addressing_style': 'path'}))
        self.addCleanup(client.close)
        for bucket in (ctx.src['bucket'], ctx.dst['bucket']):
            client.create_bucket(Bucket=bucket)
        data = DATA * (16 * 1024**2 // len(DATA))
        client.put_object(Bucket=ctx.src['bucket'], Key=KEY, Body=data, ContentType='image/example',
                          Metadata={'fixture': 'private'}, CacheControl='private', ChecksumSHA256=checksum(data))
        original = ctx.progress

        def disconnect(stage, **fields):
            original(stage, **fields)
            if stage == 'storage_download' and proc.poll() is None:
                stop(proc)

        with patch.object(ctx, 'progress', disconnect):
            with self.assertRaises(Failure) as raised:
                storage.command(ctx, 'pull', args())
        self.assertTrue(raised.exception.retryable, raised.exception.code)
        part = next(ctx.state.rglob('*.part'))
        self.assertTrue(0 < part.stat().st_size < len(data))
        start()
        result = storage.command(ctx, 'pull', args(resume=True))
        self.assertEqual(result['bytes_copied'], len(data))
        local = dict(Bucket=ctx.dst['bucket'], Key=KEY)
        stored = client.get_object(**local)
        self.assertEqual(stored['Body'].read(), data)
        self.assertEqual(stored['Metadata'], {'fixture': 'private'})
        self.assertEqual(stored['ContentType'], 'image/example')
        self.assertEqual(stored['CacheControl'], 'private')
        self.assertEqual(storage.command(ctx, 'pull', args())['unchanged'], 1)
        client.put_object(**local, Body=b'local edit')
        self.assertEqual(storage.command(ctx, 'fetch', args(key=KEY))['conflicts'], 1)
        self.assertEqual(client.get_object(**local)['Body'].read(), b'local edit')
        for private in (secret, access, endpoint, KEY, DATA.decode()):
            self.assertNotIn(private, repr((ctx.events, result)))
