"""PostgreSQL adapter. Only approved native archives and local policy may supply SQL."""
from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import random
import re
import secrets
import select
import shutil
import socket
import ssl
import subprocess
import time
from urllib.parse import urlsplit

from replica_policy import Failure, read_json, write_json


BLOCK = 1024 * 1024
IDENT = r'[A-Za-z_][A-Za-z_0-9]{0,62}'
DIGEST = r'[a-f0-9]{64}'
TOKEN = r'[a-f0-9]{32}'
TOOLS = ('psql', 'pg_dump', 'pg_restore')
TRANSIENT = (b'connection refused', b'connection reset', b'connection timed out',
             b'server closed the connection unexpectedly', b'timeout expired',
             b'ssl syscall error: eof', b'temporary failure in name resolution')


def require(ok, message, code='db_policy'):
    if not ok:
        raise Failure(code, message)


def ident(value):
    require(isinstance(value, str) and re.fullmatch(IDENT, value), 'Expected a simple PostgreSQL identifier.')
    return '"' + value + '"'


def table(value):
    require(isinstance(value, str) and value.count('.') == 1, 'Expected schema.table.')
    return '.'.join(ident(part) for part in value.split('.'))


def literal(value):
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return 'TRUE' if value else 'FALSE'
    if isinstance(value, int):
        return str(value)
    require(isinstance(value, str) and not re.search(r'[\\\x00-\x1f]', value), 'Unsafe filtering value.')
    return "'" + value.replace("'", "''") + "'"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def checksum(ctx, path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while block := stream.read(BLOCK):
            ctx.check()
            digest.update(block)
    return digest.hexdigest()


def retry(ctx, operation):
    for attempt in range(3):
        ctx.check()
        try:
            return operation(attempt)
        except Failure as exc:
            if not exc.retryable or attempt == 2:
                raise
            ctx.progress('db_read_retry', attempt=attempt + 2)
            end = time.monotonic() + random.uniform(.5, 1) * 2 ** attempt
            while (remaining := end - time.monotonic()) > 0:
                ctx.check()
                time.sleep(min(.1, remaining))


def host_name(host):
    require(isinstance(host, str) and 0 < len(host) <= 253, 'Invalid PostgreSQL host.')
    try:
        ipaddress.ip_address(host)
    except ValueError:
        require(all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
                    for label in host.split('.')), 'Expected one exact host.')
    require('%' not in host, 'Scoped address not allowed.')


