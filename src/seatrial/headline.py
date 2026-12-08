"""The plain-language headline that opens every report: what happened, how sure it is, what to do.

Three lines, read from the verdicts and interpretations already in a summary; nothing here changes
a verdict. The tables and per-case readings stay underneath for anyone who wants the statistics.
"""
import re
import shlex

from seatrial import report, stats

GRADED = ('regressed', 'improved', 'inconclusive', 'non-inferior')
SMALL_RUN = stats.SMALL_RUN
# At most this many assertion drops are named in the first line; the rest are counted.
MAX_DROPS = 3


# Flags a rerun keeps from the command that made the run, so it measures the same thing again.
KEPT_FLAGS = ('--model', '--base-model', '--head-model', '--effort', '--trigger', '--timeout', '--correction')
SAME = object()  # rerun(): keep the run's trial count.


def _join_command(parts):
    return shlex.join(parts)


def _arm_value(summary, key):
    """What --base, --head, or --rev took for an arm: its name from seatrial.toml, else its revision."""
    setup = (summary.get('setups') or {}).get(key) or {}
    revision = (summary.get('revisions') or {}).get(key)
    if isinstance(revision, dict):  # Older summaries keep {name, tree} per arm.
        revision = revision.get('name')
    return setup.get('name') or setup.get('revision') or revision or key


def _limit():
    from seatrial import runner
    return runner.limits()['max_n']


def _needed(result):
    """Trials per side the result's recommendation names (`--n N`), else its trials_needed. A sequential
    run's recommendation sizes a fixed-n rerun, which trials_needed at the per-look threshold does not."""
    meaning = result.get('interpretation') or {}
    named = re.search(r'`--n (\d+)`', meaning.get('recommendation') or '')
    return int(named.group(1)) if named else meaning.get('trials_needed')


def _more(summary, results):
    """Trials per side for a rerun that can settle these results: the most any of them needs, else twice
    this run's n. 0 when that is above the project's max_n, so no command is offered."""
    needed = [found for found in map(_needed, results) if found]
    n = summary.get('n') or 0
    want = max(needed) if needed else n * 2
    want = max(want, n + 1) if n else want
    return want if want and want <= _limit() else 0


def rerun(summary, cases=None, n=SAME):
    """The seatrial command that repeats this run, narrowed to cases and with n trials per side.

    None when n is 0 (more trials than the project allows) or the run cannot be repeated from its summary."""
    if n == 0:
        return None
    more = n is not SAME
    n = summary.get('n') if n is SAME else n
    found = summary.get('invocation') or {}
    if not found and any(not s.get('name') and (s.get('files') or s.get('mcp') or s.get('model'))
                         for s in (summary.get('setups') or {}).values()):
        return None  # An older check, or flags this summary did not record: a bare revision would differ.
    command = found.get('command') or ('compare' if report.arms_pair(summary) else 'run')
    hosts = sorted({host for entry in summary['cases'].values() for host in entry['hosts']})
    if command == 'check':
        parts = ['seatrial', 'check'] + (['--base', found['base_ref']] if found.get('base_ref') else [])
        parts += [t for host in found.get('hosts') or () for t in ('--host', host)]
        return _join_command(parts + (['--n', str(n)] if n else []))
    arms_ = summary.get('arms') or []
    if command == 'compare' and len(arms_) == 2:
        parts = ['seatrial', 'compare', '--base', _arm_value(summary, arms_[0]), '--head', _arm_value(summary, arms_[1])]
    elif command == 'run' and len(arms_) == 1:
        parts = ['seatrial', 'run', '--rev', _arm_value(summary, arms_[0])]
    else:
        return None
    chosen = cases or list(summary['cases'])
    parts += [t for case_id in chosen for t in ('--case', case_id)]
    if chosen and all((summary['cases'].get(c) or {}).get('holdout') for c in chosen):
        parts.append('--holdout')
    parts += [t for host in hosts for t in ('--host', host)]
    parts += list(found.get('flags') or [])
    # More looks shrink a sequential run's per-look threshold, so a rerun for more trials runs fixed-n.
    if found.get('sequential') and not more:
        parts.append('--sequential')
    return _join_command(parts + (['--n', str(n)] if n else []))


