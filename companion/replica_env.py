"""Read approved development exports; publish only controller-defined public literals."""
import hashlib
import http.client
import json
import os
import random
import re
import select
import ssl
import stat
import subprocess
import tempfile
import time

from replica_policy import Failure, NAME


LIMIT = 1024 * 1024
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
HOST = rf"{LABEL}(?:\.{LABEL})*"
SENSITIVE = re.compile(
    r"SECRET|PASSWORD|PASSWD|TOKEN|CREDENTIAL|PRIVATE|AUTH|DATABASE_URL|"
    r"(?:^|_)(?:PASS|KEY|DSN|JWT|COOKIE|SIGNATURE)(?:_|$)|APIKEY|ACCESSKEY", re.I)


def _require(condition):
    if not condition:
        raise Failure("env_policy", "Check approved environment endpoints and public key mappings.")


def _url(value, *, origin=False, local=False):
    # No userinfo, escapes, query strings, fragments, controls or interpolated paths.
    pattern = r"https://" if origin else r"https?://"
    pattern += r"(127\.0\.0\.1|\[::1\]):([0-9]{1,5})" if local else f"({HOST})(?::([0-9]{{1,5}}))?"
    if not origin:
        pattern += r"(?:/[A-Za-z0-9_./~-]*)?"
    match = re.fullmatch(pattern, value) if isinstance(value, str) else None
    _require(match and ".." not in value and len(value) <= 2048)
    host, port = match.groups()
    _require(len(host) <= 253 and (not port or 0 < int(port) <= 65535))
    return host, int(port) if port else 443


