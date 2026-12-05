"""Run trials: mount skill revisions, isolate each host, launch, collect, and grade.

Records go to `<run>/records.jsonl` as each trial ends, so an interrupted run keeps
its finished trials. Each trial directory keeps its project and evidence for regrading;
private host state, including any copied login, is removed when the trial ends.
"""
import concurrent.futures
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import threading
import time

from seatrial import __version__, arm_mcp, arms as named, checks, config, report, shims, stub_mcp
from seatrial.ports import Trial, git_environment, validate_evidence
from seatrial.process import launch
from seatrial.workspace import (NONE, arm_files, check_revision, delta, manifest, mount, mount_files, new_run_directory,
                                resolve, retained, skill_tree, tree_hash)

STOP = ('usage_limit', 'auth_error')


def schedule(cases, hosts, arms, n, start=0, arm_hosts=None):
    """Interleave arms so time and load effects reach both arms evenly; trial indexes start..n-1.

    arm_hosts, {arm: [host]}, limits an arm to some hosts: a run over several models keeps
    one arm per model, and each model belongs to one host."""
    jobs = []
    for index in range(start, n):
        for position, case in enumerate(cases):
            for host in hosts:
                if host not in case.hosts:
                    continue
                order = arms if (index + position) % 2 == 0 else list(reversed(arms))
                jobs += [{'case': case, 'host': host, 'arm': arm, 'index': index} for arm in order
                         if arm_hosts is None or host in arm_hosts.get(arm, ())]
    return jobs


def trial_timeout(case, context):
    """The override, else the case value, else the default; never above the cap."""
    return min(context['timeout_override'] or case.timeout or context['timeout'], limits()['max_timeout'])


def defaults():
    """Run defaults from the active configuration."""
    active = config.active()
    return active.defaults if active else dict(config.DEFAULTS)


def limits():
    """Hard caps from the active configuration."""
    active = config.active()
    return active.limits if active else dict(config.LIMITS)


def _project_base(project):
    if not (project / '.git').exists():
        return None
    try:
        return subprocess.run(['git', '-C', str(project), 'rev-parse', 'HEAD'], check=True,
                              capture_output=True, text=True).stdout.strip()
    except subprocess.CalledProcessError:
        return None


def _source_manifest(project, installed):
    found = manifest(project, source=True)
    if installed is None:
        return found
    try:
        inside = installed.resolve().relative_to(project.resolve())
    except ValueError:
        return found
    prefix = str(inside) + os.sep
    return {p: h for p, h in found.items() if not p.startswith(prefix)}


EMPTY_SHA256 = hashlib.sha256(b'').hexdigest()
# Git files that change nothing while empty. Claude Code's Linux sandbox creates them empty
# at start-up, as mount points for its write protection, before the agent runs a command.
NO_OP_WHEN_EMPTY = {'config.worktree', 'objects/info/alternates', 'objects/info/http-alternates'}


def _git_manifest(project):
    """Hash Git metadata, with the index by its entries rather than its bytes.

    `git status` and `git diff` rewrite the index to refresh file stat data, so its bytes
    change on read-only commands. Its entries, with their assume-unchanged and skip-worktree
    flags, change only when the agent stages or hides a change. Files in NO_OP_WHEN_EMPTY
    count only once they hold something."""
    git = project / '.git'
    found = {p: h for p, h in manifest(git).items()
             if p != 'index' and not (Path(p).as_posix() in NO_OP_WHEN_EMPTY and h == EMPTY_SHA256)}
    if (git / 'index').exists():
        staged = subprocess.run(['git', '-C', str(project), 'ls-files', '--stage', '-v'],
                                capture_output=True, env=git_environment(os.environ))
        found['index'] = hashlib.sha256(staged.stdout + staged.stderr).hexdigest()
    return found


def other_skills(case, host, trial, evidence):
    """Skills from the plugin other than the case skill; a sign the wrong skill triggered."""
    if trial.plugin is None:  # No plugin: every skill is already reported as foreign.
        return []
    found = set()
    for single in checks.split_skills(evidence):  # Two reads of one relative path can differ in origin.
        if not single['skills'][0] or host.foreign_skills(trial, single) or host.unknown_skills(trial, single):
            continue
        if not checks.skill_triggered(single, case.skill)[0]:
            found.add(checks.skill_entries(single)[0][1])
    return sorted(found)[:10]


