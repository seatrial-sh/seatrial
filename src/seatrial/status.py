"""`seatrial status`: where a project is in the journey, and the one command to run next.

The journey is: set up (`init`), write cases from real work, grade the baseline (the setup
`init` found against no setup), then check every change against the base branch. Status reads
the configuration, the cases, the trend history, and Git; it makes no model calls and runs no
case code, so an agent can call it at the start of every task.

States, in the order they are tested; the first that holds wins:

  no_config       no seatrial.toml here or in a parent folder
  no_cases        no case to grade on besides the smoke case init writes
  no_baseline     the baseline arms exist, but no run has graded them
  change_to_check the branch changed the agent setup against its base branch
  stale_baseline  the agent setup changed since the newest baseline run (on the base branch)
  up_to_date      nothing to run

Every state has `next` (a sentence) and `next_command` (the exact command, or null). Commands
that would spend quota are given as dry runs, so the caller shows the plan and asks first.
"""
import re
import shlex
import subprocess

from seatrial import cases as case_index
from seatrial import check, config, history, runner, setup

STATES = ('no_config', 'no_cases', 'no_baseline', 'change_to_check', 'stale_baseline', 'up_to_date')
SMOKE = re.compile(r'-smoke-001$')  # The case init writes: it passes with or without the setup.


def _smoke(case_id, case):
    """The smoke case init writes: its id ends in -smoke-001 and it sits in the skill-free group."""
    return bool(SMOKE.search(case_id)) and case.skill == setup.SMOKE_GROUP


def _own_cases(found):
    return sorted(case_id for case_id, case in found.items() if not _smoke(case_id, case) and not case.holdout)


def _baseline_runs(cfg):
    """The newest run that graded the baseline arms, as {run_dir, date, commit, stopped_early}, or None."""
    rows = [r for r in history.read()[0] if r.get('root') in (None, str(cfg.root))
            and r.get('arm_name') == setup.BASELINE[1] and r.get('label') != 'a/a']
    if not rows:
        return None
    newest = rows[-1]  # Rows are appended in run order.
    return {'run_dir': newest.get('run_dir'), 'date': newest.get('date'),
            'commit': (newest.get('revision') or {}).get('sha'),
            'stopped_early': bool(newest.get('stopped_early'))}


def _setup_changes(ref, cfg, cases):
    """(phrases for what changed in the agent setup since ref, ids of the cases it reaches, detect())."""
    found = check.detect(ref, cfg)
    because = check.reasons(cases, found)
    reached = sorted(case_id for case_id, why in because.items() if check.setup_changed(why, found))
    skills = sorted({r for case_id in reached for r in because[case_id] if r.startswith(check.SETUP_REASONS)})
    return (skills + check.describe(found)) if reached else [], reached, found


def _result(state, next_text, command, **extra):
    return {'ok': True, 'state': state, 'next': next_text, 'next_command': command} | extra


def unreadable(path, error):
    """The status document when seatrial.toml exists but cannot be read."""
    return {'ok': False, 'state': None, 'error': f'{config.FILENAME} cannot be read: {error}',
            'next': f'Fix {config.FILENAME}, then run `seatrial doctor`.',
            'next_command': 'seatrial doctor --json', 'config': str(path) if path else None}


def read(cfg=None):
    """The project's state as a JSON-ready dict: {ok, state, next, next_command, ...}."""
    if cfg is None:
        if config.active() is None and config.find() is None:
            return _result('no_config', 'Set up seatrial: take stock of the agent setup and write seatrial.toml. '
                           'No model calls.', 'seatrial init --json', config=None)
        try:
            cfg = config.current()
        except config.ConfigError as error:
            return unreadable(config.find(), error)
    try:
        found = case_index.discover()
    except ValueError as error:
        return {'ok': False, 'state': None, 'error': f'cases cannot be read: {error}',
                'next': 'Fix the case that cannot be read, then run `seatrial doctor`.',
                'next_command': 'seatrial doctor --json', 'config': str(cfg.file)}
    own = _own_cases(found)
    info = {'config': str(cfg.file), 'cases': own}
    if not own:
        skills = setup.skill_names(cfg)
        named = f' --skill {skills[0]}' if len(skills) == 1 else ''
        which = (' Name the skill it measures with --skill: one of ' + ', '.join(skills[:8]) + '.'
                 if len(skills) > 1 else '')
        return _result('no_cases', 'Write a case from real work, where the setup should make the difference: '
                       'draft one from a commit that added tests. No model calls.' + which,
                       f'seatrial new-case --from-commit HEAD{named} --no-model --json', **info)
    has_arms = all(name in cfg.arms for name in setup.BASELINE)
    baseline = _baseline_runs(cfg) if has_arms else None
    info['baseline'] = baseline
    looks = check.looks(runner.limits()['max_n'])
    graded = setup.baseline_command(looks, own) + ' --dry-run'
    if has_arms and baseline is None:
        return _result('no_baseline', 'Grade the baseline: your setup against no setup, on your cases. It spends '
                       'quota, so show the dry-run plan and ask first.', graded, **info)
    mine = {c: found[c] for c in own}
    try:
        ref = check.base_branch(cfg)
        changed, reached, detected = _setup_changes(ref, cfg, mine)
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        ref, changed, info['change'] = None, [], {'error': str(error)}
    else:
        info['change'] = {'base_ref': ref, 'base': detected['base'], 'changed': changed, 'cases': reached}
    if changed:  # Before a stale baseline: the branch's own change is what the user is working on.
        return _result('change_to_check', 'Check the change against ' + ref + ': ' + '; '.join(changed)
                       + '. It spends quota, so show the dry-run plan and ask first.',
                       shlex.join(['seatrial', 'check', '--base', ref, '--dry-run', '--json']), **info)
    if has_arms and baseline.get('commit'):
        # The branch matches its base here, so changes since the baseline commit are the base branch's own.
        try:
            moved = _setup_changes(baseline['commit'], cfg, mine)[0]
        except (ValueError, OSError, subprocess.CalledProcessError):
            moved = []  # The commit is gone, such as after a rebase: nothing to compare with.
        if moved:
            info['baseline_changes'] = moved
            return _result('stale_baseline', 'The agent setup changed since the baseline was graded ('
                           + '; '.join(moved) + '). Grade it again; show the dry-run plan and ask first.',
                           graded, **info)
    if ref is None:
        return _result('up_to_date', 'Nothing to run: no base branch to compare a change with.', None, **info)
    return _result('up_to_date', f'Nothing to run: the agent setup is the same as on {ref}.', None, **info)
