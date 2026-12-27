import argparse
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import localtest
import replica_files as files
from replica_policy import Failure, write_json


class Artifacts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for name in ('CONFIG', 'STATE'):
            change = patch.object(localtest, name, root / name)
            change.start()
            self.addCleanup(change.stop)
        self.p = dict(name='demo', local_path=str(root / 'mirror'), host='dev.coder', workspace='dev',
                      path=str(root) + ':/usr/bin:/bin')
        self.path = localtest.CONFIG / 'files/demo.json'
        self.data = b'sample fixture'
        self.item = dict(path='/exports/demo-fixture', size=len(self.data), sha256=hashlib.sha256(self.data).hexdigest())
        self.rules = dict(environment='development', target='local', read_only=True,
                          host='dev.coder', workspace='dev', files={'fixture': self.item})
        self.dest = localtest.STATE / 'demo/files/fixture'
        self.sftp = root / 'sftp'
        self.sftp.write_text('''#!/bin/bash
set -eu
read -r action remote part
[[ $remote == /exports/demo-fixture && ${!#} == dev.coder ]]
if [[ $action == get ]]; then
    printf 'sample ' > "$part"
    echo 'Connection reset' >&2
    exit 255
fi
[[ $action == reget && $(< "$part") == 'sample ' ]]
printf fixture >> "$part"
''')
        self.sftp.chmod(0o700)

    def pull(self, alias='fixture', dry_run=False):
        write_json(self.path, self.rules)
        return files.command(localtest, self.p, argparse.Namespace(operation='pull', alias=alias, dry_run=dry_run))

    @patch.object(files.time, 'sleep', return_value=None)
    def test_disconnect_resume_preserves_verified_artifact_and_local_changes(self, delay):
        self.assertEqual(self.pull(dry_run=True)['bytes'], len(self.data))
        self.assertFalse(self.dest.parent.exists())
        self.assertTrue(self.pull()['verified'])
        self.assertEqual(self.dest.read_bytes(), self.data)
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(delay.call_count, 1)
        self.assertTrue(self.pull()['unchanged'])
        self.dest.write_bytes(b'local changes')
        with self.assertRaisesRegex(Failure, 'differs'):
            self.pull()
        self.assertEqual(self.dest.read_bytes(), b'local changes')

    def test_denies_non_development_unknown_alias_and_command_syntax(self):
        with self.assertRaises(Failure):
            self.pull('private')
        self.rules['environment'] = 'production'
        with self.assertRaises(Failure):
            self.pull()
        self.rules['environment'] = 'development'
        for path in ('/export/*', '/exports/f\nput x y', '/../private', '/export/.env'):
            self.item['path'] = path
            with self.assertRaises(Failure):
                self.pull()
        self.assertFalse(self.dest.exists())

    @patch.object(files.time, 'sleep', return_value=None)
    def test_corrupt_content_never_published(self, delay):
        self.item['sha256'] = '0' * 64
        with self.assertRaisesRegex(Failure, 'verification failed'):
            self.pull()
        self.assertFalse(self.dest.exists())
