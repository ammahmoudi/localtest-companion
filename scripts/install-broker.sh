#!/usr/bin/env bash
# Run inside the Coder workspace. This does not touch Ubuntu or app profiles.
set -euo pipefail
case "$#:${1-}" in
    '0:'|'1:--skill-only') ;;
    *) echo 'Usage: install-broker.sh [--skill-only]' >&2; exit 2 ;;
esac
tool_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
command -v python3 >/dev/null || { echo 'Python 3.10+ is required' >&2; exit 1; }
python3 - "$tool_root" "${LOCALTEST_INSTALL_PREFIX:-$HOME/.local}" "$@" <<'PY'
import os
from pathlib import Path
import shlex
import sys
import tempfile

if sys.version_info < (3, 10):
    raise SystemExit('Python 3.10+ is required')


def install_new(path, contents, mode):
    if path.exists() or path.is_symlink():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Publish a complete file without following or overwriting an existing entry.
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(contents)
        staged.flush()
        os.fchmod(staged.fileno(), mode)
        try:
            os.link(staged.name, path)
        except FileExistsError:
            return False
    return True


root, prefix = map(lambda p: Path(p).expanduser().resolve(), sys.argv[1:3])
relative_skill = Path('skills/localtest-companion/SKILL.md')
contents = (root / relative_skill).read_bytes()

if len(sys.argv) == 3:
    broker = root / 'companion/remote.py'
    if not broker.is_file():
        raise SystemExit('Cannot find companion/remote.py')
    wrapper = prefix / 'bin/localtest-remote'
    command = '#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' ' + shlex.quote(str(broker)) + ' "$@"\n'
    if install_new(wrapper, command.encode(), 0o755):
        print(f'Installed Coder CLI: {wrapper}')
        print(f'Ubuntu bridge broker path: {broker}')
        print('Keep the tool checkout at this path.')
    else:
        print(f'Preserved existing Coder CLI: {wrapper}')

skill = Path.home() / '.agents' / relative_skill
if install_new(skill, contents, 0o644):
    print(f'Installed Agent Skill: {skill}')
    print('Start a new agent session to discover the skill.')
else:
    print(f'Preserved existing Agent Skill: {skill}')
PY
