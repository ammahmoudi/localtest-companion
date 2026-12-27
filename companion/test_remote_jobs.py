import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bridge_worker as worker
import remote


class RemoteJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        store = patch.object(remote, "STORE", self.root / "broker")
        store.start()
        self.addCleanup(store.stop)
        self.db = remote.database()
        self.addCleanup(self.db.close)
        self.profile = {"name": "demo", "local_path": str(self.root), "bridge": {"enabled": True},
                        "actions": {"test": {}, "db-pull": {"command": "false"}}}
        self.app = SimpleNamespace(load=lambda project: self.profile)
        self.journal = worker.Journal(self.root)
        self.addCleanup(lambda: self.journal.db.close())
        self.process = None
        self.addCleanup(self.disconnect)
        self.env = dict(os.environ, LOCALTEST_REMOTE_STATE=str(remote.STORE))
        self.marker = self.root / "executions"
        self.grants = ["db-pull"]
        policy = patch.object(worker, "managed_actions", side_effect=lambda project: self.grants)
        policy.start()
        self.addCleanup(policy.stop)

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, remote.__file__, *args], env=self.env,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, code, result.stderr + result.stdout)
        return json.loads(result.stdout)

    def connect(self, upgraded=True, actions=None):
        self.process = subprocess.Popen([sys.executable, remote.__file__, "serve", "demo"], env=self.env,
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        peer = remote.Peer(self.process.stdout, self.process.stdin)
        peer.send({"type": "hello", "project": "demo", "protocol": 2 if upgraded else 1,
                   "actions": actions or ["test", "db-pull"], "managed_actions": self.grants})
        if upgraded:
            self.assertEqual(peer.receive(5)["type"], "welcome")
            self.journal.reconcile(peer)
        self.assertEqual(peer.receive(5)["type"], "ping")
        return peer

    def disconnect(self):
        if self.process:
            self.process.stdin.close()
            self.process.wait(timeout=5)
            self.process.stdout.close()
            self.process.stderr.close()
            self.process = None

    def dispatch(self, peer):
        job_id = remote.submit(self.db, "demo", "db-pull", [], 20)
        peer.send({"type": "pong"})
        job = peer.receive(5)
        self.assertEqual(job["id"], job_id)
        return job

    def launch(self, peer, job, pause=False):
        # Exercise the actual stream parser, child process group and SSH stdio framing.
        script = """
import json, os, sys, time
assert 'TEST_TOKEN' not in os.environ
print('private-raw-output', flush=True)
print('private-stderr', file=sys.stderr)
print(json.dumps(dict(type='progress',stage='approval_required',bytes=42,token='private-token')), flush=True)
if sys.argv[2] == 'wait': time.sleep(15)
with open(sys.argv[1], 'a') as f: f.write('x')
print(json.dumps(dict(type='result',ok=True,code='ok',data=dict(rows=7,records=['private-row']))))
"""
        def launcher(project, action, job_id):
            self.assertEqual((project, action, job_id), ("demo", "db-pull", job["id"]))
            return [sys.executable, "-c", script, str(self.marker), "wait" if pause else "finish"]
        with patch.object(worker, "managed_argv", launcher), patch.dict(os.environ, TEST_TOKEN="private-environment"):
            worker.run_job(peer, job, "demo", self.app, self.journal, True, lambda: None)

    def lost_result(self, after_commit):
        peer = self.connect()
        job = self.dispatch(peer)
        send, receive = peer.send, peer.receive

        def send_or_drop(message):
            if not after_commit and message["type"] == "result":
                raise EOFError("Lost result")
            send(message)

        def receive_or_drop(timeout):
            message = receive(timeout)
            if after_commit and message["type"] == "ack":
                raise EOFError("Lost ACK")
            return message

        peer.send, peer.receive = send_or_drop, receive_or_drop
        with self.assertRaises(EOFError):
            self.launch(peer, job)
        self.disconnect()
        before = self.cli("result", "--json", job["id"])
        self.assertEqual(before["status"], "done" if after_commit else "needs_attention")
        self.journal.db.close()
        self.journal = worker.Journal(self.root)
        self.connect()
        stored = self.cli("result", "--json", job["id"])
        self.assertEqual(stored["result"]["data"], {"rows": 7})
        self.assertEqual(stored["status"], "done")
        if after_commit:
            self.assertEqual(before["result"]["finished_at"], stored["result"]["finished_at"])
        replay = self.cli("run", "--json", "--job-id", job["id"], "--timeout", "20", "demo", "db-pull")
        self.assertEqual(replay, stored)
        self.assertEqual(self.marker.read_text(), "x")
        self.assertEqual(self.cli("history", "demo")["jobs"][0]["code"], "ok")
        for database in (remote.STORE / "queue.sqlite3", self.root / "jobs.sqlite3"):
            self.assertNotIn(b"private-", database.read_bytes())

    def test_disconnect_before_result_delivery(self):
        self.lost_result(False)

    def test_disconnect_after_result_commit_before_ack(self):
        self.lost_result(True)

    def test_crash_with_claim_but_no_outcome_never_replays(self):
        peer = self.connect()
        job = self.dispatch(peer)
        digest = remote.request_digest("demo", "db-pull", [], 20, True)
        self.journal.claim(job["id"], digest)
        self.disconnect()
        self.journal.db.close()
        self.journal = worker.Journal(self.root)
        self.connect()
        result = self.cli("result", "--json", job["id"])
        self.assertEqual(result["status"], "needs_attention")
        self.assertIn("not replayed", result["result"]["output"])
        self.assertEqual(self.journal.claim(job["id"], digest)["code"], "needs_attention")
        with self.assertRaisesRegex(ValueError, "different request"):
            self.journal.claim(job["id"], "other")
        conflict = self.cli("run", "--json", "--job-id", job["id"], "demo", "test", code=1)
        self.assertEqual(conflict["code"], "id_conflict")

    def test_running_cancellation_stops_at_approval(self):
        peer = self.connect()
        job = self.dispatch(peer)
        send = peer.send

        def cancel_on_progress(message):
            if message.get("stage") == "approval_required":
                self.assertEqual(self.cli("cancel", "--json", job["id"])["status"], "cancelling")
            send(message)

        peer.send = cancel_on_progress
        self.launch(peer, job, pause=True)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.cli("result", "--json", job["id"])["status"], "cancelled")
        logs = subprocess.check_output([sys.executable, remote.__file__, "logs", job["id"]], env=self.env, timeout=5)
        self.assertNotIn(b"private-", logs)
        self.assertIn({"stage": "approval_required", "bytes": 42},
                      [{k: v for k, v in json.loads(line).items() if k in ("stage", "bytes")} for line in logs.splitlines()])

    def test_cancellation_and_expiry_while_offline(self):
        queued = self.cli("queue", "demo", "test")
        self.cli("cancel", "--json", queued["job_id"])
        with patch.object(remote.time, "time", return_value=time.time() - 10):
            expired = remote.submit(self.db, "demo", "test", [], 20, allow_offline=True, ttl=1)
        self.connect()
        self.assertEqual(self.cli("result", queued["job_id"], "--json")["code"], "cancelled")
        self.assertEqual(self.cli("result", expired, "--json")["code"], "expired")
        with self.db:
            self.db.execute("UPDATE jobs SET created=0 WHERE id=?", (expired,))
        replay = self.cli("queue", "--json", "--job-id", expired, "--timeout", "20", "demo", "test", code=1)
        self.assertEqual(replay["code"], "result_expired")

    def test_existing_prefixed_diagnostic_survives_upgrade_without_data_grants(self):
        self.profile["actions"]["db-target"] = {"command": "printf ready"}
        self.grants.clear()
        peer = self.connect(actions=worker.runtime_actions(self.profile))
        status = self.cli("capabilities", "demo")
        self.assertIn("db-target", status["actions"])
        self.assertNotIn("db-pull", status["actions"])
        self.assertEqual(status["managed_actions"], [])
        job_id = remote.submit(self.db, "demo", "db-target", [], 10)
        peer.send({"type": "pong"})
        job = peer.receive(5)
        self.assertEqual(job["id"], job_id)
        self.assertFalse(job["managed"])

    def test_managed_grant_never_downgrades_to_registered_command(self):
        self.connect()
        self.assertEqual(self.cli("capabilities", "demo")["managed_actions"], ["db-pull"])
        bad = self.cli("run", "--json", "demo", "db-pull", "private-argument", code=1)
        self.assertEqual(bad["code"], "invalid_arguments")
        self.assertNotIn(b"private-argument", (remote.STORE / "queue.sqlite3").read_bytes())
        pending = remote.submit(self.db, "demo", "db-pull", [], 20)
        self.disconnect()
        self.assertEqual(self.cli("queue", "--json", "demo", "db-pull", code=1)["code"], "offline")
        self.connect(upgraded=False)
        self.assertEqual(self.cli("capabilities", "demo")["actions"], ["test"])
        self.assertEqual(self.cli("result", pending, "--json")["code"], "not_enabled")
        self.grants.clear()
        self.assertNotIn("db-pull", worker.capabilities(self.profile))
        with self.assertRaisesRegex(ValueError, "not enabled"):
            worker.specification(self.profile, "db-pull", [], self.app)

    def test_disconnect_retries_are_capped_and_stop_when_disabled(self):
        ssh = self.root / "ssh"
        ssh.write_text("#!/bin/sh\nexit 255\n")
        ssh.chmod(0o755)
        self.profile["host"] = "offline"
        self.app.STATE = self.root
        self.app.ssh_destination = lambda host: (None, host, None)
        self.app.project_env = lambda p: {"PATH": str(self.root)}
        path = self.root / "bridge/demo/connection.json"
        delays = []

        def backoff(delay):
            connection = json.loads(path.read_text())
            self.assertEqual(connection["state"], "backoff")
            self.assertAlmostEqual(connection["retry_at"], 1000 + delay)
            delays.append(delay)
            if len(delays) == 8:
                self.profile["bridge"]["enabled"] = False

        clock = SimpleNamespace(time=lambda: 1000, sleep=backoff, monotonic=time.monotonic)
        with patch.object(worker, "time", clock), patch.object(worker.signal, "signal"):
            worker.run(self.profile, self.app)
        self.assertEqual(json.loads(path.read_text())["state"], "stopped")
        self.assertEqual(len(delays), 8)
        for delay, cap in zip(delays, (2, 4, 8, 16, 32, 60, 60, 60)):
            self.assertLessEqual(cap / 2, delay)
            self.assertLessEqual(delay, cap)

    def test_v1_broker_sees_only_runtime_actions(self):
        left, right = socket.socketpair()
        with left, right, left.makefile("rwb", buffering=0) as client, right.makefile("rwb", buffering=0) as server:
            peer = remote.Peer(server, server)
            frames = []

            def broker():
                frames.append(peer.receive(3))
                peer.send({"type": "ping"})
                frames.append(peer.receive(3))
                right.shutdown(socket.SHUT_RDWR)

            thread = threading.Thread(target=broker)
            thread.start()
            with self.assertRaises(EOFError):
                worker.session(remote.Peer(client, client), self.profile, self.app, self.journal, lambda: None)
            thread.join(5)
            self.assertEqual(frames[0]["actions"], ["journal", "status", "test"])
            self.assertEqual(frames[1], {"type": "pong"})

    def test_redact_before_truncating_split_and_ansi_secrets(self):
        output = worker.RuntimeOutput({"TEST_TOKEN": "private-value"})
        for chunk in (b"a" * remote.MAX_OUTPUT, b"private-value\n", b"ok:pri\x1b[3", b"1mvate-", b"value\x1b[0m\n",
                      b"PASSWORD=private-password\n", b"Authorization: Bearer private-key\n", b"ordinary output"):
            output.feed(chunk)
        output.finish_line()
        self.assertTrue(output.truncated)
        self.assertNotIn(b"private-", output.tail)
        self.assertIn(b"ok:[redacted]", output.tail)
        self.assertTrue(output.tail.endswith(b"ordinary output"))


if __name__ == "__main__":
    unittest.main()