def _baseline_command(summary):
    """The dry run that gives a one-arm run a before-and-after verdict on the same cases and hosts: that
    arm as the base; for the working tree, the working tree against no setup (a run of the working tree
    is not what `check` compares); or `check` when the run measured several setups."""
    arms_ = summary.get('arms') or []
    value = _arm_value(summary, arms_[0]) if len(arms_) == 1 else None
    if not value:
        return 'seatrial check --dry-run'
    hosts = sorted({h for e in summary['cases'].values() for h in e['hosts']})
    base = ['--base', 'NONE', '--head', 'WORKTREE'] if value == 'WORKTREE' else ['--base', value]
    parts = ['seatrial', 'compare', *base] + [t for c in summary['cases'] for t in ('--case', c)]
    if summary['cases'] and all(e.get('holdout') for e in summary['cases'].values()):
        parts.append('--holdout')
    parts += [t for h in hosts for t in ('--host', h)]
    parts += list((summary.get('invocation') or {}).get('flags') or [])
    return _join_command(parts + ['--dry-run'])


def _plural(n, word):
    return f'{n} {word}' + ('' if n == 1 else 's')


def _join(words):
    return words[0] if len(words) == 1 else ', '.join(words[:-1]) + ' and ' + words[-1]


def subject(summary):
    """What the head arm changed, as the subject of a sentence, or None when the arms are alike."""
    if report.label(summary) != 'a/b':
        return None
    if not summary.get('revisions'):  # Older or hand-made summaries cannot say what changed.
        return 'Your change'
    if _bare_base(summary):  # The baseline `init` writes: the whole setup against none of it.
        return 'Your agent setup'
    if _none_base(summary):  # --base NONE: the head's skills against no skills, not a change to them.
        head = (summary.get('setups') or {}).get(report.arms_pair(summary)[1]) or {}
        return 'Your skills' if not head.get('files') and not head.get('mcp') else 'Your agent setup'
    parts = [name for name, changed in (('skills', not report.same_skills(summary)),
                                        ('instruction files', report.files_change(summary)),
                                        ('MCP servers', report.mcp_change(summary))) if changed]
    models = report.model_change(summary)
    if models and not parts:
        pairs = {tuple(pair) for pair in models.values()}
        if len(pairs) == 1:
            base, head = next(iter(pairs))
            return f'Switching from {base} to {head}'
        return 'The model change'
    if models:
        parts.append('the model')
    return f'Your change to {_join(parts)}' if parts else 'Your change'


def _none_base(summary):
    """True when the base arm is the NONE revision: no skills and the plain request."""
    from seatrial import arms
    pair = report.arms_pair(summary)
    setups = summary.get('setups') or {}
    revisions = summary.get('revisions') or {}
    if not pair:
        return False
    base = setups.get(pair[0]) or {}
    found = revisions.get(pair[0])
    name = found.get('name') if isinstance(found, dict) else found
    return arms.NONE in (base.get('revision'), name)


def _bare_base(summary):
    """True when the base is a named arm that mounts no skills, files, or MCP servers, such as init's
    `no-setup`, and the head arm mounts some. A bare NONE revision keeps naming what the head changed."""
    from seatrial import arms
    pair = arms.pair(summary)
    setups = summary.get('setups') or {}
    if not pair or not all(key in setups for key in pair):
        return False
    base, head = (setups[key] for key in pair)
    if not base.get('name'):
        return False
    def mounts(setup):
        return arms.mounts_skills(setup) or bool(setup.get('files')) or bool(setup.get('mcp'))
    return not mounts(base) and mounts(head) and (base.get('model') or None) == (head.get('model') or None)