def isolation_findings(host, trial, evidence):
    """Skills from outside the plugin, and commands that name the evaluated project.

    Trials run outside the project, so a command with its path means the agent found
    the cases or graders; a grade from such a trial is not a clean measurement."""
    found = {}
    if trial.plugin is None:  # Nothing was installed: every loaded skill is foreign, except project files.
        project = set(host.project_skills(trial, evidence)) | set(host.missing_skills(trial, evidence))
        foreign, unknown = [s for s in evidence['skills'] if s and s not in project], []
    else:
        foreign, unknown = host.foreign_skills(trial, evidence), host.unknown_skills(trial, evidence)
    if foreign:
        found['foreign_skills'] = sorted(set(foreign))[:10]
    if unknown:
        found['unknown_skills'] = sorted(set(unknown))[:10]
    root = config.current().root
    if root not in Path(trial.directory).resolve().parents:
        path = re.compile(re.escape(str(root)) + r'(?![\w.-])')
        naming = [c for c in evidence['commands'] if path.search(c)]
        if naming:
            found['outside_access'] = [c[:300] for c in naming[:5]]
    return found


def effective_trigger(trigger, no_plugin):
    """NONE trials send the request alone, whatever the case asks for."""
    return 'auto' if no_plugin else trigger


def _exclude_pattern(rel):
    """A .git/info/exclude line that matches exactly one path from the project root."""
    # Git drops trailing spaces from a pattern unless they are escaped.
    return '/' + ''.join('\\' + c if c in '*?[]\\!#' else c for c in rel.rstrip(' ')) + \
        ''.join('\\ ' for _ in range(len(rel) - len(rel.rstrip(' '))))


def place_files(arm, mounted, project):
    """Copy an arm's instruction files into a built trial project at their relative paths.

    The files stay out of `git status` through .git/info/exclude, as an untracked plugin copy
    would not: the fixture's history and status look as the case built them."""
    source, files = mounted
    for rel in files:
        target = project / rel
        if os.path.lexists(target) or any(p.is_file() or p.is_symlink() for p in target.parents
                                          if project in p.parents):  # A linked folder would write elsewhere.
            raise ValueError(f'the case project already has {rel}, which arm {arm} mounts from files')
    for rel in files:
        (project / rel).parent.mkdir(parents=True, exist_ok=True)
        (project / rel).write_bytes((source / rel).read_bytes())
    info = project / '.git' / 'info'
    if files and (project / '.git').is_dir():
        info.mkdir(exist_ok=True)
        with (info / 'exclude').open('a') as handle:
            handle.write(''.join(_exclude_pattern(rel) + '\n' for rel in files))


def build_prompt(host, skill, request, plugin, trigger):
    """The host invocation and the request; NONE and auto trials send the request alone."""
    if plugin is None or trigger == 'auto':
        return request
    return host.invocation(skill) + '\n' + request


# Here, not in shims.py: shims.py is part of the grader hash of every case with `cli`, so a change to
# it would change the identity of those cases.
KEPT_CLI_LOG = 'kept-cli-log'  # In the trial folder, outside the project.


def keep_cli_log(directory, project):
    """Create the `cli` log before the agent starts, with a hard link to it outside the project.

    An agent can delete `.scratch` to tidy up (a Codex trial did), which removed every logged call and
    failed graders that need exit statuses. Deleting the project's name for the file leaves the link,
    and the calls logged until then. A file system without hard links keeps only the project's name."""
    log, kept = project / shims.LOG, directory / KEPT_CLI_LOG / shims.LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    log.touch()
    kept.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(log, kept)
    except OSError:
        pass


def cli_calls(directory, project):
    """The trial's `cli` calls in order: the kept log, then the project's log when the agent removed the
    first one and a later call started a new one."""
    kept_root = directory / KEPT_CLI_LOG
    log, kept = project / shims.LOG, kept_root / shims.LOG
    if not kept.is_file():
        return shims.collect(project)
    try:
        replaced = log.is_file() and not os.path.samefile(log, kept)
    except OSError:
        replaced = False
    return shims.collect(kept_root) + (shims.collect(project) if replaced else [])


