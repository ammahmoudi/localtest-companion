"""Protocol shared by the runtime CLI and the separately installed data account."""
import argparse
import fcntl
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import time

LIB = Path('/usr/local/lib/localtest-data')
ETC = Path('/etc/localtest-data')
VAR = Path('/var/lib/localtest-data')
OPERATIONS = {
    'db': ('status', 'pull', 'backup', 'restore', 'rollback', 'migrate', 'migration-status', 'history'),
    'env': ('sources', 'pull', 'diff', 'validate'),
    'storage': ('status', 'pull', 'fetch'),
}
REMOTE = {'db-status', 'db-backup', 'db-pull', 'db-migrate', 'db-migration-status',
          'env-validate', 'env-pull', 'storage-sync', 'storage-status'}
OPTIONS = dict(source=None, target=None, mode='full', table=[], artifact=None, from_target=None,
               replace=False, resume=False, dry_run=False, service=None, prefix=None, key=None)
NAME = re.compile(r'[a-z][a-z0-9-]{0,39}')
JOB = re.compile(r'[a-f0-9]{32}')


class Failure(ValueError):
    def __init__(self, code, message, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as temp:
        try:
            json.dump(payload, temp, allow_nan=False, sort_keys=True)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(temp.name, path)
            fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except FileNotFoundError:
        return default


def account(name):
    if not NAME.fullmatch(name):
        raise Failure('invalid_profile', 'Invalid local project name.')
    return 'lt-' + hashlib.sha256(name.encode()).hexdigest()[:20]


def public_policy(name):
    account(name)
    path = ETC / name / 'grants.json'
    try:
        info = path.lstat()
        if info.st_uid or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            return {}
        return read_json(path, {})
    except (OSError, ValueError):
        return {}


def managed_actions(project):
    return sorted(REMOTE.intersection(public_policy(project).get('remote', [])))


def key_hints(project):
    # Presence only, never values. These untrusted hints cannot affect grants.
    import localtest
    folder = localtest.CONFIG / 'env' / project
    hints = {}
    for path in folder.glob('*.env'):
        if not path.is_symlink() and path.is_file() and NAME.fullmatch(path.stem):
            hints[path.stem] = sorted(k for k, v in localtest.env_values(path).items() if v)
    return hints


def launcher(name, job, request):
    if not JOB.fullmatch(job):
        raise Failure('invalid_job', 'Invalid job identifier.')
    if request['operation'].startswith('env-'):
        request['keys'] = key_hints(name)
    remote = request.get('remote') is True
    sudo = ['/usr/bin/sudo', '-n'] if remote else ['/usr/bin/sudo']
    return [*sudo, '-u', account(name), '--', str(LIB / ('run' if remote else 'local')),
            name, job, json.dumps(request, separators=(',', ':'))]


def managed_argv(project, action, job_id):
    if action not in managed_actions(project):
        raise Failure('not_allowed', 'Managed operation not enabled.')
    return launcher(project, job_id, {'operation': action, 'remote': True})


def emit(**fields):
    print(json.dumps(fields, allow_nan=False, separators=(',', ':')), flush=True)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Context:
    def __init__(self, name, job, request):
        account(name)
        if not JOB.fullmatch(job):
            raise Failure('invalid_job', 'Invalid job identifier.')
        self.name, self.operation_id = name, job
        self.state = VAR / name / 'state'
        self.publish = VAR / name / 'published'
        self.settings = ETC / name / 'policy.json'
        with self.settings.open() as file:
            self.config = json.load(file)
            self.policy_stat = os.fstat(file.fileno())
        self.revision = digest(self.config)
        self.remote = request.get('remote') is True
        self.operation = request['operation']
        self.hints = request.get('keys', {})
        self.deadline = time.monotonic() + min(int(self.config.get('timeout', 1800)), 14400)
        self.approved_until = None
        self.job = self.state / 'jobs' / f'{job}.json'
        self.decision = self.state / 'decisions' / f'{job}.json'
        self.kind, _, self.action = self.operation.partition('-')
        if self.operation == 'storage-sync':
            self.action = 'pull'
        if self.action not in OPERATIONS.get(self.kind, ()):
            raise Failure('unknown_operation', 'Unknown data operation.')
        if self.remote:
            if self.operation not in REMOTE or self.operation not in self.config.get('remote', []):
                raise Failure('not_allowed', 'This operation is not enabled for Coder.')
            opts = {'resume': True, 'replace': self.kind == 'db' and
                    (self.action == 'migrate' or (self.action == 'pull' and self.config['db'].get('replace') is True))}
        else:
            opts = request.get('options', {})
        if self.operation not in self.config.get('allow', []) or set(opts) - OPTIONS.keys():
            raise Failure('not_allowed', 'Operation or options not allowed by local policy.')
        self.args = argparse.Namespace(**(OPTIONS | opts))
        for key in ('replace', 'dry_run', 'resume'):
            if type(getattr(self.args, key)) is not bool:
                raise Failure('invalid_options', 'Expected a boolean option.')
        if self.args.dry_run and self.action not in ('pull', 'fetch'):
            raise Failure('invalid_options', 'Only transfers support a dry run.')
        self.plan = dict(project=name, job_id=job, operation=self.operation, remote=self.remote,
                         revision=self.revision, options=vars(self.args))
        self.requires_approval = (self.action in ('migrate', 'restore', 'rollback') or
                                  (self.kind == 'db' and self.action == 'pull') or
                                  self.operation in self.config.get('confirm', [])) and not self.args.dry_run

    def local_keys(self, service):
        return set(self.hints.get('project', ())) | set(self.hints.get(service, ()))

    def check(self):
        if time.monotonic() >= self.deadline:
            raise Failure('timeout', 'Operation deadline exceeded.')
        if self.approved_until and time.time() >= self.approved_until:
            raise Failure('approval_expired', 'Local approval expired; review the target before retrying.')
        current = self.settings.stat()
        if (not os.path.samestat(current, self.policy_stat)
                or current.st_ctime_ns != self.policy_stat.st_ctime_ns):
            raise Failure('policy_changed', 'Policy changed. Review the current state before retrying.')

    def progress(self, stage, **fields):
        self.check()
        emit(type='progress', stage=stage, job_id=self.operation_id, **fields)

    def secret(self, reference):
        if not isinstance(reference, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', reference):
            raise Failure('invalid_reference', 'Invalid credential reference.')
        path = ETC / self.name / 'credentials' / reference
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Failure('insecure_credential', 'Expected a private credential owned by the data account.')
        return path

    def _endpoint(self, kind, role, alias):
        section = self.config[kind]
        key = section.get(role) if alias is None else alias
        if not isinstance(key, str) or not NAME.fullmatch(key):
            raise Failure('unknown_endpoint', 'An approved endpoint alias is required.')
        entry = section.get(role + 's', {}).get(key)
        expected = 'development' if role == 'source' else 'local'
        if not entry or entry.get('environment') != expected:
            raise Failure('endpoint_denied', f'Only allowlisted {expected} endpoints are permitted.')
        if role == 'source' and entry.get('read_only') is not True:
            raise Failure('read_only_required', 'Configure a read-only development source.')
        return dict(entry, alias=key)

    def source(self, kind, alias=None):
        return self._endpoint(kind, 'source', alias)

    def target(self, kind, alias=None):
        return self._endpoint(kind, 'target', alias)

    def record(self, status, **fields):
        write_json(self.job, {**self.plan, 'status': status, 'time': time.time(), **fields})

    def authorize(self):
        if not self.requires_approval:
            return
        self.decision.unlink(missing_ok=True)
        expires = time.time() + 300
        self.record('awaiting_approval', expires=expires)
        self.progress('approval_required')
        while time.time() < expires:
            self.check()
            reply = read_json(self.decision, None)
            if reply is not None:
                self.decision.unlink()
                if reply.get('plan') != digest(self.plan) or not reply.get('approved'):
                    raise Failure('denied', 'Approval denied or not for this exact plan.')
                self.approved_until = reply['expires']
                self.check()
                return
            time.sleep(.25)
        raise Failure('approval_timeout', 'No local approval received within five minutes.')

    def run(self):
        with (self.state / 'operation.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Failure('busy', 'A data operation is already active for this project.') from None
            previous = read_json(self.job, None)
            if previous:
                if previous.get('status') == 'done' and all(previous.get(k) == v for k, v in self.plan.items()):
                    return previous['result']
                raise Failure('needs_attention', 'Operation already exists. Review its history; it was not replayed.')
            if self.args.dry_run:
                self.check()
                return importlib.import_module('replica_' + self.kind).command(self, self.action, self.args)
            try:
                self.authorize()
                self.check()
                self.record('running', approved_until=self.approved_until)
                if self.action == 'history':
                    result = {'operations': history(self.name, 'db-')}
                else:
                    adapter = importlib.import_module('replica_' + self.kind)
                    result = adapter.command(self, self.action, self.args)
                self.record('done', result=result, approved_until=self.approved_until)
                return result
            except (Exception, KeyboardInterrupt) as error:
                self.record('needs_attention', code=getattr(error, 'code', 'operation_failed'),
                            approved_until=self.approved_until)
                raise


def history(name, prefix=''):
    account(name)
    jobs = []
    for path in (VAR / name / 'state/jobs').glob('*.json'):
        row = read_json(path, {})
        if row.get('operation', '').startswith(prefix) and row['operation'] != 'db-history':
            jobs.append({k: row[k] for k in ('job_id', 'operation', 'time', 'status', 'code', 'remote') if k in row})
    return sorted(jobs, key=lambda x: x['time'], reverse=True)[:100]


def approve(name, job):
    # Only the separate password-prompting sudo entry point calls this function.
    account(name)
    if not JOB.fullmatch(job) or not sys.stdin.isatty():
        raise Failure('tty_required', 'Review and approve from an interactive Ubuntu terminal.')
    state = VAR / name / 'state'
    record = read_json(state / 'jobs' / f'{job}.json', {})
    if record.get('status') != 'awaiting_approval' or time.time() >= record.get('expires', 0):
        raise Failure('not_pending', 'No live request awaiting approval.')
    policy = read_json(ETC / name / 'policy.json', {})
    if record['revision'] != digest(policy):
        raise Failure('policy_changed', 'The policy has changed. Request a new operation.')
    plan = {key: record[key] for key in ('project', 'job_id', 'operation', 'remote', 'revision', 'options')}
    scope = policy[plan['operation'].split('-')[0]]
    endpoints = {key: plan['options'].get(key) or scope.get(key) for key in ('source', 'target')}
    print(json.dumps({'plan': plan, 'endpoints': endpoints}, indent=2))
    verdict = input(f'Type {name} to authorize this one operation, or press Enter to deny: ') == name
    write_json(state / 'decisions' / f'{job}.json', {'plan': digest(plan), 'approved': verdict,
                                                     'expires': time.time() + min(1800, int(policy.get('timeout', 1800)))})
    print('Approved.' if verdict else 'Denied.')


def main(mode, argv):
    def stop(signum, frame):
        raise Failure('cancelled', 'Operation interrupted. Reconcile state before retrying.')
    signal.signal(signal.SIGTERM, stop)
    os.umask(0o077)
    try:
        if mode == 'approve':
            approve(*argv)
            return 0
        name, job, payload = argv
        request = json.loads(payload)
        # The passwordless entry point must never honor a caller's claim to be local.
        request['remote'] = mode == 'run'
        ctx = Context(name, job, request)
        data = ctx.run()
        ok = data.get('valid') is not False and data.get('ok') is not False
        emit(type='result', ok=ok, code='ok' if ok else 'validation_failed', data=data)
        return 0 if ok else 1
    except Failure as error:
        emit(type='result', ok=False, code=error.code, message=str(error), retryable=error.retryable)
    except (Exception, KeyboardInterrupt):
        # Never pass provider exceptions, tracebacks, or subprocess diagnostics to the broker.
        emit(type='result', ok=False, code='operation_failed',
             message='Check the local policy, credential permissions, installed tools and operation history.')
    return 1