def _results(summary):
    return [(case_id, host, entry, result) for case_id, entry in report.case_order(summary)
            for host, result in entry['hosts'].items()]


def _verdict(result):
    decision = result.get('decision') or {}
    return None if decision.get('reason') else decision.get('verdict')


def _counts(result, side):
    primary = (result.get('interpretation') or {}).get('primary') or {}
    found = primary.get(side)
    return f"{found['passes']}/{found['valid']}" if found else '?'


def _assertion_counts(summary, result, assertion, side):
    """Passes/valid of one assertion in the base or head arm, or '?' when the summary lacks them."""
    pair = report.arms_pair(summary)
    s = (result.get('arms') or {}).get(pair[0 if side == 'base' else 1]) if pair else None
    if not s or assertion not in (s.get('assertion_passes') or {}):
        return '?'
    return f"{s['assertion_passes'][assertion]}/{s['valid']}"


def _hosts(summary):
    return {h for _, h, _, _ in _results(summary)}


def _unit(summary):
    """What one case-host result is called: a case, or a result when several hosts ran each case."""
    return 'result' if len(_hosts(summary)) > 1 else 'case'


def _where(case_id, host, summary):
    hosts = {h for _, h, _, _ in _results(summary)}
    return f'case {case_id} on {host}' if len(hosts) > 1 else f'case {case_id}'


def _names(found, summary):
    """Case names for a list of results, once each, with the host when the run used several."""
    hosts = {h for _, h, _, _ in _results(summary)}
    names = [f'{c} on {h}' if len(hosts) > 1 else c for c, h, *_ in found]
    return list(dict.fromkeys(names))


def _zero_sure(result):
    """The certainty line of a zero-tolerance regression: the rule blocks the change, but one failure does
    not prove the change caused it; with the failing trials and any failures of the rule without the change."""
    context = result.get('zero_tolerance') or {}
    meaning = result.get('interpretation') or {}
    assertion = context.get('assertion') or meaning.get('deciding_assertion')
    if not context:  # An older summary: no counts to quote.
        return (f'Blocked by a rule, not proven: `{assertion}` must never fail, so one failure blocks the change, '
                'but one failure does not show that the change caused it.')
    trials = context['head_failed_trials']
    more = context['head_failures'] - len(trials)  # The arm summary names at most report.MAX_TRIAL_IDS.
    named = (f" (trial{'s' if len(trials) > 1 else ''} {', '.join(trials)}"
             f"{f' and {more} more' if trials and more > 0 else ''})" if trials else '')
    base, valid = context['base_passes'], context['base_valid']
    high = 1 - stats.wilson(base, valid)[0]
    text = (f"Blocked by a rule, not proven: `{assertion}` must never fail, and it failed in "
            f"{context['head_failures']} of {context['head_valid']} head trials{named}. Base passed {base}/{valid}, "
            f'but that does not show base never fails: a failure rate up to {high * 100:.0f}% fits {valid} trials.')
    others = [f"{x['host']} (passed {x['passes']}/{x['valid']})" for x in context['base_failures_elsewhere']]
    if others:
        text += f' Without the change it also failed on {_join(others)}.'
    history = context.get('history') or {}
    if history.get('failures'):
        text += (f" Earlier base trials of this case failed it {history['failures']} of {history['trials']} "
                 'times.')
    if 'flaky_base' in (meaning.get('qualifiers') or []):
        text += ' So the rule looks flaky; the change may not be the cause.'
    return text


def _zero_step(result, case_id):
    """The next step after a zero-tolerance regression: read the failing trials, and when the rule also
    fails without the change, consider fixing the rule before the change."""
    context = result.get('zero_tolerance') or {}
    trials = context.get('head_failed_trials') or []
    more = (context.get('head_failures') or 0) - len(trials)
    which = (f"trial{'s' if len(trials) > 1 else ''} {', '.join(trials)}"
             f"{f' (and {more} more)' if more > 0 else ''} of {case_id}" if trials
             else f'the failing trials of {case_id}')
    flaky = 'flaky_base' in ((result.get('interpretation') or {}).get('qualifiers') or [])
    if flaky:
        return (f'Read {which} first: if the failure has nothing to do with the change, fix the flaky rule '
                f"(or make `{context.get('assertion')}` a `rate`) and compare again; otherwise fix the change.")
    return f'Do not merge it as is: read {which}, fix the change, and compare again.'


