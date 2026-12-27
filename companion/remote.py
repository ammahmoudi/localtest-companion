#!/usr/bin/env python3
"""Cloud request queue and SSH stdio broker for the Ubuntu localtest worker."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import sqlite3
import sys
import time
import uuid

STORE = Path(os.environ.get("LOCALTEST_REMOTE_STATE", "~/.local/state/localtest-remote")).expanduser()
MAX_OUTPUT = 128 * 1024
PROTOCOL = 2
RETENTION = 7 * 86400
MANAGED_ACTIONS = frozenset({"db-status", "db-backup", "db-pull", "db-migrate", "db-migration-status",
                             "env-validate", "env-pull", "storage-sync", "storage-status"})
TERMINAL = ("done", "cancelled", "needs_attention")
UNKNOWN = {"exit_code": 255, "code": "needs_attention",
           "output": "Outcome is unknown. Job was not replayed. Check local state and this job's recorded result before taking further action."}


class RequestError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def valid_name(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", value):
        raise ValueError("Invalid project/action name")
    return value


def valid_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Job ID must be 32 lowercase hexadecimal characters")
    return value


def request_digest(project, action, args, timeout, managed):
    return hashlib.sha256(json.dumps([project, action, args, timeout, managed]).encode()).hexdigest()


def identifier(value, default):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,63}", value) else default


# Strip formatting before matching, so escape sequences cannot split a key or value.
ANSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\|$)|\x1b[@-_]")
SENSITIVE = re.compile(r"password|passwd|passphrase|secret|token|credential|private[_-]?key|api[_-]?key|"
                       r"access[_-]?key|auth|cookie|database[_-]?url|db[_-]?url|dsn|(?:^|_)(?:pass|key|jwt|signature)(?:_|$)", re.I)
ASSIGNMENT = re.compile(r"""(?i)(?<![\w-])(?:[\w-]{0,80}(?:password|passwd|passphrase|secret|token|credential|"""
                        r"""private[_-]?key|api[_-]?key|access[_-]?key|authorization|cookie|database[_-]?url|db[_-]?url|dsn|jwt)"""
                        r"""[\w-]{0,80}['"]?[ \t]*(?::|=|[ \t])|bearer[ \t]+|(?:postgres(?:ql)?|mysql|redis|mongodb)://|"""
                        r"""[a-z][a-z0-9+.-]{0,30}://[^\s/@]+:[^\s/@]+@).*""")


def redact(text, secrets=()):
    text = ANSI.sub("", text)
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return ASSIGNMENT.sub("[redacted]", text)


def aggregates(data):
    """Never pass through arbitrary strings, map keys, rows or tool diagnostics."""
    fields = ("bytes", "total_bytes", "transferred_bytes", "downloaded_bytes", "size_bytes", "rows", "tables",
              "files", "objects", "completed", "total", "copied", "skipped", "failed", "changed", "missing",
              "invalid", "applied", "pending", "migrations", "extensions", "services", "keys", "conflicts",
              "errors", "warnings", "count", "attempt", "verified", "ready", "available", "healthy", "valid",
              "connected", "approved", "dry_run", "restored", "promoted", "backed_up", "encrypted", "resumed",
              "rollback_available", "exists", "major", "checked", "planned", "unchanged", "oversized",
              "bytes_planned", "bytes_copied", "estimated_bytes", "resumable", "approval_required")
    if not isinstance(data, dict):
        return {}
    return {k: data[k] for k in fields if k in data and isinstance(data[k], int) and abs(data[k]) < 2 ** 63}


class Peer:
    def __init__(self, reader, writer):
        self.reader, self.writer, self.buffer = reader, writer, b""

    def send(self, value):
        self.writer.write(json.dumps(value).encode() + b"\n")
        self.writer.flush()

    def receive(self, timeout=30):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.reader], [], [], remaining)[0]:
                raise TimeoutError("Bridge peer stopped responding")
            data = os.read(self.reader.fileno(), 65536)
            if not data:
                raise EOFError("Bridge connection closed")
            self.buffer += data
            if len(self.buffer) > 2 * 1024 * 1024:
                raise ValueError("Bridge frame too large")
        line, self.buffer = self.buffer.split(b"\n", 1)
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("Invalid bridge frame")
        return value


