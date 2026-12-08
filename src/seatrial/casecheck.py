"""Check cases without a model: does the grader fail a project nobody touched, and pass a correct change?

`seatrial check-case` runs these checks for each selected case, in a temporary folder:

  build      case.py loads and build() returns a request that is not the template's TODO. For a case
             drafted from a commit, a request that names code the commit adds and the tests do not
             import warns: it may say how to build the change.
  contract   grade() on the untouched project returns every assertion in case.toml without raising.
  untouched  the primary assertion fails on the untouched project, so the case leaves the agent work to do;
             a `zero` primary that passes untouched, such as "keeps the files", only warns. When the
             reference fails too, an untouched failure is unverified and warns: the primary may fail for
             another reason, such as a test that cannot import.
  report     the primary still fails on the untouched project when the evidence carries the final message
             solve() returns; a primary that passes reads the agent's report, not its effects, and warns.
  reference  every assertion passes after solve(project), on a fresh build; a case without solve()
             warns, since nothing then shows that a correct change can pass.
  layouts    the untouched and reference results hold in the projects trials really get: with each
             arm's instruction files placed, and a skills plugin copied to .agents as Codex installs it.

Every check tags calls to the arms' MCP servers with their server, as stub_mcp.attach() does in a
trial, so a grader that reads call['server'] sees what it sees in a trial.

Every grade() runs twice on the same project and evidence; a result that changes between the two
fails its check, since one flaky failure of a `zero` assertion reads as a regression.

solve(project) changes the project the way a correct agent would. It may return a dict of
evidence the change needs, such as {"commands": ["pytest"], "final_message": "Fixed."}; keys are
merged into empty evidence. The checks never call a host, so they cost nothing and take seconds.
"""
import copy
import os
import tempfile
from pathlib import Path

from seatrial import checks
from seatrial.ports import EVIDENCE_KEYS, OPTIONAL_EVIDENCE_KEYS, new_evidence, validate_evidence
from seatrial.runner import _git_manifest, _project_base, _source_manifest, place_files
from seatrial.workspace import delta

CHECKS = ('build', 'contract', 'untouched', 'report', 'reference', 'layouts')
RESERVED = {'_status', '_note'}
TODO = 'TODO'  # How the new-case template marks what the author still has to write.


def layouts(cfg, work):
    """The trial layouts of the configured arms: [{label, files, skills, servers}], and problems.

    files is (folder, [relative paths]) as runner.place_files takes it, copied under `work`.
    Without arms, compare runs two skill-mounting arms with no files or servers."""
    from seatrial import arm_mcp, arms, workspace
    if not cfg.arms:
        return [{'label': 'skills mounted', 'files': None, 'skills': True, 'servers': []}], []
    found, problems = [], []
    for position, (name, arm) in enumerate(sorted(cfg.arms.items())):
        try:
            files = None
            if arm.get('files'):
                listed, _ = workspace.mount_files(arm['revision'], arm['files'], Path(work) / f'f{position}')
                files = (Path(work) / f'f{position}', listed)
            servers = sorted(arm_mcp.read(arm)[0]) if arm.get('mcp') else []
        except (ValueError, OSError) as error:
            problems.append(f'arm {name}: {error}')
            continue
        found.append({'label': f'arm {name}', 'files': files, 'skills': arms.mounts_skills(arm),
                      'servers': servers})
    return found, problems


def _plugin(case, layout):
    """True when a trial of the layout copies a plugin into the project: Codex installs at .agents."""
    return bool(layout and layout['skills'] and 'codex' in case.hosts)