def _sure(meaning, alpha):
    evidence = meaning.get('evidence')
    if evidence == 'zero_tolerance':
        return ('Blocked by a rule, not proven: one new failure of a zero-tolerance rule blocks the change, '
                'but does not show that the change caused it.')
    limit = alpha / 5 if evidence == 'strong' else alpha
    word = 'Very likely real' if evidence == 'strong' else 'Likely real'
    return f'{word}: a change this large would happen by chance less than {limit * 100:.2g}% of the time.'


def _noise(result):
    floor = result.get('noise_floor') or {}
    if floor.get('within') and not floor.get('stale'):
        return ' But it is within the noise this case showed when both sides ran the same setup, so it may be chance.'
    return ''


def lines(summary):
    """[what happened, how sure it is, what to do next]."""
    return _plan(summary)[0]


def next_command(summary):
    """The exact seatrial command that carries out the third line, or None when the next step is not a
    seatrial command (keep the change, fix a grader) or needs a limit raised in seatrial.toml."""
    return _plan(summary)[1]


def _plan(summary):
    """([what happened, how sure it is, what to do next], next command or None)."""
    results = _results(summary)
    alpha = report.gate_alpha(summary)
    prefix = 'Partial results (the run stopped early). ' if summary.get('stopped_early') else ''
    if summary.get('stopped_early') and summary.get('stopped_by') == 'max_cost_usd':
        prefix = (f"Partial results (the run stopped when the reported cost reached --max-cost-usd "
                  f"{summary.get('max_cost_usd'):g}). ")
    if not results:
        return [prefix + 'No results: no case ran.', 'There is nothing to measure yet.',
                'Check the selection with `seatrial list`, then run again.'], 'seatrial list'
    if not report.arms_pair(summary) or all(len(r[3]['arms']) < 2 for r in results):
        return _single(summary, results, prefix)
    # An A/A run whose every comparison had a reason, such as too few valid trials, measured no noise.
    if report.label(summary) == 'a/a' and any(_verdict(r[3]) for r in results):
        return _same(summary, results, prefix)
    found, command = _compare(summary, results, prefix, alpha)
    unused = _unused(summary, results)
    if unused:  # Before the certainty: a run that never loaded the setup mostly measures the agent without it.
        found[1] = unused + ' ' + found[1]
    return found, command


def _unused(summary, results):
    """A sentence naming the compared cases whose head arm loaded its skills in under half its trials."""
    pair = report.arms_pair(summary)
    found = [(c, h, r['arms'][pair[1]]) for c, h, _, r in results
             if 'setup_unused' in ((r.get('interpretation') or {}).get('qualifiers') or [])]
    if not found:
        return ''
    loaded = sum(s['skills_loaded']['loaded'] for *_, s in found)
    valid = sum(s['skills_loaded']['trials'] for *_, s in found)
    where = _join(_names(found, summary))
    return (f'The skills loaded in only {loaded} of {valid} head trials ({where}), so this mostly measures the '
            'agent without them; invoke the skill explicitly or check its description.')


