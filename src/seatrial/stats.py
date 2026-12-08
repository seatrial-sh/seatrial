"""Statistics for small trial counts. Verdicts are advisory, not merge gates."""
from collections import Counter
from math import ceil, comb, erfc, exp, log, sqrt
from statistics import NormalDist

ALPHA = 0.05
CORRECTIONS = ('none', 'holm', 'bh')


def pass_at_k(n, c, k):
    """Chance that at least one of k trials passes, estimated from c passes in n trials."""
    if n == 0 or k > n:
        return None
    if n - c < k:
        return 1.0
    return 1 - comb(n - c, k) / comb(n, k)


def pass_pow_k(n, c, k):
    """Chance that all k trials pass (pass^k), estimated from c passes in n trials."""
    if n == 0 or k > n:
        return None
    return comb(c, k) / comb(n, k)


def wilson(c, n, z=1.96):
    """Wilson score interval (low, high) for c passes in n trials; None when n is 0."""
    if n == 0:
        return None
    rate, z2 = c / n, z * z
    centre = (rate + z2 / (2 * n)) / (1 + z2 / n)
    half = z / (1 + z2 / n) * sqrt(rate * (1 - rate) / n + z2 / (4 * n * n))
    return max(0.0, centre - half), min(1.0, centre + half)


def rate_difference(c1, n1, c2, n2, z=1.96):
    """Head minus base pass rate, (estimate, low, high), with the Newcombe hybrid score interval
    built from each arm's Wilson interval; base is c1 of n1, head c2 of n2. None when an arm is empty."""
    if n1 == 0 or n2 == 0:
        return None
    p1, p2 = c1 / n1, c2 / n2
    (l1, u1), (l2, u2) = wilson(c1, n1, z), wilson(c2, n2, z)
    estimate = p2 - p1
    return (estimate, max(-1.0, estimate - sqrt((p2 - l2) ** 2 + (u1 - p1) ** 2)),
            min(1.0, estimate + sqrt((u2 - p2) ** 2 + (p1 - l1) ** 2)))


def effect(c1, n1, c2, n2):
    """A rate_difference() as the stable summary entry, or None when an arm is empty."""
    difference = rate_difference(c1, n1, c2, n2)
    if difference is None:
        return None
    estimate, low, high = difference
    return {'estimate': estimate, 'ci': [low, high], 'level': 0.95, 'metric': 'rate_difference'}


def effect_text(entry):
    """An effect() entry in percentage points, for example `−30 pp (−60 to +4)`."""
    def points(x):
        # One significant digit near 0, so a nonzero bound never prints as −0 or +0.
        value = x * 100
        return (f'{value:+.1g}' if 0 < abs(value) < 1 else f'{value:+.0f}').replace('-', '−')
    return f"{points(entry['estimate'])} pp ({points(entry['ci'][0])} to {points(entry['ci'][1])})"


def trials_needed(p1, p2, alpha=ALPHA, z_power=0.8416):
    """Approximate trials per arm for a two-sided test at alpha to detect p1 versus p2 with 80% power.

    Normal approximation; Fisher's exact test is conservative, so treat the result as a floor.
    None when the rates are equal."""
    if p1 == p2:
        return None
    mean = (p1 + p2) / 2
    z_alpha = NormalDist().inv_cdf(1 - alpha / 2)
    root = z_alpha * sqrt(2 * mean * (1 - mean)) + z_power * sqrt(p1 * (1 - p1) + p2 * (1 - p2))
    return ceil(root * root / (p1 - p2) ** 2)


def detectable_change(rate, n, alpha=ALPHA):
    """Smallest change from rate that n trials per arm detect at alpha with 80% power, in at least one
    direction (a gain from a high rate may not fit below 1); None when no change within 0..1 is."""
    for points in range(1, 101):
        for other in (rate + points / 100, rate - points / 100):
            if 0 <= other <= 1 and trials_needed(rate, other, alpha) <= n:
                return points / 100
    return None


