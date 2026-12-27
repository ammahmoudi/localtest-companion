---
name: localtest-companion
description: Use when editing a Coder project that runs on Ubuntu or Windows WSL 2 through Localtest Companion, checking sync, preview health, logs or tests, or managing a registered runtime and its local development database.
---

# Localtest Companion

## Find the right project and machine

- **Coder** holds the authoritative source and runs `localtest-remote`. Identify the actual registered profile name and source checkout; a workspace name or folder alone is not a registration. Run `localtest-remote status NAME` to check the Ubuntu worker and its advertised actions. If the CLI is not on PATH, check `~/.local/bin/localtest-remote`. An offline worker needs runtime-side attention, not a substitute app in Coder.
- **Ubuntu** (native or inside WSL 2) runs `localtest`, the one-way source mirror, the app, and its local services/data. Use `localtest status`, `localtest config NAME`, and `localtest sync-status NAME` to confirm the profile, mirror, and port without exposing credentials. Do not edit the mirror or collect environment files.
- **Windows** hosts the browser, not the Linux CLI or services. Ubuntu/WSL `127.0.0.1:PORT`, Coder `localhost:PORT`, and Windows `localhost:PORT` are different test locations. Probe the app in its runtime first. On Windows, separately verify the browser reaches the forwarded WSL app at its configured address (typically `http://localhost:PORT`). Never use a Coder HTTP response as evidence of Ubuntu or Windows reachability.

## Edit, sync, verify

1. Edit and save in the registered Coder source; no commit is needed. Changes outside that checkout do not sync. Check sync on Ubuntu; source delivery is not proof of hot reload or rebuild completion.
2. In Coder, run `localtest-remote status NAME`, then `localtest-remote run NAME status` and `localtest-remote run NAME journal 80` for runtime state and recent app logs. Run `localtest-remote run NAME health` and `localtest-remote run --timeout 900 NAME test` only if those names are advertised. Custom actions flush sync first, but may still run before a rebuild is ready. On the runtime itself, use `localtest logs NAME` or `localtest run NAME ACTION` as appropriate.
3. Handle registration, start/restart (`localtest start NAME`), stop, configuration, and bridge enable/disable on Ubuntu with the user's approval. From Coder use only advertised named actions; perform a lifecycle change remotely only through a narrowly scoped action explicitly approved for that operation. Do not add a generic shell or run trusted sync code as a workaround for missing authorization.
4. Check exit codes and actual output. Report the profile, host, verified endpoint, and observed sync, readiness, and test results; distinguish skipped or failed checks. If you lack runtime access, give the user exact commands labeled for Ubuntu/WSL and continue independent Coder work.

## Protect local data

- Before any database check or migration, confirm the exact intended **development** database host or socket, port (if applicable), database name, and owning runtime from the project's trusted local configuration without printing credentials. If the target is ambiguous, stop. Coder's database can be different from Ubuntu's even when both configurations say `localhost`.
- Use only project-allowlisted named commands for aggregate, read-only diagnostics (such as schema version or counts) and for explicitly approved project migrations on the confirmed development database. Do not pass through raw SQL, fetch row data or dumps, copy secrets, or run destructive writes, resets, or drops. If no suitable action exists, ask for a narrow runtime-side command rather than expanding access.
- Keep secrets out of arguments and output; both may be recorded in Coder. Do not replay an action with an unknown outcome after a timeout or disconnect. Look up `localtest-remote result JOB_ID` if available and reconcile runtime state before considering another run. Do not queue offline work unless requested.

Browser sharing is optional and separate from registration, sync, and the command bridge. Use it only when requested, with a trusted workspace and the intended tab; otherwise leave it off.
