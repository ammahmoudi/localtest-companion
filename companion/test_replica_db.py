"""Set LOCALTEST_TEST_PG_BIN to a PostgreSQL bin directory to run two private clusters."""
from argparse import Namespace
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import replica_db as db
from replica_policy import Context, Failure, OPTIONS


class Local:
    source = Context.source
    target = Context.target
    _endpoint = Context._endpoint

    def __init__(self, path):
        self.state = path
        self.events = []
        self.operation_id = secrets.token_hex(16)
        self.config = {'db': {'source': 'dev', 'target': 'local', 'data_dir': str(path),
                              'sources': {'dev': {'environment': 'development', 'read_only': True}},
                              'targets': {'local': {'environment': 'local'}}}}
        self.cancelled = False

    def check(self):
        if self.cancelled:
            raise Failure('cancelled', 'Cancelled')

    def secret(self, ref):
        return self.state / ref

    def progress(self, stage, **fields):
        self.check()
        self.events.append([stage, fields])

    def run(self, action, **kwargs):
        self.operation_id = secrets.token_hex(16)
        return db.command(self, action, Namespace(**(OPTIONS | kwargs)))


def certificate(root):
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1,DNS:127.0.0.1',
                    '-keyout', root / 'key.pem', '-out', root / 'cert.pem'],
                   check=True, stderr=subprocess.DEVNULL)