def database():
    STORE.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(STORE / "queue.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    # Keep the original table layouts writable by v1 brokers during upgrades.
    # Request fingerprints outlive results: expiring output cannot authorize replay.
    db.executescript("""
    CREATE TABLE IF NOT EXISTS workers (
      project TEXT PRIMARY KEY, heartbeat REAL, online INTEGER, details TEXT);
    CREATE TABLE IF NOT EXISTS jobs (
      id TEXT PRIMARY KEY, project TEXT, action TEXT, args TEXT, timeout INTEGER,
      created REAL, expires REAL, status TEXT, result TEXT);
    CREATE TABLE IF NOT EXISTS requests (
      id TEXT PRIMARY KEY, digest TEXT, managed INTEGER, protocol INTEGER DEFAULT 1);
    CREATE TABLE IF NOT EXISTS events (
      seq INTEGER PRIMARY KEY, job TEXT, at REAL, progress TEXT);
    CREATE INDEX IF NOT EXISTS job_events ON events(job,seq);
    CREATE INDEX IF NOT EXISTS project_jobs ON jobs(project,status,created);
    """)
    with db:
        db.execute("DELETE FROM jobs WHERE created < ? AND status IN ('done','cancelled','needs_attention')",
                   (time.time() - RETENTION,))
        db.execute("DELETE FROM events WHERE at < ?", (time.time() - RETENTION,))
        db.execute("UPDATE jobs SET status='done', result=? WHERE status='pending' AND expires <= ?",
                   (json.dumps(expired()), time.time()))
    (STORE / "queue.sqlite3").chmod(0o600)
    return db


def expired():
    return {"exit_code": 124, "code": "expired", "output": "Request expired before execution",
            "truncated": False, "finished_at": time.time()}


def worker_status(db, project):
    row = db.execute("SELECT * FROM workers WHERE project=?", (project,)).fetchone()
    status = {"version": PROTOCOL, "project": project, "online": False, "protocol": 1,
              "actions": [], "managed_actions": []}
    if row is None:
        return {**status, "reason": "Ubuntu bridge has not connected"}
    age = time.time() - row["heartbeat"]
    status.update(json.loads(row["details"]), online=bool(row["online"] and age < 30),
                  last_contact=row["heartbeat"], last_seen_seconds_ago=round(age, 1))
    if not status["online"] or status["protocol"] != PROTOCOL:
        status["managed_actions"] = []
        status["actions"] = [a for a in status["actions"] if a not in MANAGED_ACTIONS]
    return status


def submit(db, project, action, args, timeout, allow_offline=False, ttl=None, job_id=None):
    valid_name(project)
    managed = valid_name(action) in MANAGED_ACTIONS
    if managed and args:
        raise RequestError("invalid_arguments", "Managed actions take no arguments")
    if not 1 <= timeout <= 1800:
        raise ValueError("Timeout must be between 1 and 1800 seconds")
    if ttl is not None and not 1 <= ttl <= 86400:
        raise ValueError("Queue expiry must be between 1 and 86400 seconds")
    if len(json.dumps(args)) > MAX_OUTPUT:
        raise ValueError("Request arguments are too large")
    job_id = uuid.uuid4().hex if job_id is None else valid_id(job_id)
    digest = request_digest(project, action, args, timeout, managed)
    with db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT digest FROM requests WHERE id=?", (job_id,)).fetchone()
        if existing:
            if existing[0] != digest:
                raise RequestError("id_conflict", "Job ID already reserved for another request")
            if not db.execute("SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone():
                raise RequestError("result_expired", "Result expired; job was not replayed")
            return job_id
        status = worker_status(db, project)
        if not status["online"] and (managed or not allow_offline):
            raise RequestError("offline", "Ubuntu bridge is offline. Enable it on Ubuntu with: localtest bridge enable " + project)
        if status["online"] and action not in status["managed_actions" if managed else "actions"]:
            raise RequestError("not_enabled", "Action is not enabled on Ubuntu: " + action)
        now = time.time()
        db.execute("INSERT INTO requests(id,digest,managed) VALUES (?,?,?)", (job_id, digest, managed))
        db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,NULL)",
                   (job_id, project, action, json.dumps(args), timeout, now,
                    now + (ttl if ttl is not None else timeout + 30), "pending"))
    return job_id


def event(db, job_id, stage, data=None, log=None):
    progress = {"stage": identifier(stage, "running"), **aggregates(data)}
    if log:
        progress["log"] = log
    db.execute("INSERT INTO events(job,at,progress) VALUES (?,?,?)", (job_id, time.time(), json.dumps(progress)))