def _drops(summary, graded, skip=()):
    """Assertions that fell by two trials' worth or more in a compared case and host without a regression.
    The non-inferiority margin lets such drops through, so the headline names them rather than hide them.

    [(case, host, assertion, 'base passes/valid', 'head passes/valid')], largest drop first."""
    pair = report.arms_pair(summary)
    found = []
    for case_id, host, entry, result in graded:
        if _verdict(result) == 'regressed':
            continue
        base, head = result['arms'][pair[0]], result['arms'][pair[1]]
        nb, nh = base['valid'], head['valid']
        if not nb or not nh:
            continue
        # The margin decide() applied: two of the planned trials, not of the valid ones.
        margin = 2 / (summary.get('n') or min(nb, nh))
        for a in entry.get('assertions') or base['assertion_passes']:
            bp, hp = base['assertion_passes'].get(a), head['assertion_passes'].get(a)
            drop = None if bp is None or hp is None else bp / nb - hp / nh
            if drop is not None and drop >= margin - 1e-9 and (case_id, host, a) not in skip:
                found.append((drop, case_id, host, a, f'{bp}/{nb}', f'{hp}/{nh}'))
    found.sort(key=lambda x: -x[0])
    return [x[1:] for x in found]


def _drop_text(summary, drops):
    """' Still, `a` fell from 3/5 to 1/5 in case x on codex.' for the first drops, and a count of the rest."""
    if not drops:
        return ''
    named = [f'`{a}` fell from {base} to {head} in {_where(c, h, summary)}' for c, h, a, base, head in drops[:MAX_DROPS]]
    more = len(drops) - MAX_DROPS
    rest = f', and {_plural(more, "other assertion")} fell as far' if more > 0 else ''
    return (f' Still, {_join(named)}{rest}: within the two-trial margin, so not a verdict, but not ruled out '
            'either.')


def _beyond(summary):
    """The note for a step that asks for more trials than [limits] max_n allows, else ''."""
    return (f' That needs more than the {_limit()} trials per side `[limits] max_n` allows; raise it in '
            'seatrial.toml first.')