class Safety(unittest.TestCase):
    def test_denies_unsafe_filters_endpoints_and_unapproved_transfers(self):
        ctx = Local(Path('.'))
        for host in ('localhost', '127.0.0.1,other', 'db.test', '127.0.0.1/32'):
            with self.assertRaises(Failure):
                db.endpoint(ctx, dict(host=host, database='copy', port=1234, user='owner',
                                      passfile='secret', system_identifier='234'), False)
        for value in ('accounts', 'public.*', 'public.users;DROP', 'pg_catalog.\nusers'):
            with self.assertRaises(Failure):
                db.filtering({'exclude_data': [value]}, 'full', [])
        spec = ctx.config['db']['sources']['dev']
        spec.update(trusted_dump=True, allow_private_staging=True)
        with self.assertRaisesRegex(Failure, 'pre-sanitized'):
            db.plan_pull(ctx, None, None, {}, Namespace(source=None))
        spec['environment'] = 'production'
        with self.assertRaisesRegex(Failure, 'development'):
            db.plan_pull(ctx, None, None, {}, Namespace(source=None))

    def test_docker_mapping_never_changes_client_destination(self):
        ctx = Local(Path('.'))
        target = dict(host='127.0.0.1', port=15432, database='copy', user='owner',
                      passfile='secret', system_identifier='234')
        self.assertEqual(db._server_endpoint(target), ('127.0.0.1', 15432))
        for address in ('172.19.0.3', 'fd12::2'):
            mapped = dict(target, docker=dict(server_address=address, server_port=5432))
            env = db.endpoint(ctx, mapped, False)
            self.assertEqual((env['PGHOST'], env['PGHOSTADDR'], env['PGPORT']), ('127.0.0.1', '127.0.0.1', '15432'))
            self.assertEqual(db._server_endpoint(mapped), (address, 5432))
            with self.assertRaisesRegex(Failure, 'loopback'):
                db.endpoint(ctx, dict(mapped, host=address), False)
            with self.assertRaisesRegex(Failure, 'local targets'):
                db.endpoint(ctx, mapped, True)

    def test_invalid_docker_mapping_never_falls_back_to_direct(self):
        valid = dict(server_address='192.168.25.4', server_port=5432)
        invalid = [None, False, {}, {'server_port': 5432}, {'server_address': '10.0.0.2'},
                   dict(valid, unexpected=True)]
        invalid += [dict(valid, server_port=value) for value in (0, 65536, True, '5432', 5432.5)]
        invalid += [dict(valid, server_address=value) for value in (
            'db', '10.0.0.0/8', '172.32.0.1', '127.0.0.1', '0.0.0.0', '::1', 'fd00::1%eth0',
            '169.254.0.1', '8.8.8.8', "10.0.0.2' OR true --", 42)]
        for mapping in invalid:
            with self.subTest(mapping=mapping), self.assertRaises(Failure):
                db._server_endpoint(dict(host='127.0.0.1', port=15432, docker=mapping))

    def test_no_retry_of_policy_and_cancelled_backoff(self):
        ctx = Local(Path('.'))
        calls = []
        def operation(attempt):
            calls.append(attempt)
            ctx.cancelled = True
            raise Failure('db_transport', 'disconnect', True)
        with self.assertRaisesRegex(Failure, 'Cancelled'):
            db.retry(ctx, operation)
        self.assertEqual(calls, [0])
        ctx.cancelled = False
        def denied(attempt):
            calls.append(attempt)
            raise Failure('db_policy', 'denied')
        with self.assertRaisesRegex(Failure, 'denied'):
            db.retry(ctx, denied)
        self.assertEqual(calls, [0, 0])

    def test_https_disconnect_checkpoint_corruption_and_changed_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            certificate(root)
            ctx = Local(root)
            data = b'a' * db.BLOCK + b'b' * db.BLOCK + b'private-row'
            starts = []
            class Server(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_HEAD(self):
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(data)))
                    self.end_headers()

                def do_GET(self):
                    start, _, stop = self.headers.get('Range', 'bytes=0-')[6:].partition('-')
                    offset, last = int(start), int(stop or len(data) - 1)
                    starts.append(offset)
                    self.send_response(206 if 'Range' in self.headers else 200)
                    self.send_header('Content-Length', str(last + 1 - offset))
                    if 'Range' in self.headers:
                        self.send_header('Content-Range', f'bytes {offset}-{last}/{len(data)}')
                    self.end_headers()
                    if len(starts) == 1:
                        self.wfile.write(data[:db.BLOCK + 10])
                        self.connection.shutdown(socket.SHUT_WR)
                    else:
                        self.wfile.write(data[offset:last + 1])

            with ThreadingHTTPServer(('127.0.0.1', 0), Server) as server:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(root / 'cert.pem', root / 'key.pem')
                server.socket = tls.wrap_socket(server.socket, server_side=True)
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    spec = dict(url=f'https://127.0.0.1:{server.server_port}/private', size=len(data),
                                expanded_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), extensions={}, ca='cert.pem')
                    request = db.https_source(ctx, spec)
                    path = root / 'snapshot.part'
                    db.download(ctx, request, spec, path, False)
                    self.assertEqual(starts, [0, db.BLOCK])
                    self.assertEqual(path.read_bytes(), data)
                    hashes = [hashlib.sha256(data[i:i + db.BLOCK]).hexdigest() for i in (0, db.BLOCK)]
                    db.write_json(path.with_suffix('.chunks'), dict(identity=db.fingerprint(spec), chunks=hashes))
                    path.write_bytes(data[:db.BLOCK] + b'x' * db.BLOCK)
                    db.download(ctx, request, spec, path, True)
                    self.assertEqual(starts[-1], db.BLOCK)
                    data = b'z' * len(data)
                    with self.assertRaisesRegex(Failure, 'checksum mismatch'):
                        db.download(ctx, request, spec, path, True)
                    self.assertFalse(path.exists())
                    path.with_suffix('.verified').write_bytes(data)
                    data = data[:db.BLOCK] + b'q' * db.BLOCK + data[2 * db.BLOCK:]
                    spec.update(sha256=hashlib.sha256(data).hexdigest(), chunk_sha256=[
                        hashlib.sha256(data[i:i+db.BLOCK]).hexdigest() for i in range(0, len(data), db.BLOCK)])
                    starts.clear()
                    starts.append(-1)  # Only the initial full download simulates a disconnect.
                    db.incremental(ctx, db.https_source(ctx, spec), spec, path, False)
                    self.assertEqual(starts[1:], [db.BLOCK])
                    self.assertEqual(path.read_bytes(), data)
                    self.assertNotIn('private-row', str(ctx.events))
                finally:
                    server.shutdown()
                    thread.join()


