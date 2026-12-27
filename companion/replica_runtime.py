"""Local-only service inventory. No shell, generated commands, or captured logs."""
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import time
from urllib.parse import urlsplit

from replica_policy import Failure


NAME = r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}"
SCOPES = ['db', 'env', 'storage']
MANIFESTS = ('package.json', 'pnpm-workspace.yaml', 'pnpm-lock.yaml', 'package-lock.json',
             'yarn.lock', 'pyproject.toml', 'requirements.txt', 'uv.lock', 'Cargo.toml',
             'Cargo.lock', 'go.mod', 'go.sum')


def _require(condition):
    if not condition:
        raise Failure('runtime_config', 'Check the local service names, manager, paths and loopback probes.')


def _identifier(text):
    return isinstance(text, str) and re.fullmatch(NAME, text)


def _inside(root, value):
    _require(isinstance(value, str) and value and not Path(value).is_absolute())
    path = (root / value).resolve()
    _require(path.is_relative_to(root))
    return path


def _port(value):
    _require(type(value) is int and 1 <= value <= 65535)
    return value


def _probe_config(s):
    _require(sum(k in s for k in ('url', 'port', 'heartbeat')) == 1)
    if 'heartbeat' in s:
        _require(_identifier(s['heartbeat']) and not s.get('discover'))
        return None, None
    if 'port' in s:
        return None, _port(s['port'])
    url = s['url']
    _require(isinstance(url, str) and url.isascii() and all(32 < ord(c) < 127 for c in url))
    parsed = urlsplit(url)
    _require(parsed.scheme in ('http', 'https') and not parsed.fragment and not parsed.query
             and re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\])(:[0-9]+)?', parsed.netloc))
    return parsed, _port(parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80))


def _services(profile, home):
    root = Path(profile['local_path']).resolve()
    name = profile['name']
    _require(_identifier(name))
    path = Path(home) / 'services' / (name + '.json')
    try:
        _require(not path.is_symlink() and not path.resolve().is_relative_to(root))
        if not path.exists():
            return {'app': dict(unit=f'localtest-{name}.service', url=profile['url'])}
        data = json.loads(path.read_text())
        _require(isinstance(data, dict) and set(data) == {'services'})
        return data['services']
    except (OSError, ValueError, RuntimeError):
        raise Failure('runtime_config', 'Check local services file permissions and JSON.') from None


def _inventory(profile, home, service):
    if os.geteuid() == 0:
        raise Failure('runtime_identity', 'Inspect and manage runtime services as the normal Ubuntu user.')
    root = Path(profile['local_path']).resolve()
    services = _services(profile, home)
    _require(isinstance(services, dict) and 0 < len(services) <= 64)
    _require(service is None or (_identifier(service) and service in services))
    seen = set()
    for key, s in services.items():
        _require(_identifier(key) and isinstance(s, dict) and not set(s).difference({
            'unit', 'compose', 'cwd', 'submodules', 'migrations', 'tools', 'depends_on',
            'url', 'port', 'heartbeat', 'timeout', 'max_age', 'discover', 'infrastructure'}))
        for field in ('tools', 'submodules', 'depends_on'):
            _require(isinstance(s.get(field, []), list))
        _require(all(_identifier(t) for t in s.get('tools', [])))
        _require(all(t in SCOPES for t in s.get('depends_on', [])))
        for field in ('discover', 'infrastructure'):
            _require(type(s.get(field, False)) is bool)
        for field in ('timeout', 'max_age'):
            value = s.get(field, 20)
            _require(type(value) is int and 1 <= value <= 600)
        try:
            s['probe'], s['expected'] = _probe_config(s)
            s['folder'] = _inside(root, s.get('cwd', '.'))
            s['modules'] = [_inside(root, v) for v in s.get('submodules', [])]
            if 'migrations' in s:
                s['migration_dir'] = _inside(s['folder'], s['migrations'])
        except (ValueError, RuntimeError, OSError):
            raise Failure('runtime_config', 'Check service directory and loopback readiness settings.') from None
        _require(('unit' in s) != ('compose' in s))
        if 'unit' in s:
            identity = s['unit']
            _require(isinstance(identity, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.@-]*\.service', identity)
                     and identity != 'localtest-sync.service' and not identity.startswith('localtest-bridge-'))
        else:
            c = s['compose']
            _require(isinstance(c, dict) and set(c) == {'file', 'project', 'service', 'container_port'})
            _require(_identifier(c['service']) and _identifier(c['project']) and isinstance(c['file'], str))
            _port(c['container_port'])
            file = Path(c['file'])
            _require(file.is_absolute() and not file.is_symlink() and file.is_file()
                     and not file.resolve().is_relative_to(root) and s['expected'] is not None)
            identity = (c['project'], c['service'])
        _require(identity not in seen)
        seen.add(identity)
    return services if service is None else {service: services[service]}