# Evidence levels, from the rule that set the verdict. Stable values for tools that parse summaries.
EVIDENCE = ('zero_tolerance', 'strong', 'significant', 'not_significant', 'insufficient_trials')
# Qualifiers that limit what a verdict claims; interpret() and report.correct() add them.
#   underpowered  non-inferior, but the run cannot rule out a large drop: no drop of SMALL_RUN or less is
#                 detectable at these trials
#   setup_unused  the head arm mounts skills, but they loaded in fewer than half of its valid trials
#   flaky_base    a zero-tolerance regression whose assertion also failed without the change: in the base
#                 arm on another host of the run, or in earlier base trials of the case (trend history),
#                 and nothing else (another new zero-tolerance failure, a significant drop) shows a regression
QUALIFIERS = ('underpowered', 'setup_unused', 'flaky_base')
# Above this detectable change (as a fraction), a non-inferior run is too small to call a change safe.
SMALL_RUN = 0.5


def rate(c, n):
    """Pass count, rate, 95% Wilson interval, and margin (half the interval width) for c of n."""
    if not n:
        return {'passes': c, 'valid': n, 'rate': None, 'ci': None, 'margin': None}
    low, high = wilson(c, n)
    return {'passes': c, 'valid': n, 'rate': round(c / n, 4), 'ci': [round(low, 4), round(high, 4)],
            'margin': round((high - low) / 2, 4)}


def percent(r):
    """A rate() as text, for example `7/10 (40–89%)`."""
    text = f"{r['passes']}/{r['valid']}"
    return f"{text} ({r['ci'][0] * 100:.0f}–{r['ci'][1] * 100:.0f}%)" if r.get('ci') else text


