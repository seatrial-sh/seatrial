"""Trial grading, per-arm summaries, comparisons, and the Markdown report."""
from statistics import median
import subprocess

from seatrial import checks, grader, stats
from seatrial.arms import pair as arms_pair
from seatrial.workspace import NONE

# Statuses that are graded. Every other status is invalid and excluded from pass rates.
GRADED = ('completed',)


def grade(record, case, project, evidence):
    """Grade one trial. A grader exception fails every assertion; a grader past its time limit makes the trial
    `grader_timeout`. Neither stops the run."""
    record['grader_sha256'] = case.identity()['grader_sha256']
    record['final_words'] = len((evidence.get('final_message') or '').split())
    for key in ('lines_added', 'lines_removed', 'line_counts_error', 'note', 'assertions', 'pass', 'errors'):
        record.pop(key, None)
    try:
        record.update(checks.line_counts(project, evidence.get('project_base') or 'HEAD'))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        record['line_counts_error'] = f'{type(error).__name__}: {error}'[:300]
    try:
        graded = grader.run(case, project, evidence)
    except TimeoutError as error:  # The grader, not the agent, failed: the trial is invalid, not failed.
        record['status'] = 'grader_timeout'
        record['errors'] = [str(error)]
        return record
    except Exception as error:  # The agent can delete or rewrite any file a grader reads.
        detail = str(error) if isinstance(error, grader.GraderError) else f'{type(error).__name__}: {error}'
        graded = {a: (False, f'grader error: {detail}'[:300])
                  for a in case.assertions if a != 'skill_triggered'}  # The trace still grades it.
    if 'skill_triggered' in case.assertions and 'skill_triggered' not in graded:
        graded['skill_triggered'] = checks.skill_triggered(evidence, case.skill)
    if graded.get('_status') == 'control':
        record['status'] = 'control'
        record['note'] = graded.get('_note')
        return record
    missing = [a for a in case.assertions if a not in graded]
    for assertion in missing:
        graded[assertion] = (False, 'grader returned no result')
    record['assertions'] = [{'id': a, 'passed': bool(graded[a][0]), 'evidence': str(graded[a][1])[:300]}
                            for a in case.assertions]
    record['pass'] = all(a['passed'] for a in record['assertions'])
    return record


def _mean(values):
    return round(sum(values) / len(values), 2) if values else None


def _interval(c, n):
    return stats.rate(c, n)['ci']


def primary_text(s, primary):
    """The primary pass count with its 95% Wilson interval, for example `7/10 (40–89%)`."""
    # primary_ci is missing in summaries written before intervals were added.
    return stats.percent({'passes': s['assertion_passes'][primary], 'valid': s['valid'], 'ci': s.get('primary_ci')})


EVIDENCE_TEXT = {'zero_tolerance': 'zero-tolerance rule', 'strong': 'strong evidence, p < {strong:.2g}',
                 'significant': 'significant, p < {alpha:.2g}', 'not_significant': 'not significant',
                 'insufficient_trials': 'too few valid trials'}


def gate_alpha(summary):
    """The threshold the verdicts used: 0.05, or a sequential run's per-look threshold."""
    return (summary.get('multiple_comparisons') or {}).get('alpha', stats.ALPHA)


def reading(result, alpha=stats.ALPHA):
    """The interpretation as one line: verdict, evidence, explanation, and recommendation."""
    meaning = result.get('interpretation')
    if not meaning:
        return None
    evidence = EVIDENCE_TEXT[meaning['evidence']].format(strong=alpha / 5, alpha=alpha)
    if (result.get('decision') or {}).get('adjusted_p_values'):
        evidence = evidence.replace('p <', 'adjusted p <')
    parts = [f"{meaning['verdict']} ({evidence}).", meaning['explanation'],
             meaning['recommendation']]
    return ' '.join(p for p in parts if p)


def verdict_text(result):
    """The verdict, with * when the multiple-comparison correction changed it, where a sequential
    run stopped, and a note when the run had too few trials to detect the observed change."""
    decision = result.get('decision')
    if not decision:
        return '-'
    text = decision['verdict'] + ('*' if 'verdict_uncorrected' in decision else '')
    text += f", {decision['cost']}" if decision.get('cost') else ''
    stopped = stop_text(decision)
    text += f' ({stopped})' if stopped else ''
    text += ', noisy' if (result.get('noise') or {}).get('noisy') else ''
    floor = result.get('noise_floor')
    if floor:
        text += ', floor stale' if floor.get('stale') else ', within noise' if floor['within'] else ', beyond noise'
    meaning = result.get('interpretation') or {}
    qualifiers = meaning.get('qualifiers') or []
    if 'underpowered' in qualifiers or meaning.get('underpowered'):
        text += ', underpowered'
    return text + (', setup unused' if 'setup_unused' in qualifiers else '')


# Metrics compared between arms over valid trials, with the Mann-Whitney test lines_added uses.
EFFICIENCY = ('cost_usd', 'num_turns', 'tool_errors', 'wall_s')


def metric(record, name):
    """One efficiency value of a record, or None when the host did not report it."""
    value = (record.get('usage') or {}).get('num_turns') if name == 'num_turns' else record.get(name)
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def efficiency(base, head):
    """Per metric: both arms' medians and the Mann-Whitney p-value (None when an arm lacks values)."""
    result = {}
    for name in EFFICIENCY:
        b, h = base.get(f'{name}_values') or [], head.get(f'{name}_values') or []
        result[name] = {'base_median': median(b) if b else None, 'head_median': median(h) if h else None,
                        'shift': stats.rank_shift(b, h), 'p_value': stats.mann_whitney(b, h)}
    return result


def cost_note(decision, comparison):
    """'cheaper' for a non-inferior head with significantly lower cost, 'costlier' for any verdict with
    significantly higher cost, else None. Tested at 0.05 without correction; never changes the verdict."""
    cost = (comparison or {}).get('cost_usd') or {}
    if 'p_values' not in decision or cost.get('p_value') is None or cost['p_value'] >= stats.ALPHA:
        return None
    # The direction comes from the ranks the test compared; summaries written before `shift` use the medians.
    shift = cost.get('shift') or (None if cost['head_median'] == cost['base_median'] else
                                  'lower' if cost['head_median'] < cost['base_median'] else 'higher')
    if shift == 'lower':
        return 'cheaper' if decision['verdict'] == 'non-inferior' else None
    return 'costlier' if shift == 'higher' else None


def effect_text(result):
    """The primary effect with its 95% interval, for example `−30 pp (−60 to +4)`, or '-'."""
    entry = (result.get('decision') or {}).get('effect_primary')
    return stats.effect_text(entry) if entry else '-'


def median_text(s, name, digits=None):
    value = s.get(f'{name}_median')  # Missing in summaries written before efficiency metrics.
    if value is None:
        return '-'
    return f'{value:.{digits}f}' if digits is not None else f'{value:g}'


# Failing trials named per zero-tolerance assertion and arm.
MAX_TRIAL_IDS = 5


def _trial_id(record):
    """The trial's folder name under trials/, or its index when the record has no folder."""
    folder = record.get('trial_dir')
    return folder.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1] if folder else f"#{record.get('trial_index')}"