def complete(db, job_id, result, *, interrupted=False):
    """A durable completion wins over disconnect cleanup and duplicate delivery."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,action,protocol FROM jobs LEFT JOIN requests USING(id) WHERE id=?", (job_id,)).fetchone()
        if not row or row["status"] in ("done", "cancelled") or (interrupted and row["status"] == "needs_attention"):
            return
        exit_code = int(result.get("exit_code", 1))
        code = identifier(result.get("code"), "ok" if exit_code == 0 else "action_failed")
        output = str(result.get("output", ""))
        data = {}
        if row["action"] in MANAGED_ACTIONS:
            data = aggregates(result.get("data"))
            output = json.dumps({"code": code, "data": data})
        else:
            output = redact(output)
        status = "done"
        if code == "needs_attention":
            output = UNKNOWN["output"]
            if row["protocol"] == PROTOCOL:
                status = code
        elif code == "cancelled":
            status = code
        stored = {"exit_code": exit_code, "code": code, "output": output[-MAX_OUTPUT:],
                  "truncated": bool(result.get("truncated", False) or len(output) > MAX_OUTPUT),
                  "finished_at": time.time(), "data": data, "retryable": result.get("retryable") is True}
        db.execute("UPDATE jobs SET status=?, result=? WHERE id=?", (status, json.dumps(stored), job_id))
        event(db, job_id, code, data)


def cancel(db, job_id):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT status,protocol FROM jobs LEFT JOIN requests USING(id) WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise RequestError("unknown_job", "Unknown job ID")
        if row["status"] == "pending":
            result = {"exit_code": 130, "code": "cancelled", "output": "Cancelled before execution",
                      "finished_at": time.time(), "truncated": False}
            db.execute("UPDATE jobs SET status='cancelled', result=? WHERE id=?", (json.dumps(result), job_id))
            event(db, job_id, "cancelled")
            return "cancelled"
        if row["status"] in ("running", "cancelling") and row["protocol"] == PROTOCOL:
            db.execute("UPDATE jobs SET status='cancelling' WHERE id=?", (job_id,))
            event(db, job_id, "cancelling")
            return "cancelling"
        raise RequestError("not_cancellable", "Job is terminal or its worker cannot cancel running jobs")


def reconcile(peer, db, project):
    peer.send({"type": "welcome", "protocol": PROTOCOL})
    while True:
        offer = peer.receive()
        if offer.get("type") == "ready":
            return
        if offer.get("type") != "offer":
            raise ValueError("Unexpected reconciliation frame")
        job_id = valid_id(offer.get("id"))
        row = db.execute("""SELECT status FROM jobs JOIN requests USING(id)
                            WHERE id=? AND project=? AND digest=? AND protocol=?""",
                         (job_id, project, offer.get("digest"), PROTOCOL)).fetchone()
        if not row or row["status"] == "pending":
            peer.send({"type": "skip", "id": job_id})
            continue
        peer.send({"type": "resend", "id": job_id})
        result = peer.receive()
        if result.get("id") != job_id or result.get("type") != "result":
            raise ValueError("Expected the recorded result for the offered job")
        complete(db, job_id, result)
        peer.send({"type": "ack", "id": job_id})


def serve(project):
    valid_name(project)
    db = database()
    lock = (STORE / (project + ".lock")).open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    peer = Peer(sys.stdin.buffer, sys.stdout.buffer)
    active = None
    try:
        hello = peer.receive(15)
        if hello.get("type") != "hello" or hello.get("project") != project:
            raise ValueError("Unexpected worker handshake")
        protocol = PROTOCOL if hello.get("protocol") == PROTOCOL else 1
        runtime = hello.get("actions")
        managed = hello.get("managed_actions", []) if protocol == PROTOCOL else []
        if not isinstance(runtime, list) or not isinstance(managed, list):
            raise ValueError("Worker did not advertise its actions")
        actions = {a for a in runtime if valid_name(a) not in MANAGED_ACTIONS}
        grants = {a for a in managed if valid_name(a) in MANAGED_ACTIONS}
        details = json.dumps({"host": hello.get("host"), "local_path": hello.get("local_path"),
                              "actions": sorted(actions | grants), "managed_actions": sorted(grants), "protocol": protocol})

        def heartbeat():
            with db:
                db.execute("INSERT OR REPLACE INTO workers VALUES (?,?,1,?)", (project, time.time(), details))

        if protocol == PROTOCOL:
            reconcile(peer, db, project)
        # Includes jobs abandoned by a killed broker. Never dispatch them again.
        for job in db.execute("SELECT id FROM jobs WHERE project=? AND status IN ('running','cancelling')", (project,)).fetchall():
            complete(db, job["id"], UNKNOWN, interrupted=True)
        heartbeat()
        while True:
            job = db.execute("""SELECT jobs.*,managed FROM jobs LEFT JOIN requests USING(id)
                                WHERE project=? AND status='pending' ORDER BY created LIMIT 1""", (project,)).fetchone()
            if not job:
                peer.send({"type": "ping"})
                pong = peer.receive(15)
                if pong.get("type") != "pong":
                    raise ValueError("Unexpected keepalive response")
                if protocol == PROTOCOL and "managed_actions" in pong:
                    grants = {a for a in pong["managed_actions"] if valid_name(a) in MANAGED_ACTIONS}
                    details = json.dumps({**json.loads(details), "actions": sorted(actions | grants),
                                          "managed_actions": sorted(grants)})
                heartbeat()
                time.sleep(1)
                continue
            job_id, action = job["id"], job["action"]
            if job["expires"] <= time.time():
                complete(db, job_id, expired())
                continue
            if action not in (grants if job["managed"] else actions):
                complete(db, job_id, {"exit_code": 1, "code": "not_enabled", "output": "Action is no longer enabled"})
                continue
            params = json.loads(job["args"])
            managed = bool(job["managed"])
            with db:
                if not db.execute("UPDATE jobs SET status='running' WHERE id=? AND status='pending'", (job_id,)).rowcount:
                    continue
                db.execute("INSERT OR IGNORE INTO requests(id,digest,managed) VALUES (?,?,?)",
                           (job_id, request_digest(project, action, params, job["timeout"], managed), managed))
                db.execute("UPDATE requests SET protocol=? WHERE id=?", (protocol, job_id))
                event(db, job_id, "dispatched")
            active = job_id
            log_budget = MAX_OUTPUT
            peer.send({"type": "job", "id": active, "action": action, "args": params,
                       "timeout": job["timeout"], "managed": managed, "expires": job["expires"]})
            while True:
                response = peer.receive(30)
                if response.get("id") != active:
                    raise ValueError("Worker responded for the wrong job")
                heartbeat()
                if response.get("type") == "heartbeat":
                    if protocol == PROTOCOL:
                        with db:
                            if response.get("stage"):
                                log = None
                                if not managed and response["stage"] == "output" and log_budget:
                                    log = redact(str(response.get("log", "")))[:log_budget]
                                    log_budget -= len(log)
                                event(db, active, response["stage"], response, log)
                            status = db.execute("SELECT status FROM jobs WHERE id=?", (active,)).fetchone()[0]
                        peer.send({"type": "control", "id": active, "cancel": status == "cancelling",
                                   "expired": time.time() >= job["expires"]})
                    continue
                if response.get("type") != "result":
                    raise ValueError("Unexpected job response")
                complete(db, active, response)
                # Commit before the ACK and never overwrite on broken pipe.
                active = None
                peer.send({"type": "ack", "id": job_id})
                break
    finally:
        if active:
            complete(db, active, UNKNOWN, interrupted=True)
        with db:
            db.execute("UPDATE workers SET online=0 WHERE project=?", (project,))
        lock.close()
        db.close()


def job_row(db, job_id):
    row = db.execute("SELECT * FROM jobs WHERE id=?", (valid_id(job_id),)).fetchone()
    if row is None:
        raise RequestError("unknown_job", "Unknown job ID")
    return row


def describe(db, row, include_result=True):
    result = json.loads(row["result"]) if row["result"] else None
    details = {key: row[key] for key in ("project", "action", "status", "created", "expires", "timeout")}
    progress = db.execute("SELECT at,progress FROM events WHERE job=? ORDER BY seq DESC LIMIT 1", (row["id"],)).fetchone()
    details.update(version=PROTOCOL, job_id=row["id"], code=result.get("code") if result else None,
                   progress={"at": progress[0], **json.loads(progress[1])} if progress else None)
    if include_result:
        details["result"] = result
    return details


def logs(db, job_id, follow):
    cursor = sent = 0
    while True:
        row = job_row(db, job_id)
        for seq, at, progress in db.execute("SELECT seq,at,progress FROM events WHERE job=? AND seq>? ORDER BY seq", (job_id, cursor)):
            record = json.loads(progress)
            sent += len(record.get("log", ""))
            print(json.dumps({"version": PROTOCOL, "job_id": job_id, "seq": seq, "at": at, **record}), flush=True)
            cursor = seq
        if row["status"] in TERMINAL and row["result"] and row["action"] not in MANAGED_ACTIONS:
            result = json.loads(row["result"])
            tail = result["output"][0 if result["truncated"] else sent:]
            if tail:
                print(json.dumps({"version": PROTOCOL, "job_id": job_id, "stage": "tail" if result["truncated"] else "output",
                                  "at": result["finished_at"], "log": redact(tail)}), flush=True)
        if not follow or row["status"] in TERMINAL:
            return
        time.sleep(.25)


def commands(db, args):
    if args.command in ("status", "capabilities"):
        status = worker_status(db, args.project)
        print(json.dumps(status, indent=2))
        return 0 if status["online"] else 1
    if args.command == "history":
        if not 1 <= args.limit <= 200:
            raise ValueError("History limit must be between 1 and 200")
        rows = db.execute("SELECT * FROM jobs WHERE project=? ORDER BY created DESC LIMIT ?", (args.project, args.limit))
        print(json.dumps({"version": PROTOCOL, "jobs": [describe(db, row, False) for row in rows]}))
        return 0
    if args.command == "logs":
        logs(db, args.job_id, args.follow)
        return 0
    if args.command == "result":
        row = job_row(db, args.job_id)
        print(json.dumps(describe(db, row) if args.json else dict(row), indent=2))
        return 0
    if args.command == "cancel":
        status = cancel(db, args.job_id)
        if args.json:
            print(json.dumps({"version": PROTOCOL, "job_id": args.job_id, "status": status}))
        else:
            print(("Cancelled pending job " if status == "cancelled" else "Requested cancellation of job ") + args.job_id)
        return 0
    params = args.args[1:] if args.args[:1] == ["--"] else args.args
    queue = args.command == "queue"
    job_id = submit(db, args.project, args.action, params, args.timeout, allow_offline=queue,
                    ttl=args.expires_in if queue else None, job_id=args.job_id)
    if queue:
        row = job_row(db, job_id)
        print(json.dumps({"version": PROTOCOL, "job_id": job_id, "status": row["status"],
                          "expires_in_seconds": int(row["expires"] - row["created"])}))
        return 0
    print(f"Ubuntu job {job_id}: {args.project}/{args.action}", file=sys.stderr, flush=True)
    deadline = time.monotonic() + args.timeout + 35
    while time.monotonic() < deadline:
        row = job_row(db, job_id)
        if row["status"] in TERMINAL:
            result = json.loads(row["result"]) if row["result"] else {"exit_code": 130, "output": "Cancelled"}
            if args.json:
                print(json.dumps(describe(db, row)))
            else:
                print(result["output"], end="" if result["output"].endswith("\n") else "\n")
                if result.get("truncated"):
                    print("[Output limited to its last 128 KiB]", file=sys.stderr)
            return result["exit_code"] if 0 <= result["exit_code"] <= 255 else 1
        time.sleep(.25)
    if args.json:
        print(json.dumps({"version": PROTOCOL, "job_id": job_id, "code": "wait_timeout"}))
    else:
        print("Timed out waiting. Retrieve the result with: localtest-remote result " + job_id, file=sys.stderr)
    return 124


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        if "--json" in sys.argv[1:]:
            print(json.dumps({"version": PROTOCOL, "code": "invalid_arguments", "message": "Invalid command options"}))
            self.exit(2)
        super().error(message)


def main():
    parser = ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("status", "capabilities", "history", "serve"):
        r = sub.add_parser(command)
        r.add_argument("project", type=valid_name)
        if command == "history":
            r.add_argument("--limit", type=int, default=20)
    for command in ("run", "queue"):
        r = sub.add_parser(command)
        r.add_argument("--json", action="store_true")
        r.add_argument("--job-id", type=valid_id)
        r.add_argument("--timeout", type=int, default=600)
        if command == "queue":
            r.add_argument("--expires-in", type=int, default=3600)
        r.add_argument("project", type=valid_name)
        r.add_argument("action", type=valid_name)
        r.add_argument("args", nargs=argparse.REMAINDER)
    for command in ("result", "cancel", "logs"):
        r = sub.add_parser(command)
        r.add_argument("job_id", type=valid_id)
        if command == "logs":
            r.add_argument("--follow", action="store_true")
        else:
            r.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.command == "serve":
        serve(args.project)
        return 0
    try:
        db = database()
        try:
            return commands(db, args)
        finally:
            db.close()
    except (ValueError, sqlite3.Error, OSError) as error:
        if not getattr(args, "json", args.command in ("capabilities", "history", "logs")):
            raise
        print(json.dumps({"version": PROTOCOL, "code": getattr(error, "code", "invalid_request"),
                          "message": str(error) if isinstance(error, ValueError) else "Broker storage unavailable"}))
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, sqlite3.Error, OSError, EOFError) as error:
        print("localtest-remote: " + str(error), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