# Only a reviewed target policy can opt into a translated server endpoint.
_DOCKER_NETWORKS = tuple(map(ipaddress.ip_network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', 'fc00::/7')))


def _server_endpoint(spec):
    if 'docker' not in spec:
        return spec['host'], spec['port']
    mapping = spec['docker']
    require(isinstance(mapping, dict) and mapping.keys() == {'server_address', 'server_port'},
            'Pin both Docker server_address and server_port.')
    address, port = mapping['server_address'], mapping['server_port']
    require(type(port) is int and 0 < port <= 65535, 'Invalid Docker server port.')
    require(isinstance(address, str) and '%' not in address, 'Expected one Docker server address.')
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise Failure('db_policy', 'Expected one Docker server IP literal.') from None
    require(any(ip in network for network in _DOCKER_NETWORKS), 'Use a private Docker bridge address.')
    return str(ip), port


def endpoint(ctx, spec, source):
    host, port = spec.get('host'), spec.get('port')
    host_name(host)
    require(type(port) is int and 0 < port <= 65535, 'Invalid PostgreSQL port.')
    for key in ('database', 'user'):
        ident(spec.get(key))
    env = {'PGHOST': host, 'PGPORT': str(port), 'PGUSER': spec['user'],
           'PGPASSFILE': str(ctx.secret(spec.get('passfile'))), 'PGCONNECT_TIMEOUT': '8',
           'PGGSSENCMODE': 'disable', 'PGCLIENTENCODING': 'UTF8'}
    if source:
        require('docker' not in spec, 'Docker mappings are only for local targets.')
        env.update(PGSSLMODE='verify-full', PGSSLROOTCERT=str(ctx.secret(spec.get('ca'))),
                   PGSSLMINPROTOCOLVERSION='TLSv1.2')
    else:
        require(host in ('127.0.0.1', '::1') and spec['database'] not in ('template0', 'template1', 'postgres')
                and not spec['database'].startswith('lt_'), 'Expected a dedicated loopback target.')
        require(re.fullmatch(r'[0-9]{1,20}', str(spec.get('system_identifier'))), 'Pin the target system identifier.')
        if 'app_role' in spec:
            ident(spec['app_role'])
            require(spec['app_role'] != spec['user'], 'A separate local app role is required.')
        # Modern libpq must not send a cleartext password to a local port squatter.
        env.update(PGSSLMODE='disable', PGHOSTADDR=host, PGREQUIREAUTH='scram-sha-256')
    return env


class Native:
    def __init__(self, ctx, config):
        self.ctx = ctx
        self.directory = Path(config.get('bin_dir', '/usr/bin'))
        require(self.directory.is_absolute(), 'Use a trusted absolute PostgreSQL bin directory.')
        versions = []
        for tool in TOOLS:
            output = self.run(tool, {}, '--version')
            match = re.search(rb'PostgreSQL\) (\d+)\.', output)
            require(match, 'Cannot identify PostgreSQL client.', 'db_version')
            versions.append(int(match[1]))
        require(len(set(versions)) == 1 and versions[0] >= 14, 'Use matching PostgreSQL 14+ tools.', 'db_version')
        self.major = versions[0]

    def _start(self, tool, env, *args, out=subprocess.PIPE, readonly=True):
        self.ctx.check()
        options = '-csearch_path=pg_catalog -cstandard_conforming_strings=on -clock_timeout=5s'
        if readonly:
            options += ' -cdefault_transaction_read_only=on'
        clean = dict(env, LC_ALL='C', PATH='/usr/bin:/bin', PGOPTIONS=options, HOME='/nonexistent')
        # Never pass SQL, connection strings or passwords on the command line.
        try:
            return subprocess.Popen([self.directory / tool, *args], env=clean, stdin=subprocess.PIPE,
                                    stdout=out, stderr=subprocess.PIPE, umask=0o077)
        except OSError:
            raise Failure('db_tools', 'Install the approved PostgreSQL client tools.') from None

    def run(self, tool, env, *args, sql='', out=subprocess.PIPE, readonly=True):
        proc = self._start(tool, env, *args, out=out, readonly=readonly)
        data = sql.encode()
        try:
            while True:
                try:
                    result, errors = proc.communicate(data, timeout=.25)
                    break
                except subprocess.TimeoutExpired:
                    data = None
                    self.ctx.check()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if proc.returncode:
            transient = readonly and any(msg in errors.lower() for msg in TRANSIENT)
            raise Failure('db_transport' if transient else 'db_native',
                          'PostgreSQL operation failed. Check connectivity, credentials, permissions and schema.', transient)
        return result

    def sql(self, env, database, query, *, write=False):
        def execute(attempt):
            return self.run('psql', dict(env, PGDATABASE=database), '-XqAtw', '-v', 'ON_ERROR_STOP=1',
                            sql=query, readonly=not write).decode().strip()
        return execute(0) if write else retry(self.ctx, execute)

    def inspect(self, env, database, sql):
        return json.loads(self.sql(env, database, sql))

    @contextmanager
    def snapshot(self, env, database, marker, guard):
        # Keep the exporter alive until pg_dump imports its database-local snapshot.
        proc = self._start('psql', dict(env, PGDATABASE=database, PGAPPNAME=marker),
                           '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-f', '-')
        with proc:
            try:
                proc.stdin.write(f"""BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
                    SELECT CASE WHEN {guard} THEN pg_export_snapshot() ELSE 'denied' END;
                """.encode())
                proc.stdin.flush()
                while not select.select([proc.stdout], [], [], .25)[0]:
                    self.ctx.check()
                token = proc.stdout.readline(128).strip()
                require(re.fullmatch(rb'[A-Fa-f0-9]+-[A-Fa-f0-9]+-[0-9]+', token),
                        'Cannot pin the local database snapshot.', 'db_identity')
                yield token.decode('ascii')
            finally:
                proc.kill()

    def dump(self, env, database, path, *flags):
        def transfer(attempt):
            # Always start a complete dump, never resume at a byte offset.
            self.ctx.progress('db_new_snapshot', attempt=attempt + 1)
            with open(path, 'wb', opener=private_open) as stream:
                self.run('pg_dump', dict(env, PGDATABASE=database), '-w', '-Fc', '-Z6', '--no-acl',
                         '--no-subscriptions', '--no-publications', '--no-security-labels', '--no-tablespaces',
                         '--no-comments', '--lock-wait-timeout=5s', *flags, out=stream)
                os.fsync(stream.fileno())
        retry(self.ctx, transfer)
        return checksum(self.ctx, path)

    def verify(self, path, digest):
        require(path.is_file() and not path.is_symlink() and checksum(self.ctx, path) == digest,
                'Archive integrity check failed.', 'db_integrity')
        with path.open('rb') as stream:
            require(stream.read(5) == b'PGDMP', 'Expected a custom PostgreSQL archive.', 'db_integrity')
        # Read through every compressed data block, not just the table of contents.
        self.run('pg_restore', {}, '--file=/dev/null', path)

    def restore(self, env, database, path, *sections):
        self.run('pg_restore', env, '-w', '-d', database, '--no-owner', '--no-acl', '--no-tablespaces',
                 '--no-subscriptions', '--no-publications', '--no-security-labels', '--no-comments',
                 '--single-transaction', '--exit-on-error', *sections, path, readonly=False)


def private_open(path, flags):
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def https_source(ctx, spec):
    raw = spec['url']
    require(isinstance(raw, str) and re.fullmatch(r'https://[!-~]+', raw) and not any(c in raw for c in '\\?#@'),
            'Expected an exact HTTPS archive path without credentials or query.')
    url = urlsplit(raw)
    host_name(url.hostname)
    require(url.path.startswith('/') and (url.port is None or url.port > 0), 'Invalid archive endpoint.')
    require(re.fullmatch(DIGEST, spec.get('sha256', '')) and type(spec.get('size')) is int and spec['size'] > 0
            and type(spec.get('expanded_bytes')) is int and spec['expanded_bytes'] > 0
            and isinstance(spec.get('extensions'), dict), 'Pin archive digest, sizes and extension versions.')
    context = ssl.create_default_context(cafile=str(ctx.secret(spec['ca'])) if 'ca' in spec else None)
    headers = {'Accept-Encoding': 'identity'}
    if 'bearer' in spec:
        token = ctx.secret(spec['bearer']).read_text().strip()
        require(re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token), 'Invalid artifact credential.')
        headers['Authorization'] = 'Bearer ' + token

    hashes = spec.get('chunk_sha256')
    if hashes is not None:
        require(isinstance(hashes, list) and len(hashes) == (spec['size'] + BLOCK - 1) // BLOCK
                and all(isinstance(d, str) and re.fullmatch(DIGEST, d) for d in hashes),
                'Expected one pinned SHA-256 per MiB of the immutable export.')

    def request(method, start, consume, end=None):
        conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=10, context=context)
        try:
            ranged = bool(start) or end is not None
            extra = {'Range': f'bytes={start}-{end if end is not None else ""}'} if ranged else {}
            conn.request(method, url.path, headers={**headers, **extra})
            response = conn.getresponse()
            if response.status in (408, 429, 500, 502, 503, 504):
                raise Failure('db_transport', 'Archive server temporarily unavailable.', True)
            size = spec['size']
            stop = size - 1 if end is None else end
            require(response.status == (206 if ranged else 200) and response.getheader('Content-Length') == str(stop - start + 1)
                    and response.getheader('Content-Encoding', 'identity') == 'identity'
                    and (not ranged or response.getheader('Content-Range') == f'bytes {start}-{stop}/{size}'),
                    'Archive endpoint denied access or returned an unexpected snapshot.', 'db_integrity')
            if consume:
                consume(response)
        except ssl.SSLCertVerificationError:
            raise Failure('db_tls', 'Cannot authenticate the archive server.') from None
        except socket.gaierror as error:
            raise Failure('db_transport', 'Archive DNS lookup failed.', error.errno == socket.EAI_AGAIN) from None
        except (ConnectionError, TimeoutError, http.client.IncompleteRead, ssl.SSLEOFError):
            raise Failure('db_transport', 'Archive transfer interrupted.', True) from None
        finally:
            conn.close()
    retry(ctx, lambda attempt: request('HEAD', 0, None))
    return request


