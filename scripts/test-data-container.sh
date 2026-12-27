#!/usr/bin/env bash
# This script creates users and policies, so only run inside a fresh isolated test container.
set -euo pipefail
[[ -f /.dockerenv && ${LOCALTEST_EMPTY_TEST_CONTAINER:-} == yes && ! -e /etc/localtest-data ]]
cd /work
useradd --create-home --user-group ltruntime
install -d -m 0700 /root/demo
cat > /root/demo/policy.json <<'JSON'
{"allow":["env-sources","env-pull","env-validate"],"remote":["env-validate"],
 "env":{"source":"export","target":"local","sources":{"export":{"provider":"local","environment":"development","read_only":true,"file":"export"}},
        "targets":{"local":{"environment":"local","services":{"app":{"COLOR":{"source":"export","values":["blue","green"]}}}}}}}
JSON
chmod 0600 /root/demo/policy.json
bash scripts/install-data.sh demo ltruntime /root/demo/policy.json
controller=$(stat --format=%U /var/lib/localtest-data/demo/state)
creds=/etc/localtest-data/demo/credentials
printf 'COLOR=blue\nAPI_TOKEN=never_publish_this\n' >/root/demo/export
install -o "$controller" -g "$controller" -m 0600 /root/demo/export "$creds/export"
if runuser -u ltruntime -- test -r "$creds/export"; then exit 1; fi
# Passwordless access is limited to the exact managed (remote) entry point.
runas() { runuser -u ltruntime -- sudo -n -u "$controller" -- "/usr/local/lib/localtest-data/$1" "${@:2}"; }
if output=$(runas run demo 10000000000000000000000000000000 '{"operation":"env-pull","remote":false}'); then exit 1; fi
grep -q 'not_allowed' <<<"$output"
if runas local demo 20000000000000000000000000000000 '{"operation":"env-pull"}' 2>/dev/null; then exit 1; fi
if runas approve demo 30000000000000000000000000000000 2>/dev/null; then exit 1; fi
sudo -u "$controller" -- /usr/local/lib/localtest-data/local demo 40000000000000000000000000000000 '{"operation":"env-pull"}'
file=/var/lib/localtest-data/demo/published/app.env
runuser -u ltruntime -- grep -qx 'COLOR=blue' "$file"
if grep -q 'never_publish_this' "$file"; then exit 1; fi
runas run demo 50000000000000000000000000000000 '{"operation":"env-validate"}' | grep -q '"valid":true'
# An update must retain the private file and service output, not create new grants.
bash scripts/install-data.sh demo ltruntime /root/demo/policy.json
cmp /root/demo/export "$creds/export"
runuser -u ltruntime -- grep -qx 'COLOR=blue' "$file"
printf '%s\n' 'Isolated Localtest controller checks passed.'