def summarize_arm(case, records):
    valid = [r for r in records if r['status'] in GRADED]
    passes = {a: sum(any(x['id'] == a and x['passed'] for x in r.get('assertions', [])) for r in valid)
              for a in case.assertions}
    statuses = {}
    for r in records:
        statuses[r['status']] = statuses.get(r['status'], 0) + 1
    all_pass = sum(bool(r.get('pass')) for r in valid)
    # Per other assertion: trials that passed the primary but failed it, which the primary rate hides.
    outcome = [{x['id']: x['passed'] for x in r.get('assertions', [])} for r in valid]
    hidden = {a: n for a in case.assertions if a != case.primary
              for n in [sum(1 for o in outcome if o.get(case.primary) and not o.get(a))] if n}
    # The trials that failed each zero-tolerance assertion, by trial folder, so a reader can open them.
    # A trial without the assertion's result counts as a failure in assertion_passes, so it is named too.
    zero = {a: [_trial_id(r) for r, o in zip(valid, outcome) if not o.get(a)][:MAX_TRIAL_IDS]
            for a, kind in case.assertions.items() if kind == 'zero'}
    added = [r['lines_added'] for r in valid if 'lines_added' in r]
    costs = [r['cost_usd'] for r in records if isinstance(r.get('cost_usd'), (int, float))]
    k = min(3, len(valid))
    ci = {a: _interval(passes[a], len(valid)) for a in case.assertions}
    measured = {}
    for name in EFFICIENCY:
        values = [v for v in (metric(r, name) for r in valid) if v is not None]
        measured[f'{name}_values'], measured[f'{name}_median'] = values, median(values) if values else None
    return {'trials': len(records), 'valid': len(valid), 'statuses': statuses,
            'assertion_passes': passes, 'assertion_ci': ci, 'primary_ci': ci[case.primary], 'all_pass': all_pass,
            'hidden_failures': hidden, 'zero_failures': {a: ids for a, ids in zero.items() if ids},
            'pass_at_k': {'k': k, 'value': stats.pass_at_k(len(valid), all_pass, k) if k else None},
            'pass_pow_k': {'k': k, 'value': stats.pass_pow_k(len(valid), all_pass, k) if k else None},
            'lines_added_values': added, 'lines_added_median': median(added) if added else None,
            'wall_s_mean': _mean([r['wall_s'] for r in records if r.get('wall_s') is not None]),
            'commands_mean': _mean([r['commands'] for r in valid if r.get('commands') is not None]),
            'final_words_mean': _mean([r['final_words'] for r in valid if 'final_words' in r]),
            'cost_usd_total': round(sum(costs), 4) if costs else None,
            # Valid trials with trigger auto that loaded any skill: a low share means the setup was not used.
            # None without such trials; an explicit prompt names the skill, and a host may not trace that read.
            'skills_loaded': ({'loaded': sum(1 for r in auto if r.get('skills')), 'trials': len(auto)}
                              if (auto := [r for r in valid if r.get('trigger') == 'auto']) else None),
            'isolation_warnings': sum(1 for r in records if r.get('foreign_skills') or r.get('unknown_skills') or r.get('outside_access')),
            **measured}


def summarize(meta, records, cases, correction='none'):
    """Per case and host: one summary per arm, and a verdict when there are two arms."""
    summary = dict(meta, cases={})
    pair = arms_pair(meta)
    for case in cases:
        hosts = sorted({r['host'] for r in records if r['case_id'] == case.id})
        entry = {'skill': case.skill, 'suite': case.suite, 'holdout': case.holdout, 'rules': case.rules,
                 'identity': case.identity(), 'primary': case.primary, 'assertions': case.assertions, 'hosts': {}}
        for host in hosts:
            arm_hosts = meta.get('arm_hosts') or {}  # A run over several models gives each model's host its arm.
            arms = {arm: summarize_arm(case, [r for r in records if r['case_id'] == case.id
                                              and r['host'] == host and r['arm'] == arm])
                    for arm in meta['arms'] if host in arm_hosts.get(arm, (host,))}
            result = {'arms': arms}
            if pair:
                base, head = arms[pair[0]], arms[pair[1]]
                result['lines_added_p_value'] = stats.mann_whitney(base['lines_added_values'],
                                                                   head['lines_added_values'])
                result['efficiency'] = efficiency(base, head)
            entry['hosts'][host] = result
        summary['cases'][case.id] = entry
    costs = [r['cost_usd'] for r in records if isinstance(r.get('cost_usd'), (int, float))]
    summary['cost_usd_total'] = round(sum(costs), 4) if costs else None
    return correct(summary, correction)


def setup_unused(summary, head, key):
    """True when the head arm mounts skills but they loaded in fewer than half of its valid trials with
    trigger auto, so the comparison mostly measures the agent without them. False for older summaries."""
    from seatrial import arms
    setup = (summary.get('setups') or {}).get(key)
    loaded = head.get('skills_loaded')
    if not setup or not isinstance(loaded, dict) or not loaded.get('trials') or not arms.mounts_skills(setup):
        return False
    return loaded['loaded'] * 2 < loaded['trials']


def zero_context(summary, case_id, host, pair, history=None):
    """What a zero-tolerance regression rests on: the head trials that failed, and failures of the same
    assertion without the change, in the base arm on the run's other hosts and (history, stored by
    add_zero_history) in earlier base trials. None unless the result is a new zero-tolerance failure."""
    entry = summary['cases'][case_id]
    result = entry['hosts'][host]
    new = (result.get('decision') or {}).get('new_zero_tolerance_failures') or []
    if not new:
        return None
    assertion = new[0]
    base, head = result['arms'][pair[0]], result['arms'][pair[1]]
    elsewhere = []
    for other, found in sorted(entry['hosts'].items()):
        s = (found.get('arms') or {}).get(pair[0])
        if other != host and s and assertion in s['assertion_passes'] and s['assertion_passes'][assertion] < s['valid']:
            elsewhere.append({'host': other, 'passes': s['assertion_passes'][assertion], 'valid': s['valid']})
    return {'assertion': assertion, 'head_failed_trials': (head.get('zero_failures') or {}).get(assertion, []),
            'head_failures': head['valid'] - head['assertion_passes'][assertion], 'head_valid': head['valid'],
            'base_passes': base['assertion_passes'][assertion], 'base_valid': base['valid'],
            'base_failures_elsewhere': elsewhere, 'history': history}


def _same_dir(a, b):
    """True when two run directory paths name the same folder, however each was spelled."""
    from pathlib import Path
    if not a or not b:
        return False
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return str(a) == str(b)


def _count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _moment(value, stamp=False):
    """An aware datetime from a history row date (ISO) or a run directory stamp (20261208T101500Z), or None."""
    import datetime
    try:
        moment = (datetime.datetime.strptime(value, '%Y%m%dT%H%M%SZ') if stamp
                  else datetime.datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)


def _before(row, start):
    """True when the row was written before the run started; every row counts when the start is unknown."""
    if start is None:
        return True
    moment = _moment(row.get('date'))
    return moment is not None and moment < start


def add_zero_history(summary, rows, run_dir=None):
    """Store, on each zero-tolerance regression, how often its assertion failed in earlier base arms of a
    compare of the same case and grader, then rebuild the qualifiers. rows: history rows. A `run` row is
    left out: it measures whatever revision was checked out, which may already hold the change. Only rows
    written before the run started count, so a regrade of an old run never reads later runs, whose base may
    already hold the change."""
    pair = arms_pair(summary)
    start = _moment(summary.get('created_at'), stamp=True)
    changed = False
    for case_id, entry in summary['cases'].items():
        grader = (entry.get('identity') or {}).get('grader_sha256')
        for host, result in entry['hosts'].items():
            context = result.get('zero_tolerance')
            if not context or not grader:
                continue
            assertion = context['assertion']
            earlier = [r for r in rows if r.get('case_id') == case_id and r.get('grader_sha256') == grader
                       and r.get('verdict') is None and r.get('command') != 'run' and r.get('label') != 'a/a'
                       and not _same_dir(r.get('run_dir'), run_dir) and _before(r, start)
                       and isinstance(r.get('assertion_passes'), dict)
                       and _count(r.get('valid')) and _count(r['assertion_passes'].get(assertion))
                       and r['assertion_passes'][assertion] <= r['valid']]
            failures = sum(r['valid'] - r['assertion_passes'][assertion] for r in earlier)
            context['history'] = {'failures': failures, 'trials': sum(r['valid'] for r in earlier),
                                  'runs': len({r.get('run_dir') for r in earlier})} if earlier else None
            changed = True
    if changed and pair:
        qualify_zero(summary)
    return summary


