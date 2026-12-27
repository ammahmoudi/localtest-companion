# Local development data and agent operations (0.2)

Coder owns source. Ubuntu (including WSL 2) owns the runtime, private overrides, and development data. Mutagen still runs one way. The broker carries job IDs, status, and bounded results, **not** PostgreSQL snapshots or media. Browser sharing is unrelated. None of these data operations are enabled by upgrading.

## Upgrade both sides

Use the reviewed `desktop/browser-sharing` branch of https://github.com/ammahmoudi/localtest-companion. Keep the tool outside the registered application checkout. In both tool checkouts, first finish or reconcile any running job. Update only a clean checkout pointing at the intended fork: `git pull --ff-only origin desktop/browser-sharing`. If you installed from a portable bundle, use its `setup/` directory for the Ubuntu commands.

1. **Coder**: for a new installation run `bash scripts/install-broker.sh`. An existing checkout-backed wrapper reads the new `companion/remote.py` directly. For a desktop-bundled broker, back up and replace the unmodified `~/.local/share/localtest-broker/companion/remote.py` with the reviewed release file. Keep any custom launcher. The installer never overwrites a skill: compare `skills/localtest-companion/SKILL.md` with `~/.agents/skills/localtest-companion/SKILL.md`; if uncustomized, run `install -m 0644 skills/localtest-companion/SKILL.md ~/.agents/skills/localtest-companion/SKILL.md`. Open a fresh agent session. Check `localtest-remote capabilities NAME` after updating Ubuntu.
   Only the exact managed names are reserved: `db-status`, `db-backup`, `db-pull`, `db-migrate`, `db-migration-status`, `env-validate`, `env-pull`, `storage-sync`, `storage-status`. Review and rename any colliding legacy actions. Other prefixed diagnostics such as `db-target` continue to work. The existing profile is not rewritten.
2. **Ubuntu or WSL**: `bash companion/install.sh` for a new installation or `bash companion/update.sh` for an existing one. Neither update nor a desktop launch grants data access. If the bridge was intentionally enabled, let active jobs finish, then `localtest bridge enable NAME` to reconnect with the new worker. Restart an app only when ready to reload its runtime or environment. Existing profiles, volumes, and overrides stay in place.
3. **Desktop**: extract the entire portable build into a new directory. Use **Projects → App → Service health**, **Other checks → Runtime plan**, **Jobs → Overview → Capabilities / Recent jobs**, and **History → Job progress**. Older broker/worker versions still handle legacy actions; upgrade both ends for managed operations. Data administration and approval require an interactive Ubuntu terminal, not the desktop command log.

## Set up the data identity once per profile