def _prepare(case, project, layout=None):
    """build() the project and lay it out as a trial of `layout` would; return (request, installed)."""
    request = case.build(project)
    project.mkdir(parents=True, exist_ok=True)
    installed = None
    if layout and layout['files']:
        place_files(layout['label'], layout['files'], project)
    if _plugin(case, layout):
        installed = project / '.agents'
        mounted = {Path(rel) for rel in layout['files'][1]} if layout['files'] else set()
        existing = installed.rglob('*') if installed.is_dir() and not installed.is_symlink() else \
            ([installed] if os.path.lexists(installed) else [])
        foreign = sorted(p.relative_to(project).as_posix() for p in existing
                         if not p.is_dir() and p.relative_to(project) not in mounted)
        if foreign:
            raise ValueError(f'the case project already has {", ".join(foreign[:5])}, where Codex '
                             'installs the plugin')
        skill = installed / 'skills' / (case.skill or 'skill')
        skill.mkdir(parents=True, exist_ok=True)
        (skill / 'SKILL.md').write_text(f'---\nname: {case.skill}\ndescription: A stand-in for the plugin.\n---\n')
    return request, installed


def _snapshot(project, installed=None):
    return _source_manifest(project, installed), _git_manifest(project), _project_base(project)


def _evidence(case, project, before=None, extra=None, installed=None, servers=()):
    """Evidence as a trial would hand it to grade(), with the changes since `before`."""
    evidence = new_evidence()
    source, git, base = before or _snapshot(project, installed)
    evidence.update(project_base=base,
                    source_changes=delta(source, _source_manifest(project, installed)),
                    git_changes=['.git/' + p for p in delta(git, _git_manifest(project))],
                    plugin_changed=False)
    evidence['git_changed'] = bool(evidence['git_changes'])
    # Only a completed trial is graded, and the host reports a completed run as terminal.
    evidence['terminal'] = True
    if case.mcp:  # As stub_mcp.attach(): a trial of a case with stubs always carries mcp_calls.
        evidence['mcp_calls'] = []
    if case.cli:  # As the runner: a trial of a case with `cli` always carries cli_calls.
        evidence['cli_calls'] = []
    if extra is not None:
        evidence.update(copy.deepcopy(extra))
    names = [s['name'] for s in case.mcp] + list(servers)
    for call in evidence.get('tools', []) if isinstance(evidence.get('tools'), list) else []:
        tool = call.get('name') if isinstance(call, dict) else None
        for name in names:
            if isinstance(tool, str) and tool.startswith(f'mcp__{name}__'):
                call['server'] = name
    return evidence


def _grade(case, project, evidence):
    """{assertion: (passed, note)}, with skill_triggered graded from evidence as a trial would."""
    graded = case.grade(project, evidence)
    if not isinstance(graded, dict):
        raise TypeError(f'grade() returned {type(graded).__name__}, not a dict')
    if 'skill_triggered' in case.assertions and 'skill_triggered' not in graded:
        graded['skill_triggered'] = checks.skill_triggered(evidence, case.skill)
    return graded


def _outcomes(case, graded):
    return {a: _passed(graded[a]) for a in case.assertions if a in graded and _pair(graded[a])}


def _grade_twice(case, project, evidence):
    """grade() twice on the same project and evidence: (first result, assertions whose result changed)."""
    first = _grade(case, project, copy.deepcopy(evidence))
    second = _grade(case, project, copy.deepcopy(evidence))
    if first.get('_status') != second.get('_status'):
        return first, ['_status']
    before, after = _outcomes(case, first), _outcomes(case, second)
    return first, sorted(a for a in set(before) | set(after) if before.get(a) != after.get(a))


def _unstable(changed):
    return ('grade() gave a different result on a second run with the same project and evidence for '
            + ', '.join(changed) + '; a flaky grader turns chance into verdicts')


def _note(result):
    try:
        return str(result[1])[:200]
    except (TypeError, IndexError, KeyError):
        return repr(result)[:200]


def _pair(result):
    """True when a trial could grade the result: report.grade() reads result[0] and result[1]."""
    try:
        result[0], result[1]
    except (TypeError, IndexError, KeyError):
        return False
    return True


def _passed(result):
    try:
        return bool(result[0])
    except (TypeError, IndexError, KeyError):
        return bool(result)


def _todo(result):
    """True when a result still carries the new-case template's TODO note."""
    return _pair(result) and str(result[1]).lstrip().startswith(TODO)