def _compare(summary, results, prefix, alpha):
    """The headline of an A/B run: the worst verdict class leads."""
    graded = [r for r in results if _verdict(r[3]) in GRADED]
    if not graded:
        reasons = sorted({(r[3].get('decision') or {}).get('reason') or 'no decision' for r in results})
        none = 'the case could not' if len(results) == 1 else f'none of the {len(results)} cases could'
        return [prefix + f'No verdict: {none} be compared.',
                f"Why: {'; '.join(reasons)[:200]}.",
                'Fix the causes of the invalid trials (see the table below), then run again.'], rerun(summary)
    who = subject(summary)
    lower = who[0].lower() + who[1:]
    by = {v: [r for r in graded if _verdict(r[3]) == v] for v in GRADED}
    total = len(graded)
    skipped = len(results) - total
    unit = _unit(summary)  # Several hosts: each case and host is one result, so do not call them cases.
    tail = f' {_plural(skipped, unit)} could not be compared.' if skipped else ''
    if by['regressed']:
        case_id, host, entry, result = by['regressed'][0]
        meaning = result.get('interpretation') or {}
        where = _where(case_id, host, summary)
        worse = meaning.get('deciding_assertion')
        zero = meaning.get('evidence') == 'zero_tolerance'
        if zero:
            context = result.get('zero_tolerance') or {}
            before = f" in {context['base_valid']} base trials" if context else ' before'
            what = f"`{worse}` failed in {where}, which it never did{before}"
        elif worse and worse != entry['primary']:  # The regression is on another assertion than the primary.
            what = (f"`{worse}` passed {_assertion_counts(summary, result, worse, 'head')} in {where}, down from "
                    f"{_assertion_counts(summary, result, worse, 'base')}")
        else:
            what = f"{where} passed {_counts(result, 'head')}, down from {_counts(result, 'base')}"
        count = f" ({len(by['regressed'])} of {_plural(total, unit)} got worse)" if total > 1 else ''
        return [prefix + f'{who} made things worse: {what}{count}.' + tail,
                (_zero_sure(result) if zero else _sure(meaning, alpha)) + _noise(result),
                _zero_step(result, case_id) if zero else
                f'Do not merge it as is: read the failing trials of {case_id}, fix the change, and compare again.'], \
            rerun(summary)
    if by['improved']:
        case_id, host, entry, result = by['improved'][0]
        meaning = result.get('interpretation') or {}
        count = (f" ({len(by['improved'])} of {_plural(total, unit)} improved, none significantly worse)"
                 if total > 1 else '')
        open_cases = _names(by['inconclusive'], summary)
        noise = _noise(result)
        step = ('Keep the change only if a rerun with more trials confirms it.' if noise else 'Keep the change.') \
            + (f" Before you rely on it, rerun {_join(open_cases)} with more "
               'trials: a drop there is not ruled out yet.' if open_cases else '')
        if noise:  # Significant, so its trials_needed is below n; within the noise floor, double n.
            command = rerun(summary, n=_more(summary, []))
        elif open_cases:
            command = rerun(summary, cases=[r[0] for r in by['inconclusive']],
                            n=_more(summary, [r[3] for r in by['inconclusive']]))
        else:
            command = None
        return [prefix + f"{who} helped: {_where(case_id, host, summary)} passed {_counts(result, 'head')}, "
                f"up from {_counts(result, 'base')}{count}." + tail + _drop_text(summary, _drops(summary, graded)),
                _sure(meaning, alpha) + noise, step], command
    if by['inconclusive']:
        case_id, host, entry, result = by['inconclusive'][0]
        meaning = result.get('interpretation') or {}
        dropped = meaning.get('deciding_assertion') or entry['primary']
        count = f" ({len(by['inconclusive'])} of {_plural(total, unit)})" if total > 1 else ''
        if meaning.get('evidence') == 'zero_tolerance':  # Failed on both sides: no drop, and more trials do not help.
            # Both counts, so the reader sees which side did better before reading blame into it.
            sides = (f"{_assertion_counts(summary, result, dropped, 'head')} passed with it, "
                     f"{_assertion_counts(summary, result, dropped, 'base')} without")
            return [prefix + f'Cannot call {lower} safe: `{dropped}` failed in {_where(case_id, host, summary)} '
                    f"with and without it ({sides}{'; ' + count[2:-1] if count else ''})." + tail
                    + _drop_text(summary, _drops(summary, graded, skip={(case_id, host, dropped)})),
                    'Settled for now: that assertion is a zero-tolerance rule, and it already failed before the change.',
                    meaning.get('recommendation') or f'Fix `{dropped}` first, then compare again.'], rerun(summary)
        return [prefix + f'Too early to tell whether {lower} hurt: `{dropped}` dropped in '
                f'{_where(case_id, host, summary)}{count}, but the run cannot tell that from chance yet.' + tail
                + _drop_text(summary, _drops(summary, graded, skip={(case_id, host, dropped)})),
                'Not settled: the drop is larger than two trials but not statistically significant.',
                meaning.get('recommendation') or 'Run more trials per side, then compare again.'], \
            rerun(summary, cases=[r[0] for r in by['inconclusive']],
                  n=_more(summary, [r[3] for r in by['inconclusive']]))
    base = sum(int(_counts(r[3], 'base').split('/')[0]) for r in graded if '/' in _counts(r[3], 'base'))
    head = sum(int(_counts(r[3], 'head').split('/')[0]) for r in graded if '/' in _counts(r[3], 'head'))
    trials = [_counts(r[3], side).split('/')[1] for r in graded for side in ('base', 'head')
              if '/' in _counts(r[3], side)]
    held = (f"{_counts(graded[0][3], 'head')} after, {_counts(graded[0][3], 'base')} before" if total == 1 else
            f"{head} passes after, {base} before, across {_plural(total, unit)}") if trials else ''
    detectable = [m['detectable_change'] for *_, r in graded
                  if (m := r.get('interpretation') or {}).get('detectable_change')]
    # A compared case with no detectable change is too small to detect any drop at all.
    blind = [r for *_, r in graded if (m := r.get('interpretation') or {}).get('detectable_change') is None
             and (m.get('primary') or {}).get('difference') is not None]
    if blind:
        sure = ('This run is too small to rule out a drop: at these pass rates and trial counts, even a large '
                'drop could go unseen.')
    elif detectable:
        sure = (f'This rules out a large drop, not a small one: with these trials, a drop smaller than about '
                f'{max(detectable) * 100:.0f} points could go unseen.')
    else:
        sure = 'No assertion dropped by more than two trials, and nothing got significantly worse.'
    better = [r for r in graded if ((r[3].get('interpretation') or {}).get('primary') or {}).get('difference', 0) > 0
              and (r[3].get('interpretation') or {}).get('recommendation')]
    drops = _drops(summary, graded)
    # A drop within the margin is not a verdict, but "nothing got worse" would hide it.
    worse = 'Nothing got significantly worse' if drops else 'Nothing got worse'
    small = blind or (detectable and max(detectable) > SMALL_RUN)
    # A small run guards only against large drops; say so rather than call the change safe.
    if blind:
        step = f'{worse}, but this run is too small to show a drop; run more trials per side before you rely on it.'
    elif small:
        step = f'{worse}, but this run only catches large drops; run more trials per side if a small drop matters.'
    else:
        step = f'Safe to keep: {worse[0].lower()}{worse[1:]}.'
    more = _more(summary, []) if small else 0
    command = rerun(summary, n=more) if small else None
    if small and not more:
        step += _beyond(summary)
    if better:
        advice = better[0][3]['interpretation']['recommendation']
        if advice.startswith('Run '):
            step += f' To show it helps on {better[0][0]}, {advice[0].lower()}{advice[1:]}'
            command = command or rerun(summary, cases=[better[0][0]], n=_more(summary, [better[0][3]]))
        else:  # Such as "A +5-point change needs more than 1000 trials ...".
            step += f' It may help on {better[0][0]}, but showing it is costly: {advice}'
    return [prefix + f'No sign that {lower} hurt' + (f' ({held}).' if held else '.') + tail
            + _drop_text(summary, drops), sure, step], command


