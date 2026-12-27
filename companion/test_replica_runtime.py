"""Synthetic user-manager, WSL and Compose responses; no real service controls."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import replica_runtime as runtime


class Runtime(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.root = home / 'mirror'
        self.root.mkdir()
        self.config = home / 'config'
        self.state = home / 'state'
        self.file = self.config / 'services' / 'demo.json'
        self.file.parent.mkdir(parents=True)
        self.profile = dict(name='demo', local_path=str(self.root), port=4000,
                            url='http://localhost:5000/health')
        self.manager = 'active'
        self.ports = [5000]
        self.windows = 'closed'
        self.calls = []
        for target, attribute, replacement in (
                (runtime, '_run', self.manager_run), (runtime, '_member', lambda p, g: p == '21'),
                (runtime.shutil, 'which', lambda t, path=None: t),
                (runtime.platform, 'release', lambda: '6.6-microsoft-standard-WSL2'),
                (runtime.os, 'geteuid', lambda: 1000)):
            mock = patch.object(target, attribute, replacement, create=True)
            mock.start()
            self.addCleanup(mock.stop)

    def manager_run(self, argv, timeout=5):
        self.calls.append(argv)
        if argv[0].endswith('powershell.exe'):
            return self.windows
        if argv[0] == 'ss':
            return ''.join(f'LISTEN 0 128 127.0.0.1:{port} 0.0.0.0:* users:(("secret",pid=21,fd=8))\n'
                           for port in self.ports)
        if argv[0] == 'systemctl':
            return f'ActiveState={self.manager}\nControlGroup=/user.slice/test.service\n'
        if argv[0] == 'docker' and 'ps' in argv:
            return json.dumps(dict(Project='demo', Service='db', State='running', Health='healthy',
                                   Publishers=[dict(URL='127.0.0.1', TargetPort=5432,
                                                    Protocol='tcp', PublishedPort=54222)]))
        if 'up' in argv or 'restart' in argv:
            return ''
        raise AssertionError(argv)

    def configure(self, **services):
        self.file.write_text(json.dumps({'services': services}))

    def run_action(self, action='health', **kwargs):
        return runtime.command(self.profile, self.config, self.state, action, **kwargs)

    def test_existing_profile_actual_url_and_independent_windows_result(self):
        with patch.object(runtime.http.client, 'HTTPConnection') as client:
            client.return_value.getresponse.return_value.status = 200
            report = self.run_action()['services']['app']
            client.assert_called_once_with('localhost', 5000, timeout=2)
            client.return_value.request.assert_called_once_with('GET', '/health')
            self.assertTrue(report['ready'])
            self.assertEqual(report['windows_tcp'], 'closed')
            self.assertIn('localtest-demo.service', self.calls[0])
            self.assertNotIn('secret', json.dumps(report))
            self.windows = 'open'
            client.return_value.getresponse.return_value.status = 302
            report = self.run_action()['services']['app']
            self.assertFalse(report['ready'])
            self.assertEqual(report['windows_tcp'], 'open')

    @patch.object(runtime, '_linux_probe', return_value=True)
    def test_stale_listener_and_unrelated_owner_block_restart(self, probe):
        self.manager = 'inactive'
        with patch.object(runtime, '_member', return_value=False):
            report = self.run_action()['services']['app']
            self.assertTrue(report['stale_process'])
            self.assertTrue(report['port_conflict'])
            self.assertFalse(report['ready'])
            self.assertEqual(report['observed_ports'], [])
            with self.assertRaises(runtime.Failure):
                self.run_action('restart')
        self.assertFalse(any('restart' in argv for argv in self.calls))

    @patch.object(runtime, '_linux_probe', return_value=True)
    def test_discovery_only_when_unambiguous_and_opted_in(self, probe):
        self.ports = [5001]
        self.assertFalse(self.run_action()['ok'])
        self.configure(api=dict(unit='api.service', url='http://127.0.0.1:5000/ready', discover=True))
        self.assertEqual(runtime.endpoint(self.profile, self.config, 'api'), 'http://127.0.0.1:5001')
        self.assertTrue(self.run_action()['ok'])
        self.ports.append(5002)
        with self.assertRaises(runtime.Failure):
            runtime.endpoint(self.profile, self.config, 'api')

    def test_worker_stale_heartbeat_is_not_ready(self):
        self.configure(worker=dict(unit='worker.service', heartbeat='worker.beat', max_age=5))
        beat = self.state / 'demo' / 'worker.beat'
        beat.parent.mkdir(parents=True)
        beat.touch()
        self.assertTrue(self.run_action()['ok'])
        os.utime(beat, (1, 1))
        self.assertFalse(self.run_action()['ok'])

    @patch.object(runtime, '_linux_probe', return_value=False)
    def test_lockfile_and_migration_review_do_not_apply_changes(self, probe):
        self.configure(api=dict(unit='api.service', cwd='apps/api', migrations='migrations',
                                submodules=['vendor/shared'], port=5000, depends_on=['db']))
        folder = self.root / 'apps/api/migrations'
        folder.mkdir(parents=True)
        (folder / 'new.sql').write_text('private migration text')
        (self.root / 'pnpm-lock.yaml').touch()
        result = self.run_action('plan', dry_run=True)
        report = result['services']['api']
        for flag in ('install_required', 'rebuild_required', 'migration_review', 'restart_required'):
            self.assertTrue(report[flag])
        self.assertEqual(report['missing_submodules'], 1)
        self.assertFalse(result['ok'])
        self.assertFalse(self.state.exists())
        self.assertNotIn('private', json.dumps(result))
        self.assertFalse(any('restart' in argv or 'start' in argv for argv in self.calls))

    @patch.object(runtime, '_linux_probe', return_value=True)
    def test_only_selected_compose_infrastructure_service_restarted(self, probe):
        file = self.config / 'stack.yaml'
        file.touch()
        self.configure(api=dict(unit='api.service', port=5000),
                       database=dict(compose=dict(project='demo', service='db', file=str(file), container_port=5432),
                                     port=5432, discover=True, infrastructure=True))
        with self.assertRaises(runtime.Failure):
            self.run_action('restart')
        result = self.run_action('restart', service='database')
        self.assertEqual(result['services']['database']['port'], 54222)
        self.assertFalse(any(argv[0] == 'systemctl' for argv in self.calls))
        mutations = [argv for argv in self.calls if 'up' in argv or 'restart' in argv]
        self.assertEqual(len(mutations), 1)
        self.assertIn('--no-deps', mutations[0])
        self.assertNotIn('--force-recreate', mutations[0])
        self.assertEqual(mutations[0][-1], 'db')

    @patch.object(runtime, '_linux_probe', return_value=False)
    def test_conflicting_planned_ports_prevent_starting_either_service(self, probe):
        self.ports = []
        self.manager = 'inactive'
        self.configure(a=dict(unit='a.service', port=5000, infrastructure=True),
                       b=dict(unit='b.service', port=5000, infrastructure=True))
        plan = self.run_action('plan')
        self.assertFalse(plan['ok'])
        self.assertTrue(all(report['port_conflict'] for report in plan['services'].values()))
        with self.assertRaises(runtime.Failure):
            self.run_action('up')
        self.assertFalse(any('start' in argv for argv in self.calls))

    @patch.object(runtime, '_linux_probe', return_value=False)
    def test_cancellation_between_inspection_and_dispatch_blocks_start(self, probe):
        self.ports = []
        self.manager = 'inactive'
        self.configure(db=dict(unit='db.service', port=5000, infrastructure=True))
        def check():
            if self.calls:
                raise runtime.Failure('cancelled', 'Cancelled')
        with self.assertRaises(runtime.Failure) as failure:
            self.run_action('up', check=check)
        self.assertEqual(failure.exception.code, 'cancelled')
        self.assertFalse(any('start' in argv for argv in self.calls))

    @patch.object(runtime, '_linux_probe', return_value=True)
    def test_unknown_restart_never_replayed(self, probe):
        def dropped(argv, timeout=5):
            if 'restart' in argv:
                self.calls.append(argv)
                return None
            return self.manager_run(argv, timeout)
        with patch.object(runtime, '_run', dropped), self.assertRaises(runtime.Failure) as failure:
            self.run_action('restart')
        self.assertEqual(failure.exception.code, 'needs_attention')
        self.assertEqual(sum('restart' in argv for argv in self.calls), 1)

    def test_reject_remote_destination_bridge_and_unsafe_paths_before_inspection(self):
        for spec in (dict(url='http://localhost@outside.invalid:80', unit='api.service'),
                     dict(unit='localtest-bridge-demo.service', port=5000),
                     dict(unit='api.service', port=5000, cwd='../config'),
                     dict(unit='api.service', port=True),
                     dict(unit='api.service', heartbeat='../outside')):
            with self.subTest(spec=spec), self.assertRaises(runtime.Failure):
                self.configure(api=spec)
                self.run_action('restart')
        self.assertEqual(self.calls, [])