def interpret(assertions, primary, base, head, decision, alpha=ALPHA, test_alpha=None, rerun_alpha=None):
    """Read a decide() verdict together with the primary pass rates and their 95% Wilson
    intervals, and say how many trials would settle a non-significant result.

    Advisory only: the verdict and its Fisher gate stay with decide(). Evidence uses the gate
    p-value: the adjusted one when a correction ran. test_alpha is the per-test threshold for
    trial counts, for example alpha divided by the correction family. Returns stable fields
    for tools plus `explanation` and `recommendation` text rendered from them. rerun_alpha, for a
    sequential run, sizes the recommended rerun as a fixed-n run at that threshold."""
    test_alpha = test_alpha or alpha
    nb, nh = base['valid'], head['valid']
    verdict = decision['verdict']
    b, h = rate(base['assertion_passes'][primary], nb), rate(head['assertion_passes'][primary], nh)
    result = {'verdict': verdict, 'evidence': 'insufficient_trials', 'deciding_assertion': None,
              'deciding_p_value': None,
              'primary': {'assertion': primary, 'base': b, 'head': h, 'difference': None, 'p_value': None,
                          'intervals_overlap': None},
              'underpowered': False, 'trials_needed': None, 'detectable_change': None, 'qualifiers': [],
              'alpha': round(test_alpha, 6), 'explanation': None, 'recommendation': None}
    if decision.get('reason'):
        result['explanation'] = f"Not compared: {decision['reason']}."
        result['recommendation'] = 'Fix the causes of the invalid trials, then run again.'
        return result
    adjusted = decision.get('adjusted_p_values') or {}

    def gate(a):
        return adjusted.get(a, decision['p_values'][a])

    def p_text(a):
        raw = decision['p_values'][a]
        changed = a in adjusted and adjusted[a] != raw
        return f'Fisher p = {raw:.3f}' + (f', adjusted p = {adjusted[a]:.3f}' if changed else '')

    p = gate(primary)
    n = min(nb, nh)
    overlap = b['ci'][0] <= h['ci'][1] and h['ci'][0] <= b['ci'][1]
    difference = h['rate'] - b['rate']
    needed = trials_needed(b['rate'], h['rate'], test_alpha)
    result['primary'].update(difference=round(difference, 4), p_value=p, intervals_overlap=overlap)
    result.update(trials_needed=needed, detectable_change=detectable_change(b['rate'], n, test_alpha))
    rates = f'`{primary}` passed {percent(b)} in base and {percent(h)} in head'
    if verdict == 'regressed' and decision['new_zero_tolerance_failures']:
        names = ', '.join(f'`{a}`' for a in decision['new_zero_tolerance_failures'])
        result.update(evidence='zero_tolerance', deciding_assertion=decision['new_zero_tolerance_failures'][0])
        result['explanation'] = (f'{names} passed in every base trial and failed in at least one head trial; '
                                 'one failure of a zero-tolerance assertion is a regression.')
    elif verdict in ('regressed', 'improved'):
        a = decision['significantly_worse'][0] if verdict == 'regressed' else primary
        strong = gate(a) < alpha / 5
        result.update(evidence='strong' if strong else 'significant', deciding_assertion=a,
                      deciding_p_value=gate(a))
        moved = (f"`{a}` fell from {percent(rate(base['assertion_passes'][a], nb))} in base to "
                 f"{percent(rate(head['assertion_passes'][a], nh))} in head" if verdict == 'regressed' else rates)
        result['explanation'] = (f'{moved}; {p_text(a)}: a change this large would happen by chance less '
                                 f'than {(alpha / 5 if strong else alpha) * 100:.2g}% of the time if the '
                                 'revisions behaved the same.')
    elif blocking := [a for a, kind in assertions.items() if kind == 'zero' and head['assertion_passes'][a] < nh]:
        # Head fails a zero-tolerance assertion that base also failed: no regression, but no other verdict.
        names = ', '.join(f'`{a}`' for a in blocking)
        result.update(evidence='zero_tolerance', deciding_assertion=blocking[0], trials_needed=None,
                      detectable_change=None)
        result['explanation'] = (f'{names} failed in head, and in base too, so the failure is not new; a '
                                 'zero-tolerance failure in head rules out `improved` and `non-inferior`. '
                                 f'{rates[0].upper()}{rates[1:]}; {p_text(primary)}.')
        result['recommendation'] = f'Fix {names} first; more trials do not change this verdict.'
    else:
        # Not significant. For `inconclusive`, an assertion dropped by more than two trials' worth.
        if verdict == 'inconclusive':
            a = min(assertions, key=lambda x: head['assertion_passes'][x] / nh - base['assertion_passes'][x] / nb)
            b, h = rate(base['assertion_passes'][a], nb), rate(head['assertion_passes'][a], nh)
            p, difference = gate(a), h['rate'] - b['rate']
            needed = trials_needed(b['rate'], h['rate'], test_alpha)
            result.update(trials_needed=needed, detectable_change=detectable_change(b['rate'], n, test_alpha))
            rates = (f'`{a}` dropped from {percent(b)} in base to {percent(h)} in head, more than two trials\' '
                     'worth')
        else:
            a = primary
        result.update(evidence='not_significant', deciding_assertion=a, deciding_p_value=p)
        result['explanation'] = (f"{rates}; {p_text(a)} is not significant, so this run cannot tell the "
                                 'revisions apart' + (f" on `{a}`." if a != primary else
                                                      f"; the 95% intervals {'overlap' if overlap else 'do not overlap'}."))
        if verdict == 'non-inferior':
            result['explanation'] += " No assertion dropped by more than two trials' worth."
        # Equal rates leave nothing to size: a clean regression guard already holds.
        result['underpowered'] = needed is not None and needed > n
        detectable = result['detectable_change']
        # Not result['underpowered']: any small observed difference needs more trials than ran, even when
        # the run could have caught a large drop, and that is what this qualifier and the badge claim.
        if verdict == 'non-inferior' and (detectable is None or detectable > SMALL_RUN):
            # The 2-trial margin is a point rule, not a bound: say when the run is too small to back it.
            result['qualifiers'].append('underpowered')
    if 'verdict_uncorrected' in decision:
        result['explanation'] += (f" Without the multiple-comparison correction the verdict would be "
                                  f"`{decision['verdict_uncorrected']}`.")
    threshold = f' at alpha {test_alpha:.3g}' if test_alpha != ALPHA else ''
    rerun = ''
    if result['underpowered'] and rerun_alpha:
        # More looks shrink the per-look threshold, so a larger sequential run would stay underpowered.
        needed = trials_needed(b['rate'], h['rate'], rerun_alpha)
        threshold = f' at alpha {rerun_alpha:.3g}' if rerun_alpha != ALPHA else ''
        rerun = ' in a fixed-n run without `--sequential`'
    if result['underpowered'] and needed > 1000:
        smallest = result['detectable_change']
        result['recommendation'] = (f'A {difference * 100:+.0f}-point change needs more than 1000 trials per '
                                    f'revision to detect with 80% power{threshold}'
                                    + (f'; at {n} valid trials this run detects changes of about '
                                       f'{smallest * 100:.0f} points or more, in at least one direction.'
                                       if smallest else '.'))
    elif result['underpowered']:
        result['recommendation'] = (f'Run about {needed} valid trials per revision{rerun} (`--n {needed}` or more, '
                                    'since invalid trials do not count; raise `[limits] max_n` first if it is '
                                    f'lower) to detect a {difference * 100:+.0f}-point change with 80% power{threshold}.')
    return result