def run_trial(job, context):
    case, host, arm = job['case'], context['adapters'][job['host']], job['arm']
    directory = context['work'] / 'trials' / secrets.token_hex(4)  # Neutral, agent-visible path.
    project = directory / case.project
    directory.mkdir(parents=True)
    effort = context['effort'] or case.effort
    timeout = trial_timeout(case, context)
    plugin = context['mounts'][arm]
    request = case.build(project)
    mounted = context['files'].get(arm)
    if mounted:
        place_files(arm, mounted, project)
    trigger = effective_trigger(context['trigger'] or case.trigger, plugin is None)
    prompt = build_prompt(host, case.skill, request, plugin, trigger)
    trial = Trial(directory, project, plugin, prompt, context['arm_models'][arm][host.name],
                  effort, timeout, context['budget_usd'], mcp=case.stubs(),
                  servers=context['servers'][arm], instructions=list(mounted[1]) if mounted else None)
    record = {'case_id': case.id, 'case_version': case.version, 'host': host.name, 'arm': arm,
              'trial_index': job['index'], 'revision': context['revisions'][arm], 'trigger': trigger,
              'cli_version': context['versions'][host.name], 'model': trial.model, 'effort': effort,
              'flags_sha256': host.pin(trial.model, effort), 'trial_dir': str(directory)}
    installed = None
    try:
        installed = host.prepare(trial)
        before = (_source_manifest(project, installed), _git_manifest(project),
                  manifest(installed) if installed else {})
        project_base = _project_base(project)
        started = datetime.datetime.now(datetime.timezone.utc)
        environment = host.environment(trial, os.environ)
        if case.cli:  # After the manifests: the wrappers live outside the project, the log in its scratch folder.
            environment = shims.on_path(environment, shims.install(directory, project, case.cli))
            keep_cli_log(directory, project)
        process = launch(host.command(trial), project, environment, trial.trace, trial.stderr, trial.timeout)
        evidence = stub_mcp.attach(trial, host.collect(trial))
        if case.cli:
            evidence['cli_calls'] = cli_calls(directory, project)
    finally:
        record.update(host.release(trial, context['lock']))
    problems = validate_evidence(evidence)
    if problems:
        raise ValueError(f'{host.name} adapter returned invalid evidence: {problems}')
    evidence.update(project_base=project_base,
                    source_changes=delta(before[0], _source_manifest(project, installed)),
                    git_changes=['.git/' + p for p in delta(before[1], _git_manifest(project))],
                    plugin_changed=bool(installed and delta(before[2], manifest(installed))))
    evidence['git_changed'] = bool(evidence['git_changes'])
    (directory / 'evidence.json').write_text(json.dumps(evidence) + '\n')
    stderr = trial.stderr.read_text(errors='replace')[-4000:] if trial.stderr.exists() else ''
    status = host.classify(process, evidence, stderr)
    record.update(started_at=started.isoformat(timespec='seconds'),
                  wall_s=round(process['ended'] - process['started'], 1), exit=process.get('exit'),
                  stalled_s=process.get('stalled_s', 0.0), status=status, usage=evidence['usage'],
                  cost_usd=evidence['cost_usd'], commands=len(evidence['commands']),
                  delegations=evidence['delegations'], delegation_traces=evidence['delegation_traces'],
                  skills=sorted(set(evidence['skills']))[:20], tool_errors=evidence.get('tool_errors'))
    record.update(isolation_findings(host, trial, evidence))
    if status == 'completed' and trial.plugin is None and record.get('foreign_skills'):
        status = record['status'] = 'contaminated'  # The baseline ran a skill: not a no-skill measurement.
    reported = evidence.get('model')
    if reported:
        record['reported_model'] = reported
        if status == 'completed' and not host.model_matches(trial.model, reported):
            # The host ran another model, so the trial does not measure the arm's model.
            status = record['status'] = 'wrong_model'
            evidence['errors'].append(f'requested model {trial.model}, the host reported {reported}')
    other = other_skills(case, host, trial, evidence)
    if other:
        record['other_skills'] = other
    if process.get('kill_failed'):  # Leaked processes must be visible, never silent.
        record['kill_failed'] = process['kill_failed']
    if status == 'completed':
        report.grade(record, case, project, evidence)
    # Regrading must measure this candidate, not a later edit of the retained files. Kept for every
    # status: a regrade may reclassify a contaminated trial under newer isolation rules.
    (directory / 'retained.json').write_text(json.dumps(
        {'project': retained(project), 'evidence_sha256': file_sha256(directory / 'evidence.json')}) + '\n')
    if status != 'completed':
        record['errors'] = evidence['errors'][-2:] + ([stderr[-500:]] if stderr.strip() else [])
    return record