def _run(argv, timeout=5):
    # Never inherit a remote Docker context, a project's .env, or a caller's shell flags.
    env = {k: os.environ[k] for k in ('HOME', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS',
                                     'WSL_INTEROP', 'WSL_DISTRO_NAME') if k in os.environ}
    env.update(PATH='/usr/local/bin:/usr/bin:/bin', LC_ALL='C')
    try:
        result = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, env=env,
                                cwd='/', timeout=timeout, text=True, errors='replace')
        return result.stdout if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _compose(c):
    return ['docker', '--host', 'unix:///var/run/docker.sock', 'compose', '--env-file', '/dev/null',
            '--file', c['file'], '--project-name', c['project']]


def _compose_state(c):
    output = _run(_compose(c) + ['ps', '--all', '--format', 'json', c['service']])
    if output is None:
        return 'unknown', set(), set(), None
    try:
        # Compose v2 emits either a JSON array or one object per line.
        rows = (json.loads(output) if output.lstrip().startswith('[') else
                [json.loads(line) for line in output.splitlines() if line.strip()])
        if not rows:
            return 'inactive', set(), set(), None
        row, = rows
        if row['Service'] != c['service'] or row['Project'] != c['project']:
            return 'unknown', set(), set(), None
        if row['State'] != 'running':
            return 'inactive', set(), set(), None
        ports = {p['PublishedPort'] for p in row.get('Publishers') or []
                 if p['Protocol'] == 'tcp' and p['TargetPort'] == c['container_port']
                 and p.get('URL') in ('127.0.0.1', '::1', '0.0.0.0', '::')
                 and type(p['PublishedPort']) is int and 1 <= p['PublishedPort'] <= 65535}
        state = 'active' if row.get('Health') in (None, '', 'healthy') else 'unhealthy'
        return state, ports, set(), None
    except (ValueError, TypeError, KeyError):
        return 'unknown', set(), set(), None


def _member(pid, group):
    try:
        groups = Path('/proc', pid, 'cgroup').read_text().splitlines()
    except OSError:
        return False
    return any(line == '0::' + group or line.startswith('0::' + group + '/') for line in groups)


def _systemd_state(unit):
    raw = _run(['systemctl', '--user', 'show', '-p', 'ActiveState,ControlGroup,ExecMainStartTimestampMonotonic', unit])
    props = dict(line.split('=', 1) for line in (raw or '').splitlines() if '=' in line)
    state = props.get('ActiveState')
    if state not in ('active', 'inactive', 'activating', 'deactivating', 'failed', 'reloading'):
        state = 'unknown'
    mono = props.get('ExecMainStartTimestampMonotonic', '')
    started = time.time() - time.monotonic() + int(mono) / 1e6 if mono.isdecimal() and int(mono) else None
    owned, other = set(), set()
    group = props.get('ControlGroup')
    for line in (_run(['ss', '-H', '-ltnp']) or '').splitlines():
        columns = line.split(maxsplit=5)
        if len(columns) < 5:
            continue
        host, _, number = columns[3].rpartition(':')
        if host not in ('127.0.0.1', '[::1]', '*', '0.0.0.0', '[::]') or not number.isdecimal():
            continue
        pids = re.findall(r'pid=(\d+),', columns[-1])
        if group and group != '/' and pids and all(_member(pid, group) for pid in pids):
            owned.add(int(number))
        else:
            other.add(int(number))
    return state, owned - other, other, started