def _single(summary, results, prefix):
    """One arm: pass rates, the weakest case, and how to get a before-and-after verdict."""
    passes = valid = hidden = 0
    rows, others = [], {}
    setups = {arm for *_, result in results for arm in result['arms']}
    cases, hosts = list(dict.fromkeys(r[0] for r in results)), _hosts(summary)
    for case_id, host, entry, result in results:
        on = f' on {host}' if len(hosts) > 1 else ''
        for arm, s in result['arms'].items():
            p, v = s['assertion_passes'][entry['primary']], s['valid']
            passes, valid = passes + p, valid + v
            # Trials that passed the main check but failed another; older summaries lack all_pass.
            hidden += max(p - s['all_pass'], 0) if isinstance(s.get('all_pass'), int) else 0
            # Name only checks that failed in trials that passed the main one; older summaries lack
            # hidden_failures, so fall back to every other check that failed.
            failed = (s['hidden_failures'] if isinstance(s.get('hidden_failures'), dict) else
                      {a: 1 for a, count in s['assertion_passes'].items() if a != entry['primary'] and count < v})
            for assertion in failed:
                key = f'`{assertion}`' + (f' in `{case_id}`' if len(cases) > 1 else '') + on
                others[key] = others.get(key) or (entry.get('assertions') or {}).get(assertion) == 'zero'
            where = f'{case_id} {report.arm_label(summary, arm)}' if len(setups) > 1 else case_id
            rows.append((p / v if v else 0, f'{where}{on} ({p}/{v})'))
    if not valid:
        return [prefix + f'No valid trials in {_plural(len(cases), "case")}.',
                'There is nothing to measure: every trial was invalid.',
                'Fix the causes of the invalid trials (see the table below), then run again.'], rerun(summary)
    low, ci = min(rows), stats.wilson(passes, valid)
    weakest = f' Weakest: {low[1]}.' if len(rows) > 1 and low[0] < 1 else ''
    named = [a + (' (zero-tolerance)' if zero else '') for a, zero in others.items()]
    also = (f', but {hidden} of those failed another check: {_join(named)}' if hidden and named else '')
    zero = [a for a, z in others.items() if z]
    sure = (f'{len(setups)} setups ran side by side without a base, so these are pass rates (see each setup in '
            'the table below), not a before-and-after verdict.' if len(setups) > 1 else
            f'One setup only, so this is a pass rate ({ci[0] * 100:.0f}–{ci[1] * 100:.0f}% with 95% confidence), '
            'not a before-and-after verdict.')
    command = _baseline_command(summary)
    first = (f"Read the trials that failed {_join(zero)} first: a zero-tolerance rule must never fail. "
             if zero else '')
    ran = _plural(len(cases), 'case') + (f' ran on {len(hosts)} hosts' if len(hosts) > 1 else ' ran')
    compare = ('To see whether your setup helps on these cases, compare it with no setup'
               if '--base NONE --head WORKTREE' in command else
               'To see whether a change helps, compare it with this baseline')
    return [prefix + f'{ran}: the main check passed {passes} of {valid} trials' + also + '.' + weakest, sure,
            first + f'{compare}: `{command}`.'], command


