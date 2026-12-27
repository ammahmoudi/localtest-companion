"""Local orchestration. The app user never opens the provider credentials."""
import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time
import uuid

import replica_policy as policy
from replica_policy import Failure


def register(sub):
    for kind, commands in policy.OPERATIONS.items():
        options = commands + (('edit',) if kind == 'env' else ())
        actions = sub.add_parser(kind, help=f'Manage local development {kind}').add_subparsers(dest='operation', required=True)
        for action in options:
            parser = actions.add_parser(action)
            parser.add_argument('name')
            if action != 'edit':
                parser.add_argument('--target')
            if action in ('pull', 'fetch', 'diff'):
                parser.add_argument('--source')
            if action in ('pull', 'fetch'):
                parser.add_argument('--dry-run', action='store_true')
                parser.add_argument('--resume', action='store_true')
            if kind == 'db' and action in ('pull', 'restore'):
                parser.add_argument('--replace', action='store_true')
            if kind == 'db' and action == 'pull':
                parser.add_argument('--mode', choices=['full', 'schema', 'data', 'selective'], default='full')
                parser.add_argument('--table', action='append', default=[])
            if action == 'restore':
                parser.add_argument('--artifact', required=True, help='Backup job ID from db history')
                parser.add_argument('--from-target', help='Approved local database that owns the backup')
            if kind == 'env':
                parser.add_argument('--service')
            if kind == 'storage' and action == 'fetch':
                parser.add_argument('--key', required=True)
            if kind == 'storage' and action == 'pull':
                parser.add_argument('--prefix')
    files = sub.add_parser('files', help='Receive named Coder exports into local storage')
    operations = files.add_subparsers(dest='operation', required=True)
    operations.add_parser('status').add_argument('name')
    pull = operations.add_parser('pull')
    pull.add_argument('name')
    pull.add_argument('alias')
    pull.add_argument('--dry-run', action='store_true')
    for command in ('replicate', 'refresh'):
        parser = sub.add_parser(command, help='Sync source and approved local development resources')
        parser.add_argument('name')
        for flag in ('database', 'env', 'storage', 'dry-run', 'resume'):
            parser.add_argument('--' + flag, action='store_true')
    parser = sub.add_parser('runtime', help='Inspect or operate configured services')
    parser.add_argument('operation', choices=('status', 'plan', 'health', 'deps', 'up', 'restart'))
    parser.add_argument('name')
    parser.add_argument('--service')
    parser.add_argument('--dry-run', action='store_true')
    approve = sub.add_parser('approve', help='Review one pending data request interactively')
    approve.add_argument('name')
    approve.add_argument('job_id')


def approve(name, job_id):
    if not policy.JOB.fullmatch(job_id):
        raise Failure('invalid_job', 'Expected the exact operation ID.')
    # Never authorize over stdin from a broker or reuse a cached sudo decision.
    if not sys.stdin.isatty():
        raise Failure('tty_required', 'Review the operation at the Ubuntu terminal.')
    subprocess.run(['/usr/bin/sudo', '-k', '-u', policy.account(name), '--',
                    str(policy.LIB / 'approve'), name, job_id], check=True)


def invoke(name, operation, **options):
    job = uuid.uuid4().hex
    command = policy.launcher(name, job, {'operation': operation, 'options': options})
    result = None
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, stdin=subprocess.DEVNULL) as process:
        try:
            for line in process.stdout:
                message = json.loads(line)
                if message['type'] == 'progress':
                    print(line, end='', file=sys.stderr, flush=True)
                    if message['stage'] == 'approval_required':
                        if sys.stdin.isatty():
                            approve(name, job)
                        else:
                            print(f'At a trusted Ubuntu terminal: localtest approve {name} {job}', file=sys.stderr)
                elif message['type'] == 'result':
                    result = message
            code = process.wait()
        finally:
            if process.poll() is None:
                process.terminate()
    if not result:
        raise Failure('controller_unavailable', 'Check the data account installation and operation history. Do not replay an unknown outcome.')
    if not result['ok'] or code:
        if 'data' in result:
            print(json.dumps(result['data']), file=sys.stderr)
        raise Failure(result['code'], result.get('message', 'Operation failed validation.'))
    return {'job_id': job, **result['data']}


def edit_override(app, profile, service):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Failure('tty_required', 'Use env edit in a local terminal, never from an agent action.')
    path = Path(profile['env_file'])
    if service:
        path = path.with_name(app.name_ok(service) + '.env')
    if path.is_symlink() or path.resolve().is_relative_to(Path(profile['local_path']).resolve()):
        raise Failure('invalid_override', 'Local overrides must stay outside the source mirror.')
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    subprocess.run([*shlex.split(os.environ.get('VISUAL') or os.environ.get('EDITOR') or 'editor'), str(path)], check=True)
    app.env_values(path)
    return {'valid': True, 'restart_required': True}