def fisher(a, n1, b, n2):
    """Two-sided Fisher exact p-value for a/n1 versus b/n2 successes."""
    total, k = n1 + n2, a + b
    if total == 0:
        return 1.0

    def probability(x):
        return comb(n1, x) * comb(n2, k - x) / comb(total, k)

    observed = probability(a)
    return min(1.0, sum(probability(x) for x in range(max(0, k - n2), min(n1, k) + 1)
                        if probability(x) <= observed * (1 + 1e-9)))


def min_attainable_p(a, n1, b, n2):
    """The smallest Fisher p-value any table with these margins can reach.

    A test whose minimum is at or above alpha can never be significant; leaving it
    out of a correction family keeps the correction from over-penalizing (Tarone).
    The hypergeometric is unimodal, so the minimum sits at one of the two extreme tables."""
    k = a + b
    low, high = max(0, k - n2), min(n1, k)
    return min(fisher(low, n1, k - low, n2), fisher(high, n1, k - high, n2))


def _u_statistic(base, head):
    """Mann-Whitney U for base, with the pooled value counts used for the tie correction."""
    counts = Counter(base + head)
    ranks, position = {}, 1
    for value, count in sorted(counts.items()):
        ranks[value] = position + (count - 1) / 2
        position += count
    return sum(ranks[v] for v in base) - len(base) * (len(base) + 1) / 2, counts


def rank_shift(base, head):
    """'higher' or 'lower' when head values rank above or below base, 'none' when balanced, None when an arm
    is empty. This is the direction the Mann-Whitney test measures; medians can point the other way."""
    if not base or not head:
        return None
    u, _ = _u_statistic(base, head)
    middle = len(base) * len(head) / 2
    return 'none' if u == middle else 'lower' if u > middle else 'higher'


def mann_whitney(base, head):
    """Two-sided rank test with normal approximation, ties, and continuity correction."""
    if not base or not head:
        return None
    u, counts = _u_statistic(base, head)
    nb, nh = len(base), len(head)
    total = nb + nh
    ties = sum(t ** 3 - t for t in counts.values())
    variance = nb * nh / 12 * (total + 1 - ties / (total * (total - 1)))
    if variance == 0:
        return 1.0
    distance = max(0, abs(u - nb * nh / 2) - 0.5)
    return erfc(distance / sqrt(2 * variance))


def holm(p_values):
    """Holm step-down adjusted p-values, in input order; controls the family-wise error rate."""
    m = len(p_values)
    adjusted, running = [0.0] * m, 0.0
    for rank, index in enumerate(sorted(range(m), key=lambda i: p_values[i])):
        running = max(running, min(1.0, (m - rank) * p_values[index]))
        adjusted[index] = running
    return adjusted