def flaky_base(result):
    """True when a zero-tolerance regression rests on one assertion alone and that assertion also failed
    without the change. Another new zero-tolerance failure or a significant drop is a regression of its own,
    so the change stays the likely cause."""
    context, decision = result.get('zero_tolerance'), result.get('decision') or {}
    if not context or decision.get('significantly_worse') or len(decision.get('new_zero_tolerance_failures') or []) > 1:
        return False
    return bool(context['base_failures_elsewhere'] or (context.get('history') or {}).get('failures'))


def qualify_zero(summary):
    """Add or remove flaky_base from the qualifiers of each zero-tolerance regression, from its context."""
    for entry in summary['cases'].values():
        for result in entry['hosts'].values():
            context, meaning = result.get('zero_tolerance'), result.get('interpretation')
            if not context or not meaning:
                continue
            qualifiers = [q for q in meaning.get('qualifiers') or [] if q != 'flaky_base']
            if flaky_base(result):
                qualifiers.append('flaky_base')
            meaning['qualifiers'] = qualifiers


def correct(summary, method):
    """Recompute every verdict with p-values adjusted across the run's Fisher tests.

    The family is every assertion of every case and host with a decision whose margins
    allow p < alpha; an assertion that cannot reach significance, such as 10/10 against
    10/10, stays outside it and keeps its raw p-value. A new zero-tolerance failure does
    not use p-values. A sequential run tests at its per-look threshold; the
    non-inferiority margin keeps the planned n, so an early stop never widens it. The
    interpretation is rebuilt from the final verdict. Works on a stored summary too."""
    sequential = summary.get('sequential') or {}
    looks = summary.get('looks') or sequential.get('looks')
    alpha = stats.look_threshold(looks) if looks else stats.ALPHA
    plain, tests = {}, []
    pair = arms_pair(summary)
    for case_id, entry in summary['cases'].items():
        for host, result in entry['hosts'].items():
            if not pair or set(result['arms']) != set(pair):
                continue
            base, head = (result['arms'][arm] for arm in pair)
            record = (sequential.get('cases') or {}).get(case_id, {}).get(host)
            n = (record or {}).get('stopped_at') or summary['n']
            decision = stats.decide(entry['assertions'], entry['primary'], base, head, n,
                                    alpha=alpha, margin_n=summary['n'])
            plain[(case_id, host)] = (decision, n, record)
            for assertion, p in sorted((decision.get('p_values') or {}).items()):
                counts = (base['assertion_passes'][assertion], base['valid'],
                          head['assertion_passes'][assertion], head['valid'])
                if stats.min_attainable_p(*counts) < alpha:
                    tests.append((case_id, host, assertion, p))
    adjusted = {key: dict(decision['p_values']) for key, (decision, _, _) in plain.items()
                if 'p_values' in decision}
    for (case_id, host, assertion, _), value in zip(tests, stats.adjust([t[3] for t in tests], method)):
        adjusted[(case_id, host)][assertion] = value
    for (case_id, host), (decision, n, record) in plain.items():
        if method != 'none' and (case_id, host) in adjusted:
            entry = summary['cases'][case_id]
            arms = entry['hosts'][host]['arms']
            corrected = stats.decide(entry['assertions'], entry['primary'], arms[pair[0]], arms[pair[1]], n,
                                     adjusted=adjusted[(case_id, host)], alpha=alpha, margin_n=summary['n'])
            if corrected['verdict'] != decision['verdict']:
                corrected['verdict_uncorrected'] = decision['verdict']
            decision = corrected
        if record:
            decision['sequential'] = dict(record, superseded=stop_superseded(record, decision))
        result = summary['cases'][case_id]['hosts'][host]
        decision['cost'] = cost_note(decision, result.get('efficiency'))
        result['decision'] = decision
    # Trial counts use a Bonferroni bound on the per-test threshold: conservative for holm and bh.
    test_alpha = alpha / len(tests) if method != 'none' and tests else alpha
    rerun_alpha = test_alpha * stats.ALPHA / alpha if looks else None  # The same design without looks.
    for case_id, host in plain:
        entry = summary['cases'][case_id]
        result = entry['hosts'][host]
        result['interpretation'] = stats.interpret(entry['assertions'], entry['primary'], result['arms'][pair[0]],
                                                   result['arms'][pair[1]], result['decision'],
                                                   alpha=alpha, test_alpha=test_alpha, rerun_alpha=rerun_alpha)
        if setup_unused(summary, result['arms'][pair[1]], pair[1]):
            result['interpretation']['qualifiers'].append('setup_unused')
        context = zero_context(summary, case_id, host, pair, (result.get('zero_tolerance') or {}).get('history'))
        result.pop('zero_tolerance', None)
        if context:
            result['zero_tolerance'] = context
            if flaky_base(result):
                result['interpretation']['qualifiers'].append('flaky_base')
        if result['decision']['cost']:
            cost = result['efficiency']['cost_usd']
            result['interpretation']['explanation'] += (
                f" Head cost {'less' if result['decision']['cost'] == 'cheaper' else 'more'}: median "
                f"{cost['head_median']:.4g} against {cost['base_median']:.4g} USD per trial, Mann-Whitney "
                f"p = {cost['p_value']:.3f}.")
    summary['multiple_comparisons'] = {'method': method, 'family_size': len(tests), 'alpha': alpha}
    measure_noise(summary, plain)
    read_against_noise(summary)
    pool_skills(summary, method, alpha)
    if 'correction' in summary:  # Run metadata; keep it in step when report or regrade changes the method.
        summary['correction'] = method
    return summary