def _rules(ctx, target, service, source):
    services = target.get("services")
    _require(isinstance(services, dict) and services)
    if service is not None:
        _require(service in services)
        services = {service: services[service]}
    providers = {}
    for name, keys in services.items():
        _require(NAME.fullmatch(name) and isinstance(keys, dict) and keys)
        for key, rule in keys.items():
            _require(KEY.fullmatch(key) and isinstance(rule, dict) and isinstance(rule.get("required", True), bool))
            if rule.get("local") is True:
                _require(rule.keys() <= {"local", "required"})
                continue
            alias, original = rule.get("source"), rule.get("from", key)
            _require(isinstance(alias, str) and alias and isinstance(original, str) and KEY.fullmatch(original))
            _require(not SENSITIVE.search(key) and not SENSITIVE.search(original))
            _require(not re.fullmatch(r"PATH|HOME|SHELL|ENV|BASH_ENV|NODE_OPTIONS|PYTHONPATH|(?:LD|DYLD|SSH)_.*", key))
            _require(rule.keys() <= {"source", "from", "required", "values", "urls"})
            _require(("values" in rule) != ("urls" in rule))
            if "values" in rule:
                values = rule["values"]
                _require(isinstance(values, list) and values and all(
                    isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", v) for v in values))
            else:
                _require(isinstance(rule["urls"], dict) and rule["urls"])
                for remote, loopback in rule["urls"].items():
                    _url(remote)
                    _url(loopback, local=True)
            if alias not in providers:
                providers[alias] = ctx.source("env", alias)
                _require(providers[alias].get("provider") in {"local", "coder", "dokploy"})
    if source is not None:
        _require(source in providers)
        services = {name: keys for name, keys in services.items()
                    if any(rule.get("source") == source for rule in keys.values())}
    return services, providers


def _bounded(file, size=LIMIT):
    data = file.read(size + 1)
    if len(data) > size:
        raise Failure("env_size", "Environment export exceeds its size limit.")
    return data.decode("utf-8")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise Failure("env_format", "Ambiguous provider response.")
    return result


def _dokploy(ctx, provider):
    host, port = _url(provider["origin"], origin=True)
    project, environment, app = (provider[k] for k in ("project_id", "environment_id", "application_id"))
    _require(all(re.fullmatch(r"[A-Za-z0-9_-]{1,128}", x) for x in (project, environment, app)))
    with ctx.secret(provider["token"]).open("rb") as file:
        token = _bounded(file, 8192).rstrip("\r\n")
    _require(re.fullmatch(r"[!-~]+", token))
    # Direct connection: no proxy, cookies, redirect handling or forwarding of the header.
    connection = http.client.HTTPSConnection(host, port, context=ssl.create_default_context(), timeout=10)
    try:
        connection.request("GET", "/api/application.one?applicationId=" + app,
                           headers={"x-api-key": token, "Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise Failure("env_http", "Dokploy GET denied or unavailable; check access and endpoint.",
                              retryable=response.status in {408, 429, 502, 503, 504})
            data = bytearray()
            while chunk := response.read1(65536):
                ctx.check()
                if len(data) + len(chunk) > LIMIT:
                    raise Failure("env_size", "Dokploy export exceeds its size limit.")
                data.extend(chunk)
            if response.length:
                raise Failure("env_transport", "Incomplete Dokploy response.", retryable=True)
            body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    finally:
        connection.close()
    env = body.get("environment") if isinstance(body, dict) else None
    if not (isinstance(env, dict) and body.get("applicationId") == app
            and body.get("environmentId") == environment and env.get("environmentId") == environment
            and env.get("projectId") == project and env.get("project", {}).get("projectId", project) == project
            and str(env.get("name", "")).strip().lower() not in {"production", "prod", "staging"}):
        raise Failure("env_identity", "Dokploy resource does not match the approved development scope.")
    _require(isinstance(body.get("env"), str))
    return body["env"]


def _coder(ctx, provider):
    host, port, user, path = (provider[k] for k in ("host", "port", "user", "export"))
    _require(len(host) <= 253 and re.fullmatch(HOST, host) and re.fullmatch(r"[a-zA-Z_][\w.-]*", user, re.ASCII))
    _require(type(port) is int and 0 < port <= 65535)
    _require(re.fullmatch(r"(?:/[A-Za-z0-9_.-]+)+", path) and not {".", ".."}.intersection(path.split("/")))
    identity = str(ctx.secret(provider["identity"]))
    known_hosts = str(ctx.secret(provider["known_hosts"]))
    _require(all(re.fullmatch(r"/[A-Za-z0-9_./-]+", p) for p in (identity, known_hosts)))
    # Ignore all user/system ssh config, including ProxyCommand and alternate identities.
    argv = ["/usr/bin/ssh", "-F", "/dev/null", "-nT", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
            "-oIdentityAgent=none", "-oPreferredAuthentications=publickey", "-oClearAllForwardings=yes",
            "-oStrictHostKeyChecking=yes",
            "-oGlobalKnownHostsFile=/dev/null", "-oUserKnownHostsFile=" + known_hosts,
            "-oUpdateHostKeys=no", "-oConnectTimeout=8", "-i", identity,
            "-p", str(port), user + "@" + host, "/usr/bin/cat", "--", path]
    data, diagnostic = bytearray(), bytearray()
    deadline = time.monotonic() + 20
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}) as process:
        try:
            pipes = [process.stdout, process.stderr]
            while pipes:
                ctx.check()
                if time.monotonic() >= deadline:
                    raise TimeoutError
                for pipe in select.select(pipes, [], [], 0.2)[0]:
                    chunk = os.read(pipe.fileno(), 65536)
                    if not chunk:
                        pipes.remove(pipe)
                    elif pipe is process.stderr:
                        diagnostic.extend(chunk[:4096 - len(diagnostic)])
                    elif len(data) + len(chunk) > LIMIT:
                        raise Failure("env_size", "Coder export exceeds its size limit.")
                    else:
                        data.extend(chunk)
            code = process.wait(timeout=2)
            if code:
                transient = code == 255 and re.search(
                    rb"Connection (?:timed out|refused|reset)|Network is unreachable|"
                    rb"Temporary failure in name resolution|Broken pipe", diagnostic)
                raise Failure("env_ssh", "Check Coder SSH identity, pinned host and read-only export.",
                              retryable=bool(transient))
        finally:
            if process.poll() is None:
                process.kill()
    return data.decode("utf-8")


def _entries(text, wanted=None):
    entries = {}
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.removeprefix("export ").partition("=")
        key = key.strip()
        if wanted is not None and key not in wanted:
            continue
        if not sep or not KEY.fullmatch(key) or key in entries:
            raise Failure("env_format", "Use one unambiguous KEY=value line per mapped entry.")
        value = value.strip()
        if len(value) >= 2 and value[0] in "\"'" and value[0] == value[-1]:
            value = value[1:-1]
        entries[key] = value
    return entries


def _read(ctx, provider, wanted):
    for attempt in range(3):
        ctx.check()
        try:
            if provider["provider"] == "dokploy":
                text = _dokploy(ctx, provider)
            elif provider["provider"] == "coder":
                text = _coder(ctx, provider)
            else:
                with ctx.secret(provider["file"]).open("rb") as file:
                    text = _bounded(file)
            return _entries(text, wanted)
        except Failure as error:
            if not error.retryable or attempt == 2:
                raise
        except (ConnectionError, TimeoutError, subprocess.TimeoutExpired, http.client.IncompleteRead):
            if attempt == 2:
                raise Failure("env_transport", "Environment provider unreachable.", retryable=True) from None
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, http.client.HTTPException):
            raise Failure("env_provider", "Check provider policy, TLS trust, access and export format.") from None
        ctx.progress("env_retry", attempt=attempt + 1)
        time.sleep(random.uniform(0.1, 0.3) * 2 ** attempt)


