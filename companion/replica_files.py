"""One-way, on-demand development artifact delivery over a registered Coder SSH alias."""
import fcntl
import hashlib
import os
from pathlib import Path
import random
import re
import stat
import subprocess
import time

from replica_policy import Failure, read_json


def _entries(app, profile):
    root = Path(profile['local_path']).resolve()
    file = app.CONFIG / 'files' / (profile['name'] + '.json')
    area = app.STATE / profile['name'] / 'files'
    if (file.is_symlink() or file.resolve().is_relative_to(root) or area.resolve().is_relative_to(root)
            or not area.resolve().is_relative_to(app.STATE.resolve())):
        raise Failure('files_policy', 'Use a private file policy and storage outside the mirror.')
    settings = read_json(file, {})
    if not settings:
        return area, {}
    if (settings.get('environment') != 'development' or settings.get('host') != profile['host']
            or settings.get('workspace') != profile['workspace'] or settings.get('target') != 'local'
            or settings.get('read_only') is not True or not isinstance(settings.get('files'), dict)):
        raise Failure('files_policy', 'The development workspace must match the configured read-only source.')
    entries = settings['files']
    for alias, item in entries.items():
        app.name_ok(alias)
        path = item.get('path', '')
        # Batch SFTP commands never accept remote action arguments or shell syntax.
        if (not re.fullmatch(r'(?:/[A-Za-z0-9][A-Za-z0-9._-]*)+', path)
                or not re.fullmatch(r'[0-9a-f]{64}', item.get('sha256', ''))
                or type(item.get('size')) is not int or not 0 <= item['size'] <= 5 * 1024**3):
            raise Failure('files_policy', 'Each artifact needs an exact path, size (up to 5 GiB) and SHA-256.')
    return area, entries


def _valid(path, item):
    if path.is_symlink() or not path.is_file() or path.stat().st_size != item['size']:
        return False
    checksum = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest() == item['sha256']


def _receive(app, profile, item, part):
    user, host, port = app.ssh_destination(profile['host'])
    cmd = ['sftp', '-q', '-b', '-', '-oBatchMode=yes', '-oStrictHostKeyChecking=yes',
           '-oConnectTimeout=60', '-oClearAllForwardings=yes', '-oForwardAgent=no',
           '-oServerAliveInterval=15', '-oServerAliveCountMax=3']
    # Coder-generated SSH profiles may discard known hosts via /dev/null.
    pins = app.CONFIG / 'files' / (profile['name'] + '.known_hosts')
    if pins.exists():
        if pins.is_symlink() or pins.resolve().is_relative_to(Path(profile['local_path']).resolve()):
            raise Failure('files_policy', 'Keep verified host keys outside the mirror.')
        cmd.append('-oUserKnownHostsFile="' + str(pins) + '"')
    if port:
        cmd.extend(['-P', str(port)])
    cmd.extend(['--', f'{user}@{host}' if user else host])
    for attempt in range(3):
        if part.is_symlink() or (part.exists() and not stat.S_ISREG(part.stat().st_mode)):
            raise Failure('files_path', 'Unsafe staging entry.')
        if part.exists() and part.stat().st_size >= item['size']:
            if _valid(part, item):
                return
            part.unlink()
        operation = 'reget' if part.exists() else 'get'
        try:
            # Bound a dishonest or changed server's download, even before digest verification.
            result = subprocess.run(['prlimit', f"--fsize={item['size']}", '--', *cmd], cwd=part.parent,
                                    input=f"{operation} {item['path']} {part.name}\n".encode(),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=900,
                                    env={'HOME': str(Path.home()), 'PATH': profile['path'], 'LC_ALL': 'C'})
            if result.returncode == 0:
                if _valid(part, item):
                    return
                part.unlink(missing_ok=True)
                raise Failure('integrity', 'Artifact verification failed. Review the pinned file before retrying.')
            if not re.search(rb'Connection (?:timed out|reset|closed|refused)|Broken pipe|Network is unreachable',
                             result.stderr, re.I) or re.search(rb'Permission denied|host key|authentication', result.stderr, re.I):
                raise Failure('files_denied', 'Check the SSH alias, pinned host, SFTP support and approved source.')
        except subprocess.TimeoutExpired:
            pass
        if attempt < 2:
            time.sleep(random.uniform(.5, 1) * 2 ** attempt)
    raise Failure('files_transport', 'Transfer interrupted. Repeat the same approved pull to resume.', True)


def command(app, profile, args):
    area, entries = _entries(app, profile)
    if args.operation == 'status':
        return {'files': {alias: {'ready': _valid(area / alias, item), 'bytes': item['size']}
                          for alias, item in entries.items()}}
    alias = app.name_ok(args.alias)
    if alias not in entries:
        raise Failure('files_denied', 'Artifact is not approved on this laptop.')
    item = entries[alias]
    path = area / alias
    if path.exists() or path.is_symlink():
        if not _valid(path, item):
            raise Failure('files_conflict', 'Existing local file differs. Preserve it and choose a new alias.')
        return {'verified': True, 'unchanged': True, 'bytes': item['size']}
    if args.dry_run:
        return {'dry_run': True, 'planned': 1, 'bytes': item['size']}
    area.mkdir(mode=0o700, parents=True, exist_ok=True)
    if area.stat().st_mode & 0o077:
        raise Failure('files_path', 'The destination must be private to the runtime user.')
    part = area / ('.' + item['sha256'] + '.part')
    with (area / '.transfer.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        _receive(app, profile, item, part)
        part.chmod(0o600)
        os.link(part, path, follow_symlinks=False)
        part.unlink()
    return {'verified': True, 'copied': 1, 'bytes': item['size']}