def incremental(ctx, request, spec, path, resume):
    """Reuse only content authenticated by this snapshot's trusted manifest."""
    cache = path.with_suffix('.verified')
    reused = 0
    size = spec['size']
    with open(path, 'r+b' if resume and path.exists() else 'w+b', opener=private_open) as out:
        previous = open(cache, 'rb', opener=private_open) if cache.exists() else None
        try:
            for index, expected in enumerate(spec['chunk_sha256']):
                ctx.check()
                offset = index * BLOCK
                length = min(BLOCK, size - offset)
                out.seek(offset)
                block = out.read(length) if resume else b''
                if len(block) == length and hashlib.sha256(block).hexdigest() == expected:
                    reused += length
                    continue
                if previous:
                    previous.seek(offset)
                    block = previous.read(length)
                if len(block) == length and hashlib.sha256(block).hexdigest() == expected:
                    reused += length
                else:
                    def fetch(attempt):
                        chunks = []
                        request('GET', offset, lambda response: chunks.append(response.read(length)), offset + length - 1)
                        if not chunks or len(chunks[0]) != length:
                            raise Failure('db_transport', 'Incomplete snapshot block.', True)
                        return chunks[0]
                    block = retry(ctx, fetch)
                    require(hashlib.sha256(block).hexdigest() == expected, 'Snapshot block mismatch.', 'db_integrity')
                out.seek(offset)
                out.write(block)
                ctx.progress('db_download', bytes=offset + length, total=size)
            out.truncate(size)
            out.flush()
            os.fsync(out.fileno())
        finally:
            if previous:
                previous.close()
    require(checksum(ctx, path) == spec['sha256'], 'Snapshot checksum mismatch.', 'db_integrity')
    ctx.progress('db_reuse', bytes=reused, total=size)


