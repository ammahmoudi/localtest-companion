"""Ubuntu-side named-action runner; connects outbound through Coder SSH."""
import fcntl
import json
import os
from pathlib import Path
import random
import selectors
import shlex
import signal
import socket
import sqlite3
import subprocess
import sys
import time

from remote import (MANAGED_PREFIXES, MAX_OUTPUT, PROTOCOL, RETENTION, SENSITIVE, UNKNOWN, Peer,
                    aggregates, identifier, redact, request_digest, valid_id, valid_name)
from replica_policy import managed_actions, managed_argv, read_json, write_json

COMMON = ("status", "journal")


def runtime_actions(p):
    return sorted(set(COMMON).union(a for a in p.get("actions", {}) if not a.startswith(MANAGED_PREFIXES)))


def capabilities(p):
    return sorted(runtime_actions(p) + managed_actions(valid_name(p["name"])))


def specification(p, action, params, app):
    if action not in runtime_actions(p):
        raise ValueError("Action is not enabled: " + action)
    root = Path(p["local_path"]).resolve()
    env = app.project_env(p)
    cwd = root if root.exists() else Path.home()
    if action == "status":
        if params:
            raise ValueError("status takes no arguments")
        return ["systemctl", "--user", "show", app.unit(p["name"]), "--property=ActiveState,SubState,Result"], cwd, env
    if action == "journal":
        if len(params) > 1:
            raise ValueError("journal accepts an optional line count")
        lines = line_count(params[0] if params else "100")
        return ["journalctl", "--user", "-u", app.unit(p["name"]), "-n", str(lines), "--all", "--output=cat", "--no-pager"], cwd, env
    config = p["actions"][action]
    cwd = (root / config.get("cwd", ".")).resolve()
    if not cwd.is_relative_to(root):
        raise ValueError("Action working directory must stay inside the project")
    # The command is registered locally by the user. Request arguments are
    # positional parameters, never interpolated into shell source.
    return ["bash", "-c", config["command"], "localtest-action", *params], cwd, env


def line_count(value):
    count = int(value)
    if not 1 <= count <= 2000:
        raise ValueError("Line count must be between 1 and 2000")
    return count


class StopAction(Exception):
    def __init__(self, code):
        self.code = code


class RuntimeOutput:
    """Redact complete lines before taking a tail. Never retain a fragment of a long secret."""
    def __init__(self, env):
        self.secrets = sorted({part for name, value in env.items() if SENSITIVE.search(name)
                               for part in value.splitlines() if part}, key=len, reverse=True)
        self.tail = bytearray()
        self.sent = 0
        self.line = bytearray()
        self.truncated = False
        self.discard = False

    def feed(self, chunk):
        for part in chunk.splitlines(keepends=True):
            if len(self.line) + len(part) > MAX_OUTPUT:
                self.discard = self.truncated = True
            if not self.discard:
                self.line.extend(part)
            if part.endswith(b"\n"):
                self.finish_line()

    def finish_line(self):
        if self.discard:
            self.tail.extend(b"[Oversized line omitted]\n")
        elif self.line:
            self.tail.extend(redact(self.line.decode(errors="replace"), self.secrets).encode())
        self.line.clear()
        self.discard = False
        if len(self.tail) > MAX_OUTPUT:
            self.truncated = True
            del self.tail[:-MAX_OUTPUT]


