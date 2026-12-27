#!/usr/bin/env bash
# Installs the Linux companion; app registration and startup are separate opt-ins.
set -euo pipefail

usage() {
    cat <<'HELP'
Usage: bash scripts/setup-ubuntu.sh [options]

Run as your normal Ubuntu user, including in Ubuntu on WSL 2. Installs only
missing Ubuntu prerequisites and the bundled companion. No app, command bridge,
or browser sharing is started by default.

  --coder-url URL                Set up Coder from a trusted HTTPS deployment;
                                 use the existing Linux CLI/login where possible
  --name NAME --workspace NAME --remote PATH --host SSH_HOST
                                 Supply all four to verify the source over SSH
                                 and register a profile (default: no profile)
  --local PATH                   New/empty Ubuntu mirror (default: ~/localtest/NAME)
  --port PORT                    Local app port (default: next free profile port)
  --url URL                      Preview URL (default: http://localhost:PORT)
  --setup-command COMMAND        Trusted local setup command
  --start-command COMMAND        Trusted foreground app command (default: detect Node)
  --stop-command COMMAND         Trusted local cleanup command
  --ignore PATTERN               Additional sync ignore (repeatable)
  --restart-on-change            Restart the app when synced files change
  --start                        Start/restart the registered profile now
  -h, --help                     Show this help and exit

Prepare and select app-specific Node/Python/Docker/database requirements before
registration; this script does not install them. Fill in the local project.env
before starting if the app requires local settings. For Coder-side agent jobs,
run the separate scripts/install-broker.sh installer in your Coder workspace.
HELP
}

fail() { printf 'Setup: %s\n' "$*" >&2; exit 1; }
usage_error() { fail "$* See --help."; }

coder_url='' name='' workspace='' remote='' host=''
start=false
add_args=()
while (($#)); do
    case $1 in
        -h|--help) usage; exit 0 ;;
        --start) start=true; shift ;;
        --restart-on-change) add_args+=("$1"); shift ;;
        --coder-url|--name|--workspace|--remote|--host|--local|--port|--url|--setup-command|--start-command|--stop-command|--ignore)
            if (($# < 2)) || [[ -z $2 || $2 == --* ]]; then
                usage_error "$1 needs a value."
            fi
            case $1 in
                --coder-url) coder_url=$2 ;;
                --name) name=$2 ;;
                --workspace) workspace=$2 ;;
                --remote) remote=$2 ;;
                --host) host=$2 ;;
                --setup-command|--start-command|--stop-command) add_args+=("${1%-command}=$2") ;;
                *) add_args+=("$1=$2") ;;
            esac
            shift 2 ;;
        *) usage_error "Unknown argument: $1." ;;
    esac