def download(ctx, request, spec, path, resume):
    journal = path.with_suffix('.chunks')
    identity = fingerprint(spec)
    record = read_json(journal, {}) if resume else {}
    if record.get('identity') != identity or not path.exists():
        path.unlink(missing_ok=True)
        journal.unlink(missing_ok=True)
        record = {'identity': identity, 'chunks': []}
    chunks = record['chunks']
    size = spec['size']
    with open(path, 'a+b', opener=private_open) as stream:
        stream.seek(0)
        for index, digest in enumerate(chunks):
            ctx.check()
            block = stream.read(BLOCK)
            if len(block) != min(BLOCK, size - index * BLOCK) or hashlib.sha256(block).hexdigest() != digest:
                del chunks[index:]
                break

        def transfer(attempt):
            start = min(size, len(chunks) * BLOCK)
            stream.truncate(start)
            if start == size:
                return

            def consume(response):
                offset = start
                while offset < size:
                    ctx.check()
                    length = min(BLOCK, size - offset)
                    block = response.read(length)
                    if len(block) != length:
                        raise Failure('db_transport', 'Archive read interrupted.', True)
                    stream.write(block)
                    chunks.append(hashlib.sha256(block).hexdigest())
                    offset += length
                    if len(chunks) % 16 == 0:
                        checkpoint()
                    if len(chunks) % 16 == 0 or offset == size:
                        ctx.progress('db_download', bytes=offset, total=size)

            def checkpoint():
                stream.flush()
                os.fsync(stream.fileno())
                write_json(journal, record)

            try:
                request('GET', start, consume)
            finally:
                checkpoint()
        retry(ctx, transfer)
    if checksum(ctx, path) != spec['sha256']:
        path.unlink()
        journal.unlink(missing_ok=True)
        raise Failure('db_integrity', 'Discarded archive: pinned checksum mismatch.')
    journal.unlink(missing_ok=True)


# No relation data or object names in status/results. The private extension map
# is compared against the local defaults before any stage is created.
SUMMARY = """
SELECT json_build_object(
 'major', current_setting('server_version_num')::integer / 10000,
 'size', pg_database_size(current_database()),
 'tables', (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
            WHERE relkind IN ('r','p') AND nspname !~ '^pg_' AND nspname NOT IN ('information_schema','localtest_control')),
 'extensions', coalesce((SELECT json_object_agg(extname, extversion) FROM pg_extension), '{}'),
 'invalid', EXISTS(SELECT FROM pg_constraint WHERE NOT convalidated) OR
            EXISTS(SELECT FROM pg_index WHERE NOT indisvalid),
 'control', to_regnamespace('localtest_control') IS NOT NULL,
 'oid', (SELECT oid::bigint FROM pg_database WHERE datname=current_database())
 {extra})
"""
SOURCE_CHECK = """,
 'safe', current_setting('transaction_read_only') = 'on'
 AND EXISTS(SELECT FROM pg_stat_ssl WHERE pid=pg_backend_pid() AND ssl)
 AND NOT EXISTS(SELECT FROM pg_roles WHERE pg_has_role(oid,'MEMBER') AND
       (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls OR
        rolname NOT IN (current_user,'pg_read_all_data')))
 AND NOT has_database_privilege(current_database(),'CREATE')
 AND NOT EXISTS(SELECT FROM pg_namespace WHERE nspname !~ '^pg_' AND has_schema_privilege(oid,'CREATE'))
 AND NOT EXISTS(SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
     WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' AND
     ((c.relkind IN ('r','p','v','m','f') AND (NOT has_table_privilege(c.oid,'SELECT') OR
         has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR
         has_any_column_privilege(c.oid,'INSERT,UPDATE') OR c.relrowsecurity OR c.relkind='f'))
      OR (c.relkind='S' AND (NOT has_sequence_privilege(c.oid,'SELECT') OR has_sequence_privilege(c.oid,'UPDATE,USAGE')))))
"""


def summary(pg, env, name, extra=''):
    info = pg.inspect(env, name, SUMMARY.replace('{extra}', extra))
    require(info['major'] == pg.major, 'Match source, target and native tool major versions.', 'db_version')
    require(not info['invalid'], 'Database contains invalid constraints or indexes.', 'db_incompatible')
    return info


def selected_tables(pg, env, name, tables):
    require(tables and len(tables) == len(set(tables)) and all(t.startswith('public.') for t in tables),
            'Select distinct ordinary tables in public.')
    refs = ','.join(f'to_regclass({literal(table(item))})' for item in tables)
    ok = pg.sql(env, name, f"""
        WITH chosen AS (SELECT unnest(ARRAY[{refs}]) AS id)
        SELECT (SELECT count(*) FROM pg_class WHERE oid IN (SELECT id FROM chosen) AND relkind='r')={len(tables)}
         AND NOT EXISTS(SELECT FROM pg_constraint WHERE contype='f' AND conrelid IN (SELECT id FROM chosen)
                        AND confrelid NOT IN (SELECT id FROM chosen))
         AND NOT EXISTS(SELECT FROM pg_inherits WHERE inhrelid IN (SELECT id FROM chosen)
                        OR inhparent IN (SELECT id FROM chosen))
         AND NOT EXISTS(SELECT FROM pg_attribute a JOIN pg_type t ON t.oid=a.atttypid
                        WHERE a.attrelid IN (SELECT id FROM chosen) AND NOT a.attisdropped
                        AND t.typnamespace <> 'pg_catalog'::regnamespace);
    """)
    require(ok == 't', 'Selection is missing a table, type, partition or foreign key dependency.', 'db_dependency')