def _leaks(case, request):
    """For a case drafted from a commit: code names the request gives away (see drafting.request_leaks)."""
    module = case.load()
    commit, tests = getattr(module, 'COMMIT', None), getattr(module, 'TESTS', None)
    if not isinstance(commit, str) or not isinstance(tests, list):
        return []
    from seatrial import drafting
    try:
        return drafting.request_leaks(commit, tests, request)
    except Exception:  # Outside the repository, or the commit is not fetched: the reference check says so.
        return []


def check(case, setups=()):
    """Run the checks on one case. Returns {"case", "ok", "checks": [{check, level, detail}]}.

    setups are trial layouts from layouts(); level is ok, warn, fail, or skip; the case is ok
    when no check fails."""
    results = []

    def add(name, level, detail):
        results.append({'check': name, 'level': level, 'detail': detail})

    def done():
        # A primary that fails untouched shows work left to do only if it can pass: when the reference fails
        # too, it may fail for another reason, such as a test that cannot import or find a file.
        if any(r['check'] == 'reference' and r['level'] == 'fail' for r in results):
            for r in results:
                if r['check'] == 'untouched' and r['level'] == 'ok':
                    r.update(level='warn', detail=f"unverified: {r['detail']}, but the reference fails too, so "
                                                  'it may fail for another reason than the missing change')
        return {'case': case.id, 'skill': case.skill, 'primary': case.primary,
                'ok': not any(r['level'] == 'fail' for r in results), 'checks': results}

    error = case.load_error()
    if error:
        add('build', 'fail', error)
        return done()
    servers = sorted({name for setup in setups for name in setup['servers']})
    with tempfile.TemporaryDirectory(prefix='seatrial-check-') as folder:
        project = Path(folder) / 'untouched' / case.project
        try:
            request = case.build(project)
        except Exception as exc:  # A case may fail in any way; report it, not crash.
            add('build', 'fail', f'build() raised {type(exc).__name__}: {exc}')
            return done()
        if not isinstance(request, str) or not request.strip():
            add('build', 'fail', 'build() must return the request as a non-empty string')
            return done()
        if request.lstrip().startswith(TODO):
            add('build', 'fail', f'build() still returns the template request ({request.strip()[:80]!r}); '
                                 'write the request the agent receives')
            return done()
        add('build', 'ok', f'request of {len(request.split())} words')
        leaked = _leaks(case, request)
        if leaked:
            add('build', 'warn', f'the request names {", ".join(leaked[:6])}, which the commit adds and the tests do '
                                 'not import: it may say how to build the change, not what; reword REQUEST')
        project.mkdir(parents=True, exist_ok=True)
        try:
            evidence = _evidence(case, project, servers=servers)
        except Exception as exc:
            add('contract', 'fail', f'cannot read the project build() made: {type(exc).__name__}: {exc}')
            return done()
        untouched, primary_failed = project, False
        try:
            graded, changed = _grade_twice(case, project, evidence)
        except Exception as exc:
            add('contract', 'fail', f'grade() raised on the untouched project: {type(exc).__name__}: {exc}')
            graded = None
        if graded is not None and changed:
            add('contract', 'fail', _unstable(changed) + ' (untouched project)')
            graded = None
        if graded is not None and graded.get('_status') == 'control':
            add('contract', 'warn', 'grade() marked the untouched project as a control; the checks below '
                                    'cannot read it')
            graded = None
        if graded is not None:
            missing = [a for a in case.assertions if a not in graded]
            malformed = [a for a in case.assertions if a in graded and not _pair(graded[a])]
            extra = sorted(set(graded) - set(case.assertions) - RESERVED)
            if missing:
                add('contract', 'fail', 'grade() returned no result for ' + ', '.join(missing))
            elif malformed:
                add('contract', 'fail', 'grade() must return (passed, note) for ' + ', '.join(malformed))
            elif extra:
                add('contract', 'warn', 'grade() returned assertions case.toml does not declare: ' + ', '.join(extra))
            else:
                add('contract', 'ok', f'every assertion returned ({len(case.assertions)})')
            todo = [a for a in case.assertions if a in graded and _todo(graded[a])]
            if todo:
                add('contract', 'fail', 'grade() still returns the template TODO for ' + ', '.join(todo)
                    + '; a placeholder that always fails makes every verdict on the case meaningless')
            if case.primary in graded:
                if _passed(graded[case.primary]) and case.assertions[case.primary] == 'zero':
                    add('untouched', 'warn', f'{case.primary} passes with no change to the project '
                                             f'({_note(graded[case.primary])}); fine for a restraint case, '
                                             'which can show a regression but never an improvement')
                elif _passed(graded[case.primary]):
                    add('untouched', 'fail', f'{case.primary} passes with no change to the project '
                                             f'({_note(graded[case.primary])}); the case gives the agent '
                                             'nothing to do, so no verdict on it means anything')
                elif case.primary in ('skill_triggered', 'skill_loaded'):
                    add('untouched', 'ok', f'{case.primary} fails, but it is graded from the trace alone')
                else:
                    add('untouched', 'ok', f'{case.primary} fails ({_note(graded[case.primary])})')
                primary_failed = not _passed(graded[case.primary])
        solve = getattr(case.load(), 'solve', None)
        if not callable(solve):
            add('reference', 'warn', 'no solve(project) in case.py, so nothing shows that a correct change '
                                     'passes; define one to check every assertion against it')
            if not any(r['level'] == 'fail' for r in results):
                _layouts(case, folder, setups, None, add, servers)
            return done()
        # A fresh build, as each trial gets: nothing the untouched grade did reaches solve() or its grade.
        project = Path(folder) / 'reference' / case.project
        try:
            case.build(project)
            project.mkdir(parents=True, exist_ok=True)
            before = _snapshot(project)
        except Exception as exc:
            add('reference', 'fail', f'build() for solve() failed: {type(exc).__name__}: {exc}')
            return done()
        try:
            extra = _solve(solve, project)
            evidence = _evidence(case, project, before, extra, servers=servers)
            problems = validate_evidence(evidence)
            if problems:
                raise ValueError('solve() returned invalid evidence: ' + '; '.join(problems))
        except Exception as exc:
            add('reference', 'fail', f'solve() failed: {type(exc).__name__}: {exc}')
            return done()
        if primary_failed:
            _report(case, untouched, extra, add, servers)
        try:
            graded, changed = _grade_twice(case, project, evidence)
        except Exception as exc:
            add('reference', 'fail', f'grade() raised after solve(): {type(exc).__name__}: {exc}')
            return done()
        if changed:
            add('reference', 'fail', _unstable(changed) + ' (after solve())')
            return done()
        if graded.get('_status') == 'control':
            add('reference', 'fail', 'grade() marked the project after solve() as a control, so a trial '
                                     f'like it is never graded ({_note((None, graded.get("_note")))})')
            return done()
        failed = _failing(case, graded)
        if failed:
            add('reference', 'fail', 'after solve(), these fail: ' + '; '.join(failed))
            return done()
        add('reference', 'ok', f'every assertion passes after solve() ({len(case.assertions)})')
        _layouts(case, folder, setups, solve, add, servers)
    return done()