def replicate(app, profile, args, runtime):
    name = profile['name']
    grants = policy.public_policy(name)
    scopes = [key for key, selected in [('env', args.env), ('db', args.database), ('storage', args.storage)] if selected]
    configured = grants.get('scopes', [])
    scopes = scopes or [s for s in ('env', 'db', 'storage') if s in configured]
    if not scopes or any(s not in configured for s in scopes):
        raise Failure('missing_policy', 'Configure approved data scopes first. See docs/REPLICATION.md.')
    stages = []
    sequence = uuid.uuid4().hex
    report = {'operation_id': sequence, 'dry_run': args.dry_run, 'scopes': scopes, 'stages': stages}
    journal = app.STATE / name / 'replication' / f'{sequence}.json'

    def record(stage, **fields):
        stages.append({'stage': stage, **fields})
        if not args.dry_run:
            policy.write_json(journal, report)

    def services(action, service=None):
        return runtime.command(profile, app.CONFIG, app.STATE, action, service=service, dry_run=args.dry_run)

    try:
        if not args.dry_run:
            # Cached startup is permitted for development, never for a refresh.
            app.run(['mutagen', 'sync', 'flush', app.sync_name(profile)], timeout=900,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        record('source', action='would_flush' if args.dry_run else 'flushed')
        plan = services('plan')
        record('requirements', details=plan)
        if not plan['ok'] and not args.dry_run:
            raise Failure('requirements', 'Resolve missing tools, submodules, or port conflicts before refresh.')
        record('infrastructure', details=services('up'))
        changed = set()
        affected_env = set()
        for kind in scopes:
            options = {'dry_run': args.dry_run, 'resume': args.resume}
            if kind == 'db':
                options['replace'] = grants.get('replace') is True
            value = invoke(name, kind + '-pull', **options)
            record(kind, details=value)
            if kind == 'env':
                affected_env.update(value.get('changed_services', []))
                if affected_env:
                    changed.add('env')
                if not args.dry_run:
                    record('validation', details=invoke(name, 'env-validate'))
            elif kind == 'storage':
                if not args.dry_run and (value.get('conflicts') or value.get('pending')):
                    raise Failure('storage_conflict', 'Inspect conflicting local objects before restarting services.')
                if value.get('copied') or (args.dry_run and value.get('planned')):
                    changed.add(kind)
            elif not value.get('unchanged'):
                changed.add(kind)
        if 'db' in scopes and grants.get('migrate'):
            if args.dry_run:
                record('migrate', action='would_request_local_approval')
            else:
                migration = invoke(name, 'db-migrate', replace=True)
                record('migrate', details=migration)
                if migration.get('promoted'):
                    changed.add('db')
        for alias, service in plan['services'].items():
            if service['infrastructure']:
                continue
            impacted = changed.intersection(service['depends_on'])
            if impacted == {'env'} and alias not in affected_env and 'app' not in affected_env:
                impacted.clear()
            if service['restart_required'] or impacted or not service['ready']:
                record('restart', service=alias, details=services('restart', alias))
        if args.dry_run:
            record('health', action='would_check_configured_services')
        else:
            if 'db' in scopes:
                record('db-status', details=invoke(name, 'db-status'))
            if 'storage' in scopes:
                record('storage-status', details=invoke(name, 'storage-status'))
            deadline = time.monotonic() + 45
            while True:
                health = services('health')
                if health['ok'] or time.monotonic() >= deadline:
                    break
                time.sleep(1)
            record('health', details=health)
            if not health['ok']:
                raise Failure('not_ready', 'One or more services failed readiness checks.')
        record('complete')
        return report
    except (Failure, OSError, subprocess.SubprocessError, KeyboardInterrupt) as error:
        record('halted', code=getattr(error, 'code', 'interrupted'),
               recovery='Inspect runtime plan and db history. Reconcile any unknown outcome; only resume verified downloads.')
        print(json.dumps(report), file=sys.stderr)
        raise


def dispatch(app, args):
    import replica_runtime
    name = app.name_ok(args.name)
    if args.action == 'approve':
        return approve(name, args.job_id)
    profile = app.load(name)
    if args.action == 'files':
        import replica_files
        return replica_files.command(app, profile, args)
    if args.action == 'runtime':
        return replica_runtime.command(profile, app.CONFIG, app.STATE, args.operation,
                                       service=args.service, dry_run=args.dry_run)
    if args.action in ('replicate', 'refresh'):
        return replicate(app, profile, args, replica_runtime)
    if args.operation == 'edit':
        return edit_override(app, profile, args.service)
    options = {k: v for k, v in vars(args).items() if k in policy.OPTIONS}
    if args.operation in ('rollback', 'migrate'):
        options['replace'] = True
    if options.get('table') and options['mode'] == 'full':
        options['mode'] = 'selective'
    return invoke(name, args.action + '-' + args.operation, **options)