def _observe(s):
    state, owned, other, started = (_systemd_state(s['unit']) if 'unit' in s else _compose_state(s['compose']))
    port = s['expected']
    if s.get('discover') and port not in owned and len(owned) == 1:
        port, = owned
    return state, owned, port, port in other, started


def endpoint(profile, config_home, service):
    """Resolve a configured origin; never guess among multiple observed listeners."""
    s = _inventory(profile, config_home, service)[service]
    _, owned, port, conflict, _ = _observe(s)
    if not port or conflict or (owned and port not in owned):
        raise Failure('runtime_endpoint', 'Resolve conflicting or ambiguous local service ports first.')
    url = s['probe']
    if not url:
        return f'127.0.0.1:{port}'
    host = '[::1]' if url.hostname == '::1' else url.hostname
    return f'{url.scheme}://{host}:{port}'


def _linux_probe(s, port, state):
    if 'heartbeat' in s:
        path = state / s['heartbeat']
        return 0 <= time.time() - _mtime(path) <= s.get('max_age', 60)
    parsed = s['probe']
    if not parsed:
        with socket.create_connection(('127.0.0.1', port), timeout=2):
            return True
    client = http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    conn = client(parsed.hostname, port, timeout=2)
    try:
        conn.request('GET', parsed.path or '/')
        return 200 <= conn.getresponse().status < 300
    finally:
        conn.close()


def _windows_tcp(port):
    if not port or 'microsoft' not in platform.release().lower():
        return 'not_applicable'
    exe = '/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe'
    script = ("$c=New-Object Net.Sockets.TcpClient; try {"
              f"$t=$c.ConnectAsync('127.0.0.1',{_port(port)}); "
              "if ($t.Wait(2000) -and $c.Connected) {'open'} else {'closed'}"
              "} catch {'closed'} finally {$c.Dispose()}")
    result = (_run([exe, '-NoProfile', '-NonInteractive', '-Command', script]) or '').strip()
    return result if result in ('open', 'closed') else 'unknown'


def _health(s, state):
    manager, owned, port, conflict, started = _observe(s)
    try:
        reachable = _linux_probe(s, port, state)
    except (OSError, http.client.HTTPException, ValueError):
        reachable = False
    attributed = port is None or port in owned
    conflict |= bool(port and reachable and not attributed)
    stale = bool(reachable and manager in ('inactive', 'failed'))
    if port is None and started and reachable:
        stale |= _mtime(state / s['heartbeat']) < started
    return dict(manager=manager, port=port, observed_ports=sorted(owned), port_conflict=conflict,
                stale_process=stale, linux_ready=reachable,
                ready=manager == 'active' and reachable and attributed and not conflict and not stale), started


def _mtime(file):
    return file.stat().st_mtime if not file.is_symlink() and file.is_file() else 0


def _requirements(profile, alias, s, state, started):
    folder = s['folder']
    root = Path(profile['local_path']).resolve()
    folders = {root, folder, *s['modules']}
    markers = state / 'runtime'
    latest = max(_mtime(base / name) for base in folders for name in MANIFESTS)
    tools = set(s.get('tools', []))
    tools.update(('systemctl', 'ss') if 'unit' in s else ('docker',))
    if 'unit' in s and any((base / 'pnpm-lock.yaml').is_file() for base in folders):
        tools.add('pnpm')
    missing = [t for t in sorted(tools) if not shutil.which(t, path=profile.get('path'))]
    modules = sum(not base.is_dir() or not any(base.iterdir()) for base in s['modules'])
    installed = _mtime(markers / (alias + '.installed'))
    for base in (root, folder):
        for stamp in ('.modules.yaml', '.package-lock.json'):
            installed = max(installed, _mtime(_inside(root, str((base / 'node_modules' / stamp).relative_to(root)))))
    install = latest > installed
    rebuild = latest > _mtime(markers / (alias + '.built'))
    migration = False
    if 'migration_dir' in s:
        directory = s['migration_dir']
        marker = _mtime(markers / (alias + '.migrated'))
        migration = not directory.is_dir() or not marker or directory.stat().st_mtime > marker or any(
            _mtime(f) > marker for f in directory.rglob('*'))
    return dict(missing_tools=missing, missing_submodules=modules, missing_cwd=not folder.is_dir(),
                install_required=install, rebuild_required=rebuild, migration_review=migration,
                restart_required=latest > (started or _mtime(markers / (alias + '.restarted'))))