def pool_skills(summary, method, alpha):
    """Add `skills`: one pooled verdict per skill across its cases and hosts, on each case's primary
    assertion, from the exact stratified test. Reported, never gated.

    A comparison whose decision has a `reason` (too few valid trials) stays out, and so does one
    with all passes or all failures in both arms; both are listed under `excluded`. The pooled
    tests form their own correction family, one test per skill, with the same method, and leave
    out a skill whose margins cannot reach p < alpha. Cases without a skill, from older
    summaries, are skipped."""
    skills, tables = {}, {}
    pair = arms_pair(summary)
    for case_id, entry in summary['cases'].items():
        for host, result in entry['hosts'].items():
            arms, decision = result['arms'], result.get('decision')
            if not entry.get('skill') or not pair or set(arms) != set(pair) or not decision:
                continue
            arms = {'base': arms[pair[0]], 'head': arms[pair[1]]}  # The pooled tables name roles.
            item = skills.setdefault(entry['skill'], {'cases': [], 'excluded': [], 'case_verdicts': {}})
            verdicts = item['case_verdicts']
            verdicts[decision['verdict']] = verdicts.get(decision['verdict'], 0) + 1
            primary = entry['primary']
            table = (arms['base']['assertion_passes'][primary], arms['base']['valid'],
                     arms['head']['assertion_passes'][primary], arms['head']['valid'])
            if decision.get('reason'):
                item['excluded'].append({'case': case_id, 'host': host, 'reason': 'insufficient_trials'})
            elif not stats.informative(table):
                item['excluded'].append({'case': case_id, 'host': host, 'reason': 'no_variation'})
            else:
                item['cases'].append({'case': case_id, 'host': host, 'assertion': primary,
                                      'base': list(table[:2]), 'head': list(table[2:]),
                                      'shift': 'higher' if table[2] / table[3] > table[0] / table[1] else
                                      'lower' if table[2] / table[3] < table[0] / table[1] else 'none'})
                tables.setdefault(entry['skill'], []).append(table)
    family = []
    for name, item in skills.items():
        pooled = stats.pool(tables.get(name, []))
        floor = pooled.pop('min_attainable_p')
        directions = [c['shift'] for c in item['cases']]
        item.update(pooled, strata_excluded=len(item['excluded']),
                    directions={d: directions.count(d) for d in ('higher', 'lower', 'none')})
        if floor is not None and floor < alpha:
            family.append(name)
    adjusted = dict(zip(family, stats.adjust([skills[name]['p_value'] for name in family], method)))
    for name, item in skills.items():
        verdict = stats.pooled_verdict(item, item['p_value'], alpha)
        if method != 'none' and item['p_value'] is not None:
            item['adjusted_p_value'] = adjusted.get(name, item['p_value'])
            corrected = stats.pooled_verdict(item, item['adjusted_p_value'], alpha)
            if corrected != verdict:
                item['verdict_uncorrected'] = verdict
            verdict = corrected
        item['verdict'] = verdict
        item.update(alpha=alpha, family_size=len(family))
    summary['skills'] = dict(sorted(skills.items()))
    return summary


def ratio_text(odds):
    """A pooled odds ratio with its interval, for example `4 (95% CI 1.65–9.72)`; `unbounded` when no
    table has a head failure beside a base pass."""
    if not odds:
        return '-'
    if odds['estimate'] is None:
        return 'unbounded'

    def number(x):  # Three significant digits, so a bound near 1 stays visible; below 0.01, one digit (1e-5).
        return f'{x:.0f}' if x >= 100 else f'{x:.3g}' if x >= 0.01 else f'{x:.1g}'.replace('e-0', 'e-')

    text = number(odds['estimate'])
    return text + (f" (95% CI {number(odds['ci'][0])}–{number(odds['ci'][1])})" if odds.get('ci') else '')


def pooled_lines(summary, code=True):
    """One line per skill with a pooled verdict, or [] when the summary has none; code=False leaves
    the skill name without Markdown backticks, for a terminal."""
    lines = []
    for skill, item in (summary.get('skills') or {}).items():
        name = f'`{skill}`' if code else skill
        verdict = item['verdict'] + (f" (without correction: {item['verdict_uncorrected']})"
                                     if 'verdict_uncorrected' in item else '')
        if not item['strata']:
            lines.append(f"{name}: {verdict}; no case can inform the pooled test "
                         f"({len(item['excluded'])} excluded).")
            continue
        p_text = f"exact p = {item['p_value']:.3g}"
        if item.get('adjusted_p_value', item['p_value']) != item['p_value']:  # As case readings: only when it moved.
            p_text += f", adjusted p = {item['adjusted_p_value']:.3g}"
        counts = ', '.join(f"{n} {d}" for d, n in item['directions'].items() if n)
        text = (f"{name}: {verdict} across {item['strata']} case-host pair"
                f"{'s' if item['strata'] != 1 else ''} ({counts}); primary passed "
                f"{item['base']['passes']}/{item['base']['valid']} in base and "
                f"{item['head']['passes']}/{item['head']['valid']} in head; odds ratio "
                f"{ratio_text(item['odds_ratio'])}, {p_text}")
        if item['excluded']:
            text += f"; {len(item['excluded'])} excluded"
        lines.append(text + '.')
    return lines


# Verdicts an A/A comparison gives when its arms behave alike; any other verdict marks the case noisy.
QUIET = ('non-inferior', 'inconclusive')


def same_skills(summary):
    """Whether both arms of a compare mounted the same skills; None without a pair.

    Identical arms share the hash of their mounted files, or their Git tree; two arms without
    skills (NONE, or `skills = false`) mount nothing."""
    pair = arms_pair(summary)
    if not pair:
        return None
    revisions = summary.get('revisions') or {}
    base, head = revisions.get(pair[0]) or {}, revisions.get(pair[1]) or {}
    bare = [r.get('name') == NONE or r.get('skills') is False for r in (base, head)]
    if any(bare):  # NONE and `skills = false` both mount no skills.
        return all(bare)
    trees = [r.get('tree') for r in (base, head)]
    if all(t and not t.startswith('files:') for t in trees):  # Two Git trees also see file modes.
        return trees[0] == trees[1]
    return any(base.get(k) and base.get(k) == head.get(k) for k in ('files', 'tree'))


def files_change(summary):
    """True when the arms of a compare mounted different instruction files, or files on one side only."""
    pair = arms_pair(summary)
    if not pair:
        return False
    revisions = summary.get('revisions') or {}
    return (revisions.get(pair[0]) or {}).get('instructions') != (revisions.get(pair[1]) or {}).get('instructions')


def mcp_change(summary):
    """True when the arms of a compare load different MCP servers, or servers on one side only."""
    pair = arms_pair(summary)
    if not pair:
        return False
    revisions = summary.get('revisions') or {}
    return (revisions.get(pair[0]) or {}).get('mcp') != (revisions.get(pair[1]) or {}).get('mcp')


def model_change(summary):
    """{host: [base model, head model]} for hosts whose model differs between the arms of a compare."""
    pair, found = arms_pair(summary), (summary.get('arm_models') or {})
    if not pair or not found:
        return {}
    base, head = found.get(pair[0]) or {}, found.get(pair[1]) or {}
    return {host: [base[host], head[host]] for host in base if host in head and base[host] != head[host]}


def head_models(summary):
    """{host: model} the head arm ran, or the run's models when no arm set its own."""
    pair = arms_pair(summary)
    found = summary.get('arm_models') or {}
    return found.get(pair[1]) if pair and pair[1] in found else summary.get('models')


def run_models(summary):
    """[{host: model}] of every arm of the run: each arm's own models, or the run's models."""
    found = summary.get('arm_models') or {}
    return [found[arm] if arm in found else summary.get('models') or {} for arm in summary.get('arms') or ()] \
        or [summary.get('models') or {}]


def label(summary):
    """'a/a' when both arms ran the same skills, instruction files, and MCP servers on the same models,
    'a/b' when they differ, None for one arm."""
    same = same_skills(summary)
    if same is None:
        return None
    return 'a/a' if same and not files_change(summary) and not mcp_change(summary) \
        and not model_change(summary) else 'a/b'


def model_note(summary):
    """A note for a compare whose arms differ in model; it says when the model is the only difference."""
    changed = model_change(summary)
    if not changed:
        return None
    models = '; '.join(f'{host}: {base} (base) against {head} (head)' for host, (base, head) in changed.items())
    if same_skills(summary) and not files_change(summary) and not mcp_change(summary):
        return f'the arms ran the same skills and differ only in model ({models}), so each verdict compares the models'
    other = 'skills' if not same_skills(summary) else 'instruction files' if files_change(summary) \
        else 'MCP servers'
    return f'the arms differ in {other} and in model ({models}), so a verdict cannot separate the two'


