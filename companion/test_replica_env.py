"""Synthetic, isolated environment policy and provider checks (Ubuntu/WSL)."""
import argparse
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import replica_env as env
from replica_policy import Failure


class Context:
    remote = False

    def __init__(self, root):
        self.root = root
        self.publish = root / "runtime"
        self.publish.mkdir()
        self.publish.chmod(0o2750)
        self.sources = {"export": {"provider": "local", "file": "development"}}
        self.services = {"app": {
            "API_URL": {"source": "export", "from": "BACKEND_URL",
                        "urls": {"https://dev.example.invalid/api": "http://127.0.0.1:8765/api"}},
            "FEATURE": {"source": "export", "values": ["on", "off"], "required": False},
            "APP_TOKEN": {"local": True},
        }}
        self.overrides = {"app": {"APP_TOKEN", "API_URL"}}
        self.events = []

    def secret(self, ref):
        return self.root / ref

    def target(self, kind, alias):
        if kind != "env" or alias not in (None, "laptop"):
            raise Failure("target", "Denied destination.")
        return {"alias": "laptop", "services": self.services}

    def source(self, kind, alias):
        if kind != "env" or alias not in self.sources:
            raise Failure("source", "Denied source.")
        return dict(self.sources[alias], alias=alias)

    def local_keys(self, service):
        return self.overrides.get(service, set())

    def check(self):
        if getattr(self, "cancelled", False):
            raise Failure("cancelled", "Operation cancelled.")

    def progress(self, stage, **fields):
        self.events.append((stage, fields))