The data administrator must be separate from untrusted application processes. Use a normal Linux user for the app, no unrestricted passwordless sudo, no privileged Docker socket or equivalent access for untrusted code, and a separate administrative account/terminal. A Docker-group user is root-equivalent; if the development machine cannot enforce this separation, do not place sensitive provider credentials on it. Use only a **trusted** development source, isolated local cluster and encrypted volumes (including WSL's host disk). PostgreSQL restores execute database code: never trust an unknown publisher even for selective or schema-only restores. Do not copy production data or keys.

Prepare root-owned `/root/demo.json` with `sudoedit`, mode 0600. Keep it outside application and tool checkouts. The following is an illustrative **non-secret** policy, not a discovery mechanism. Replace all examples with approved endpoints, database identity and credential reference names. Remove unused sections and grants. Only `development` sources with `read_only: true` and `local` targets are allowed; staging, production and unknown labels are denied. A label cannot establish provenance: have the provider administrator verify the endpoint and issue an actual read-only account. `allow` controls local commands; `remote` is a strictly limited subset. The special `storage-sync` grant means an agent may perform a storage pull. `confirm` can add local approvals for other operations.

```json
{
  "allow": ["db-status", "db-history", "db-pull", "db-backup", "db-restore", "db-rollback", "db-migration-status", "db-migrate", "env-sources", "env-pull", "env-diff", "env-validate", "storage-status", "storage-pull", "storage-fetch", "storage-sync"],
  "remote": ["db-status", "db-backup", "env-validate", "storage-status"],
  "confirm": ["storage-sync"],
  "db": {
    "source": "dev", "target": "scratch", "replace": false, "apply_migrations": false,
    "data_dir": "/srv/local-cluster", "retain": 3,
    "sources": {"dev": {"environment":"development", "read_only":true, "host":"dev-db.example.org", "port":5432, "database":"sanitized", "user":"export_reader", "passfile":"dev.pgpass", "ca":"dev-ca.pem", "trusted_dump":true, "sanitized":true}},
    "targets": {"scratch": {"environment":"local", "host":"127.0.0.1", "port":15432, "database":"demo_scratch", "user":"demo_owner", "passfile":"local.pgpass", "system_identifier":"1234567890123456789", "app_role":"demo_app"}}
  },
  "env": {
    "source":"platform", "target":"runtime",
    "sources":{"platform":{"environment":"development", "read_only":true, "provider":"dokploy", "origin":"https://platform.example.org", "project_id":"project-id", "environment_id":"development-id", "application_id":"api-id", "token":"platform-reader"}},
    "targets":{"runtime":{"environment":"local", "services":{"app":{"API_ORIGIN":{"source":"platform", "urls":{"https://api.dev.example.org":"http://127.0.0.1:8080"}, "required":true}, "LOG_LEVEL":{"source":"platform", "values":["info","debug"]}, "DATABASE_URL":{"local":true,"required":true}}}}}
  },
  "storage": {
    "source":"assets", "target":"media",
    "sources":{"assets":{"environment":"development", "read_only":true, "endpoint":"https://assets.example.org", "region":"auto", "bucket":"dev-assets", "credentials":"reader.json", "prefixes":["uploads/"], "max_object_bytes":104857600}},
    "targets":{"media":{"environment":"local", "endpoint":"http://127.0.0.1:9000", "region":"us-east-1", "bucket":"demo-local", "credentials":"local.json"}}
  }
}
```

From the trusted release root, run `sudo bash scripts/install-data.sh demo "$USER" /root/demo.json`. This creates a locked per-project data account, installs root-managed handlers, and grants the runtime user only a fixed passwordless **remote** handler for that profile. Local administration and approval use normal sudo access. Set up only from reviewed release files in an admin-controlled location, not a writable mirror. After any policy or controller change, repeat installation and reconnect an enabled bridge when idle. Grants are rechecked at dispatch. Never give the application account write access to these files.

Use the printed account as `ACCOUNT` below. Have the administrator install each referenced file with `sudo install -o ACCOUNT -g ACCOUNT -m 0600 /root/approved-file /etc/localtest-data/demo/credentials/REFERENCE`. The directory is root-controlled. Use exact libpq passfile records (`host:port:database:user:password`, with a database wildcard **only on the dedicated local cluster** for admin, staging and rollback databases); PEM certificate files; dedicated read-only Dokploy API key files; and S3 JSON files with `access_key`, `secret_key` and optionally `session_token`. Never put values in the policy, shell arguments, synced code, chat or jobs. Keep backups private and encrypted. Remove grants and rotate credentials if compromised.

### PostgreSQL (including Dokploy or Coder-hosted development databases)

Use a trusted TLS endpoint with hostname verification and a read-only role without write/create, superuser, bypass, or administrative grants. A Dokploy application URL is not the PostgreSQL host. If Coder is not directly reachable, use a separately secured development export rather than opening a production database. Use matching PostgreSQL 14+ server/client majors, install the matching `postgresql-client` package and select `db.bin_dir` when multiple versions are installed. Set `data_dir` to a readable directory on the same filesystem as the local cluster for free-space checks. Use a dedicated loopback PostgreSQL instance and a non-superuser owner with CREATEDB. The administrator must grant that role EXECUTE on `pg_catalog.pg_control_system()` in the maintenance database `postgres`, and verify `SELECT system_identifier FROM pg_control_system()` there before pinning the identifier. Keep application roles separate from database owners. Do not grant the source role any DDL/DML privileges.

**Docker-published PostgreSQL:** keep the client `host` and `port` on the laptop loopback binding. If PostgreSQL sees a different address or port, add an explicit `docker` object inside that local target, for example:

```json
{
  "environment":"local", "host":"127.0.0.1", "port":15432,
  "docker":{"server_address":"172.19.0.3","server_port":5432},
  "database":"demo_scratch","user":"demo_owner","app_role":"demo_app",
  "passfile":"local.pgpass","system_identifier":"1234567890123456789"
}
```

The administrator must verify the container, volume, loopback-only publication and cluster ID independently. From a trusted TCP session **through the published port** to `postgres`, check `SELECT inet_server_addr(), inet_server_port(), system_identifier FROM pg_control_system();` against that inventory. Pin the exact private bridge IP (RFC 1918 or IPv6 ULA) and port, never a hostname, wildcard or subnet. Keep the published endpoint in the passfile. The controller needs matching native client tools, not Docker socket access. Without `docker`, the server must report the loopback endpoint as before.

If Docker changes the address, stop and reverify before updating the administrator policy. Prefer a stable private address. A new mapping uses a separate backup archive, but the same promotion journal so interrupted cutovers remain visible. Backups and data-only schema copies need an additional read-only snapshot session and visibility of the manager's own sessions in `pg_stat_activity`. On upgrade, reinstall the reviewed controller with `scripts/install-data.sh` as above; no change to the Coder broker or application connection string is required. Check `localtest db status demo` before granting transfer permissions.

```bash
localtest db status demo
localtest db pull demo --dry-run
localtest db backup demo
localtest db history demo
localtest db pull demo --target scratch
localtest db pull demo --mode schema --target scratch
localtest db pull demo --mode selective --table public.products --target scratch
localtest db pull demo --mode data --replace
localtest db restore demo --artifact BACKUP_JOB_ID --from-target scratch --target other
localtest db migration-status demo
localtest db migrate demo
localtest db rollback demo
```

These are alternatives, not a script. `other` must first be added to `targets`. Prefer a fresh database. To replace an existing target explicitly use `--replace`; for remote/replicate replacement set `db.replace: true` only after review. Stop writers and close application connections before requesting a cutover. Backups and stage validation precede replacement. The previous database is retained for rollback; review disk usage and clean obsolete disabled databases independently, never automatically delete unknown volumes. Use only dependency-closed selections. Data-only mode reuses an existing approved local schema. SQL migrations are reviewed single statements in `db.migrations`, e.g. `[{"id":"m001","sql":"ALTER TABLE public.products ADD COLUMN local_note text"}]`. They do not execute synced Prisma hooks. Set `apply_migrations` only to include approved migrations in a full refresh. Verify migration status and local app compatibility separately.

Default to a pre-sanitized source. To exclude whole table data use `db.exclude_data`, e.g. `["public.events"]`. Optional local `db.sanitize` rules such as `{"public.accounts":{"delete_where":{"sensitive":true},"set":{"email":null}}}` run on the private staging copy, **not before transfer**. Only permit an unsanitized source with explicit `db.require_sanitized_source: false` and source `allow_private_staging: true` on trusted encrypted storage. If raw records may not leave development, require upstream anonymization and grant access only to that export.

For immutable HTTPS snapshots use a development source with `url`, `sha256`, `size`, `expanded_bytes`, `major`, `extensions` (name→version), `sanitized: true`, `trusted_dump: true`, `read_only: true`, `environment: development`, optional `ca` and `bearer` credential references. Use a trusted `pg_dump -Fc -Z6` archive. `--resume` can reuse verified bytes of the same snapshot. Optional `chunk_sha256` is the ordered list of lowercase SHA-256 digests of consecutive 1 MiB blocks (last may be shorter). With this manifest and HTTP Range support, the controller retains one verified snapshot on private storage and downloads only changed blocks on the next pull. This optimizes transfer, not restore: the full verified archive is still restored into a separate database. Interrupted live dumps must be regenerated; this isn't WAL streaming or general row-level change capture. Never reverse-sync.

### Environment and storage

- `localtest env sources demo`, `env diff demo`, `env pull demo --source platform`, `env validate demo`. `--source` is a configured alias; omit it to combine sources. Start with a complete pull. Add one Dokploy source per selected project/environment/application triple. Alternative `local` provider: `file` is a private credential reference. Alternative `coder` provider: `host`, `port`, `user`, pinned `known_hosts` and `identity` references, and a read-only absolute `export` path on a directly reachable SSH endpoint. Use a forced read-only export account; the controller does not inherit your Coder SSH configuration. Never use a general shell or export secrets to the broker.
- Map only approved public literals or exact HTTPS/HTTP origins to loopback URLs (including storage). Map a differently named input using `from`. Local-only keys are presence checks, not exported. Review `localtest env edit demo [--service api]` locally. For the primary `app`, managed defaults are overridden by the existing `project.env`, then `app.env`. For additional services load `/var/lib/localtest-data/demo/published/SERVICE.env`, then `~/.config/localtest/env/demo/project.env`, then `~/.config/localtest/env/demo/SERVICE.env` using explicit absolute `EnvironmentFile=` or Compose `env_file` paths. Never publish private overrides. Restart only affected services after review.
- Install the optional storage SDK in an administrator-owned environment: `sudo python3 -m venv /usr/local/lib/localtest-data/venv` then `sudo /usr/local/lib/localtest-data/venv/bin/pip install 'boto3[crt]>=1.36,<2'`. Use an existing local bucket and a recent MinIO supporting conditional creates. Grant remote list/read only and local list/read/create only. Use `localtest storage status demo`, `storage pull demo --dry-run`, `storage pull demo --prefix uploads/ --resume`, or lazy per-object `storage fetch demo --key uploads/example.jpg --resume`. No remote writes/deletes. Review conflicts rather than overwriting local modifications. Limit object size to at most 5 GiB. Never put sensitive object identifiers into agent arguments.

## Existing bridge and on-demand files

No MCP server or inbound port is required. The Coder agent runs the broker CLI; the laptop initiates an outbound SSH connection and runs approved handlers locally. The bridge stays separate from the app, automatic source sync, and browser sharing. To enable it **only with the owner's permission**, run `localtest bridge enable demo` on Ubuntu. Disable with `localtest bridge disable demo`. Configure explicit app actions; for example, on Ubuntu:

```sh
localtest action demo health --command 'exec "$HOME/.local/bin/localtest" runtime health demo'
localtest action demo restart --command 'exec "$HOME/.local/bin/localtest" runtime restart demo --service api'
```

For optional files outside the normal source mirror, use the app user's registered SSH/SFTP workspace, **not** database or storage credentials. This is for public development artifacts only. Keep the approved file and its size and SHA-256 under `~/.config/localtest/files/demo.json` on Ubuntu, not inside synced code. For example, a file with exactly the three bytes `abc`:

```json
{"environment":"development","read_only":true,"target":"local","workspace":"dev","host":"dev.coder","files":{"fixture":{"path":"/home/coder/exports/sample.bin","size":3,"sha256":"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"}}}
```

The workspace and host must match the registration. Require a verified SSH host key, an SFTP-capable endpoint and `prlimit` from util-linux. When a Coder proxy sets `UserKnownHostsFile /dev/null`, place a verified OpenSSH known-hosts entry for the alias in `~/.config/localtest/files/demo.known_hosts`. Compare its fingerprint with the trusted workspace before installing or rotating it. This file affects only artifact delivery; strict verification stays enabled. Use a simple absolute export path with no spaces or hidden components.

`localtest files status demo` lists the approved aliases and local verification status. `localtest files pull demo fixture --dry-run` previews; omit `--dry-run` to fetch. Incomplete files resume with bounded connection retries, and only a size- and digest-verified file is published to `~/.local/state/localtest/demo/files/fixture`. No uploads, deletes, or overwriting local edits. Use a new alias for a changed artifact.

To let Coder request **only that file**, the laptop owner can register `localtest action demo fetch-fixture --command 'exec "$HOME/.local/bin/localtest" files pull demo fixture'`, then reconnect the bridge. From Coder check `localtest-remote capabilities demo` and use `localtest-remote run --json demo fetch-fixture`. This ordinary named runtime action has the same trust boundary as application code. It does not expose a general filesystem capability or run under the data account. Never grant a generic shell, arbitrary file reader or file uploader.

## Services and refresh

Existing profiles default to the app unit and URL. For multi-service projects, create `~/.config/localtest/services/demo.json` outside the mirror:

```json
{"services":{
  "frontend":{"unit":"localtest-demo.service","url":"http://127.0.0.1:3000/","tools":["pnpm"],"cwd":"apps/web","depends_on":["env"]},
  "api":{"unit":"demo-api.service","url":"http://127.0.0.1:8080/health","migrations":"prisma/migrations","submodules":["vendor/shared"]},
  "worker":{"unit":"demo-worker.service","heartbeat":"worker.beat","max_age":60},
  "db":{"compose":{"file":"/srv/demo/compose.yaml","project":"demo","service":"db","container_port":5432},"port":15432,"infrastructure":true}
}}
```

Use one manager per named service; add separate storage and MCP probes as appropriate. Systemd listener attribution needs `ss` (iproute2) and cgroup v2. `discover: true` permits a single unambiguous alternative bound port. Worker heartbeats live under `~/.local/state/localtest/NAME/`. Compose must use a reviewed stack file outside the mirror and local Docker; app recreation requires persistent volumes. Pre-pull/build images yourself. `localtest runtime plan demo`, `runtime health demo`, `runtime up demo`, `runtime restart demo --service api` inspect requirements, probe readiness, start configured infrastructure, or restart one service. Time-based dependency, rebuild, and migration signals are review hints, not permission to run scripts. Initialize submodules in Coder; Mutagen transfers their working files, not Git metadata. WSL and Windows TCP results are separate; verify the user-facing URL in Windows too.

Run `localtest replicate demo --dry-run` before changing anything. Select scopes with `--env`, `--database`, `--storage`, or omit to use configured scopes. `localtest refresh demo --resume` repeats source flush, preflight, local infrastructure startup, approved transfers, optional migrations, affected restarts, and health. It stops on errors. Review `~/.local/state/localtest/NAME/replication/` for the last completed stage. This is not a distributed transaction: previously completed scopes persist when a later stage fails. Never run refresh blindly after an unknown outcome.

## Operator approval and disconnect recovery

Use `localtest-remote capabilities demo` in Coder, then only enabled actions such as `localtest-remote run --json demo db-status`. For health, tests and a reviewed restart, register narrowly scoped local actions as in the main README; `localtest runtime health demo` can be a health action. Never forward user-supplied SQL, paths, shell, credentials or arbitrary arguments to managed handlers. Add `db-pull`, `db-migrate`, `env-pull`, or `storage-sync` to `remote` only when reviewed locally. Reconnect after changing grants. Denying a grant in policy takes precedence over stale capability advertisements.

For database pull, restore, rollback, migration, or a separately gated action, review the exact request and type the project name **on the laptop**. During a remote job use `localtest approve demo JOB_ID` within five minutes. Confirm the job ID, aliases, policy revision, intended replacement and backup first. Decline unexpected requests. Jobs cannot approve themselves. Only a trusted administrator should be able to run the approval entry point. Do not use a shared terminal or automatic approval.

From Coder use `localtest-remote history demo`, `logs JOB_ID --follow`, `result JOB_ID --json` and `cancel JOB_ID`. Reattach to the job instead of submitting another. The bridge reconnects with backoff; cancellation cannot undo committed work. After a lost connection, policy change, timeout or failed migration, reconcile job history, `db history`, `db status`, `db migration-status`, storage status, and `runtime health` before further writes. For a failed cutover, inspect the live and retained databases with the local administrator; rollback or restore only a verified backup into an approved target. Resume only eligible immutable downloads. Never automatically repeat an uncertain mutation.