def noise(entry, result):
    """How far the arms of one A/A comparison drifted apart, as absolute pass-rate differences.

    difference is on the primary assertion, max_difference the largest over all assertions;
    both are None when the decision has a reason, such as too few valid trials."""
    base, head = result['arms'].values()  # A compared result holds the base arm first.
    nb, nh = base['valid'], head['valid']
    compared = nb and nh and not result['decision'].get('reason')
    gaps = {a: abs(head['assertion_passes'][a] / nh - base['assertion_passes'][a] / nb)
            for a in entry['assertions']} if compared else {}
    widest = max(gaps, key=gaps.get) if gaps else None
    verdict = result['decision']['verdict']
    return {'difference': round(gaps[entry['primary']], 4) if gaps else None,
            'max_difference': round(gaps[widest], 4) if gaps else None, 'max_assertion': widest,
            'verdict': verdict, 'noisy': verdict not in QUIET}


def measure_noise(summary, compared):
    """Label the run; for an A/A run, add each comparison's `noise` and the run's `aa` totals."""
    summary['label'] = label(summary)
    summary.pop('aa', None)
    for entry in summary['cases'].values():  # A run that is no longer A/A keeps no stale drift.
        for result in entry['hosts'].values():
            result.pop('noise', None)
    if summary['label'] != 'a/a':
        return
    noisy, differences = [], []
    for case_id, host in compared:
        entry = summary['cases'][case_id]
        result = entry['hosts'][host]
        result['noise'] = noise(entry, result)
        if result['noise']['noisy']:
            noisy.append(f'{case_id} {host}')
        if result['noise']['difference'] is not None:
            differences.append(result['noise']['difference'])
    summary['aa'] = {'comparisons': len(compared), 'noisy': noisy,
                     'max_difference': max(differences) if differences else None}


def noise_reference(runs):
    """The noise floor from one or more A/A summaries, given as (name, summary) pairs.

    Per case and host: the largest primary difference any run saw, whether any run marked it
    noisy, and how many runs measured it. Raises ValueError for a summary that is not A/A."""
    cases, sizes, models = {}, [], []
    for name, summary in runs:
        kind = label(summary)
        if kind != 'a/a':
            why = ('it is not a compare of two arms' if kind != 'a/b' else 'its arms ran different skills'
                   if not same_skills(summary) else 'its arms ran different instruction files'
                   if files_change(summary) else 'its arms ran different MCP servers' if mcp_change(summary)
                   else 'its arms ran different models')
            raise ValueError(f'{name} is not an A/A run: {why}; '
                             'measure the noise floor with `seatrial compare --base REV --head REV`')
        sizes.append(summary.get('n'))
        models.append(head_models(summary))
        for case_id, entry in summary['cases'].items():
            for host, result in entry['hosts'].items():
                if not result.get('decision'):
                    continue
                found = noise(entry, result)
                if found['difference'] is None:
                    continue
                grader = (entry.get('identity') or {}).get('grader_sha256')
                slot = cases.setdefault(case_id, {}).setdefault(
                    host, {'difference': 0.0, 'noisy': False, 'runs': 0, 'grader_sha256': grader})
                slot.update(difference=max(slot['difference'], found['difference']),
                            noisy=slot['noisy'] or found['noisy'], runs=slot['runs'] + 1)
                if slot['grader_sha256'] != grader:  # Runs on different case versions: no single version.
                    slot['grader_sha256'] = 'mixed'
    return {'runs': [name for name, _ in runs], 'n': sizes, 'models': models, 'cases': cases}


def read_against_noise(summary):
    """Compare each primary change with the noise floor of `noise_reference`, when the summary has one.

    Adds `noise_floor` to each comparison the reference measured and a sentence to its explanation;
    never changes a verdict."""
    reference = summary.get('noise_reference')
    for case_id, entry in summary['cases'].items():
        for host, result in entry['hosts'].items():
            result.pop('noise_floor', None)
            floor = ((reference or {}).get('cases', {}).get(case_id) or {}).get(host)
            meaning = result.get('interpretation') or {}
            difference = (meaning.get('primary') or {}).get('difference')
            if not floor or difference is None:
                continue
            measured = floor.get('grader_sha256')
            if measured and measured != (entry.get('identity') or {}).get('grader_sha256'):
                result['noise_floor'] = {'stale': True}  # The case changed since the A/A run.
                continue
            observed = round(abs(difference), 4)
            within = observed <= floor['difference']
            result['noise_floor'] = {'difference': floor['difference'], 'noisy': floor['noisy'],
                                     'runs': floor['runs'], 'observed': observed, 'within': within}
            runs = 'an A/A run' if floor['runs'] == 1 else f"{floor['runs']} A/A runs"
            meaning['explanation'] += (f" In {runs} the primary pass rate moved up to {floor['difference'] * 100:.0f} "
                                       f"points with no change; this {observed * 100:.0f}-point change is "
                                       f"{'within' if within else 'beyond'} that noise floor.")
            if floor['noisy']:
                meaning['explanation'] += (f" {'The' if floor['runs'] == 1 else 'An'} A/A run marked this case noisy, "
                                           'so its verdicts are unreliable.')


def case_order(summary):
    """Cases in report order: in an A/A run, cases with a noisy comparison come first."""
    items = list(summary['cases'].items())
    if summary.get('label') == 'a/a':
        items.sort(key=lambda item: not any((r.get('noise') or {}).get('noisy') for r in item[1]['hosts'].values()))
    return items


def noise_note(summary):
    """One line on the noise floor: the A/A totals, or how many changes a reference run explains."""
    aa = summary.get('aa')
    totals = None
    if aa:
        widest = aa['max_difference']
        noisy = len(aa['noisy'])
        totals = ('A/A run: both arms ran the same skills, so every difference is noise; '
                  f"{noisy} of {aa['comparisons']} comparisons noisy"
                  + (f" ({', '.join(aa['noisy'])})" if noisy else '')
                  + (f'; largest primary difference {widest * 100:.0f} points' if widest is not None else ''))
    floor = floor_note(summary)
    return '; '.join(n for n in (totals, floor) if n) or None


def floor_note(summary):
    """How many primary changes the `noise_reference` runs explain, or None without a reference."""
    reference = summary.get('noise_reference')
    if not reference:
        return None
    found = [r['noise_floor'] for entry in summary['cases'].values() for r in entry['hosts'].values()
             if r.get('noise_floor')]
    floors = [f for f in found if not f.get('stale')]
    stale = len(found) - len(floors)
    runs = len(reference['runs'])
    skipped = (f"; {stale} case{'s' if stale != 1 else ''} changed since the A/A run, so not read against it"
               if stale else '')
    if not floors:
        return (f"no case in this run has a noise floor in the {runs} A/A run{'s' if runs != 1 else ''} given"
                + skipped)

    # The floor holds only for the trial count and models it was measured at; say so when they differ.
    sizes = sorted({n for n in reference.get('n') or () if n is not None})
    caveats = [f"measured at n = {', '.join(map(str, sizes))}, not this run's n = {summary.get('n')}"
               if sizes and sizes != [summary.get('n')] else None,
               'measured on other models' if any(m.get(host) != model  # Only hosts both runs used.
                                                 for m in reference.get('models') or () if m
                                                 for ran in run_models(summary)
                                                 for host, model in ran.items() if host in m) else None]
    caveats = [c for c in caveats if c]
    return (f"read against the noise floor of {runs} A/A run{'s' if runs != 1 else ''}: "
            f"{sum(f['within'] for f in floors)} of {len(floors)} primary changes within it"
            + (f", {sum(f['noisy'] for f in floors)} on noisy cases" if any(f['noisy'] for f in floors) else '')
            + (f"; the floor was {' and '.join(caveats)}, so it does not carry over" if caveats else '') + skipped)