def _published(path, header):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}, False
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o640)
    with path.open("rb") as file:
        content = _bounded(file)
    return _entries(content), not content.startswith(header)


def _publish(ctx, updates):
    # Validate and stage the entire batch before replacing even one service file.
    staged = {}
    committed = 0
    try:
        for path, content in updates.items():
            ctx.check()
            with tempfile.NamedTemporaryFile(dir=ctx.publish, delete=False) as file:
                staged[path] = file.name
                file.write(content)
                file.flush()
                os.fchmod(file.fileno(), 0o640)
                os.fsync(file.fileno())
        for path, temporary in staged.items():
            ctx.check()
            os.replace(temporary, path)
            committed += 1
        directory = os.open(ctx.publish, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except (OSError, Failure):
        if committed:
            raise Failure("needs_attention", "Partial environment publication; run env diff before restarting.") from None
        raise
    finally:
        for temporary in staged.values():
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _resolve(rule, value):
    if "urls" in rule:
        return rule["urls"].get(value)
    # Emit the policy literal, never a provider string, even under an approved name.
    return next((public for public in rule["values"] if public == value), None)


def command(ctx, action, args):
    """The app-user CLI owns edit. This isolated process never reads app-owned files."""
    _require(action in {"sources", "diff", "pull", "validate"})
    target = ctx.target("env", args.target)
    services, providers = _rules(ctx, target, args.service, args.source)
    if action == "sources":
        return {"sources": {alias: p["provider"] for alias, p in providers.items()
                            if args.source is None or alias == args.source}}
    directory = ctx.publish.lstat()
    _require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.geteuid()
             and directory.st_mode & stat.S_ISGID and not directory.st_mode & 0o027)
    fetched = {}
    if action != "validate":
        for alias, provider in providers.items():
            if args.source is None or alias == args.source:
                wanted = {r.get("from", k) for keys in services.values() for k, r in keys.items()
                          if r.get("source") == alias}
                fetched[alias] = _read(ctx, provider, wanted)
    details, updates = {}, {}
    stale_services = []
    missing = invalid = 0
    for service, keys in services.items():
        ctx.check()
        local = ctx.local_keys(service)
        path = ctx.publish / (service + ".env")
        # Never combine an old source/target binding with a new one on a partial pull.
        scope = {r["source"]: providers[r["source"]] for r in keys.values() if "source" in r}
        policy = json.dumps([target["alias"], service, keys, scope], sort_keys=True).encode()
        header = "# localtest " + hashlib.sha256(policy).hexdigest() + "\n"
        old, stale = _published(path, header)
        if stale or any(key not in keys or keys[key].get("local") for key in old):
            stale = True
            stale_services.append(service)
        if stale and args.source is not None and action != "validate":
            raise Failure("env_stale", "Mappings changed; pull the whole service before selecting a source.")
        invalid += int(stale and action == "validate")
        details[service] = {}
        values = {}
        for key, rule in keys.items():
            alias = rule.get("source")
            required = rule.get("required", True)
            value = None
            if alias is None:
                status = "valid" if key in local else "missing"
            elif alias in fetched:
                raw = fetched[alias].get(rule.get("from", key))
                value = _resolve(rule, raw)
                status = "valid" if value is not None else ("missing" if raw is None else "invalid")
            else:
                value = old.get(key)
                allowed = rule["values"] if "values" in rule else rule["urls"].values()
                status = "missing" if value is None else ("valid" if value in allowed else "invalid")
            if value is not None:
                values[key] = value
            missing += int(required and status == "missing")
            invalid += int(status == "invalid")
            if not ctx.remote:
                change = "unchanged"
                if value != old.get(key):
                    change = "removed" if value is None else ("changed" if key in old else "added")
                details[service][key] = {"source": alias or "local", "required": required, "status": status,
                                         "overridden": alias is not None and key in local, "change": change}
        if action != "validate" and (values != old or stale or not path.exists()):
            content = (header + "".join(f"{key}={value}\n" for key, value in sorted(values.items()))).encode()
            _require(len(content) <= LIMIT)
            updates[path] = content
    result = {"valid": not (missing or invalid), "missing": missing, "invalid": invalid, "changed": len(updates)}
    if not ctx.remote:
        result.update(services=details, changed_services=[path.stem for path in updates], stale_services=stale_services)
    if action == "pull" and not args.dry_run:
        if not result["valid"]:
            raise Failure("env_invalid", "Run env diff; resolve missing or invalid entries before pulling.")
        if updates:
            _publish(ctx, updates)
    return result
