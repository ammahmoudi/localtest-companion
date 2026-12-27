"""Run the desktop's bundled installers on an explicitly selected Linux host."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def executable(name):
    found = shutil.which(name) or shutil.which(str(Path.home() / ".local/bin" / name))
    return found


def write_files(root, files):
    for name, contents in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")


def install_broker(root, files, *options):
    write_files(root, files)
    subprocess.run(["bash", root / "scripts/install-broker.sh", *options], check=True,
                   env=dict(os.environ, LOCALTEST_INSTALL_PREFIX=str(Path.home() / ".local")))


def install(kind, files):
    if sys.version_info < (3, 10):
        raise SystemExit("Localtest requires Python 3.10 or later on this host.")
    if kind == "companion":
        missing = [name for name in ("ssh", "systemctl", "git") if not shutil.which(name)]
        if missing:
            raise SystemExit("Install these Linux prerequisites first: " + ", ".join(missing))
        if subprocess.run(["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL).returncode:
            raise SystemExit("The Linux user service manager is unavailable. Enable systemd in this runtime and sign in as the runtime user.")
        name, check = "localtest", "status"
    else:
        name, check = "localtest-remote", "--help"
    if existing := executable(name):
        subprocess.run([existing, check], check=True, stdout=subprocess.DEVNULL)
        print(f"Verified existing {name}: {existing}", flush=True)
        if kind == "broker":
            with tempfile.TemporaryDirectory(prefix="localtest-skill-") as stage:
                skill_files = {path: files[path] for path in
                               ("scripts/install-broker.sh", "skills/localtest-companion/SKILL.md")}
                install_broker(Path(stage), skill_files, "--skill-only")
        return
    if kind == "companion":
        with tempfile.TemporaryDirectory(prefix="localtest-install-") as stage:
            root = Path(stage)
            write_files(root, files)
            subprocess.run([sys.executable, root / "companion/install.py"], check=True)
    else:
        # The broker wrapper points to this checkout; its files must outlive setup.
        install_broker(Path.home() / ".local/share/localtest-broker", files)
    subprocess.run([Path.home() / ".local/bin" / name, check], check=True, stdout=subprocess.DEVNULL)
    print(f"Installed and verified {name}.", flush=True)


try:
    install(sys.argv[1], json.load(sys.stdin))
except (OSError, ValueError, subprocess.CalledProcessError) as error:
    sys.exit(f"Localtest setup: {error}")