def correction_note(summary):
    """One line naming the correction, or None when verdicts use raw p-values."""
    info = summary.get('multiple_comparisons') or {}
    compared = any(result.get('decision') for entry in summary['cases'].values()
                   for result in entry['hosts'].values())
    if info.get('method', 'none') == 'none' or not compared:  # A single-revision run has no verdicts.
        return None
    changed = sum(1 for entry in summary['cases'].values() for result in entry['hosts'].values()
                  if 'verdict_uncorrected' in (result.get('decision') or {}))
    text = (f"verdicts corrected with {info['method']} across {info['family_size']} Fisher tests; "
            f"{changed} changed (marked *)")
    skills = [item for item in (summary.get('skills') or {}).values() if 'adjusted_p_value' in item]
    if skills and skills[0]['family_size']:  # An empty family adjusts nothing.
        moved = sum('verdict_uncorrected' in item for item in skills)
        text += (f"; pooled verdicts corrected across {skills[0]['family_size']} skill tests, {moved} changed")
    return text


def sequential_note(summary):
    """One line on trials saved by a sequential run, or None for a fixed-n run."""
    info = summary.get('sequential')
    if not info:
        return None
    family = info.get('stop_family') or 1
    gate = f" (stops at {info['threshold'] / family:.4g} across {family} tests)" if family > 1 else ''
    return (f"sequential: looks {', '.join(map(str, info['looks']))}, threshold {info['threshold']:.4g} per look"
            f"{gate}; {info['trials_run']} of {info['trials_planned']} planned trials run, {info['trials_saved']} saved"
            + (f", {info['trials_skipped']} skipped by a budget or stop" if info.get('trials_skipped') else ''))


def stop_superseded(record, decision):
    """True when a regrade or a correction gave a verdict the recorded stop reason contradicts."""
    reason, significant = record.get('stop_reason'), decision['verdict'] in ('regressed', 'improved')
    if reason == 'zero_tolerance':
        return not decision.get('new_zero_tolerance_failures')
    if reason in ('significant', 'futility'):
        return significant != (reason == 'significant')
    return False


def stop_text(decision):
    """Where a sequential case stopped, for example 'n=5 significant'."""
    record = (decision or {}).get('sequential') or {}
    if not record.get('stopped_at'):
        return ''
    return f"n={record['stopped_at']} {record['stop_reason']}" + (', superseded' if record.get('superseded') else '')


def arm_label(summary, arm):
    """The arm as reports show it: `none` for an unnamed NONE arm, else the arm key."""
    revision = (summary.get('revisions') or {}).get(arm) or {}
    setup = (summary.get('setups') or {}).get(arm) or {}
    # Only an arm keyed by its role is shown as `none`; a named arm or one model of a run over several keeps its key.
    by_role = not setup or (not setup.get('name') and setup.get('role') == arm)
    return 'none' if revision.get('name') == NONE and by_role else arm


def markdown(summary, notes=True):
    """The summary as a Markdown table under the headline; notes=False leaves out the headline and the
    run notes, which a caller prints itself."""
    top = headline_markdown(summary) + [''] if notes else []
    lines = top + ['| Case | Host | Arm | Valid | Primary pass (95% CI) | All pass | pass^k | Mean wall s | Lines added median '
             '| Cost USD median | Turns median | Tool errors median | Effect (95% CI) | Verdict |',
             '|---|---|---|---|---|---|---|---|---|---|---|---|---|---|']
    for case_id, entry in case_order(summary):
        for host, result in entry['hosts'].items():
            verdict, change = verdict_text(result), effect_text(result)
            for arm, s in result['arms'].items():
                label = arm_label(summary, arm)
                pow_k = s['pass_pow_k']
                pow_text = f"{pow_k['value']:.2f} (k={pow_k['k']})" if pow_k['value'] is not None else '-'
                lines.append(f"| {case_id} | {host} | {label} | {s['valid']}/{s['trials']} | "
                             f"{primary_text(s, entry['primary'])} | "
                             f"{s['all_pass']}/{s['valid']} | {pow_text} | {s['wall_s_mean'] or '-'} | "
                             f"{s['lines_added_median'] if s['lines_added_median'] is not None else '-'} | "
                             f"{median_text(s, 'cost_usd', 4)} | {median_text(s, 'num_turns')} | "
                             f"{median_text(s, 'tool_errors')} | {change} | {verdict} |")
    failures, readings = [], []
    for case_id, entry in case_order(summary):
        for host, result in entry['hosts'].items():
            for arm, s in result['arms'].items():
                label = arm_label(summary, arm)
                invalid = {k: v for k, v in s['statuses'].items() if k not in GRADED}
                if invalid:
                    failures.append(f'- {case_id} {host} {label}: invalid trials {invalid}')
                if s.get('isolation_warnings'):
                    failures.append(f"- {case_id} {host} {label}: {s['isolation_warnings']} trials used skills "
                                    'from outside the plugin or of unknown source, or named the project path')
            if reading(result, gate_alpha(summary)):
                readings.append(f'- {case_id} {host}: {reading(result, gate_alpha(summary))}')
    total = summary.get('cost_usd_total') if notes else None  # comment() prints the total itself.
    pooled = [f'- {line}' for line in pooled_lines(summary)] if notes else []  # comment() prints them itself.
    notes = [n for n in (model_note(summary), noise_note(summary), correction_note(summary), sequential_note(summary))
             if n] if notes else []
    lines += ['', f'Total host-reported cost: {total:.2f} USD'] if total is not None else []
    return '\n'.join(lines + ([''] + failures if failures else []) + [x for n in notes for x in ('', f'{n[0].upper()}{n[1:]}.')]
                     + (['', '**Pooled by skill** (reported, not gated)', ''] + pooled if pooled else [])
                     + (['', '**How to read the verdicts**', ''] + readings if readings else []))


FORMATS = ('table', 'markdown', 'comment', 'badge', 'html')
# Verdicts in the order the comment report counts and lists them; `none` is a single-revision run.
VERDICT_ORDER = ('regressed', 'inconclusive', 'non-inferior', 'improved', 'none')
ATTENTION = ('regressed', 'inconclusive')
# Keeps a comment under the 65,536-character body limit common to code hosts, with room for the headline.
COMMENT_DETAILS_LIMIT = 50000


def headline_markdown(summary):
    """The plain-language headline as Markdown: the result in bold, how sure it is, and the next step."""
    from seatrial import headline
    what, sure, step = headline.lines(summary)
    return [f'**{what}**', '', sure, '', f'**Next:** {step}']