def filtering(config, mode, tables):
    rules = config.get('sanitize', {})
    excluded = config.get('exclude_data', [])
    require(isinstance(rules, dict) and isinstance(excluded, list), 'Invalid sanitization policy.')
    statements = []
    flags = []
    for key in excluded:
        relation = table(key)
        if mode == 'schema' or (tables and key not in tables):
            continue
        flags.append('--exclude-table-data=' + relation)
        statements.append(f'DELETE FROM {relation};')
    for key, rule in rules.items():
        relation = table(key)
        require(isinstance(rule, dict) and rule and not rule.keys() - {'delete_where', 'set'}, 'Invalid filtering rule.')
        if mode == 'schema' or (tables and key not in tables):
            continue
        for action in ('delete_where', 'set'):
            if action not in rule:
                continue
            values = rule[action]
            require(isinstance(values, dict) and values, 'Expected nonempty configured column values.')
            if action == 'delete_where':
                where = ' AND '.join(f'{ident(c)} IS NOT DISTINCT FROM {literal(v)}' for c, v in values.items())
                statements.append(f'DELETE FROM {relation} WHERE {where};')
            else:
                cols = ', '.join(f'{ident(c)} = {literal(v)}' for c, v in values.items())
                statements.append(f'UPDATE {relation} SET {cols};')
    return flags, '\n'.join(statements)


def migrations(pg, env, name, info, config):
    scripts = config.get('migrations', [])
    require(isinstance(scripts, list), 'Expected ordered local migrations.')
    expected, commands = {}, []
    applied = {}
    if info['control']:
        applied = pg.inspect(env, name, "SELECT coalesce(json_object_agg(id, digest),'{}') FROM localtest_control.migrations")
    for script in scripts:
        key = script['id']
        ident(key)
        sql = script['sql'].strip().removesuffix(';')
        require(key not in expected and re.match(r'(?i)^(CREATE|ALTER|DROP|INSERT|UPDATE|DELETE|TRUNCATE|COMMENT)\s', sql)
                and not re.search(r'(?i)\b(DATABASE|ROLE|USER|GROUP|SYSTEM|TABLESPACE|SUBSCRIPTION)\b', sql)
                and not any(c in sql for c in (';', '\\', '\x00', '--', '/*')),
                'Each migration requires one trusted local statement and a unique id.')
        expected[key] = fingerprint([len(expected), sql])
        if key not in applied:
            commands.extend([sql + ';', f"INSERT INTO localtest_control.migrations VALUES ('{key}','{expected[key]}');"])
    require(applied == dict(list(expected.items())[:len(applied)]),
            'Applied migration history differs from local policy.', 'db_migration_drift')
    if commands and not info['control']:
        commands[:0] = ['CREATE SCHEMA localtest_control;',
                        'CREATE TABLE localtest_control.migrations(id text PRIMARY KEY, digest text NOT NULL);']
    return {'applied': len(applied), 'pending': len(expected) - len(applied)}, '\n'.join(commands)


def _target_identity(spec):
    return fingerprint([spec[k] for k in ('host', 'port', 'database', 'user', 'system_identifier')])