def benjamini_hochberg(p_values):
    """Benjamini-Hochberg adjusted p-values, in input order; controls the false discovery rate."""
    m = len(p_values)
    adjusted, running = [0.0] * m, 1.0
    for rank, index in reversed(list(enumerate(sorted(range(m), key=lambda i: p_values[i]), start=1))):
        running = min(running, m * p_values[index] / rank)
        adjusted[index] = min(1.0, running)
    return adjusted


def adjust(p_values, method):
    """Adjusted p-values for one family of tests; method is one of CORRECTIONS."""
    if method == 'holm':
        return holm(p_values)
    if method == 'bh':
        return benjamini_hochberg(p_values)
    if method == 'none':
        return list(p_values)
    raise ValueError(f'unknown correction {method!r}; choose one of {", ".join(CORRECTIONS)}')


def decide(assertions, primary, base, head, n, adjusted=None, alpha=ALPHA, margin_n=None):
    """Compare two arms of one case on one host.

    base and head hold 'valid' (graded trials) and 'assertion_passes' ({id: count}).
    adjusted maps each assertion to a corrected p-value; when given, the Fisher
    thresholds below use it in place of the raw p-value. alpha replaces 0.05, for
    example with the per-look threshold of a sequential run. margin_n sets the
    non-inferiority margin when it differs from n, such as the planned n of a case
    that stopped early.
    - regressed: a zero-tolerance assertion newly fails, or any assertion is
      significantly worse (Fisher p < 0.05).
    - improved: the primary assertion is significantly better and head has no
      zero-tolerance failure.
    - non-inferior: no assertion drops by more than two trials' worth.
    - inconclusive: otherwise, or fewer than 80% of trials are valid in an arm.
    """
    minimum = max(1, ceil(0.8 * n))
    if base['valid'] < minimum or head['valid'] < minimum:
        return {'verdict': 'inconclusive', 'reason': f'fewer than {minimum} valid trials in an arm'}
    nb, nh = base['valid'], head['valid']
    bp, hp = base['assertion_passes'], head['assertion_passes']
    p = {a: fisher(bp[a], nb, hp[a], nh) for a in assertions}  # Full precision; round only for display.
    new_zero = [a for a, kind in assertions.items() if kind == 'zero' and hp[a] < nh and bp[a] == nb]
    gate = adjusted if adjusted is not None else p
    worse = [a for a in assertions if bp[a] / nb > hp[a] / nh and gate[a] < alpha]
    zero_fail_head = any(hp[a] < nh for a, kind in assertions.items() if kind == 'zero')
    if new_zero or worse:
        verdict = 'regressed'
    elif hp[primary] / nh > bp[primary] / nb and gate[primary] < alpha and not zero_fail_head:
        verdict = 'improved'
    elif not zero_fail_head and all(hp[a] / nh >= bp[a] / nb - 2 / (margin_n or n) for a in assertions):
        verdict = 'non-inferior'
    else:
        verdict = 'inconclusive'
    sizes = {a: effect(bp[a], nb, hp[a], nh) for a in assertions}  # Reported, never gated.
    result = {'verdict': verdict, 'p_values': p, 'new_zero_tolerance_failures': new_zero,
              'significantly_worse': worse, 'effect': sizes, 'effect_primary': sizes[primary]}
    if adjusted is not None:
        result['adjusted_p_values'] = dict(adjusted)
    return result


def look_threshold(looks, alpha=ALPHA):
    """Bonferroni alpha spending: each look tests at alpha / number of looks."""
    return alpha / len(looks)