def execute(cases, hosts, revisions, options, on_record=None, setups=None):
    """Run every scheduled trial and return (meta, records, run directory).

    revisions maps arm keys to revision names, base first, for example {'base': 'main', 'head': 'WORKTREE'}.
    setups maps the same keys to each arm's resolved setup (see `arms`); without it each arm is
    unnamed and its key is its role. on_record(record, finished, scheduled) is called once per finished trial."""
    from seatrial import hosts as registry
    adapters = {name: registry.get(name) for name in hosts}
    versions = {name: adapter.version() for name, adapter in adapters.items()}
    missing = [name for name, version in versions.items() if version is None]
    if missing:
        raise SystemExit(f'host CLI unavailable: {", ".join(missing)}')
    for name in sorted({name for case in cases for name in case.cli}):  # Fail before any trial, not in each.
        try:
            shims.target(name)
        except ValueError as error:
            raise SystemExit(str(error)) from None
    arms = list(revisions)
    roles = ('run',) if len(arms) == 1 else ('base', 'head')
    setups = setups or {arm: {'name': None, 'role': role, 'revision': revision}
                        for (arm, revision), role in zip(revisions.items(), roles)}
    arm_hosts = options.get('arm_hosts')
    run_models = {h: options['models'][h] for h in hosts}
    arm_models = {arm: {h: m for h, m in named.models(setups[arm], run_models).items()
                        if arm_hosts is None or h in arm_hosts[arm]} for arm in arms}
    jobs = schedule(cases, hosts, arms, options['n'], arm_hosts=arm_hosts)
    for arm, revision in revisions.items():
        try:
            check_revision(revision)
            if setups[arm].get('files') is not None:
                listed = arm_files(revision, setups[arm]['files']) if setups[arm]['files'] else []
                clashes = {case.id: named.fixture_conflicts(case, listed) for case in cases}
                clashes = {k: v for k, v in clashes.items() if v}
                if clashes:
                    raise ValueError(f'arm {arm} mounts files that case fixtures also write: ' + '; '.join(
                        f'{case_id}: {", ".join(paths)}' for case_id, paths in clashes.items()))
        except ValueError as error:
            raise SystemExit(str(error)) from None
    try:
        unset = sorted({variable for setup in setups.values() if setup.get('mcp')
                        for server in arm_mcp.read(setup)[0].values() for variable in arm_mcp.references(server)
                        if variable not in os.environ})
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if unset:
        raise SystemExit(f'arm MCP servers read unset variables: {", ".join(unset)}')
    work = new_run_directory()
    mounts, identities, placed, servers = {}, {}, {}, {}
    for position, (arm, revision) in enumerate(revisions.items()):
        setup = setups[arm]
        mounts[arm] = work / f'p{position}' if named.mounts_skills(setup) else None
        if mounts[arm] is not None or revision == NONE:
            identities[arm] = mount(revision, mounts[arm])
        else:  # skills = false: the revision supplies files only.
            identities[arm] = {**resolve(revision), 'skills': False, 'tree': None}
        if setup.get('files') is not None:  # An empty list still loads the host's project instructions.
            try:  # A link that leaves the repository or reaches an input is found only while copying.
                listed, digest = mount_files(revision, setup['files'], work / f'f{position}') if setup['files'] \
                    else ([], 'files:' + tree_hash(work / f'f{position}'))
            except (ValueError, OSError, subprocess.CalledProcessError) as error:
                raise SystemExit(f'arm {arm}: cannot copy its instruction files: {error}') from None
            placed[arm] = (work / f'f{position}', listed)
            identities[arm]['instructions'] = digest
        servers[arm] = []
        if setup.get('mcp'):  # The servers run from their own copy, apart from the mounted skills.
            try:
                attached = arm_mcp.mount(setup, work / f'p{position}-mcp')
            except (ValueError, OSError, subprocess.CalledProcessError) as error:
                raise SystemExit(f'arm {arm}: cannot copy the repository for its MCP servers: {error}') from None
            servers[arm], identities[arm]['mcp'] = attached['servers'], attached['identity']
    skills = sorted({case.skill for case in cases})
    trees = {}
    for arm in arms:
        files = manifest(mounts[arm]) if mounts[arm] is not None else {}  # Hash the mount once per arm.
        trees[arm] = {skill: skill_tree(mounts[arm], skill, files) for skill in skills}
    context = {'work': work, 'adapters': adapters, 'versions': versions, 'mounts': mounts, 'files': placed,
               'servers': servers, 'revisions': identities, 'arm_models': arm_models, 'effort': options['effort'],
               'timeout': options['timeout'] or defaults()['timeout'], 'timeout_override': options['timeout'],
               'budget_usd': options['budget_usd'], 'trigger': options.get('trigger'), 'lock': threading.Lock()}
    cfg = config.current()
    started = {'created_at': work.name, 'seatrial_version': __version__, 'project': context_name(),
               'root': str(cfg.root), 'arms': arms,
               'setups': setups, 'revisions': identities, 'skill_trees': trees, 'hosts': hosts, 'cli_versions': versions,
               'models': run_models, 'effort_override': options['effort'],
               'trigger_override': options.get('trigger'),
               'n': options['n'], 'jobs': options['jobs'], 'max_minutes': options['max_minutes'],
               'max_cost_usd': options['max_cost_usd'], 'budget_usd': options['budget_usd'],
               'scheduled': len(jobs), 'correction': options.get('correction'),
               'looks': options.get('looks')}
    if options.get('invocation'):  # How to repeat the run; the headline builds its next command from it.
        started['invocation'] = options['invocation']
    # Present only when an arm runs a model of its own, so a run without one keeps its summary shape.
    if arm_hosts is not None or any(models != run_models for models in arm_models.values()):
        started['arm_models'] = arm_models
    if arm_hosts is not None:
        started['arm_hosts'] = {arm: list(found) for arm, found in arm_hosts.items()}
    (work / 'run.json').write_text(json.dumps(started, indent=2) + '\n')
    stop, records, lock = threading.Event(), [], threading.Lock()
    deadline = [time.monotonic() + options['max_minutes'] * 60]
    out = work / 'records.jsonl'
    spent, capped = [0.0], threading.Event()

    def worker(job):
        if stop.is_set() or time.monotonic() + trial_timeout(job['case'], context) > deadline[0]:
            return
        # Once reported cost reaches the cap, no trial starts. Before any cost is reported, a cap of 0 skips
        # only the trials of hosts that report cost: a host that reports none spends nothing that is counted.
        cap = options['max_cost_usd']
        if cap is not None and spent[0] >= cap and (spent[0] > 0 or context['adapters'][job['host']].reports_cost):
            capped.set()
            if spent[0] > 0:
                stop.set()
            return
        try:
            record = run_trial(job, context)
        except Exception as error:  # Keep the run and its summary; report the failed trial.
            record = {'case_id': job['case'].id, 'case_version': job['case'].version, 'host': job['host'],
                      'arm': job['arm'], 'trial_index': job['index'], 'status': 'harness_error',
                      'revision': context['revisions'][job['arm']],
                      'trigger': effective_trigger(context['trigger'] or job['case'].trigger,
                                                   context['mounts'][job['arm']] is None),
                      'wall_s': None, 'errors': [f'{type(error).__name__}: {error}'[:500]]}
        except BaseException:  # Ctrl-C or exit: no queued trial may start.
            stop.set()
            raise
        if record['status'] in STOP:
            stop.set()
        with lock:
            if isinstance(record.get('cost_usd'), (int, float)):
                spent[0] += record['cost_usd']
            records.append(record)
            with out.open('a') as handle:
                handle.write(json.dumps(record) + '\n')
            if on_record:
                on_record(record, len(records), submitted[0])

    submitted = [0]

    def run_jobs(batch):
        submitted[0] += len(batch)
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=options['jobs'])
        try:
            futures = [pool.submit(worker, job) for job in batch]  # Ctrl-C here is cancelled like one below.
            for future in futures:
                future.result()
        except BaseException:
            # Stop before joining: queued trials are cancelled, a running one finishes and keeps its record.
            stop.set()
            pool.shutdown(wait=True, cancel_futures=True)
            raise
        pool.shutdown(wait=True)

    def save_looks(progress):  # An interrupted run keeps its stops for regrade.
        (work / 'run.json').write_text(json.dumps({**started, 'sequential': progress}, indent=2) + '\n')

    pilot = options.get('pilot')
    if pilot is not None:
        def paused(found, decide=pilot):  # Time spent deciding, at a prompt, is not trial time.
            began = time.monotonic()
            try:
                return decide(found)
            finally:
                deadline[0] += time.monotonic() - began
        pilot = paused

    looks = options.get('looks')
    sequential, declined = None, []
    if looks:
        sequential = run_sequential(cases, hosts, arms, looks, records, run_jobs, stop,
                                    options.get('correction') or 'none', on_look=save_looks,
                                    pilot=pilot, declined=declined)
    else:
        run_jobs(jobs)
    meta = {**started, 'finished': len(records), 'stopped_early': stop.is_set() or len(records) < submitted[0]}
    if capped.is_set():  # Present only then, so a run without it keeps its summary shape.
        meta['stopped_by'] = 'max_cost_usd'
    if declined:
        meta['pilot_only'] = True  # Only pilot trials ran: they judge nothing.
        if 'declined' in declined:
            meta['pilot_declined'] = True
    if sequential:
        meta['sequential'] = sequential
        meta['scheduled'] = submitted[0]  # The trials the looks asked for; the plan was only a maximum.
    return meta, records, work