done
if [[ -n $name || -n $workspace || -n $remote || -n $host || ${#add_args[@]} != 0 || $start == true ]]; then
    [[ -n $name && -n $workspace && -n $remote && -n $host ]] ||
        usage_error 'Project setup requires --name, --workspace, --remote, and --host together.'
fi

[[ $(uname -s) == Linux && -r /etc/os-release ]] || fail 'Run this script in Ubuntu, not Windows or Git Bash.'
# shellcheck source=/dev/null
. /etc/os-release
[[ ${ID:-} == ubuntu ]] || fail 'Only Ubuntu is supported by this installer.'
if [[ $(uname -r) == 4.4.*[Mm]icrosoft* ]]; then
    fail 'WSL 1 is not supported. In PowerShell, run wsl --list --verbose and then wsl --set-version "YOUR-DISTRO" 2.'
fi
[[ $EUID != 0 ]] || fail 'Launch Ubuntu interactively, finish first login or configure your normal user, and rerun without sudo.'
if [[ $(< /proc/1/comm) != systemd ]]; then
    if [[ -n ${WSL_DISTRO_NAME:-} ]]; then
        distro=${WSL_DISTRO_NAME//\'/\'\'}
        printf '%s\n' 'Enable systemd in Ubuntu: use sudoedit /etc/wsl.conf to merge systemd=true under [boot].' \
            'In PowerShell, run wsl --update if necessary. Save work and close the distro before manually restarting it:' \
            "  wsl --terminate '$distro'" "  wsl --distribution '$distro'" >&2
    fi
    fail 'systemd must be PID 1. Reopen Ubuntu and rerun once systemd is enabled.'
fi
systemctl --user show-environment >/dev/null ||
    fail 'The systemd user manager is unavailable. Reopen Ubuntu as your normal user (not su/sudo); check systemd, systemd-sysv, and dbus-user-session before retrying.'

root=$(cd -- "$(dirname -- "$0")/.." && pwd)
[[ -f $root/companion/install.py && -f $root/companion/localtest.py ]] || fail 'Keep the bundled companion/ directory beside scripts/.'

missing=()
for pair in python3:python3 git:git ssh:openssh-client curl:curl; do
    command -v "${pair%:*}" >/dev/null || missing+=("${pair#*:}")
done
[[ $(dpkg-query -W -f='${db:Status-Status}' ca-certificates 2>/dev/null) == installed ]] || missing+=(ca-certificates)
if ((${#missing[@]})); then
    command -v sudo >/dev/null || fail "Install the missing Ubuntu prerequisites with an administrator: apt-get install ${missing[*]}"
    printf 'Missing Ubuntu packages: %s\n' "${missing[*]}"
    sudo apt-get update
    sudo apt-get install --no-install-recommends "${missing[@]}"
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' ||
    fail 'Select Python 3.10+ on PATH in Ubuntu, then rerun.'

if [[ -n $coder_url ]]; then
    coder_url=$(python3 - "$coder_url" <<'PY'
import sys
from urllib.parse import urlsplit

url = sys.argv[1]
try:
    parts = urlsplit(url)
    valid = (parts.scheme == "https" and parts.hostname and parts.username is None
             and parts.port != 0 and not any(c.isspace() or ord(c) < 32 for c in url)
             and not any(c in url for c in "\\?#"))
except ValueError:
    valid = False
if not valid:
    sys.exit("--coder-url must be a trusted HTTPS deployment URL without credentials, query, or fragment.")
print("https://" + parts.netloc.lower() + parts.path.rstrip("/"))
PY
)
fi

export PATH="$HOME/.local/bin:$PATH"
if command -v localtest >/dev/null; then
    printf '%s\n' 'Keeping the existing Localtest installation.'
else
    # Invoke the bundled installer directly so a Windows checkout may use CRLF.
    python3 "$root/companion/install.py"
fi

install_coder() (
    case $(uname -m) in
        x86_64) arch=amd64 ;;
        aarch64) arch=arm64 ;;
        *) fail 'Coder CLI provisioning supports x86_64 and aarch64. Install a supported Linux Coder CLI manually.' ;;
    esac
    mkdir -p -- "$HOME/.local/bin"
    tmp=$(mktemp -d "$HOME/.local/bin/.localtest-coder.XXXXXXXX")
    trap 'rm -rf -- "$tmp"' EXIT
    printf '%s\n' 'Downloading the Coder CLI from the trusted deployment over HTTPS.'
    curl --disable --fail --silent --show-error --location --compressed --proto '=https' --proto-redir '=https' \
        --connect-timeout 15 --max-time 300 --output "$tmp/coder" "${coder_url}/bin/coder-linux-${arch}" ||
        fail 'Coder CLI download failed. Install the Linux CLI from https://coder.com/docs/install/cli and retry.'
    python3 - "$tmp/coder" <<'PY'
import sys
with open(sys.argv[1], "rb") as binary:
    if binary.read(4) != b"\x7fELF":
        sys.exit("The deployment did not return a Linux Coder binary. Install the Linux CLI manually and retry.")
PY
    chmod 0755 "$tmp/coder"
    ln -T -- "$tmp/coder" "$HOME/.local/bin/coder"
)

if [[ -n $coder_url ]]; then
    command -v coder >/dev/null || install_coder
    # Use the Linux login, never a URL or token inherited from Windows or another deployment.
    unset CODER_URL CODER_SESSION_TOKEN
    config=${CODER_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/coderv2}
    configured_url=
    if [[ -f $config/url ]]; then
        configured_url=$(< "$config/url")
        [[ ${configured_url%/} == "$coder_url" ]] ||
            fail 'This Linux Coder CLI already has a different deployment. To switch explicitly, run coder login for the desired deployment in Ubuntu before retrying.'
    fi
    if [[ -z $configured_url ]] || ! coder whoami >/dev/null 2>&1; then
        printf '%s\n' 'Follow the Coder CLI sign-in prompt in this Ubuntu session.'
        coder login "$coder_url"
    fi
    CODER_CONFIGSSH_DISABLE_AUTOSTART=true coder config-ssh --use-previous-options
fi
localtest doctor

if [[ -n $name ]]; then
    # Reuse the companion's destination and profile rules; SSH receives only a
    # fixed read-only check with the explicit path quoted as one shell argument.
    CODER_SSH_DISABLE_AUTOSTART=true python3 -B - "$root/companion" "$name" "$workspace" "$remote" "$host" "${add_args[@]}" <<'PY'
from pathlib import Path
import shlex
import subprocess
import sys

source, name, workspace, remote, destination, *options = sys.argv[1:]
sys.path.insert(0, source)
from localtest import load, profile_path, ssh_destination

try:
    profile = profile_path(name)
    if not remote.startswith("/") or "\n" in remote or "\r" in remote:
        raise ValueError("--remote must be an absolute workspace folder path.")
    user, host, port = ssh_destination(destination)
    target = f"{user}@{host}" if user else host
    destination = f"{target}:{port}" if port else target
    existing = profile.exists()
    if existing:
        current = load(name)
        expected = dict(workspace=workspace, host=destination, remote_path=remote)
        for option in options:
            flag, _, value = option.partition("=")
            if flag == "--local":
                expected["local_path"] = str(Path(value).expanduser().resolve())
            elif flag == "--port":
                if port_number := int(value):
                    expected["port"] = port_number
            elif flag == "--ignore":
                expected.setdefault("ignores", []).append(value)
            elif flag == "--restart-on-change":
                expected["restart_on_change"] = True
            else:
                expected[flag[2:]] = value
        if any(current.get(key) != value for key, value in expected.items()):
            raise ValueError(f"Existing profile {name} has different settings; kept unchanged. Inspect it with localtest config {name} or choose another name.")
except (OSError, ValueError) as error:
    sys.exit(str(error))

ssh = ["ssh", "-T", "-o", "ConnectTimeout=45", "-o", "ClearAllForwardings=yes",
       "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "PermitLocalCommand=no"]
if port:
    ssh += ["-p", port]
marker = "localtest-workspace-verified"
command = f"cd {shlex.quote(remote)} && test -r . && printf '%s\\n' {marker}"
check = subprocess.run([*ssh, "--", target, command], stdout=subprocess.PIPE)
if check.returncode or marker.encode() not in check.stdout.splitlines():
    sys.exit("Could not verify the specified workspace folder over SSH. Check its SSH alias, login, and absolute path, then rerun.")
print("Verified workspace folder over SSH.", flush=True)
if existing:
    print(f"Keeping existing profile {name} and its local environment.")
else:
    sys.exit(subprocess.run(["localtest", "add", name, f"--workspace={workspace}",
                             f"--remote={remote}", f"--host={destination}", *options]).returncode)
PY
    if [[ $start == true ]]; then
        localtest start "$name"
        printf 'Startup requested. Check readiness with: localtest logs %s\n' "$name"
    else
        printf 'No app was started. Configure local app requirements and environment before running: localtest start %s\n' "$name"
    fi
fi
printf '%s\n' 'For future Ubuntu shells, add ~/.local/bin to PATH if needed.'
