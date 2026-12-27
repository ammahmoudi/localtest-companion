import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import localtest
import replica_cli as cli
import replica_policy as policy


class ManagedData(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        for module, attribute in [(policy, 'ETC'), (policy, 'VAR'), (localtest, 'CONFIG'), (localtest, 'STATE')]:
            mock = patch.object(module, attribute, self.root / attribute)
            mock.start()
            self.addCleanup(mock.stop)
        self.settings = policy.ETC / 'demo/policy.json'
        self.cfg = {'allow': ['db-pull', 'db-status', 'db-migrate', 'storage-sync'], 'remote': ['db-pull'],
                    'db': {'source': 'dev', 'target': 'test',
                           'sources': {'dev': {'environment': 'development', 'read_only': True}},
                           'targets': {'test': {'environment': 'local'}}}}
        policy.write_json(self.settings, self.cfg)
        self.job = '8' * 32
        self.state = policy.VAR / 'demo/state'
        self.state.mkdir(parents=True)
        self.request = {'operation': 'db-pull', 'remote': True}
        self.out = io.StringIO()
        logging = redirect_stdout(self.out)
        logging.__enter__()
        self.addCleanup(logging.__exit__, None, None, None)

    def context(self):
        return policy.Context('demo', self.job, self.request)

    def test_denies_unlisted_targets_production_staging_and_writable_sources(self):
        ctx = self.context()
        self.assertEqual('dev', ctx.source('db')['alias'])
        for environment in ('production', 'staging', 'local', None):
            ctx.config['db']['sources']['dev']['environment'] = environment
            with self.assertRaises(policy.Failure):
                ctx.source('db')
        ctx.config['db']['sources']['dev'].update(environment='development', read_only=False)
        with self.assertRaises(policy.Failure):
            ctx.source('db')
        with self.assertRaises(policy.Failure):
            ctx.target('db', 'unlisted')
        ctx.config['db']['targets']['test']['environment'] = 'development'
        with self.assertRaises(policy.Failure):
            ctx.target('db')

    def test_passwordless_entry_cannot_claim_local_admin_or_override_target(self):
        with patch.object(policy.signal, 'signal'), patch.object(policy.os, 'umask'), patch.object(policy, 'emit') as emit:
            request = {'operation': 'db-migrate', 'remote': False}
            self.assertEqual(1, policy.main('run', ['demo', self.job, json.dumps(request)]))
            self.assertEqual('not_allowed', emit.call_args.kwargs['code'])
        self.request['options'] = {'target': 'unlisted', 'dry_run': True}
        ctx = self.context()
        self.assertTrue(ctx.requires_approval)
        self.assertIsNone(ctx.args.target)

    def test_secret_permissions_and_references(self):
        ctx = self.context()
        creds = self.settings.parent / 'credentials'
        creds.mkdir()
        key = creds / 'reader'
        key.write_text('non-public')
        key.chmod(0o600)
        self.assertEqual(key, ctx.secret('reader'))
        (creds / 'link').symlink_to(key)
        key.chmod(0o644)
        for ref in ('reader', 'link', '../policy.json', '/etc/hosts'):
            with self.assertRaises(policy.Failure):
                ctx.secret(ref)

    def test_one_time_local_decision_and_lost_ack_return_prior_result(self):
        ctx = self.context()
        def review(delay):
            with patch.object(policy.sys.stdin, 'isatty', return_value=True), patch('builtins.input', return_value='demo'):
                policy.approve('demo', self.job)
        with patch.object(policy.time, 'sleep', side_effect=review), patch.object(policy.importlib, 'import_module') as adapter:
            adapter.return_value.command.return_value = {'tables': 5}
            self.assertEqual({'tables': 5}, ctx.run())
            self.assertEqual({'tables': 5}, self.context().run())
            self.assertEqual(1, adapter.return_value.command.call_count)
        self.assertFalse(ctx.decision.exists())
        self.assertEqual('done', policy.history('demo')[0]['status'])
        self.assertIn('approval_required', self.out.getvalue())

    def test_deny_or_revocation_prevents_writes_and_stale_replay(self):
        ctx = self.context()
        def revoke(delay):
            policy.write_json(self.settings, {**self.cfg, 'remote': []})
        with patch.object(policy.time, 'sleep', side_effect=revoke), patch.object(policy.importlib, 'import_module') as adapter:
            with self.assertRaisesRegex(policy.Failure, 'Policy changed'):
                ctx.run()
            policy.write_json(self.settings, self.cfg)
            with self.assertRaisesRegex(policy.Failure, 'not replayed'):
                self.context().run()
            adapter.assert_not_called()
        self.assertEqual('policy_changed', policy.history('demo')[0]['code'])

    def test_expired_decision_cannot_promote(self):
        ctx = self.context()
        def expire(delay):
            policy.write_json(ctx.decision, {'plan': policy.digest(ctx.plan), 'approved': True, 'expires': 1})
        with patch.object(policy.time, 'sleep', side_effect=expire), patch.object(policy.importlib, 'import_module') as adapter:
            with self.assertRaisesRegex(policy.Failure, 'expired'):
                ctx.run()
            adapter.assert_not_called()

    def test_refresh_fails_closed_before_mutation_if_source_unreachable(self):
        args = argparse.Namespace(database=True, env=False, storage=False, dry_run=False, resume=True)
        with patch.object(cli, 'invoke') as call, patch.object(localtest, 'run', side_effect=OSError), \
             patch.object(policy, 'public_policy', return_value={'scopes': ['db']}), redirect_stderr(io.StringIO()):
            with self.assertRaises(OSError):
                cli.replicate(localtest, {'name': 'demo'}, args, None)
            call.assert_not_called()
        reports = list((localtest.STATE / 'demo/replication').glob('*.json'))
        self.assertEqual('halted', policy.read_json(reports[0], {})['stages'][-1]['stage'])

    def test_dry_run_never_flushes_starts_or_migrates(self):
        args = argparse.Namespace(database=True, env=False, storage=False, dry_run=True, resume=False)
        services = {'api': dict(infrastructure=False, depends_on=['db'], restart_required=True, ready=False)}
        calls = []
        class Runtime:
            @staticmethod
            def command(*params, **kwargs):
                calls.append((params[3], kwargs['dry_run']))
                return {'services': services, 'ok': True}
        with patch.object(cli, 'invoke', return_value={'would_pull': True}) as call, patch.object(localtest, 'run') as flush, \
             patch.object(policy, 'public_policy', return_value={'scopes': ['db'], 'migrate': True}):
            report = cli.replicate(localtest, {'name': 'demo'}, args, Runtime)
            self.assertIn('migrate', [item['stage'] for item in report['stages']])
            flush.assert_not_called()
            call.assert_called_once_with('demo', 'db-pull', dry_run=True, resume=False, replace=False)
        self.assertEqual([('plan', True), ('up', True), ('restart', True)], calls)
        self.assertFalse(localtest.STATE.exists())

    def test_failed_migration_halts_before_restart_and_records_recovery(self):
        args = argparse.Namespace(database=True, env=False, storage=False, dry_run=False, resume=False)
        class Runtime:
            @staticmethod
            def command(*params, **kwargs):
                if params[3] not in ('plan', 'up'):
                    raise AssertionError('must not proceed to restart or health')
                return {'services': {}, 'ok': True}
        with patch.object(cli, 'invoke', side_effect=[{'job_id': self.job}, policy.Failure('migration', 'migration failed')]), \
             patch.object(localtest, 'run'), patch.object(policy, 'public_policy', return_value={'scopes': ['db'], 'migrate': True}), \
             redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(policy.Failure, 'migration failed'):
                cli.replicate(localtest, {'name': 'demo'}, args, Runtime)
        path, = (localtest.STATE / 'demo/replication').glob('*.json')
        result = policy.read_json(path, {})
        self.assertEqual(result['stages'][-1]['code'], 'migration')
        self.assertIn('db history', result['stages'][-1]['recovery'])
