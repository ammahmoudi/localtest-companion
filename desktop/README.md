# Localtest Desktop

Temporarily share an existing omp browser relay from your Windows or Linux desktop with a trusted Coder workspace. The browser stays on your device. Source sync and the Localtest command bridge are separate; neither is required to share a browser.

## Build and run

- **Windows:** use a native PowerShell shell, not WSL. Install Rust with rustup, the MSVC C++ build tools, and the Windows OpenSSH client. The app uses your Windows home and SSH config, not WSL's.
- **Ubuntu/Linux:** use a desktop session with X11 or Wayland and OpenGL. On Ubuntu, install `build-essential pkg-config libgl1-mesa-dev libxkbcommon-dev libxkbcommon-x11-0 libwayland-dev libx11-dev libxcursor-dev libxrandr-dev libxi-dev openssh-client` and Rust with rustup.

From the repository root on either platform:

```sh
cargo run --locked --release --manifest-path desktop/Cargo.toml
```

A successful release build places `localtest-desktop` (`localtest-desktop.exe` on Windows) under `desktop/target/release/`. Native Windows and Linux builds are also configured in the [desktop workflow](../.github/workflows/desktop.yml).

## Share a browser

1. On the machine running Desktop, open Edge or Chrome with a working omp relay. Then select **Refresh** in Desktop. If several relays are available and you cannot identify your profile by port, close the other browser profiles before sharing.
2. In a terminal on that same machine, check that `ssh YOUR_WORKSPACE_ALIAS true` succeeds without a password prompt. For Coder, generate the OpenSSH alias with `coder config-ssh` if needed. The workspace must allow SSH remote forwarding and have Linux and Python 3, as the existing companion broker requires.
3. Enter that alias in Desktop and select **Share browser profile**. If the default workspace port `19242` is already taken by `share-edge` or another process, stop the old tunnel or choose another port in **Advanced**.
4. Wait for **Sharing**. The app has verified the workspace loopback bind and the relay response. Select **Copy workspace endpoint** and use that URL as the omp relay endpoint in Coder, or ask omp to check it. Do not configure it in laptop omp; the laptop already discovers its local relay.
5. Select **Stop sharing** or quit Desktop to close the tunnel. A stopped relay may acquire a new port when restarted; refresh before reconnecting.

This shares the **entire browser profile reachable through the relay**, not an individual tab. Anyone with access to the workspace port can use the relay. Only use a trusted workspace; do not make that port public or use it on a shared workspace. The app remembers the host alias, but it does not reconnect on launch or store SSH credentials. Browsentic remains a separate integration.