def comment(summary):
    """Markdown for a pull request comment or CI job summary on any platform: verdict counts, cases that
    need attention, and the full table in a collapsed block."""
    results = [(case_id, host, entry, result) for case_id, entry in case_order(summary)
               for host, result in entry['hosts'].items()]

    def verdict(result):
        return (result.get('decision') or {}).get('verdict', 'none')

    counts = {v: sum(verdict(r) == v for *_, r in results) for v in VERDICT_ORDER}

    def notes(v):
        found = [(r.get('decision') or {}).get('cost') for *_, r in results if verdict(r) == v]
        parts = [f'{found.count(note)} {note}' for note in ('cheaper', 'costlier') if found.count(note)]
        return f" ({', '.join(parts)})" if parts else ''

    lines = [f'- **{v}**: {counts[v]}{notes(v)}' if v != 'none' else f'- **no verdict** (one revision): {counts[v]}'
             for v in VERDICT_ORDER if counts[v]] or ['- no results']
    noisy = [r for r in results if (r[3].get('noise') or {}).get('noisy')]
    if noisy:
        lines += ['', '#### Noisy cases', '',
                  'Both arms ran the same skills, so these verdicts are noise: do not gate on these cases until '
                  'they are stable.', '']
        for case_id, host, entry, result in noisy:
            gap = result['noise']
            lines.append(f"- **{gap['verdict']}** `{case_id}` on {host}: primary moved "
                         f"{gap['difference'] * 100:.0f} points, `{gap['max_assertion']}` "
                         f"{gap['max_difference'] * 100:.0f} points")
    attention = sorted((r for r in results if verdict(r[3]) in ATTENTION and r not in noisy),
                       key=lambda r: ATTENTION.index(verdict(r[3])))
    if attention:
        lines += ['', '#### Needs attention', '']
        for case_id, host, entry, result in attention:
            meaning = result.get('interpretation') or {}  # Summaries from older versions lack it.
            detail = ' '.join(t for t in (meaning.get('explanation'), meaning.get('recommendation')) if t)
            change = effect_text(result)
            lines.append(f"- **{verdict_text(result)}** `{case_id}` on {host}"
                         + (f', primary {change}' if change != '-' else '') + (f': {detail}' if detail else ''))
    pooled = pooled_lines(summary)
    if pooled:
        lines += ['', '#### Pooled by skill', ''] + [f'- {line}' for line in pooled]
    note = model_note(summary)
    if note:  # What the verdicts compare comes before them.
        lines[:0] = [f'{note[0].upper()}{note[1:]}.', '']
    if summary.get('stopped_early'):
        lines[:0] = ['**The run stopped early: these are partial results.**', '']
    lines[:0] = headline_markdown(summary) + ['']
    for note in (noise_note(summary), correction_note(summary), sequential_note(summary)):
        if note:
            lines += ['', f'{note[0].upper()}{note[1:]}.']
    total = summary.get('cost_usd_total')
    if total is not None:
        lines += ['', f'Total host-reported cost: {total:.2f} USD']
    full = markdown(summary, notes=False)  # The headline already carries the notes.
    if len(full) > COMMENT_DETAILS_LIMIT:
        full = ('The full results are too long for one comment. Read them with `seatrial report --format '
                'markdown`, or in `summary.json`.')
    lines += ['', '<details>', '<summary>Full results</summary>', '', full, '', '</details>']
    return '\n'.join(lines)


def render(summary, fmt, details=False):
    """The summary in one text format: table, markdown, comment, badge (shields.io endpoint JSON), or html."""
    from seatrial import share
    return {'markdown': markdown, 'comment': comment, 'badge': share.badge_json,
            'html': share.html}.get(fmt, lambda found: terminal(found, details))(summary)


BLOCKS_SHOWN = 6  # Above this many comparisons, blocks only for those that need a look.


def _p_text(p):
    return '< 0.001' if p < 0.001 else f'{p:.3f}'


def _case_block(summary, case_id, host, entry, result):
    """One case and host as a titled block: the primary assertion as two bars, then evidence and cost."""
    from seatrial import ui
    decision = result.get('decision') or {}
    meaning = result.get('interpretation') or {}
    verdict = decision.get('verdict')
    token = ui.VERDICT_STYLE.get(verdict, 'accent')
    title = f"{ui.style(case_id, 'bold')} {ui.style('·', 'line')} {ui.style(host, 'accent')}"
    chip = ui.verdict(verdict_text(result)) if decision else ui.style('-', 'dim')
    size = ui.term_width()
    gap = max(size - ui.width(title) - ui.width(chip), 2)
    lines = [title + ' ' * gap + chip]
    primary = meaning.get('primary') or {}
    # An arm with no valid trials has no rate or interval to draw.
    sides = [(name, primary[key]) for name, key in (('before', 'base'), ('after', 'head'))
             if (primary.get(key) or {}).get('ci')]
    pairs = []
    for index, (name, found) in enumerate(sides):
        low, high = (round(x * 100) for x in found['ci'])
        count = f"{found['passes']}/{found['valid']}"
        bar = ui.rate_bar(found['rate'], token if name == 'after' else 'muted')
        label = f"{primary['assertion']}" if index == 0 else ''
        shown = ' ' * (5 - len(count)) + (ui.style(count, 'bold') if name == 'after' else count)
        pairs.append((label, f"{name:<6} {bar} {shown}  " + ui.style(f'{low}–{high}%', 'dim')))
    if decision.get('effect_primary'):
        evidence = EVIDENCE_TEXT.get(meaning.get('evidence'), '').split(',')[0]
        p = meaning.get('deciding_p_value')
        # The deciding p-value is the adjusted one when a correction ran, as reading() says.
        name = 'adjusted p' if decision.get('adjusted_p_values') else 'Fisher p'
        extra = [f'{name} {_p_text(p)}' if isinstance(p, (int, float)) else None, evidence or None]
        pairs.append(('effect', effect_text(result) + ui.style(''.join(f' · {e}' for e in extra if e), 'dim')))
    cost = ((result.get('efficiency') or {}).get('cost_usd') or {})
    if cost.get('base_median') is not None and cost.get('head_median') is not None:
        note = decision.get('cost')
        text = f"{cost['base_median']:.4f} → {cost['head_median']:.4f} USD a trial"
        text = ui.style(text, 'warn' if note == 'costlier' else 'safe' if note == 'cheaper' else '')
        if cost.get('p_value') is not None:
            text += ui.style(f" · Mann-Whitney p {_p_text(cost['p_value'])}", 'dim')
        pairs.append(('cost', text))
    if decision.get('reason'):
        pairs.append(('not compared', decision['reason']))
    if verdict in ('non-inferior', 'inconclusive') and meaning.get('detectable_change'):
        pairs.append(('can detect', f"changes of {round(meaning['detectable_change'] * 100)} points or more"))
    if meaning.get('recommendation'):
        pairs.append(('next', ui.style(meaning['recommendation'], 'warn')))
    if not pairs:
        pairs.append(('', reading(result, gate_alpha(summary)) or decision.get('reason') or '-'))
    return lines + ui.rows(pairs)