def pilot_jobs(batch):
    """The pilot of a first look: trial 0 of each arm, on the first case each host runs."""
    first = {}
    for job in batch:
        first.setdefault(job['host'], job['case'].id)
    return [job for job in batch if job['index'] == 0 and first[job['host']] == job['case'].id]


def run_sequential(cases, hosts, arms, looks, records, run_jobs, stop, correction='none', on_look=None,
                   pilot=None, declined=None):
    """Run trials in batches up to each look; stop each case and host once its verdict is clear.

    A look whose batch did not run in full (budget, deadline, or a stopping error) ends the
    run without judging it; those cases keep stopped_at None. on_look(result) receives the
    result so far after each judged look. With pilot, a callable, the first look starts with
    pilot_jobs(): pilot(records) then returns True to go on or False to stop, and a stop appends
    'declined' to `declined`; a pilot that did not run in full appends 'incomplete'. The pilot's
    trials belong to the first look, so the looks, and the statistics, stay the same."""
    from seatrial import stats
    by_id = {case.id: case for case in cases}
    pending = {(job['case'].id, job['host']) for job in schedule(cases, hosts, arms, looks[0])}
    state = {pair: {'looks': [], 'stopped_at': None, 'stop_reason': None, 'trials_saved': 0} for pair in pending}
    # Under a correction, gate stops as if every assertion of every pair were in the family.
    family = 1 if correction == 'none' else sum(len(by_id[case_id].assertions) for case_id, _ in pending)
    planned = len(schedule(cases, hosts, arms, looks[-1]))

    def result():
        cases_out = {}
        for (case_id, host), entry in state.items():
            cases_out.setdefault(case_id, {})[host] = entry
        saved = sum(entry['trials_saved'] for entry in state.values())
        return {'looks': list(looks), 'rule': 'bonferroni', 'alpha': stats.ALPHA,
                'threshold': stats.look_threshold(looks), 'stop_family': family, 'trials_planned': planned,
                'trials_run': len(records), 'trials_saved': saved,
                'trials_skipped': max(0, planned - len(records) - saved), 'cases': cases_out}

    start = 0
    for index, look in enumerate(looks):
        batch = [job for job in schedule(cases, hosts, arms, look, start) if (job['case'].id, job['host']) in pending]
        before = len(records)
        if index == 0 and pilot is not None:
            first = pilot_jobs(batch)
            run_jobs(first)
            if stop.is_set() or len(records) - before < len(first):
                if declined is not None:
                    declined.append('incomplete')
                break
            if not pilot(list(records)):
                stop.set()
                if declined is not None:
                    declined.append('declined')
                break
            batch = [job for job in batch if not any(job is other for other in first)]
            before = len(records)
        run_jobs(batch)
        if stop.is_set() or len(records) - before < len(batch):
            break
        for case_id, host in sorted(pending):
            case = by_id[case_id]
            summaries = {arm: report.summarize_arm(case, [r for r in records if r['case_id'] == case_id
                                                          and r['host'] == host and r['arm'] == arm])
                         for arm in arms}
            step = stats.sequential_step(case.assertions, case.primary, summaries[arms[0]], summaries[arms[1]],
                                         looks, index, family=family)
            entry = state[(case_id, host)]
            entry['looks'].append({k: step[k] for k in ('n', 'p_values', 'threshold', 'outcome')})
            if step['outcome'] == 'stop':
                entry.update(stopped_at=look, stop_reason=step['reason'], trials_saved=(looks[-1] - look) * len(arms))
                pending.discard((case_id, host))
        if on_look:
            on_look(result())
        start = look
        if not pending:
            break
    return result()