def sequential_step(assertions, primary, base, head, looks, index, alpha=ALPHA, family=1):
    """Decide whether one case and host stops after look `index` of a sequential run.

    Returns {n, p_values, threshold, outcome, reason}; outcome is 'stop' or 'continue',
    and reason is zero_tolerance, significant, futility, or max_n when it stops.
    `family` is the most tests a later correction can adjust across; the stop gate divides
    the threshold by it, so a Holm or BH adjusted p-value still passes after a stop.
    Futility asks whether the remaining trials could still move a Fisher test past the
    undivided per-look threshold, the loosest one a correction can apply; it does not
    wait for a later zero-tolerance failure."""
    look, last = looks[index], index == len(looks) - 1
    reachable = look_threshold(looks, alpha)
    threshold = reachable / family
    step = {'n': look, 'p_values': {}, 'threshold': threshold, 'outcome': 'continue', 'reason': None}

    def stop(reason):
        return dict(step, outcome='stop', reason=reason)

    minimum = max(1, ceil(0.8 * look))
    if base['valid'] < minimum or head['valid'] < minimum:
        return stop('max_n') if last else step
    nb, nh = base['valid'], head['valid']
    bp, hp = base['assertion_passes'], head['assertion_passes']
    step['p_values'] = {a: fisher(bp[a], nb, hp[a], nh) for a in assertions}
    if any(kind == 'zero' and hp[a] < nh and bp[a] == nb for a, kind in assertions.items()):
        return stop('zero_tolerance')
    if decide(assertions, primary, base, head, look, alpha=threshold)['verdict'] in ('regressed', 'improved'):
        return stop('significant')
    if last:
        return stop('max_n')
    more = looks[-1] - look
    can_improve = fisher(bp[primary], nb + more, hp[primary] + more, nh + more) < reachable and \
        (hp[primary] + more) / (nh + more) > bp[primary] / (nb + more)
    can_regress = any(fisher(bp[a] + more, nb + more, hp[a], nh + more) < reachable and
                      (bp[a] + more) / (nb + more) > hp[a] / (nh + more) for a in assertions)
    return step if can_improve or can_regress else stop('futility')


# A pooled skill verdict: one test across a skill's cases and hosts on each case's primary assertion.
# A table is (base passes, base valid, head passes, head valid), the argument order of fisher().


def informative(table):
    """True when a table can move a stratified test: both arms have trials and the pooled
    trials hold at least one pass and one failure."""
    c1, n1, c2, n2 = table
    return n1 > 0 and n2 > 0 and 0 < c1 + c2 < n1 + n2


def _head_passes(table):
    """The exact null distribution of head passes in one table given its margins: {x: probability}."""
    c1, n1, c2, n2 = table
    k, total = c1 + c2, n1 + n2
    return {x: comb(n2, x) * comb(n1, k - x) / comb(total, k) for x in range(max(0, k - n1), min(n2, k) + 1)}


def _convolution(tables):
    """The exact null distribution of total head passes across independent tables: {t: probability}."""
    result = {0: 1.0}
    for table in tables:
        step, support = {}, _head_passes(table).items()
        for t, p in result.items():
            for x, q in support:
                step[t + x] = step.get(t + x, 0.0) + p * q
        result = step
    return result


def _two_sided(distribution, observed):
    """Sum of the probabilities at or below the observed one, Fisher's two-sided rule."""
    limit = distribution[observed] * (1 + 1e-9)
    return min(1.0, sum(p for p in distribution.values() if p <= limit))


def stratified_exact(tables):
    """Two-sided exact conditional test of a common odds ratio of 1 across 2x2 tables.

    Conditions on every table's margins, so total head passes follows a convolution of
    hypergeometric distributions; the p-value sums the totals no more likely than the observed
    one, as fisher() does. With one table it equals fisher(). None without an informative table."""
    return _stratified(tables)[0]


def stratified_min_attainable_p(tables):
    """The smallest p-value stratified_exact() can reach with these margins, or None.

    Each hypergeometric is log-concave, and so is their convolution, so the minimum sits at
    one of the two extreme totals, as in min_attainable_p()."""
    return _stratified(tables)[1]


def _stratified(tables):
    """(stratified_exact p, its minimum attainable p) from one convolution; (None, None) when empty."""
    tables = [t for t in tables if informative(t)]
    if not tables:
        return None, None
    distribution = _convolution(tables)
    return (_two_sided(distribution, sum(t[2] for t in tables)),
            min(_two_sided(distribution, min(distribution)), _two_sided(distribution, max(distribution))))


