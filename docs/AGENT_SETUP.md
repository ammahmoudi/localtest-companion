# Give this prompt to your coding agent

This works with agents that can read files and run terminal commands. It does not
require a particular model, editor, or app connector. The agent can work in Coder
or on Ubuntu (including WSL 2 on Windows), but one machine cannot be assumed to
have shell access to the other. Windows setup starts with `docs/WINDOWS.md`.

Copy this prompt and fill in any details you know:

```text
Set up or use Localtest Companion for my project:
https://github.com/ammahmoudi/localtest-companion/tree/desktop/browser-sharing

Prefer the installed skill at ~/.agents/skills/localtest-companion/SKILL.md.
If it isn't installed, read skills/localtest-companion/SKILL.md from the
repository, along with AGENTS.md, companion/AGENT_GUIDE.md, and docs/PROJECTS.md.
Carry out the steps available on this machine; don't stop at writing a plan.

My Coder deployment: [URL, or discover/ask]
My Coder workspace: [workspace name, or discover/ask]
My app's absolute path inside Coder: [path, or discover/ask]
My preferred local profile name and port: [name/port, or choose unused values]
My app's startup/test commands: [commands, or inspect the app's documentation]
My local operating system: [Ubuntu / Windows, or discover/ask]

First identify whether you are in Coder, native Ubuntu, Windows PowerShell,
or Ubuntu in WSL 2. On Windows, read docs/WINDOWS.md, prepare Ubuntu in WSL 2,
and verify systemd user services before installing the companion. Use Linux
tools/paths inside WSL and verify browser access from Windows as a separate check.
Inspect existing profiles
and runtimes. Keep the tool checkout separate from the app source and use a new
or empty Ubuntu mirror. Keep secrets and local data outside synced sources.

Install the Coder broker and Ubuntu companion where missing, configure the
actual SSH alias, and register the app with its documented startup commands.
Use guided setup on Windows when it applies. Ask before enabling the bridge
or any data-changing action. For an enabled bridge, use specific named health
and test actions, not a general shell or SQL action. Treat the runtime database
as separate from the Coder or production database; work with synthetic data or
aggregate read-only checks unless a reviewed migration or seed is authorized.

If you cannot reach the other machine, finish what you can here and give me a
short, exact command block labeled with the machine where I must run it. Let me
complete interactive authentication; never ask me to paste tokens into chat.

Verify a source edit reaches Ubuntu and the app's HTTP health endpoint succeeds
there. If the bridge is enabled, verify the broker receives an actual Ubuntu
action result. Use the included Python smoke example if the infrastructure
needs diagnosis. An active systemd service or successful sync alone is not
proof that the app is ready.

Add a pointer to the agent runtime guide in my app's agent instructions. Finish
with the local URL, profile/config paths, successful checks and their machine,
and any remaining blocker. Preserve unrelated profiles and services.
```

## Completion evidence

The agent should establish all of the following before reporting full setup:

- Coder has the tool checkout, Python broker, and `localtest-remote` command.
- Ubuntu has the companion, required app runtimes, and a working Coder SSH alias.
- The profile records the actual Coder source, unused port, and empty/new mirror.
- A saved file change propagates from Coder to the Ubuntu mirror.
- The app starts and an HTTP readiness probe succeeds on Ubuntu.
- If requested, `localtest-remote status NAME` is online and a named health or
  test action returns its actual result to Coder. Otherwise state that the
  bridge was left off.
- Future agents can find the Localtest Companion skill or
  `companion/AGENT_GUIDE.md` from the app's instructions.
- On Windows, Ubuntu runs in WSL 2, its systemd user manager works, and the
  local URL also opens in Windows.

The included smoke example proves the transport with a small local server.
Your real application's readiness and test results are separate checks.