def run_meta(work):
    """The run's metadata: the final summary when the run finished, else what it recorded at start."""
    for name in ('summary.json', 'run.json'):
        if (Path(work) / name).is_file():
            return json.loads((Path(work) / name).read_text())
    return {}


def context_name():
    active = config.active()
    return active.name if active else None


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest() if Path(path).is_file() else None


def retained_changes(directory, project):
    """What changed in a retained trial since grading: project files and the saved evidence."""
    saved = directory / 'retained.json'
    if not saved.exists():
        return ['retained.json is missing']
    data = json.loads(saved.read_text())
    if 'project' not in data:
        return ['retained.json predates evidence digests']
    changed = delta(data['project'], retained(directory / project))
    if data.get('evidence_sha256') != file_sha256(directory / 'evidence.json'):
        changed.append('evidence.json')
    return changed


def _reclassify_contaminated(record, case):
    """Apply the current isolation rules to a NONE trial marked contaminated by older ones.

    Only the provenance of its skill reads is read again, from the retained evidence; the trial
    becomes `completed` (and is graded with every other trial) when no foreign skill is left."""
    from seatrial import hosts
    directory = Path(record['trial_dir'])
    try:
        host = hosts.get(record['host'])
        evidence = json.loads((directory / 'evidence.json').read_text())
    except (KeyError, OSError, ValueError):
        return
    trial = Trial(directory, directory / case.project, None, '', record.get('model') or '', record.get('effort') or '', 0)
    for key in ('foreign_skills', 'unknown_skills', 'outside_access'):
        record.pop(key, None)
    record.update(isolation_findings(host, trial, evidence))
    if not record.get('foreign_skills'):
        reported = record.get('reported_model')
        wrong = bool(reported and record.get('model') and not host.model_matches(record['model'], reported))
        record['status'] = 'wrong_model' if wrong else 'completed'
        record['reclassified_from'] = 'contaminated'