def cochran_mantel_haenszel(tables):
    """Cochran-Mantel-Haenszel chi-square (1 df, with continuity correction) and its p-value, as
    (statistic, p); None without an informative table. The large-sample twin of stratified_exact()."""
    tables = [t for t in tables if informative(t)]
    if not tables:
        return None
    deviation = variance = 0.0
    for c1, n1, c2, n2 in tables:
        total, passes = n1 + n2, c1 + c2
        deviation += c2 - n2 * passes / total
        variance += n1 * n2 * passes * (total - passes) / (total * total * (total - 1))
    # Yates's half is subtracted only when it does not cross zero, as R's mantelhaen.test does.
    statistic = (abs(deviation) - (0.5 if abs(deviation) >= 0.5 else 0.0)) ** 2 / variance
    return statistic, erfc(sqrt(statistic / 2))


def mantel_haenszel_odds_ratio(tables, z=1.96):
    """Mantel-Haenszel common odds ratio of passing in head against base, with the 95% interval
    from the Robins-Breslow-Greenland variance of its log, as (estimate, low, high).

    The estimate is None when it is unbounded (no table has a head failure beside a base pass);
    low and high are None when the estimate is 0 or unbounded. None without an informative table."""
    tables = [t for t in tables if informative(t)]
    if not tables:
        return None
    r_sum = s_sum = pr = ps_qr = qs = 0.0
    for c1, n1, c2, n2 in tables:
        a, b, c, d, total = c2, n2 - c2, c1, n1 - c1, n1 + n2  # a, b: head pass, fail; c, d: base.
        r, s = a * d / total, b * c / total
        p, q = (a + d) / total, (b + c) / total
        r_sum, s_sum = r_sum + r, s_sum + s
        pr, ps_qr, qs = pr + p * r, ps_qr + p * s + q * r, qs + q * s
    if s_sum == 0:
        return None, None, None
    if r_sum == 0:
        return 0.0, None, None
    estimate = r_sum / s_sum
    half = z * sqrt(pr / (2 * r_sum ** 2) + ps_qr / (2 * r_sum * s_sum) + qs / (2 * s_sum ** 2))
    return estimate, exp(log(estimate) - half), exp(log(estimate) + half)


def pool(tables):
    """The pooled comparison of one skill's tables: totals, the exact test, CMH, and the odds ratio.

    Leaves out tables that cannot inform the test and counts them in `strata_excluded`.
    `shift` is where head passes fall against their null expectation, the direction the exact
    test measures: higher, lower, or none."""
    used = [t for t in tables if informative(t)]
    observed = sum(t[2] for t in used)
    expected = sum(t[3] * (t[0] + t[2]) / (t[1] + t[3]) for t in used)
    odds = mantel_haenszel_odds_ratio(used)
    chi = cochran_mantel_haenszel(used)
    p_value, floor = _stratified(used)
    return {'strata': len(used), 'strata_excluded': len(tables) - len(used),
            'base': {'passes': sum(t[0] for t in used), 'valid': sum(t[1] for t in used)},
            'head': {'passes': observed, 'valid': sum(t[3] for t in used)},
            'expected_head_passes': round(expected, 4) if used else None,
            'shift': None if not used else 'none' if abs(observed - expected) < 1e-9
            else 'higher' if observed > expected else 'lower',
            'p_value': p_value, 'min_attainable_p': floor,
            'cmh': {'statistic': chi[0], 'p_value': chi[1]} if chi else None,
            'odds_ratio': None if odds is None else {
                'estimate': odds[0], 'ci': None if odds[1] is None else [odds[1], odds[2]],
                'level': 0.95, 'method': 'mantel_haenszel'}}


def pooled_verdict(entry, gate_p, alpha=ALPHA):
    """improved or regressed when the gate p-value of the pooled test is below alpha, in the
    direction of `shift`; inconclusive otherwise, or without an informative table."""
    if gate_p is None or gate_p >= alpha or entry['shift'] in (None, 'none'):
        return 'inconclusive'
    return 'improved' if entry['shift'] == 'higher' else 'regressed'