class ManagedOutput:
    """Consume only complete JSONL records from the fixed data launcher."""
    def __init__(self, beat):
        self.beat = beat
        self.buffer = bytearray()
        self.discard = False
        self.result = None

    def feed(self, chunk):
        for part in chunk.splitlines(keepends=True):
            if len(self.buffer) + len(part) > MAX_OUTPUT:
                self.discard = True
            if not self.discard:
                self.buffer.extend(part)
            if not part.endswith(b"\n"):
                continue
            if not self.discard:
                try:
                    frame = json.loads(self.buffer)
                except (ValueError, RecursionError):
                    frame = None
                if isinstance(frame, dict):
                    if frame.get("type") == "progress":
                        self.beat(identifier(frame.get("stage"), "running"), aggregates(frame))
                    elif frame.get("type") == "result" and isinstance(frame.get("ok"), bool):
                        self.result = {"exit_code": 0 if frame["ok"] else 1,
                                       "code": identifier(frame.get("code"), "operation_failed"),
                                       "retryable": frame.get("retryable") is True,
                                       "data": aggregates(frame.get("data"))}
            self.buffer.clear()
            self.discard = False


def execute(argv, cwd, env, timeout, beat, *, managed=False, stream=False):
    records = ManagedOutput(beat) if managed else RuntimeOutput(env)
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL if managed else subprocess.STDOUT, start_new_session=True)
    started = last_beat = time.monotonic()
    selector = selectors.DefaultSelector()
    selector.register(process.stdout, selectors.EVENT_READ)
    stopped = None
    try:
        while True:
            now = time.monotonic()
            if now - started >= timeout:
                raise StopAction("timeout")
            if now - last_beat >= 1:
                # Stream complete, already redacted lines. After truncation the
                # cursor no longer denotes an offset; use the final tail instead.
                if stream and not records.truncated and len(records.tail) > records.sent:
                    beat("output", {"log": records.tail[records.sent:].decode(errors="replace")})
                    records.sent = len(records.tail)
                else:
                    beat()
                last_beat = now
            for key, _ in selector.select(min(.25, timeout - (now - started))):
                chunk = os.read(key.fileobj.fileno(), 16384)
                if not chunk:
                    selector.unregister(key.fileobj)
                else:
                    records.feed(chunk)
            if process.poll() is not None and not selector.get_map():
                break
    except StopAction as error:
        stopped = error.code
    finally:
        # Also terminate descendants when a runner leaves background children.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        selector.close()
        process.stdout.close()
    if stopped:
        cancelled = stopped == "cancelled"
        return {"exit_code": 130 if cancelled else 124, "code": stopped,
                "output": "[Action cancelled]\n" if cancelled else "[Action timed out]\n", "truncated": False}
    if managed:
        if records.result is None or process.returncode != records.result["exit_code"]:
            return UNKNOWN
        return records.result
    records.finish_line()
    return {"exit_code": process.returncode, "output": records.tail.decode(errors="replace"), "truncated": records.truncated}


def perform(job, p, app, beat, *, stream=False):
    action, params = job["action"], job["args"]
    if not isinstance(params, list) or not all(isinstance(x, str) for x in params):
        raise ValueError("Action arguments must be strings")
    timeout = min(max(int(job["timeout"]), 1), 1800)
    deadline = time.monotonic() + timeout

    def remaining():
        value = min(deadline - time.monotonic(), job.get("expires", float("inf")) - time.time())
        if value <= 0:
            raise StopAction("expired")
        return value

    if job.get("managed"):
        if params or not action.startswith(MANAGED_PREFIXES) or action not in managed_actions(p["name"]):
            raise ValueError("Managed action is not enabled or received arguments")
        argv = managed_argv(p["name"], action, valid_id(job["id"]))
        return execute(argv, Path("/"), {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}, remaining(), beat, managed=True)
    if action not in runtime_actions(p):
        raise ValueError("Action is not enabled: " + action)
    if action not in COMMON:
        # Run against the current saved code, not a stale local copy.
        synced = execute(["mutagen", "sync", "flush", app.sync_name(p)], Path.home(), app.project_env(p), min(remaining(), 60), beat)
        if synced["exit_code"]:
            return synced
        beat()
    argv, cwd, env = specification(p, action, params, app)
    return execute(argv, cwd, env, remaining(), beat, stream=stream)