def _same(summary, results, prefix):
    """An A/A run: both sides ran the same setup, so any verdict is noise."""
    found = [r for r in results if (r[3].get('noise') or {}).get('noisy')]
    noisy = _names(found, summary)
    n = len(results)
    if noisy:
        return [prefix + f"Both sides ran the same setup, and {len(found)} of {n} cases still disagreed: "
                f"{', '.join(noisy)}.",
                ('An A/A run measures noise, so these differences are chance, and they are large enough to fake '
                 'a verdict.'),
                'Do not gate on the noisy cases until they are stable: tighten their graders or fixtures.'], \
            _join_command(['seatrial', 'check-case'] + [t for c, *_ in found for t in ('--case', c)])
    return [prefix + 'Both sides ran the same setup, and ' + ('the case agreed.' if n == 1 else f'all {n} cases agreed.'),
            'An A/A run measures noise; none showed enough to fake a verdict.',
            'These cases are stable enough to gate on. Keep this run as their noise floor.'], None


def small_run(summary):
    """True when a `non-inferior` result of the run carries the underpowered qualifier: no drop was seen, but
    the run was too small to rule out a large one."""
    return any(_verdict(r) == 'non-inferior' and 'underpowered' in ((r.get('interpretation') or {}).get('qualifiers') or [])
               for *_, r in _results(summary))


def as_dict(summary):
    """The headline for JSON output: {result, certainty, next, next_command}."""
    found, command = _plan(summary)
    return dict(zip(('result', 'certainty', 'next'), found)) | {'next_command': command}


def status(summary):
    """The run's outcome as one word, following the same order as the headline.

    One of: empty (no case ran), invalid (no valid trial or no comparison), pass-rate (one arm, or
    several arms without a base), stable or noisy (an A/A run), regressed, improved, inconclusive,
    or non-inferior (the worst verdict of an A/B run, regressed first)."""
    results = _results(summary)
    if not results:
        return 'empty'
    if not report.arms_pair(summary) or all(len(r[3]['arms']) < 2 for r in results):
        valid = sum(s['valid'] for *_, r in results for s in r['arms'].values())
        return 'pass-rate' if valid else 'invalid'
    if report.label(summary) == 'a/a' and any(_verdict(r[3]) for r in results):
        return 'noisy' if any((r[3].get('noise') or {}).get('noisy') for r in results) else 'stable'
    found = {_verdict(r[3]) for r in results}
    return next((v for v in GRADED if v in found), 'invalid')


def pass_rate(summary):
    """(passes, valid) of the primary assertion over every case, host, and arm."""
    passes = valid = 0
    for _, _, entry, result in _results(summary):
        for s in result['arms'].values():
            passes, valid = passes + s['assertion_passes'][entry['primary']], valid + s['valid']
    return passes, valid