class Target:
    """The maintenance DB owns the cutover transaction; stage and previous DBs stay private."""

    def __init__(self, ctx, pg, spec, config):
        self.ctx, self.pg, self.spec = ctx, pg, spec
        self.env = endpoint(ctx, spec, False)
        self.name = spec['database']
        self.server = _server_endpoint(spec)
        # Re-pinning a container after recreation must not hide an unfinished cutover.
        stable = _target_identity(spec)
        self.journal = ctx.state / 'postgres' / stable / 'promotion.json'
        self.identity = self._archive_identity(stable)
        self.folder = ctx.state / 'postgres' / self.identity
        self.stage = None
        self.retain = config.get('retain', 3)
        require(type(self.retain) is int and 1 <= self.retain <= 100, 'Invalid backup retention count.')
        server_address, server_port = self.server
        self.server_guard = f"""inet_server_addr() = '{server_address}'::inet AND inet_server_port() = {server_port}
            AND current_user={literal(spec['user'])}"""
        self.guard = f"""(SELECT system_identifier::text FROM pg_control_system()) = '{spec['system_identifier']}'
            AND {self.server_guard} AND current_database()='postgres'
            AND EXISTS(SELECT FROM pg_roles WHERE rolname=current_user AND rolcreatedb AND NOT rolsuper
                       AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls)
            AND NOT EXISTS(SELECT FROM pg_roles WHERE pg_has_role(oid,'MEMBER') AND
                           (rolsuper OR rolcreaterole OR rolreplication OR rolbypassrls OR rolname IN
                            ('pg_execute_server_program','pg_write_server_files','pg_read_server_files')))"""
        if 'app_role' in spec:
            self.guard += f""" AND EXISTS(SELECT FROM pg_roles WHERE rolname={literal(spec['app_role'])}
                AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole AND NOT pg_has_role(oid,current_user,'MEMBER'))"""
        self.record = read_json(self.journal, {})
        self.live, self.incoming, self.previous = self.inventory()
        if self.record.get('state') == 'promoting':
            if self.live == self.record['new_oid'] and not self.incoming and self.previous == self.record['old_oid']:
                self.record['state'] = 'promoted'
            else:
                raise Failure('needs_attention', 'Uncertain cutover. Inspect the private promotion journal and database OIDs before proceeding.')
        self.info = self.summary(self.name, self.live) if self.live else None

    def _archive_identity(self, stable):
        return fingerprint([stable, self.server]) if 'docker' in self.spec else stable

    def summary(self, name, oid):
        info = summary(self.pg, self.env, name, f", 'server_ok', ({self.server_guard})")
        require(info.pop('server_ok') and info['oid'] == oid, 'Target changed during preflight.', 'db_identity')
        return info

    def inventory(self):
        names = [self.name, self.record.get('incoming', ''), self.record.get('previous', '')]
        lookups = ','.join(f"""(SELECT CASE WHEN datdba=current_user::regrole AND NOT datistemplate
            THEN oid::bigint ELSE -1 END FROM pg_database WHERE datname={literal(name)})""" for name in names)
        valid, major, available, *oids = self.pg.inspect(self.env, 'postgres', f"""
            SELECT json_build_array({self.guard}, current_setting('server_version_num')::integer / 10000,
            (SELECT json_object_agg(name,default_version) FROM pg_available_extensions), {lookups})
        """)
        require(valid and -1 not in oids, 'Wrong local cluster, server endpoint, database owner or role privileges.', 'db_identity')
        require(major == self.pg.major, 'Local PostgreSQL server and tool versions must match.', 'db_version')
        self.available = available
        return oids

    def compatible(self, info):
        require(info['major'] == self.pg.major, 'PostgreSQL versions do not match.', 'db_version')
        require(all(self.available.get(k) == v for k, v in info['extensions'].items()),
                'Install matching local extension versions.', 'db_extensions')

    def artifact(self, key, from_target):
        require(isinstance(key, str) and re.fullmatch(TOKEN, key), 'Restore requires a stored backup id.')
        identity = self.identity
        if from_target is not None:
            # Resolve only the approved archive namespace. Do not connect to,
            # lock or require the original live database for a separate restore.
            origin = self.ctx.target('db', from_target)
            endpoint(self.ctx, origin, False)
            require(all(origin[k] == self.spec[k] for k in ('host', 'port', 'user', 'system_identifier'))
                    and _server_endpoint(origin) == self.server,
                    'Cross-target restore requires the same local cluster and manager.', 'db_identity')
            identity = self._archive_identity(_target_identity(origin))
        path = self.ctx.state / 'postgres' / identity / (key + '.dump')
        meta = read_json(path.with_suffix('.json'), {})
        require(meta.get('identity') == identity and meta.get('artifact') == key,
                'No such backup for this target.', 'db_artifact')
        self.compatible(meta)
        self.pg.verify(path, meta['sha256'])
        return path, meta

    def dump(self, path, *flags):
        # The maintenance guard cannot run in an arbitrary app DB. Prove that
        # its exporter is visible on the pinned cluster before accepting a dump.
        marker = 'localtest-' + secrets.token_hex(16)
        with self.pg.snapshot(self.env, self.name, marker, self.server_guard) as token:
            valid = self.pg.sql(self.env, 'postgres', f"""
                SELECT ({self.guard}) AND EXISTS (
                    SELECT FROM pg_stat_activity WHERE application_name={literal(marker)}
                    AND usename=current_user AND datid={self.live} AND datname={literal(self.name)});
            """)
            require(valid == 't', 'Local backup target changed.', 'db_identity')
            return self.pg.dump(self.env, self.name, path, '--snapshot=' + token, *flags)

    def backup(self):
        self.compatible(self.info)
        key = self.ctx.operation_id
        path = self.folder / (key + '.dump')
        require(not path.exists(), 'This operation already created an archive.', 'needs_attention')
        self.ctx.progress('db_backup')
        try:
            digest = self.dump(path)
            self.pg.verify(path, digest)
            write_json(path.with_suffix('.json'), dict(self.info, artifact=key, sha256=digest, identity=self.identity))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        archives = sorted(self.folder.glob('*.dump'), key=lambda p: p.stat().st_mtime_ns, reverse=True)
        for old in archives[self.retain:]:
            old.unlink()
            old.with_suffix('.json').unlink(missing_ok=True)
        return path

    def create_stage(self):
        name = 'lt_stage_' + secrets.token_hex(16)
        quoted = ident(name)
        require(self.inventory()[0] == self.live, 'Target changed before staging.', 'db_identity')
        # CREATE/DROP DATABASE cannot use a transaction. Generate only the fixed,
        # random stage name, in the same authenticated session as the identity check.
        created = self.pg.sql(self.env, 'postgres', f"""
            SELECT 'CREATE DATABASE {quoted} TEMPLATE template0 ALLOW_CONNECTIONS false'
              WHERE {self.guard} \\gexec
            BEGIN;
            REVOKE ALL ON DATABASE {quoted} FROM PUBLIC;
            ALTER DATABASE {quoted} ALLOW_CONNECTIONS true;
            COMMIT;
            SELECT oid FROM pg_database WHERE datname={literal(name)} AND datdba=current_user::regrole;
        """, write=True)
        require(created.isdecimal(), 'The local stage could not be identified.', 'db_identity')
        self.stage = (name, int(created))
        return name

    def discard_stage(self):
        if self.stage is None:
            return
        name, oid = self.stage
        self.pg.sql(self.env, 'postgres', f"""
            SELECT 'DROP DATABASE {ident(name)}' FROM pg_database
              WHERE {self.guard} AND datname={literal(name)} AND oid={oid}
                AND datdba=current_user::regrole \\gexec
        """, write=True)

    def promote(self, incoming, oid, rollback=False):
        name = ident(self.name)
        stage = ident(incoming)
        previous = 'lt_prior_' + secrets.token_hex(16) if self.live else ''
        record = dict(state='promoting', operation=self.ctx.operation_id, incoming=incoming, previous=previous,
                      old_oid=self.live, new_oid=oid)
        self.record = record
        require(self.inventory() == [self.live, oid, None], 'Target changed before promotion.', 'db_identity')
        sql = ['BEGIN;']
        # PostgreSQL takes exclusive database locks and refuses active sessions.
        # Check OIDs under those locks, so a concurrent rename cannot change the approved swap.
        if self.live:
            sql.extend([f'ALTER DATABASE {name} RENAME TO {ident(previous)};',
                        f'ALTER DATABASE {ident(previous)} ALLOW_CONNECTIONS false;'])
        sql.append(f'ALTER DATABASE {stage} RENAME TO {name};')
        if rollback:
            sql.append(f'ALTER DATABASE {name} ALLOW_CONNECTIONS true;')
        elif 'app_role' in self.spec:
            sql.append(f"GRANT CONNECT ON DATABASE {name} TO {ident(self.spec['app_role'])};")
        guard = self.guard + f" AND EXISTS(SELECT FROM pg_database WHERE oid={oid} AND datname={literal(self.name)})"
        if self.live:
            guard += f" AND EXISTS(SELECT FROM pg_database WHERE oid={self.live} AND datname={literal(previous)})"
        sql.extend([f"DO $$ BEGIN IF ({guard}) IS NOT TRUE THEN RAISE EXCEPTION 'identity'; END IF; END $$;", 'COMMIT;'])
        self.ctx.progress('db_promotion')
        # After this point, even an apparently failed swap needs reconciliation.
        self.stage = None
        write_json(self.journal, record)
        try:
            self.ctx.check()
            self.pg.sql(self.env, 'postgres', '\n'.join(sql), write=True)
            require(self.inventory() == [oid, None, self.live], 'Confirm the database OIDs.', 'needs_attention')
        except (Failure, OSError):
            # Never repeat a rename, even when the acknowledgement was lost.
            raise Failure('needs_attention', 'Check database status and the private promotion journal; do not replay cutover.') from None
        record['state'] = 'promoted'
        write_json(self.journal, record)