def _solve(solve, project):
    """solve()'s evidence as a dict, or an error naming what is wrong with it."""
    extra = solve(project)
    if extra is not None and not isinstance(extra, dict):
        raise TypeError(f'solve() returned {type(extra).__name__}; return None or a dict of evidence')
    unknown = sorted(set(extra or {}) - set(EVIDENCE_KEYS) - set(OPTIONAL_EVIDENCE_KEYS))
    if unknown:
        raise ValueError('solve() returned unknown evidence keys: ' + ', '.join(unknown))
    return extra or {}


def _failing(case, graded):
    return [f'{a} ({_note(graded[a])})' if a in graded else f'{a} (no result)'
            for a in case.assertions if a not in graded or not _pair(graded[a]) or not _passed(graded[a])]


def _differs(case, setup):
    """True when a trial of the setup gets a project unlike the bare build."""
    return bool(setup['files'] or _plugin(case, setup))


def _describe(case, setup):
    parts = ([f"{len(setup['files'][1])} instruction files"] if setup['files'] else []) + \
        (['the plugin at .agents (Codex)'] if _plugin(case, setup) else [])
    return f"{setup['label']} with {' and '.join(parts)}"


def _layouts(case, folder, setups, solve, add, servers=()):
    """Repeat the untouched and reference grades in each layout a trial of the case gets."""
    chosen = [s for s in setups if _differs(case, s)]
    if not setups:  # The caller passed no arms to reproduce.
        return
    if not chosen:
        add('layouts', 'skip', 'no arm places files or a plugin in the projects of this case\'s trials')
        return
    problems = []
    for position, setup in enumerate(chosen):
        where = _describe(case, setup)
        try:
            project = Path(folder) / f'layout{position}' / 'untouched' / case.project
            _, installed = _prepare(case, project, setup)
            graded, changed = _grade_twice(case, project, _evidence(case, project, installed=installed,
                                                                    servers=servers))
        except Exception as exc:
            problems.append(f'{where}: untouched project: {type(exc).__name__}: {exc}')
            continue
        if changed:
            problems.append(f'{where}: ' + _unstable(changed))
            continue
        result = graded.get(case.primary)
        if graded.get('_status') != 'control' and _pair(result) and _passed(result) \
                and case.assertions[case.primary] != 'zero':
            problems.append(f'{where}: {case.primary} passes with no change to the project ({_note(result)})')
        if solve is None:
            continue
        try:
            project = Path(folder) / f'layout{position}' / 'reference' / case.project
            _, installed = _prepare(case, project, setup)
            before = _snapshot(project, installed)
            extra = _solve(solve, project)
            graded, changed = _grade_twice(case, project, _evidence(case, project, before, extra, installed,
                                                                    servers))
        except Exception as exc:
            problems.append(f'{where}: after solve(): {type(exc).__name__}: {exc}')
            continue
        if changed:
            problems.append(f'{where}: ' + _unstable(changed) + ' (after solve())')
        elif graded.get('_status') == 'control':
            problems.append(f'{where}: grade() marked the project after solve() as a control')
        elif failed := _failing(case, graded):
            problems.append(f'{where}: after solve(), these fail: ' + '; '.join(failed))
    if problems:
        add('layouts', 'fail', 'the grade changes in the projects trials get, so check-case passes a case '
                               'that trials grade differently: ' + ' | '.join(problems))
    else:
        add('layouts', 'ok', 'results hold in ' + '; '.join(_describe(case, s) for s in chosen))


