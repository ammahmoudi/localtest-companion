# Localtest Desktop

Manage Localtest projects and temporarily share an existing omp browser relay from a Windows or Linux desktop. The app runs the existing Localtest commands rather than keeping a separate copy of your profiles.

## Download and run

Open the latest successful [Desktop build](https://github.com/ammahmoudi/localtest-companion/actions/workflows/desktop.yml?query=branch%3Adesktop%2Fbrowser-sharing). Download the artifact for your operating system:

- **Windows:** extract `localtest-desktop-windows-x86_64-portable` and run `localtest-desktop.exe`. No Rust, Python, WSL, or separate webview is required to open the desktop app.
- **Ubuntu:** extract `localtest-desktop-linux-x86_64-deb` and run `sudo apt install ./localtest-desktop_0.1.0_amd64.deb`. The package manager handles desktop library dependencies. Or extract the Linux portable download and run `./localtest-desktop` on a desktop that already has those libraries.

The app opens independently of the project runtime. Browser sharing and SSH-backed operations need an available OpenSSH client and access to your existing workspace. Sharing your own Edge or Chrome also needs an already working omp extension and native relay on the browser host. The app does not silently provision any of these.

## Build from source

- **Windows:** use a native PowerShell shell, not WSL. Install Rust with rustup and the MSVC C++ build tools. The app uses your Windows home and SSH config for SSH operations, not WSL's.
- **Ubuntu/Linux:** use a desktop session with X11 or Wayland and OpenGL. On Ubuntu, install `build-essential pkg-config libgl1-mesa-dev libxkbcommon-dev libxkbcommon-x11-0 libwayland-dev libx11-dev libxcursor-dev libxrandr-dev libxi-dev openssh-client` and Rust with rustup.

From the repository root on either platform, using Rust 1.95 or newer:

```sh
cargo run --locked --release --manifest-path desktop/Cargo.toml
```

A successful release build places `localtest-desktop` (`localtest-desktop.exe` on Windows) under `desktop/target/release/`. Native Windows and Linux builds are also configured in the [desktop workflow](../.github/workflows/desktop.yml).

## Manage Localtest projects

Choose a runtime in **Settings**:

| Runtime | What needs to exist |
| --- | --- |
| Browser only | No Localtest installation or WSL; project and job controls are inactive. |
| Native Linux | Localtest installed on this Linux desktop via the [repository setup guide](../README.md#2-prepare-ubuntu). |
| Ubuntu in WSL | An Ubuntu distribution with Localtest installed. Choose the distribution explicitly when it is not the Windows default. |
| Remote Linux | An existing Linux host with Localtest installed and reachable by OpenSSH. Its destination is separate from the Coder workspace destination. |

Use **Run doctor** to check the selected runtime. Project paths, local mirrors, and commands refer to that selected Linux machine, not the Windows filesystem. Set up shell-only runtime managers through the project’s setup/start commands, or register that profile from a configured Linux terminal so it captures the intended PATH.

- **Projects** registers profiles with source and mirror paths, runtime commands, restart-on-change, URL, port, and sync ignores. Open a registered profile to start or stop it, inspect recent logs and sync state, find its configuration file, and manage its command bridge and named actions. A stopped service is not an error by itself; check logs to diagnose app readiness.
- **Coder jobs** uses your desktop’s OpenSSH client to run the existing Coder broker CLI. Install the broker separately using the [Coder setup guide](../README.md#1-prepare-coder). You can inspect bridge status, run or queue a registered action with literal arguments, and fetch or cancel a queued request by its job ID. A lost connection does not automatically replay a command.
- **Diagnostics** runs the existing `localtest doctor` check on the machine that hosts your app runtimes.

The desktop app does not set up Coder credentials, install runtimes, or change existing source-sync policy. Browse the [project configuration guide](../docs/PROJECTS.md) for running custom stacks and updating an installed companion.

## SSH destinations

Type an alias (`dev.coder`), hostname, IP address, `user@host:2222`, or `ssh://user@[2001:db8::1]:2222`. **Saved SSH hosts** searches named aliases in the desktop’s `~/.ssh/config` and its `Include` files. Selecting one only fills the field. No connections or SSH config commands run while browsing suggestions.

Project mirroring uses SSH config inside the selected Linux runtime, so the desktop’s saved-host picker appears for native Linux only. For WSL or Remote Linux, enter a destination that works inside that runtime. Mutagen’s project endpoints require an SSH alias for IPv6; set `HostName` to the IPv6 address in that runtime’s SSH config. Update the Linux companion before using explicit SSH ports in new project profiles.

## Share a browser

1. On the machine running Desktop, open Edge or Chrome with a working omp relay. Then select **Refresh** in Desktop. If several relays are available and you cannot identify your profile by port, close the other browser profiles before sharing.
2. In a terminal on that same machine, check that `ssh YOUR_WORKSPACE_ALIAS true` succeeds without a password prompt. For Coder, generate the OpenSSH alias with `coder config-ssh` if needed. The workspace must allow SSH remote forwarding and have Linux and Python 3, as the existing companion broker requires.
3. Open **Browser sharing**, enter or pick the SSH destination, and select **Review share**. Check the destination before confirming **Share browser profile**. If port `19242` is taken by `share-edge` or another process, stop the old tunnel or change the **Workspace loopback port**. This is separate from the SSH connection port.
4. Wait for **Sharing**. The app has verified the workspace loopback bind and the relay response. Select **Copy workspace endpoint** and use that URL as the omp relay endpoint in Coder, or ask omp to check it. Do not configure it in laptop omp; the laptop already discovers its local relay.
5. Select **Stop sharing** or quit Desktop to close the tunnel. A stopped relay may acquire a new port when restarted; refresh before reconnecting.

This shares the **entire browser profile reachable through the relay**, not an individual tab. Anyone with access to the workspace port can use the relay. Only use a trusted workspace; do not make that port public or use it on a shared workspace. The app remembers the host alias, but it does not reconnect on launch or store SSH credentials. Browsentic remains a separate integration.

Desktop icons are from [Microsoft Fluent System Icons](https://github.com/microsoft/fluentui-system-icons/tree/acc9fdaa5aa29883ff9acf9b5c944c18d2eb7331). The vendored SVG paths are unchanged and normalized to white for theme tinting; see the [MIT license](assets/fluent/LICENSE).

Desktop buttons and inputs use [shadcn-egui](https://github.com/oetiker/shadcn-egui); the interface uses IBM Plex Sans. The [component, font, and icon notices](assets/licenses/) ship with the downloads.