def space(ctx, config, expanded, backup):
    volume = Path(config.get('data_dir', ''))
    require(volume.is_absolute() and volume.is_dir(), 'Configure a visible directory on the local PostgreSQL volume.')
    # Include the stage, an index/WAL allowance, and local compressed archives.
    state_bytes = expanded + backup + 16 * BLOCK
    db_bytes = 2 * expanded + 16 * BLOCK
    if volume.stat().st_dev == ctx.state.stat().st_dev:
        state_bytes += db_bytes
    require(shutil.disk_usage(ctx.state).free >= state_bytes and shutil.disk_usage(volume).free >= db_bytes,
            'Insufficient space on database or private snapshot volume.', 'db_space')


def plan_pull(ctx, pg, target, config, args):
    source = ctx.source('db', args.source)
    require(source.get('trusted_dump') is True, 'Only trust exports from approved database administrators.')
    require(source.get('sanitized') is True or (config.get('require_sanitized_source') is False
            and source.get('allow_private_staging') is True and 'url' not in source),
            'Policy requires an approved pre-sanitized development dataset.', 'db_source_filter')
    require(args.mode in ('full', 'schema', 'data', 'selective') and isinstance(args.table, list),
            'Invalid snapshot mode.')
    mode = 'selective' if args.table and args.mode == 'full' else args.mode
    require(bool(args.table) == (mode == 'selective'), 'Use --table only with a selective snapshot.')
    require(mode != 'data' or target.live, 'Data-only mode requires an existing target schema.')
    flags, filters = filtering(config, mode, args.table)
    if 'url' in source:
        require(mode == 'full', 'Immutable exports require full mode.')
        target.compatible(source)
        request = https_source(ctx, source)
        size = max(source['expanded_bytes'], source['size'])
        def acquire(path):
            transfer = incremental if 'chunk_sha256' in source else download
            transfer(ctx, request, source, path, args.resume)
            return source['sha256']
    else:
        env = endpoint(ctx, source, True)
        name = source['database']
        require(not all(source[k] == target.spec[k] for k in ('host', 'port', 'database')),
                'A source cannot be its own target.', 'db_identity')
        info = summary(pg, env, name, SOURCE_CHECK)
        require(info['safe'] and not info['control'], 'Expected a TLS read-only role and no reserved schema.', 'db_source_role')
        target.compatible(info)
        size = info['size']
        if mode == 'selective':
            selected_tables(pg, env, name, args.table)
            flags.extend(['--strict-names', *('--table=' + table(t) for t in args.table)])
        elif mode == 'schema':
            flags.append('--schema-only')
        elif mode == 'data':
            require(info['extensions'] == target.info['extensions'] and not target.info['control'],
                    'Data-only mode requires matching extensions and no local migration ledger.', 'db_incompatible')
            flags.append('--data-only')
        def acquire(path):
            return pg.dump(env, name, path, *flags)
    return mode, size, filters, acquire, 'url' in source