def _mutate(action, s, timeout):
    if 'unit' in s:
        argv = ['systemctl', '--user', 'start' if action == 'up' else 'restart', s['unit']]
    else:
        c = s['compose']
        # Never replace infrastructure containers. App env_file changes require recreation.
        if action == 'restart' and s.get('infrastructure'):
            argv = _compose(c) + ['restart', '--no-deps', c['service']]
        else:
            argv = _compose(c) + ['up', '-d', '--no-deps', '--no-build', '--pull', 'never',
                                  '--no-recreate' if action == 'up' else '--force-recreate', c['service']]
    if _run(argv, timeout) is None:
        raise Failure('needs_attention', 'Inspect the selected manager and health before any retry; outcome unknown.')


def command(profile, config_home, state_home, action, service=None, dry_run=False, check=None):
    _require(action in ('plan', 'deps', 'up', 'status', 'health', 'restart'))
    services = _inventory(profile, config_home, service)
    if action == 'restart' and len(services) != 1:
        raise Failure('runtime_selection', 'Select one named service to restart.')
    if action == 'up':
        services = {k: s for k, s in services.items() if s.get('infrastructure')}
        _require(service is None or services)
    state = Path(state_home) / profile['name']
    _require(not state.resolve().is_relative_to(Path(profile['local_path']).resolve()))
    reports = {}
    for alias, s in services.items():
        if check:
            check()
        report, started = _health(s, state)
        infra = s.get('infrastructure', False)
        report.update(infrastructure=infra, depends_on=s.get('depends_on', [] if infra else SCOPES))
        report.update(_requirements(profile, alias, s, state, started))
        report['restart_required'] |= not report['ready']
        reports[alias] = report
    ports = {}
    for report in reports.values():
        port = report['port']
        if port is not None and port in ports:
            for affected in (ports[port], report):
                affected.update(port_conflict=True, ready=False, restart_required=True)
        ports[port] = report
    feasible = all(not (r['missing_tools'] or r['missing_submodules'] or r['missing_cwd'] or
                        r['port_conflict'] or r['manager'] == 'unknown') for r in reports.values())
    if action in ('restart', 'up') and not dry_run and services:
        if not feasible:
            raise Failure('runtime_preflight', 'Check user session, tools, paths and listener ownership first.')
        for alias, s in services.items():
            if action == 'up' and reports[alias]['ready']:
                continue
            timeout = s.get('timeout', 20)
            if check:
                check()
            _mutate(action, s, timeout)
            deadline = time.monotonic() + timeout
            while True:
                if check:
                    check()
                health, _ = _health(s, state)
                if health['ready']:
                    break
                if time.monotonic() >= deadline:
                    raise Failure('needs_attention', 'Inspect service readiness and manager state; do not replay automatically.')
                time.sleep(0.5)
            reports[alias].update(health, restart_required=False)
            marker = state / 'runtime' / (alias + '.restarted')
            try:
                marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                _require(not marker.is_symlink() and marker.parent.resolve().is_relative_to(state.resolve()))
                marker.touch(mode=0o600)
            except OSError:
                raise Failure('needs_attention', 'Service ready; inspect runtime state permissions before another action.') from None
    for report in reports.values():
        report['windows_tcp'] = _windows_tcp(report['port'])
    ok = feasible if dry_run or action in ('plan', 'deps') else all(r['ready'] for r in reports.values())
    return dict(ok=ok, services=reports, dry_run=dry_run)
