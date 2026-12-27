#!/usr/bin/env bash
# Run as a normal Ubuntu user. No network, package manager, or services are used.
set -euo pipefail
repo=$(cd -- "$(dirname -- "$0")/.." && pwd)
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
export FIXTURE=$fixture HOME=$fixture/home XDG_CONFIG_HOME=$fixture/home/.config
export LOCALTEST_CONFIG_DIR=$fixture/config LOCALTEST_STATE_DIR=$fixture/state
export CODER_CONFIG_DIR=$fixture/coder PATH=$fixture/bin:/usr/bin:/bin
unset CODER_URL CODER_SESSION_TOKEN
mkdir -p "$HOME" "$fixture/bin" "$fixture/coder" "$fixture/tool/companion" "$fixture/tool/scripts"
cp "$repo/scripts/setup-ubuntu.sh" "$fixture/tool/scripts/"
cp "$repo"/companion/{localtest,remote,replica_cli,replica_policy}.py "$fixture/tool/companion/"

cat > "$fixture/tool/companion/install.py" <<'PY'
raise SystemExit("unexpected companion installation")
PY
cat > "$fixture/bin/localtest" <<'SH'
#!/bin/bash
if [[ $1 == start ]]; then
    printf '%s\n' "$2" >> "$FIXTURE/starts"
    exit
fi
exec python3 "$FIXTURE/tool/companion/localtest.py" "$@"
SH
cat > "$fixture/bin/systemctl" <<'SH'
#!/bin/bash
[[ $# == 2 && $1 == --user && $2 == show-environment ]]
SH
cat > "$fixture/bin/sudo" <<'SH'
#!/bin/bash
echo 'unexpected sudo' >&2
exit 1
SH
cat > "$fixture/bin/dpkg-query" <<'SH'
#!/bin/bash
printf installed
SH
cat > "$fixture/bin/coder" <<'SH'
#!/bin/bash
set -eu
case $1 in
    login)
        [[ $2 == https://coder.example.org && ! -v CODER_SESSION_TOKEN && ! -v CODER_URL ]]
        printf '%s\n' "$2" > "$CODER_CONFIG_DIR/url"
        printf 'login\n' >> "$FIXTURE/coder-events" ;;
    whoami) test -s "$CODER_CONFIG_DIR/url" ;;
    config-ssh)
        [[ $2 == --use-previous-options ]] || exit 1
        printf 'ssh\n' >> "$FIXTURE/coder-events" ;;
    *) exit 1 ;;
esac
SH
cat > "$fixture/bin/ssh" <<'SH'
#!/bin/bash
set -eu
[[ $CODER_SSH_DISABLE_AUTOSTART == true ]]
[[ ${@: -4:1} == 2222 && ${@: -2:1} == dev@chosen.coder ]]
[[ ${FIXTURE_IGNORE_SSH_COMMAND:-0} == 0 ]] || exit 0
exec /bin/sh -c "${@: -1}"
SH
chmod +x "$fixture/bin/"*

setup() { bash "$fixture/tool/scripts/setup-ubuntu.sh" "$@"; }
reject() {
    local message=$1
    shift
    if setup "$@" >"$fixture/output" 2>&1 || ! grep -Fq -- "$message" "$fixture/output"; then
        cat "$fixture/output" >&2
        return 1
    fi
}

reject 'requires --name, --workspace, --remote, and --host together' --name sample --start
setup >/dev/null
[[ ! -e $fixture/coder-events && ! -e $LOCALTEST_CONFIG_DIR/projects && ! -e $fixture/starts ]]

remote="$fixture/workspace/quote' and space \$(touch SHOULD_NOT_EXIST)"
options=(--name sample --workspace chosen --remote "$remote" --host ssh://dev@chosen.coder:2222)
reject 'Could not verify the specified workspace folder' "${options[@]}"
[[ ! -e $LOCALTEST_CONFIG_DIR/projects/sample.json ]]
mkdir -p -- "$remote"
FIXTURE_IGNORE_SSH_COMMAND=1 reject 'Could not verify the specified workspace folder' "${options[@]}"
[[ ! -e $LOCALTEST_CONFIG_DIR/projects/sample.json ]]
cd "$fixture"
# Keep $PORT literal until the registered project's shell runs the command.
# shellcheck disable=SC2016
options+=(--port 7088 --setup-command 'printf "%s\n" "$PORT"' --start-command 'exec app --port "$PORT"' --ignore '**/local state')
CODER_SESSION_TOKEN=not-a-session CODER_URL=https://wrong.example.org setup "${options[@]}" --coder-url https://coder.example.org/ >/dev/null
profile=$LOCALTEST_CONFIG_DIR/projects/sample.json
config=$LOCALTEST_CONFIG_DIR/env/sample/project.env
cp "$profile" "$fixture/original.json"
printf 'APP_SETTING=keep\n' > "$config"
setup "${options[@]}" --coder-url https://coder.example.org >/dev/null
[[ $(< "$fixture/coder-events") == $'login\nssh\nssh' ]]
[[ $(< "$config") == APP_SETTING=keep && ! -e $fixture/starts && ! -e SHOULD_NOT_EXIST ]]
reject 'different settings; kept unchanged' "${options[@]}" --port 7089 --start
reject 'already has a different deployment' --coder-url https://other.example.org
[[ ! -e $fixture/starts ]]
setup "${options[@]}" --start >/dev/null
[[ $(< "$fixture/starts") == sample ]]
cmp "$profile" "$fixture/original.json"
printf '%s\n' 'Ubuntu bootstrap tests passed.'