def stage_restore(ctx, target, path, mode, filters, migration_sql):
    pg, env = target.pg, target.env
    ctx.progress('db_stage')
    name = target.create_stage()
    if mode == 'data':
        schema = target.folder / 'schema.tmp'
        try:
            digest = target.dump(schema, '--schema-only')
            pg.verify(schema, digest)
            pg.restore(env, name, schema, '--section=pre-data')
            pg.restore(env, name, path)
            if filters:
                pg.sql(env, name, f'BEGIN;\n{filters}\nCOMMIT;', write=True)
            pg.restore(env, name, schema, '--section=post-data')
        finally:
            schema.unlink(missing_ok=True)
    elif filters:
        pg.restore(env, name, path, '--section=pre-data', '--section=data')
        pg.sql(env, name, f'BEGIN;\n{filters}\nCOMMIT;', write=True)
        pg.restore(env, name, path, '--section=post-data')
    else:
        pg.restore(env, name, path)
    if migration_sql:
        ctx.progress('db_migrations')
        pg.sql(env, name, f'BEGIN;\n{migration_sql}\nCOMMIT;', write=True)
    info = target.summary(*target.stage)
    require(mode == 'local' or not info['control'], 'Source uses a reserved schema.')
    if 'app_role' in target.spec:
        role = ident(target.spec['app_role'])
        pg.sql(env, name, f"""
            BEGIN;
            GRANT USAGE ON SCHEMA public TO {role};
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {role};
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role};
            COMMIT;
        """, write=True)
    return name, info['oid']


def command(ctx, action, args):
    config = ctx.config['db']
    spec = ctx.target('db', args.target)
    ctx.progress('db_preflight')
    pg = Native(ctx, config)
    target = Target(ctx, pg, spec, config)
    info = target.info
    if action == 'status':
        result = dict(exists=bool(info), major=pg.major, promotion=target.record.get('state', 'none'),
                      rollback_available=bool(target.previous and target.live == target.record.get('new_oid')
                                              and target.previous == target.record.get('old_oid')))
        if info:
            result.update(tables=info['tables'], bytes=info['size'], extensions=len(info['extensions']))
        return result
    require(action in ('pull', 'restore', 'backup', 'rollback', 'migrate', 'migration-status'), 'Unsupported database action.')
    require(info or action in ('pull', 'restore'), 'No configured local database exists.', 'db_missing')
    migration_sql = filters = ''
    mode = 'local'
    size = info['size'] if info else 0
    if action in ('migration-status', 'migrate'):
        status, migration_sql = migrations(pg, target.env, target.name, info, config)
        if action == 'migration-status' or not migration_sql:
            return status
    if action == 'pull':
        mode, size, filters, acquire, immutable = plan_pull(ctx, pg, target, config, args)
    elif action == 'restore':
        path, meta = target.artifact(args.artifact, args.from_target)
        size = meta['size']
    elif action == 'rollback':
        require(target.record.get('state') == 'promoted' and target.previous and target.live == target.record['new_oid']
                and target.previous == target.record['old_oid'], 'No matching prior database to roll back to.', 'db_identity')
    if info:
        target.compatible(info)
    space(ctx, config, size, info['size'] if info else 0)
    if args.dry_run:
        return dict(dry_run=True, mode=mode, selected=len(args.table), estimated_bytes=size, target_exists=bool(info),
                    replace_required=bool(info), backup_required=bool(info), approval_required=True,
                    source_major=pg.major, target_major=pg.major, sanitization=bool(filters), resumable=immutable)
    require(not info or args.replace or action == 'backup', 'Pass --replace and approve to replace an existing target.', 'db_replace')
    target.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    result = {}
    try:
        if action == 'pull':
            path = target.folder / ('snapshot.part' if immutable else 'snapshot.tmp')
            keep_partial = False
            try:
                digest = acquire(path)
                pg.verify(path, digest)
                incoming, oid = stage_restore(ctx, target, path, mode, filters, '')
                if immutable and 'chunk_sha256' in ctx.source('db', args.source):
                    path.replace(path.with_suffix('.verified'))
            except Failure as exc:
                keep_partial = immutable and (exc.retryable or exc.code in ('timeout', 'cancelled'))
                raise
            finally:
                if not keep_partial:
                    path.unlink(missing_ok=True)
            result['mode'] = mode
        elif action == 'restore':
            incoming, oid = stage_restore(ctx, target, path, mode, '', '')
        elif action == 'rollback':
            incoming, oid = target.record['previous'], target.previous
        if info:
            backup = target.backup()
            result['artifact'] = ctx.operation_id
            if action == 'backup':
                return dict(result, bytes=backup.stat().st_size)
            if action == 'migrate':
                incoming, oid = stage_restore(ctx, target, backup, mode, '', migration_sql)
                result['applied'] = status['pending']
        target.promote(incoming, oid, rollback=action == 'rollback')
        return dict(result, promoted=True, rollback_available=bool(info))
    except (Failure, OSError):
        # The stage reference is cleared before a potentially uncertain cutover.
        target.discard_stage()
        raise