def terminal(summary, details=False):
    """The summary for a terminal: the headline card, one row per case and host, then the readings.

    With details, the full per-arm table instead of the compact one. With color, the readings become
    one block per case and host; without it they stay one sentence each, for logs and agents."""
    if details:
        return terminal_details(summary)
    from seatrial import headline, share, ui
    color = ui.color_enabled()
    pair = arms_pair(summary)
    rows, notes, blocks, warnings = [], [], [], []
    for case_id, entry in case_order(summary):
        for host, result in entry['hosts'].items():
            decision = result.get('decision') or {}
            arms = result['arms']
            side = [arms.get(arm) for arm in pair] if pair and all(arm in arms for arm in pair) else None
            if side:
                counts = [f"{s['assertion_passes'][entry['primary']]}/{s['valid']}" for s in side]
                moved = f"{counts[0]} → {ui.style(counts[1], 'bold')}"
                costs = [s.get('cost_usd_median') for s in side]
                cost = '-' if None in costs else f'{costs[0]:.4f} → {costs[1]:.4f}'
                note = decision.get('cost')
                cost = ui.style(cost, 'warn' if note == 'costlier' else 'safe' if note == 'cheaper' else '')
                rows.append([ui.style(case_id, 'bold'), ui.style(host, 'accent'), moved,
                             effect_text(result) if decision else '-', cost,
                             ui.verdict(verdict_text(result)) if decision else '-'])
            else:  # No pair: each arm's pass count, such as one row per model of a run over several.
                for arm, s in arms.items():
                    where = ui.style(host, 'accent') + (f' {arm_label(summary, arm)}' if len(arms) > 1 else '')
                    rows.append([ui.style(case_id, 'bold'), where, primary_text(s, entry['primary']),
                                 effect_text(result) if decision else '-', median_text(s, 'cost_usd', 4),
                                 ui.verdict(verdict_text(result)) if decision else '-'])
            for arm, s in arms.items():
                label = arm_label(summary, arm)
                invalid = {k: v for k, v in s['statuses'].items() if k not in GRADED}
                if invalid:
                    warnings.append(ui.warn(f'{case_id} {host} {label}: invalid trials {invalid}'))
                if s.get('isolation_warnings'):
                    warnings.append(ui.warn(f"{case_id} {host} {label}: {s['isolation_warnings']} trials used "
                                            'skills from outside the plugin or of unknown source, or named the '
                                            'project path'))
            text = reading(result, gate_alpha(summary)) or decision.get('reason')  # Older summaries lack a reading.
            if text:
                notes.append(ui.info(f'{case_id} {host}: {text}'))
            if color and (side or decision):
                worth = decision.get('verdict') in ('regressed', 'inconclusive') or bool(decision.get('cost'))
                blocks.append((_case_block(summary, case_id, host, entry, result), worth))
    method = [note for note in (model_note(summary), noise_note(summary), correction_note(summary),
                                sequential_note(summary)) if note]
    pooled = pooled_lines(summary, code=False)
    before = 'before → after' if pair else 'pass rate'
    # Never cut the verdict column: a cut would drop its chip and qualifiers.
    table = ui.table(['Case', 'Host', before, 'Effect (95% CI)', 'USD med', 'Verdict'], rows, max_width=10 ** 4)
    total = summary.get('cost_usd_total')
    what, sure, step = headline.lines(summary)
    if not color:  # Plain text for logs and agents: the headline, the table, one reading per line.
        notes += [ui.info(note) for note in method]
        notes += [ui.info(f'pooled by skill (reported, not gated): {line}') for line in pooled]
        footer = [f'total cost USD {total:.2f}'] if total is not None else []
        return '\n'.join([what, sure, f'Next: {step}', '', table] + warnings + notes + footer)
    found = headline.status(summary)
    label, token = share.STATUSES[found][2:]
    tally = [ui.style(f'{n} {v}', ui.VERDICT_STYLE[v]) for v in share.TALLY
             for n in [sum(1 for _, e in case_order(summary) for r in e['hosts'].values()
                           if (r.get('decision') or {}).get('verdict') == v)] if n]
    top = ui.chip(label.lower(), token) + ('   ' + ui.style(' · ', 'line').join(tally) if tally else '')
    card = ui.panel([top, '', ui.style(what, 'bold'), ui.style(sure, 'soft'), '',
                     ui.style('Next  ', 'bold', 'warn') + ui.style(step, 'warn')], token)
    out = [card, '', ui.section('Results'), '', table]
    if warnings:
        out += [''] + warnings
    if len(blocks) > BLOCKS_SHOWN:
        shown = [b for b, worth in blocks if worth]
        hidden = len(blocks) - len(shown)
        blocks = shown
    else:
        blocks, hidden = [b for b, _ in blocks], 0
    if blocks or hidden:
        out += ['', ui.section('By case')]
        if hidden:
            out += ['', ui.style(f'{hidden} more improved or non-inferior with no cost change; '
                                 '`seatrial report --details` lists every one.', 'dim')]
        for block in blocks:
            out += [''] + block
    facts = [('pooled', line) for line in pooled] + [('', note[0].upper() + note[1:] + '.') for note in method]
    if total is not None:
        facts.append(('total cost', f'{total:.2f} USD'))
    if facts:
        out += ['', ui.section('Method'), ''] + ui.rows([(label, value if ui.ANSI.search(value) else
                                                          ui.style(value, 'dim')) for label, value in facts])
    return '\n'.join(out)


def terminal_details(summary):
    """The summary as the full per-arm table: valid trials, pass^k, wall time, turns, tool errors."""
    from seatrial import ui
    rows, notes = [], []
    head = (arms_pair(summary) or (None, None))[1]
    for case_id, entry in case_order(summary):
        for host, result in entry['hosts'].items():
            decision = result.get('decision') or {}
            for arm, s in result['arms'].items():
                label = arm_label(summary, arm)
                pow_k = s['pass_pow_k']
                rows.append([case_id, ui.style(host, 'cyan'), label, f"{s['valid']}/{s['trials']}",
                             primary_text(s, entry['primary']), f"{s['all_pass']}/{s['valid']}",
                             f"{pow_k['value']:.2f}" if pow_k['value'] is not None else '-',
                             s['wall_s_mean'] or '-', median_text(s, 'cost_usd', 4), median_text(s, 'num_turns'),
                             median_text(s, 'tool_errors'), effect_text(result) if decision and arm == head else '',
                             ui.verdict(verdict_text(result))
                             if decision and arm == head else ''])
                invalid = {k: v for k, v in s['statuses'].items() if k not in GRADED}
                if invalid:
                    notes.append(ui.warn(f'{case_id} {host} {label}: invalid trials {invalid}'))
                if s.get('isolation_warnings'):
                    notes.append(ui.warn(f"{case_id} {host} {label}: {s['isolation_warnings']} trials used skills "
                                         'from outside the plugin or of unknown source, or named the project path'))
            text = reading(result, gate_alpha(summary)) or decision.get('reason')  # Older summaries lack a reading.
            if text:
                notes.append(ui.info(f'{case_id} {host}: {text}'))
    for note in (model_note(summary), noise_note(summary), correction_note(summary), sequential_note(summary)):
        if note:
            notes.append(ui.info(note))
    notes += [ui.info(f'pooled by skill (reported, not gated): {line}') for line in pooled_lines(summary, code=False)]
    text = ui.table(['Case', 'Host', 'Arm', 'Valid', 'Primary', 'All', 'pass^k', 'Wall s', 'USD med', 'Turns',
                     'Tool err', 'Effect', 'Verdict'], rows)
    total = summary.get('cost_usd_total')
    footer = [ui.style(f'total cost USD {total:.2f}', 'dim')] if total is not None else []
    from seatrial import headline
    what, sure, step = headline.lines(summary)
    top = [ui.style(what, 'bold'), sure, f"{ui.style('Next:', 'bold')} {step}", '']
    return '\n'.join(top + [text] + notes + footer)


def runs(state, root=None):
    """Retained run directories under state, newest first, each with a short description.

    With root, keep only runs recorded for that project root; the state directory is shared."""
    from pathlib import Path
    import json
    found = []
    for work in sorted(Path(state).glob('*/records.jsonl'), reverse=True):
        work = work.parent
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines() if line.strip()]
        meta = {}
        for name in ('summary-regraded.json', 'summary.json', 'run.json'):
            if (work / name).exists():
                meta = json.loads((work / name).read_text())
                break
        if root is not None and meta.get('root') != str(root):
            continue
        costs = [r['cost_usd'] for r in records if isinstance(r.get('cost_usd'), (int, float))]
        found.append({'name': work.name, 'path': str(work), 'project': meta.get('project'),
                      'arms': meta.get('arms'), 'revisions': meta.get('revisions'),
                      'finished': f"{len(records)}/{meta.get('scheduled', '?')}",
                      'hosts': sorted({r['host'] for r in records}),
                      'cases': sorted({r['case_id'] for r in records}),
                      'passed': sum(1 for r in records if r.get('pass')),
                      'cost_usd': round(sum(costs), 4) if costs else None,
                      'summarized': (work / 'summary.json').is_file()})
    return found