@unittest.skipUnless(os.environ.get('LOCALTEST_TEST_PG_BIN'), 'opt in with LOCALTEST_TEST_PG_BIN')
class PostgreSQL(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = Local(self.root)
        self.bin = Path(os.environ['LOCALTEST_TEST_PG_BIN']).resolve()
        self.cfg = self.ctx.config['db']
        self.cfg['bin_dir'] = str(self.bin)
        self.env = {'LC_ALL': 'C', 'PATH': '/usr/bin:/bin', 'HOME': str(self.root)}
        certificate(self.root)
        self.src = self.cluster('source', True)
        self.dst = self.cluster('target', False)
        password = secrets.token_hex(16)
        self.admin(self.src, 'postgres', f"""
            CREATE ROLE reader LOGIN PASSWORD '{password}';
            CREATE DATABASE samples;
        """)
        self.admin(self.src, 'samples', """
            REVOKE CREATE ON SCHEMA public FROM PUBLIC;
            CREATE TABLE people(id integer PRIMARY KEY, email text, sensitive boolean);
            CREATE TABLE visits(person_id integer REFERENCES people(id));
            CREATE TABLE billing(id integer);
            INSERT INTO people VALUES (1,'private-row',false),(2,'sensitive-row',true);
            INSERT INTO billing VALUES (12);
            INSERT INTO visits VALUES (1);
            GRANT USAGE ON SCHEMA public TO reader;
            GRANT SELECT ON ALL TABLES IN SCHEMA public TO reader;
        """)
        self.admin(self.dst, 'postgres', f"""
            CREATE ROLE manager LOGIN CREATEDB PASSWORD '{password}';
            CREATE ROLE app LOGIN;
            GRANT EXECUTE ON FUNCTION pg_control_system() TO manager;
        """)
        system_id = self.admin(self.dst, 'postgres', 'SELECT system_identifier FROM pg_control_system()')
        pgpass = self.root / 'pass'
        pgpass.write_text(f'127.0.0.1:{self.src}:samples:reader:{password}\n127.0.0.1:{self.dst}:*:manager:{password}\n')
        pgpass.chmod(0o600)
        self.source = self.cfg['sources']['dev']
        self.source.update(host='127.0.0.1', port=self.src, database='samples', user='reader', passfile='pass',
                           ca='cert.pem', trusted_dump=True, allow_private_staging=True)
        self.target = self.cfg['targets']['local']
        self.target.update(host='127.0.0.1', port=self.dst, database='copy', user='manager', passfile='pass',
                           system_identifier=system_id, app_role='app')
        self.cfg.update(require_sanitized_source=False, exclude_data=['public.billing'],
                        sanitize={'public.people': {'delete_where': {'sensitive': True}, 'set': {'email': None}}})
        self.password = password

    def cluster(self, name, tls):
        data = self.root / name
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        subprocess.run([self.bin / 'initdb', '-N', '-D', data, '-U', 'test_admin', '--auth-local=trust',
                        '--auth-host=scram-sha-256', '--no-locale', '-E', 'UTF8'], env=self.env,
                       stdout=subprocess.DEVNULL, check=True)
        with (data / 'postgresql.conf').open('a') as conf:
            conf.write(f"\nfsync=off\nport={port}\nunix_socket_directories='{self.root}'\nlisten_addresses='127.0.0.1'\n")
            if tls:
                conf.write(f"ssl=on\nssl_cert_file='{self.root}/cert.pem'\nssl_key_file='{self.root}/key.pem'\n")
        command = [self.bin / 'pg_ctl', '-D', data, '-s', '-w']
        subprocess.run(command + ['-l', data / 'server.log', 'start'], env=self.env, check=True)
        self.addCleanup(subprocess.run, command + ['-m', 'immediate', 'stop'], env=self.env, check=True)
        return port

    def admin(self, port, name, sql):
        return subprocess.check_output([self.bin / 'psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-U', 'test_admin',
                                        '-h', self.root, '-p', str(port), '-d', name], text=True, input=sql, env=self.env).strip()

    def test_correct_cluster_at_unapproved_server_address_is_rejected(self):
        self.target['docker'] = dict(server_address='172.18.0.3', server_port=self.dst)
        with self.assertRaisesRegex(Failure, 'server endpoint'):
            self.ctx.run('pull')
        self.assertEqual(self.admin(self.dst, 'postgres',
            "SELECT count(*) FROM pg_database WHERE datname='copy' OR datname LIKE 'lt_stage_%'"), '0')

    def test_backup_cannot_switch_databases_after_preflight(self):
        self.ctx.run('pull')
        self.admin(self.dst, 'postgres', 'CREATE DATABASE unrelated OWNER manager')
        original = db.Native.dump
        def redirect(native, env, database, path, *flags):
            return original(native, env, 'unrelated', path, *flags)
        with patch.object(db.Native, 'dump', redirect), self.assertRaises(Failure):
            self.ctx.run('backup')
        self.assertFalse(list(self.root.glob('postgres/*/*.dump')))

    def test_repin_cannot_hide_unresolved_promotion(self):
        self.ctx.run('pull')
        pg = db.Native(self.ctx, self.cfg)
        direct = db.Target(self.ctx, pg, self.target, self.cfg)
        db.write_json(direct.journal, {'state': 'promoting', 'new_oid': direct.live + 1,
                                       'old_oid': direct.live, 'incoming': 'absent', 'previous': 'absent'})
        self.target['docker'] = dict(server_address='10.1.1.2', server_port=5432)
        with patch.object(db.Target, 'inventory', return_value=[direct.live, None, None]):
            with self.assertRaisesRegex(Failure, 'Uncertain cutover'):
                self.ctx.run('status')

    def test_staged_copy_private_backup_replacement_migrations_and_rollback(self):
        run = self.ctx.run
        with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as calls:
            self.assertFalse(run('pull', dry_run=True)['target_exists'])
            self.assertFalse(run('status')['exists'])
            self.assertTrue(run('pull')['promoted'])
            self.assertNotIn(self.password, str(calls.call_args_list))
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*), count(email) FROM people'), '1|0')
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*) FROM billing'), '0')
        self.assertEqual(self.admin(self.src, 'samples', 'SELECT count(email) FROM people'), '2')
        self.assertEqual(run('status')['tables'], 3)
        with self.assertRaisesRegex(Failure, '--replace'):
            run('pull')
        artifact = run('backup')['artifact']
        archive = next(self.root.glob('postgres/*/' + artifact + '.dump'))
        self.assertEqual(archive.stat().st_mode & 0o777, 0o600)
        self.admin(self.dst, 'copy', 'INSERT INTO billing VALUES (33);')
        self.cfg['targets']['second'] = dict(self.target, database='second')
        self.cfg['targets']['other'] = dict(self.target, database='other', system_identifier='1')
        with self.assertRaisesRegex(Failure, 'No such backup'):
            run('restore', artifact=artifact, target='second', from_target=None)
        with self.assertRaisesRegex(Failure, 'same local cluster'):
            run('restore', artifact=artifact, target='second', from_target='other')
        self.cfg['targets']['mapped'] = dict(self.target, docker=dict(server_address='10.1.0.2', server_port=5432))
        with self.assertRaisesRegex(Failure, 'same local cluster'):
            run('restore', artifact=artifact, target='second', from_target='mapped')
        self.assertTrue(run('restore', artifact=artifact, target='second', from_target='local')['promoted'])
        self.assertEqual(self.admin(self.dst, 'second', 'SELECT count(*) FROM billing'), '0')
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT id FROM billing'), '33')
        self.assertTrue(run('restore', artifact=artifact, replace=True)['promoted'])
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*) FROM billing'), '0')
        self.assertTrue(run('rollback', replace=True)['promoted'])
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT id FROM billing'), '33')
        self.cfg['migrations'] = [{'id': 'first', 'sql': 'ALTER TABLE public.billing ADD COLUMN total integer'}]
        self.assertEqual(run('migration-status')['pending'], 1)
        self.assertEqual(run('migrate', replace=True)['applied'], 1)
        self.assertEqual(run('migration-status')['pending'], 0)
        self.cfg['migrations'].append({'id': 'broken', 'sql': 'ALTER TABLE public.missing ADD COLUMN x int'})
        with self.assertRaises(Failure):
            run('migrate', replace=True)
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT id, total FROM billing'), '33|')
        self.assertEqual(run('migration-status')['pending'], 1)
        self.assertEqual(self.admin(self.dst, 'postgres',
                                    "SELECT count(*) FROM pg_database WHERE datname LIKE 'lt_stage_%'"), '0')
        self.assertNotIn('private-row', json.dumps(self.ctx.events))
        self.assertNotIn(self.password, json.dumps(self.ctx.events))

    def test_dependency_data_only_target_pin_and_tamper(self):
        run = self.ctx.run
        with self.assertRaisesRegex(Failure, 'dependency'):
            run('pull', table=['public.visits'])
        self.assertTrue(run('pull', mode='schema')['promoted'])
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*) FROM people'), '0')
        self.assertTrue(run('pull', mode='data', replace=True)['promoted'])
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*) FROM people'), '1')
        self.assertTrue(run('pull', table=['public.people', 'public.visits'], replace=True)['promoted'])
        self.assertEqual(run('status')['tables'], 2)
        # Terminate the real libpq connection just after COMMIT. The client
        # must report uncertainty until a fresh OID inventory confirms the swap.
        original = db.Native.sql
        swaps = []
        def lost_ack(native, env, name, query, *, write=False):
            if write and ' RENAME TO ' in query:
                swaps.append(name)
                query += '\nSELECT pg_terminate_backend(pg_backend_pid());'
            return original(native, env, name, query, write=write)
        with patch.object(db.Native, 'sql', lost_ack):
            with self.assertRaisesRegex(Failure, 'do not replay'):
                run('pull', replace=True)
        self.assertEqual(swaps, ['postgres'])
        result = run('status')
        self.assertEqual((result['promotion'], result['tables'], result['rollback_available']), ('promoted', 3, True))
        artifact = run('backup')['artifact']
        archive = next(self.root.glob('postgres/*/' + artifact + '.dump'))
        archive.write_bytes(b'changed')
        with self.assertRaisesRegex(Failure, 'integrity'):
            run('restore', artifact=artifact, replace=True)
        self.target['system_identifier'] = '1'
        with self.assertRaisesRegex(Failure, 'cluster'):
            run('pull', replace=True)
        self.assertEqual(self.admin(self.dst, 'copy', 'SELECT count(*) FROM people'), '1')
