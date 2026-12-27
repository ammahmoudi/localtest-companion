---
name: localtest-companion
description: Use Localtest Companion for Coder projects mirrored to Ubuntu or Windows WSL 2, service readiness, job recovery, approved PostgreSQL replication, environment validation and MinIO/S3 development assets.
---

# Localtest Companion

## Find the right project and machine

- **Coder** holds the authoritative source and runs `localtest-remote`. Identify the actual registered profile name and source checkout; a workspace name or folder alone is not a registration. Run `localtest-remote status NAME` to check the Ubuntu worker and its advertised actions. If the CLI is not on PATH, check `~/.local/bin/localtest-remote`. An offline worker needs runtime-side attention, not a substitute app in Coder.
- **Ubuntu** (native or inside WSL 2) runs `localtest`, the one-way source mirror, the app, and its local services/data. Use `localtest status`, `localtest config NAME`, and `localtest sync-status NAME` to confirm the profile, mirror, and port without exposing credentials. Do not edit the mirror or collect environment files.
- **Windows** hosts the browser, not the Linux CLI or services. Ubuntu/WSL `127.0.0.1:PORT`, Coder `localhost:PORT`, and Windows `localhost:PORT` are different test locations. Probe the app in its runtime first. On Windows, separately verify the browser reaches the forwarded WSL app at its configured address (typically `http://localhost:PORT`). Never use a Coder HTTP response as evidence of Ubuntu or Windows reachability.

## Discover authority before doing work

Run `localtest-remote capabilities NAME` after `status NAME` in Coder. If offline, missing a grant, or using an older broker, report that condition; never enable a bridge or broaden permissions yourself. Workspace users share access to the enabled actions. Confirm the selected host, project and operation with the user. Source edits must not change grants. Review the [setup and recovery guide](https://github.com/ammahmoudi/localtest-companion/blob/desktop/browser-sharing/docs/REPLICATION.md) for controller installation and mixed-version upgrades.

## Edit, sync, verify

1. Edit and save in the registered Coder source; no commit is needed. Changes outside that checkout do not sync. Check sync on Ubuntu; source delivery is not proof of hot reload or rebuild completion.
2. Use `localtest-remote run --json NAME health` and `localtest-remote run --json --timeout 900 NAME test` only when advertised. Prefer scoped diagnostics over arbitrary journal output. Do not fetch logs known to contain secrets. A flush before tests is not proof of rebuild completion. On Ubuntu, `localtest runtime plan NAME` reports port conflicts, stale processes, missing dependencies and migration hints; `localtest runtime health NAME` reports each configured service separately. Windows TCP reachability does not prove browser behavior.
3. Handle registration, start/restart (`localtest start NAME`), stop, configuration, and bridge enable/disable on Ubuntu with the user's approval. From Coder use only advertised named actions; perform a lifecycle change remotely only through a narrowly scoped action explicitly approved for that operation. Do not add a generic shell or run trusted sync code as a workaround for missing authorization.
4. Check exit codes and actual output. Report the profile, host, verified endpoint, and observed sync, readiness, and test results; distinguish skipped or failed checks. If you lack runtime access, give the user exact commands labeled for Ubuntu/WSL and continue independent Coder work.

## Protect local data

- Before any database check or migration, confirm the exact intended **development** database host or socket, port (if applicable), database name, and owning runtime from the project's trusted local configuration without printing credentials. If the target is ambiguous, stop. Coder's database can be different from Ubuntu's even when both configurations say `localhost`.
- Use only project-allowlisted named commands for aggregate, read-only diagnostics (such as schema version or counts) and for explicitly approved project migrations on the confirmed development database. Do not pass through raw SQL, fetch row data or dumps, copy secrets, or run destructive writes, resets, or drops. If no suitable action exists, ask for a narrow runtime-side command rather than expanding access.
- Keep secrets out of arguments and output; both may be recorded in Coder. Do not replay an action with an unknown outcome after a timeout or disconnect. Look up `localtest-remote result JOB_ID` if available and reconcile runtime state before considering another run. Do not queue offline work unless requested.

## Managed replication and recovery

The CLI is the host/client interface; no MCP server or inbound laptop port is required. Coder sends a named request through the broker, the Ubuntu worker connects outbound over SSH, and only the permitted local handler runs. The bridge can stay up while the app is stopped. Ordinary files sync via Mutagen. For an optional large development export, run only an advertised fixed action such as `localtest-remote run --json NAME fetch-fixture`; never pass arbitrary paths, upload local changes, or read the bytes into chat. Local operators can inspect `localtest files status NAME` and verify a pinned artifact with `localtest files pull NAME ALIAS --dry-run` before requesting transfer. A dry run is a plan, not proof the file arrived.

- Only use **advertised** data capabilities. `localtest-remote run --json NAME db-status`, `db-migration-status`, `env-validate`, and `storage-status` report safe summaries. Never supply arguments to managed actions. Credentials and snapshots remain outside Coder. Environment validation reports key presence, not the validity of private values.
- Request `db-backup`, `db-pull`, `db-migrate`, `env-pull` or `storage-sync` only for an explicitly authorized development operation. Review the expected local destination with the user before requesting any write. The local operator, not the agent, runs `localtest approve NAME JOB_ID` for a pending approval from a trusted Ubuntu terminal. Never type an approval, impersonate the operator, or try to bypass a refusal. Do not touch production, staging, or unspecified endpoints.
- The human can preview approved scopes in Ubuntu with `localtest replicate NAME --dry-run`. Use a separate database first. Local `db history`, `db restore --artifact ID` and `db rollback` are operator recovery tools, not automatic agent retries. If a staged migration fails, halt downstream actions and verify the live target, backup, and migration state. Object conflicts require review; never delete local or remote assets as a fix.
- Capture the job ID and watch `localtest-remote logs JOB_ID --follow`. After a network drop, reattach with `localtest-remote history NAME` and `localtest-remote result JOB_ID --json`; do not resubmit. `cancel JOB_ID` cannot undo committed changes. For an unknown outcome, ask the operator to reconcile the durable local history, service state and actual target. Only verified immutable transfer checkpoints can be resumed. Never repeat an uncertain cutover, migration, or restart.

Browser sharing is optional and separate from registration, sync, and the command bridge. Use it only when requested, with a trusted workspace and the intended tab; otherwise leave it off.