def regrade(work, cases):
    """Grade retained trials again with the current case code; both arms alike."""
    work = Path(work)
    meta = run_meta(work)
    if not meta:
        raise ValueError(f'{work} has neither summary.json nor run.json; it cannot be regraded')
    meta = {k: v for k, v in meta.items() if k not in ('cases', 'cost_usd_total')}
    records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines() if line]
    meta.setdefault('finished', len(records))
    meta.setdefault('stopped_early', len(records) < meta.get('scheduled', len(records)))
    for record in records:
        if record['status'] == 'contaminated' and record['case_id'] in cases:
            _reclassify_contaminated(record, cases[record['case_id']])
        if record['status'] not in ('completed', 'control') or record['case_id'] not in cases:
            continue
        case = cases[record['case_id']]
        directory = Path(record['trial_dir'])
        changed = retained_changes(directory, case.project)
        if changed:  # Invalid, never regraded: the files are no longer the trial's candidate.
            record.update(status='stale', errors=['retained files changed: ' + ', '.join(changed)[:400]])
            for key in ('assertions', 'pass'):
                record.pop(key, None)
            continue
        evidence = json.loads((directory / 'evidence.json').read_text())
        record['status'] = 'completed'
        record['regraded_from_version'] = record.get('regraded_from_version', record['case_version'])
        record['case_version'] = case.version
        report.grade(record, case, directory / case.project, evidence)
    (work / 'records-regraded.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in records))
    meta['regraded'] = True
    return meta, records
