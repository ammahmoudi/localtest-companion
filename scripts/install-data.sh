#!/usr/bin/env bash
# Run from a reviewed release, never from the application mirror.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
if (( EUID != 0 || $# != 3 )); then
    echo 'Usage: sudo bash scripts/install-data.sh PROFILE RUNTIME_USER /root/approved.json' >&2
    exit 2
fi
name=$1 runtime=$2 policy=$3
[[ $name =~ ^[a-z][a-z0-9-]{0,39}$ && $runtime =~ ^[a-z_][a-z0-9_-]*$ && $(id -u "$runtime") != 0 ]]
lib=/usr/local/lib/localtest-data
etc=/etc/localtest-data/$name
base=/var/lib/localtest-data/$name
src=$(cd -- "$(dirname -- "$0")/../companion" && pwd)
controller=lt-$(printf %s "$name" | sha256sum | cut -c1-20)
command -v visudo >/dev/null
install -d -o root -g root -m 0755 "$lib" /etc/localtest-data /var/lib/localtest-data
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
# Only the administrator selects credentials, endpoint identities and grants.
python3 -I - "$policy" "$stage" "$src" <<'PY'
import json, os, stat, sys
from pathlib import Path
policy, stage, source = map(Path, sys.argv[1:])
info = policy.lstat()
if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
    sys.exit('Use a root-owned regular policy file, mode 0600.')
sys.path.insert(0, str(source))
import replica_policy as rp
config = json.loads(policy.read_text())
allowed = {f'{kind}-{action}' for kind, commands in rp.OPERATIONS.items() for action in commands} | {'storage-sync'}
grants = set(config.get('allow', []))
remote = set(config.get('remote', []))
if not grants or not grants <= allowed or not remote <= grants & rp.MANAGED_ACTIONS:
    sys.exit('Check allow and remote: remote must be a subset of explicitly allowed managed operations.')
scopes = []
for kind in rp.OPERATIONS:
    if kind not in config:
        continue
    scopes.append(kind)
    for key, expected in [('sources', 'development'), ('targets', 'local')]:
        for alias, item in config[kind].get(key, {}).items():
            if not rp.NAME.fullmatch(alias) or item.get('environment') != expected:
                sys.exit('Only named development sources and local targets are accepted.')
            if key == 'sources' and item.get('read_only') is not True:
                sys.exit('Use read-only development sources.')
if not scopes:
    sys.exit('No configured scopes.')
(stage / 'policy').write_text(json.dumps(config))
(stage / 'grants').write_text(json.dumps({'remote': sorted(remote), 'scopes': scopes,
    'replace': config.get('db', {}).get('replace') is True,
    'migrate': config.get('db', {}).get('apply_migrations') is True}))
PY
if getent passwd "$controller" >/dev/null; then
    [[ $(getent passwd "$controller" | cut -d: -f6-7) == "$base:/usr/sbin/nologin" && $(id -u "$controller") != 0 ]] || {
        echo 'Existing account is not a Localtest data account.' >&2; exit 1;
    }
else
    useradd --system --no-create-home --user-group --home-dir "$base" --shell /usr/sbin/nologin "$controller"
fi
install -d -o root -g root -m 0755 "$etc" "$base"
install -d -o root -g "$controller" -m 0750 "$etc/credentials"
install -d -o "$controller" -g "$controller" -m 0700 "$base/state"
install -d -o "$controller" -g "$(id -gn "$runtime")" -m 2750 "$base/published"
for file in remote.py replica_{policy,db,env,storage}.py; do
    install -o root -g root -m 0644 "$src/$file" "$lib/$file"
done
for entry in run local approve; do
    cat > "$stage/$entry" <<EOF
#!/bin/sh
cd / || exit 1
python=/usr/bin/python3
if [ -x $lib/venv/bin/python3 ]; then python=$lib/venv/bin/python3; fi
exec /usr/bin/env -i HOME="/var/lib/localtest-data/\$1" PATH=/usr/bin:/bin LANG=C.UTF-8 "\$python" -I -c 'import sys; sys.path.insert(0,"$lib"); import replica_policy; sys.exit(replica_policy.main("$entry", sys.argv[1:]))' "\$@"
EOF
    install -o root -g root -m 0755 "$stage/$entry" "$lib/$entry"
done
printf '%s ALL=(%s) NOPASSWD: %s/run %s *\n' "$runtime" "$controller" "$lib" "$name" > "$stage/sudoers"
visudo -c -f "$stage/sudoers" >/dev/null
install -o root -g "$controller" -m 0640 "$stage/policy" "$etc/policy.new"
mv -fT "$etc/policy.new" "$etc/policy.json"
install -o root -g root -m 0644 "$stage/grants" "$etc/grants.json"
install -o root -g root -m 0440 "$stage/sudoers" "/etc/sudoers.d/localtest-$name"
printf 'Profile: %s\nData account: %s\nInstall each reviewed credential as %s mode 0600 in %s/credentials.\n' "$name" "$controller" "$controller" "$etc"