@unittest.skipUnless(os.name == "posix", "Linux controller and publication permissions")
class Environment(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.ctx = Context(self.root)
        self.output = self.ctx.publish / "app.env"
        self.development = self.ctx.secret("development")
        self.export = "BACKEND_URL='https://dev.example.invalid/api'\nFEATURE=on\nAPP_TOKEN=private-sentinel\n"
        self.development.write_text(self.export)

    def command(self, action, source=None, service=None, target=None, dry_run=False):
        return env.command(self.ctx, action, argparse.Namespace(
            source=source, service=service, target=target, dry_run=dry_run))

    def test_exact_mapping_and_override_ownership_survive_repeated_pulls(self):
        plan = self.command("pull", dry_run=True)
        self.assertFalse(self.output.exists())
        self.assertEqual(plan["services"]["app"]["API_URL"]["change"], "added")
        self.assertTrue(plan["services"]["app"]["API_URL"]["overridden"])
        self.assertEqual(plan["services"]["app"]["APP_TOKEN"]["source"], "local")
        report = self.command("pull", target="laptop")
        self.assertEqual(report["changed_services"], ["app"])
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o640)
        content = self.output.read_text()
        self.assertIn("API_URL=http://127.0.0.1:8765/api\n", content)
        self.assertNotIn("APP_TOKEN", content)
        self.assertNotIn("BACKEND_URL", content)
        self.assertNotIn("private-sentinel", content + str(report))
        self.assertNotIn("127.0.0.1", str(report))
        self.assertNotIn("dev.example.invalid", content + str(report))
        self.development.write_text(self.export.replace("FEATURE=on\n", ""))
        diff = self.command("diff")
        self.assertEqual(diff["services"]["app"]["FEATURE"]["change"], "removed")
        self.assertEqual(content, self.output.read_text())
        self.assertTrue(self.command("pull")["services"]["app"]["API_URL"]["overridden"])
        self.assertNotIn("FEATURE", self.output.read_text())
        self.assertEqual(self.command("pull")["changed_services"], [])

    def test_validate_checks_published_and_local_presence_not_remote_or_override_values(self):
        self.assertEqual(self.command("validate")["missing"], 1)
        self.command("pull")
        self.development.unlink()
        self.assertTrue(self.command("validate")["valid"])
        self.ctx.overrides["app"].remove("APP_TOKEN")
        self.assertEqual(self.command("validate")["services"]["app"]["APP_TOKEN"]["status"], "missing")
        self.ctx.remote = True
        result = self.command("validate")
        self.assertFalse(result["valid"])
        self.assertEqual(result["missing"], 1)
        self.assertNotIn("APP_TOKEN", str(result))
        self.assertNotIn("export", str(result))

    def test_unapproved_values_and_ambiguous_keys_never_replace_previous_good_file(self):
        self.command("pull")
        before = self.output.read_bytes()
        for replacement in ("", "https://dev.example.invalid/api?token=private-sentinel",
                            "https://dev.example.invalid/api/extra", "$(touch private-sentinel)", "${SECRET}"):
            self.development.write_text("BACKEND_URL=" + replacement)
            self.assertEqual(self.command("diff")["invalid"], 1)
            with self.assertRaises(Failure) as raised:
                self.command("pull")
            self.assertNotIn("private-sentinel", str(raised.exception))
            self.assertEqual(before, self.output.read_bytes())
        self.development.write_text(self.export + "FEATURE=off\n")
        with self.assertRaises(Failure):
            self.command("pull")
        self.assertEqual(before, self.output.read_bytes())

    def test_partial_source_preserves_other_provider_and_scopes_services(self):
        self.ctx.secret("secondary").write_text("ZONE=west\n")
        self.ctx.sources["second"] = {"provider": "local", "file": "secondary"}
        self.ctx.services["app"]["ZONE"] = {"source": "second", "values": ["west", "east"]}
        self.ctx.services["worker"] = {"ZONE": {"source": "second", "values": ["west", "east"]}}
        self.assertEqual(self.command("sources")["sources"], {"export": "local", "second": "local"})
        self.command("pull")
        self.development.unlink()
        self.ctx.secret("secondary").write_text("ZONE=east\n")
        result = self.command("pull", source="second", service="app")
        self.assertEqual(result["changed_services"], ["app"])
        self.assertIn("ZONE=east\n", self.output.read_text())
        self.assertIn("FEATURE=on\n", self.output.read_text())
        self.assertIn("ZONE=west\n", (self.ctx.publish / "worker.env").read_text())
        self.ctx.services["app"]["FEATURE"]["from"] = "NEW_FEATURE"
        self.assertFalse(self.command("validate")["valid"])
        with self.assertRaises(Failure):
            self.command("pull", source="second")

    def test_missing_required_service_prevents_entire_publication(self):
        self.ctx.services["worker"] = {"ZONE": {"source": "export", "values": ["east"]}}
        with self.assertRaises(Failure):
            self.command("pull")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.command("diff")["services"]["worker"]["ZONE"]["status"], "missing")

    def test_denies_unsafe_mappings_and_unlisted_scopes(self):
        for options in ({"source": "other"}, {"target": "cloud"}, {"service": "../app"}):
            with self.assertRaises(Failure):
                self.command("pull", **options)
        for rule in ({"source": "export", "from": "APP_TOKEN", "values": ["on"]},
                     {"source": "export", "values": ["$(touch file)"]},
                     {"source": "export", "urls": {"http://dev.invalid": "https://other.invalid:1234"}},
                     {"source": "export", "urls": {"https://dev.invalid": "http://127.0.0.1:8000@evil"}},
                     {"source": "export", "urls": {"https://dev.invalid": "http://127.0.0.1:65536"}}):
            self.ctx.services["app"]["FEATURE"] = rule
            with self.assertRaises(Failure):
                self.command("pull")
        self.assertFalse(self.output.exists())

    def test_publication_refuses_symlink_and_app_writable_directory(self):
        self.output.symlink_to(self.development)
        with self.assertRaises(Failure):
            self.command("pull")
        self.assertEqual(self.development.read_text(), self.export)
        self.output.unlink()
        self.ctx.publish.chmod(0o2770)
        with self.assertRaises(Failure):
            self.command("pull")

    def test_coder_rejects_command_or_path_injection_before_launch(self):
        provider = dict(provider="coder", user="reader", port=22, host="example.invalid", identity="key",
                        known_hosts="pinned", export="/home/reader/public.env")
        with patch.object(env.subprocess, "Popen") as launch:
            for change in ({"export": "/tmp/env;id"}, {"export": "/tmp/../other"}, {"host": "-oProxyCommand=id"},
                           {"user": "bad@other"}, {"port": "22 -t"}):
                self.ctx.sources["export"] = dict(provider, **change)
                with self.assertRaises(Failure):
                    self.command("pull")
            launch.assert_not_called()

    def test_coder_reads_only_public_export_without_shell_or_diagnostic_leaks(self):
        self.ctx.sources["export"] = dict(provider="coder", user="reader", port=2222, host="example.invalid",
                                          identity="key", known_hosts="pinned", export="/home/reader/public.env")
        launch = subprocess.Popen
        self.ctx.secret("key").write_text("private-key-sentinel")
        self.ctx.secret("pinned").write_text("host-key-sentinel")

        def transport(argv, **kwargs):
            self.assertEqual(argv[-4:], ["reader@example.invalid", "/usr/bin/cat", "--", "/home/reader/public.env"])
            self.assertFalse(kwargs.get("shell"))
            self.assertIn("-oStrictHostKeyChecking=yes", argv)
            self.assertIn("-oUserKnownHostsFile=" + str(self.ctx.secret("pinned")), argv)
            self.assertNotIn("sentinel", str(argv))
            return launch(["/usr/bin/cat", str(self.development)], **kwargs)

        with patch.object(env.subprocess, "Popen", side_effect=transport):
            result = self.command("pull")
        self.assertIn("FEATURE=on\n", self.output.read_text())
        self.assertNotIn("sentinel", str(result) + self.output.read_text())

    def test_partial_publication_reports_attention_instead_of_replaying(self):
        self.ctx.services["worker"] = {"FEATURE": {"source": "export", "values": ["on"]}}
        replace = os.replace

        def cancel_after_first(old, new):
            replace(old, new)
            self.ctx.cancelled = True

        with patch.object(env.os, "replace", side_effect=cancel_after_first):
            with self.assertRaises(Failure) as raised:
                self.command("pull")
        self.assertEqual(raised.exception.code, "needs_attention")
        self.assertIn("FEATURE=on\n", self.output.read_text())
        self.assertEqual(list(self.ctx.publish.iterdir()), [self.output])

    def test_cancel_during_transport_backoff_stops_before_another_read(self):
        self.ctx.sources["export"] = {"provider": "dokploy"}
        with patch.object(env, "_dokploy", side_effect=TimeoutError) as read, \
             patch.object(env.time, "sleep", side_effect=lambda delay: setattr(self.ctx, "cancelled", True)):
            with self.assertRaises(Failure) as caught:
                self.command("pull")
        self.assertEqual(caught.exception.code, "cancelled")
        self.assertEqual(read.call_count, 1)
        self.assertFalse(self.output.exists())

    @unittest.skipUnless(shutil.which("openssl"), "openssl required for disposable TLS certificate")
    def test_dokploy_https_exact_ids_filtering_authentication_and_no_redirects(self):
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        calls = []
        body = {"applicationId": "app-1", "environmentId": "env-1", "env": self.export,
                "environment": {"environmentId": "env-1", "projectId": "project-1"},
                "password": "private-sentinel"}
        status = 200

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(handler):
                calls.append((handler.path, handler.headers.get("x-api-key") == "auth-sentinel"))
                handler.send_response(status)
                handler.send_header("Content-Type", "application/json")
                if status == 302:
                    handler.send_header("Location", "/forbidden")
                handler.end_headers()
                handler.wfile.write(json.dumps(body).encode())

            def log_message(handler, *args):
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.ctx.secret("api").write_text("auth-sentinel\n")
        origin = f"https://127.0.0.1:{server.server_port}"
        provider = dict(provider="dokploy", origin=origin, token="api", project_id="project-1",
                        environment_id="env-1", application_id="app-1")
        self.ctx.sources["export"] = provider
        output = io.StringIO()
        with patch.dict(os.environ, {"SSL_CERT_FILE": str(cert)}), redirect_stdout(output), redirect_stderr(output):
            report = self.command("pull")
            self.assertEqual(calls, [("/api/application.one?applicationId=app-1", True)])
            self.assertIn("FEATURE=on\n", self.output.read_text())
            for field in ("project_id", "environment_id", "application_id"):
                self.ctx.sources["export"] = dict(provider, **{field: "other"})
                with self.assertRaises(Failure) as caught:
                    self.command("pull")
                self.assertEqual(caught.exception.code, "env_identity")
            self.ctx.sources["export"] = provider
            for status in (302, 401, 403):
                before = len(calls)
                with self.assertRaises(Failure) as caught:
                    self.command("pull")
                self.assertFalse(caught.exception.retryable)
                self.assertEqual(len(calls), before + 1)
                output.write(str(caught.exception))
            before = len(calls)
            for bad in (origin.replace("https", "http"), origin + "/another", origin + "@other.invalid"):
                self.ctx.sources["export"] = dict(provider, origin=bad)
                with self.assertRaises(Failure):
                    self.command("pull")
            self.assertEqual(len(calls), before)
        exposed = output.getvalue() + str(report) + str(self.ctx.events) + self.output.read_text()
        for secret in ("auth-sentinel", "private-sentinel"):
            self.assertNotIn(secret, exposed)