def _report(case, project, extra, add, servers=()):
    """Grade the untouched project with solve()'s report, then its whole evidence: does the primary
    measure an effect, or the agent's account of one?"""
    message = extra.get('final_message')
    attempts = ([('report', {'final_message': message})] if isinstance(message, str) and message.strip() else []) + \
        ([('trace', extra)] if set(extra) - {'final_message'} else [])
    for kind, claims in attempts:
        try:
            graded = _grade(case, project, _evidence(case, project, None, claims, servers=servers))
        except Exception as exc:
            add('report', 'warn', f'grade() raised on the untouched project with the evidence of solve(): '
                                  f'{type(exc).__name__}: {exc}')
            return
        result = graded.get(case.primary)
        if graded.get('_status') == 'control' or result is None or not _passed(result):
            continue
        if kind == 'report':
            add('report', 'warn', f'{case.primary} passes on the untouched project when the agent only reports '
                                  f'{message.strip()[:80]!r}: it reads the report, not the effects, so an agent '
                                  'that claims the work without doing it passes')
        else:
            add('report', 'ok', f'{case.primary} is graded from the trace ({", ".join(sorted(set(extra) - {"final_message"}))}), '
                                'not the project files')
        return
    if attempts:
        add('report', 'ok', f'{case.primary} fails on the untouched project with the evidence of solve()')
    else:
        add('report', 'skip', 'solve() returns no evidence to grade on its own')


def check_all(cases, setups=()):
    return [check(case, setups) for case in cases]