class Journal:
    """Claim before spawning. Only recorded outcomes, never commands, cross reconnects."""
    def __init__(self, folder):
        path = folder / "jobs.sqlite3"
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, digest TEXT, created REAL, result TEXT, ack INTEGER DEFAULT 0)""")
            self.db.execute("UPDATE jobs SET result=NULL,ack=1 WHERE created < ? AND (result IS NOT NULL OR ack=0)",
                            (time.time() - RETENTION,))

    def claim(self, job_id, digest):
        with self.db:
            if self.db.execute("INSERT OR IGNORE INTO jobs(id,digest,created) VALUES (?,?,?)",
                               (job_id, digest, time.time())).rowcount:
                return None
            previous, result = self.db.execute("SELECT digest,result FROM jobs WHERE id=?", (job_id,)).fetchone()
            if previous != digest:
                raise ValueError("Job ID was already used for a different request")
            return json.loads(result) if result else UNKNOWN

    def record(self, job_id, result):
        with self.db:
            self.db.execute("UPDATE jobs SET result=? WHERE id=? AND result IS NULL", (json.dumps(result), job_id))

    def acknowledge(self, job_id):
        with self.db:
            self.db.execute("UPDATE jobs SET ack=1 WHERE id=?", (job_id,))

    def reconcile(self, peer):
        for job_id, digest, result in self.db.execute("SELECT id,digest,result FROM jobs WHERE ack=0"):
            peer.send({"type": "offer", "id": job_id, "digest": digest})
            reply = receive_for(peer, job_id)
            if reply["type"] == "skip":
                continue
            if reply["type"] == "resend":
                peer.send({"type": "result", "id": job_id, **(json.loads(result) if result else UNKNOWN)})
                reply = receive_for(peer, job_id)
            if reply["type"] != "ack":
                raise ValueError("Expected result acknowledgement")
            self.acknowledge(job_id)
        peer.send({"type": "ready"})


def receive_for(peer, job_id, timeout=30):
    message = peer.receive(timeout)
    if message.get("id") != job_id or "type" not in message:
        raise ValueError("Unexpected broker response")
    return message


def run_job(peer, job, project, app, journal, upgraded, contact):
    job_id = valid_id(job["id"])
    action = valid_name(job["action"])
    managed = upgraded and job.get("managed") is True
    if managed != action.startswith(MANAGED_PREFIXES) or (managed and job["args"]):
        raise ValueError("Invalid managed request")
    job["managed"] = managed
    digest = request_digest(project, action, job["args"], job["timeout"], managed)
    result = journal.claim(job_id, digest)

    def beat(stage=None, data=None):
        frame = {"type": "heartbeat", "id": job_id}
        if stage and upgraded:
            frame.update(stage=stage, **(data or {}))
        try:
            peer.send(frame)
            if upgraded:
                control = receive_for(peer, job_id, 5)
                if control["type"] != "control":
                    raise ValueError("Missing broker control")
                contact()
                if control.get("cancel"):
                    raise StopAction("cancelled")
                if control.get("expired"):
                    raise StopAction("expired")
        except (OSError, EOFError, ValueError) as error:
            # No lease on a lost connection. Terminate, do not advance to the next mutation.
            raise EOFError("Bridge control interrupted") from error

    if result is None:
        try:
            if upgraded:
                beat("starting")
            current = app.load(project)
            if current["name"] != project or not current.get("bridge", {}).get("enabled"):
                raise ValueError("Project bridge is disabled")
            result = perform(job, current, app, beat, stream=upgraded and not managed)
        except StopAction as error:
            result = {"exit_code": 130 if error.code == "cancelled" else 124, "code": error.code,
                      "output": "Action stopped before execution"}
        except EOFError:
            journal.record(job_id, UNKNOWN)
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result = {"exit_code": 1, "code": "not_enabled" if isinstance(error, ValueError) else "action_failed",
                      "output": "Managed action unavailable" if managed else "Action unavailable; check local configuration"}
        journal.record(job_id, result)
    peer.send({"type": "result", "id": job_id, **result})
    if receive_for(peer, job_id)["type"] != "ack":
        raise ValueError("Missing result acknowledgement")
    journal.acknowledge(job_id)
    contact()


def session(peer, p, app, journal, contact):
    project = valid_name(p["name"])
    # A v1 broker only reads 'actions' and sends a ping or a job immediately.
    grants = managed_actions(project)
    peer.send({"type": "hello", "protocol": PROTOCOL, "project": project, "host": socket.gethostname(),
               "local_path": p["local_path"], "actions": runtime_actions(p), "managed_actions": grants})
    message = peer.receive(30)
    upgraded = message.get("type") == "welcome" and message.get("protocol") == PROTOCOL
    if upgraded:
        journal.reconcile(peer)
        message = peer.receive(30)
    while True:
        contact()
        if message.get("type") == "ping":
            pong = {"type": "pong"}
            if upgraded and (current := managed_actions(project)) != grants:
                grants = current
                pong["managed_actions"] = grants
            peer.send(pong)
        elif message.get("type") == "job":
            run_job(peer, message, project, app, journal, upgraded, contact)
        else:
            raise ValueError("Unexpected cloud broker message")
        message = peer.receive(90)


def connect(p, app):
    argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=60",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
    user, host, port = app.ssh_destination(p["host"])
    if user:
        argv += ["-l", user]
    if port:
        argv += ["-p", port]
    if broker := p["bridge"].get("broker"):
        remote_command = ["python3", broker, "serve", p["name"]]
    else:
        remote_command = ["/bin/sh", "-c",
                          'if command -v localtest-remote >/dev/null; then exec localtest-remote "$@"; fi; '
                          'exec "$HOME/.local/bin/localtest-remote" "$@"',
                          "localtest-remote", "serve", p["name"]]
    argv += ["--", host, shlex.join(remote_command)]
    return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=app.project_env(p))


def retry_delay(attempt):
    cap = min(60, 2 ** min(attempt + 1, 6))
    return random.uniform(cap / 2, cap)


def run(p, app):
    def interrupted(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    project = valid_name(p["name"])
    folder = app.STATE / "bridge" / project
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = (folder / "worker.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    journal = Journal(folder)
    path = folder / "connection.json"
    last = read_json(path, {}).get("last_contact")
    attempt = 0

    def state(value, retry_at=None):
        write_json(path, {"state": value, "last_contact": last, "retry_at": retry_at})

    def contact():
        nonlocal last, attempt, connected, saved
        last = time.time()
        if connected is None:
            connected = time.monotonic()
            print("Ubuntu command bridge connected for " + project, flush=True)
        if time.monotonic() - connected >= 30:
            attempt = 0
        if saved is None or last - saved >= 5:
            state("connected")
            saved = last

    try:
        while True:
            connection = connected = saved = None
            try:
                p = app.load(project)
                if not p.get("bridge", {}).get("enabled"):
                    return
                if p["name"] != project:
                    raise ValueError("Bridge profile mismatch")
                state("connecting")
                connection = connect(p, app)
                session(Peer(connection.stdout, connection.stdin), p, app, journal, contact)
            except (OSError, ValueError, EOFError, subprocess.SubprocessError):
                pass
            finally:
                if connection:
                    if connection.poll() is None:
                        connection.terminate()
                        try:
                            connection.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            connection.kill()
                            connection.wait()
                    connection.stdin.close()
                    connection.stdout.close()
            delay = retry_delay(attempt)
            attempt += 1
            state("backoff", time.time() + delay)
            print(f"Bridge disconnected; retrying in {delay:.1f}s", file=sys.stderr, flush=True)
            time.sleep(delay)
    except KeyboardInterrupt:
        return
    finally:
        journal.db.close()
        state("stopped")
        lock.close()
