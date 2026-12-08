"""Formats for sharing a run outside the terminal: a README badge and a standalone HTML page.

Both read only a stored summary, so they work on any saved run, and neither changes a verdict.
"""
from html import escape
import json
import math
import re

from seatrial import __version__, headline, report

REPO = 'https://github.com/seatrial-sh/seatrial'
GUIDE = f'{REPO}/blob/main/docs/statistics.md#how-to-read-a-result'
LOGO = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 28 28"><g fill="none" stroke="#4FD1FF" '
        'stroke-width="2.4"><circle cx="14" cy="14" r="12"/><circle cx="14" cy="14" r="6.5" opacity=".6"/></g>'
        '<circle cx="14" cy="14" r="2.6" fill="#4FD1FF"/></svg>')

# Per status: the badge message, its shields.io color (hex without #), the headline label, and the CSS token
# for the status color. The pass-rate message and color are built from the counts.
STATUSES = {'regressed': ('regressed', 'FF7A59', 'REGRESSED', 'bad'),
            'improved': ('improved', '4FD1FF', 'IMPROVED', 'good'),
            'inconclusive': ('inconclusive', 'FFD166', 'INCONCLUSIVE', 'warn'),
            'non-inferior': ('no regression', '7CF5C8', 'NO REGRESSION', 'safe'),
            'stable': ('A/A stable', '7CF5C8', 'A/A STABLE', 'safe'),
            'noisy': ('A/A noisy', 'FFD166', 'A/A NOISY', 'warn'),
            'pass-rate': (None, None, 'PASS RATE', 'accent'),
            'empty': ('no results', '8BA3C1', 'NO RESULTS', 'muted'),
            'invalid': ('no verdict', '8BA3C1', 'NO VERDICT', 'muted')}
# Lowest pass rate for each color of a pass-rate badge, best first.
RATE_COLORS = ((0.9, '4FD1FF'), (0.75, '7CF5C8'), (0.5, 'FFD166'), (0.25, 'FFA36B'), (0, 'FF7A59'))
LABEL_COLOR = '0C1B2E'
# The CSS token of each verdict's color, and the order of the verdict counts under the headline.
VERDICT_TOKENS = {'regressed': 'bad', 'improved': 'good', 'non-inferior': 'hold', 'inconclusive': 'warn'}
TALLY = ('regressed', 'improved', 'non-inferior', 'inconclusive')


def badge(summary):
    """A shields.io endpoint document (https://shields.io/badges/endpoint-badge) for the run's outcome."""
    found = headline.status(summary)
    if found == 'pass-rate':
        passes, valid = headline.pass_rate(summary)
        shown = f'{passes / valid * 100:.0f}'
        message = f'{shown}% pass ({passes}/{valid})'
        # The color follows the rounded rate the message shows, so 89.5% reads 90% in the 90% color.
        color = next(c for floor, c in RATE_COLORS if int(shown) / 100 >= floor)
    else:
        message, color = STATUSES[found][:2]
        if found == 'non-inferior' and headline.small_run(summary):  # No drop seen, but a large one not ruled out.
            message += ' (small run)'
    if summary.get('stopped_early'):
        message += ' (partial)'
    return {'schemaVersion': 1, 'label': 'seatrial', 'message': message, 'color': color,
            'labelColor': LABEL_COLOR, 'logoSvg': LOGO}


def badge_json(summary):
    return json.dumps(badge(summary), indent=2)


def _inline(text):
    """Escaped text with Markdown `code` and **bold** as HTML."""
    text = escape(str(text), quote=False)
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    return re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', text)


def _pct(x):
    return f'{max(0.0, min(1.0, x)) * 100:.1f}%'


def _bar(s, primary, kind, label=None):
    """One pass-rate track: the Wilson 95% band and a tick at the rate, with the count after it.

    kind is base (before), head (after, in the verdict color --sr-c), or rate (a run without a comparison)."""
    valid = s['valid']
    passes = s['assertion_passes'][primary]
    arm = f'<span class="sr-arm">{escape(label)}</span>' if label else ''
    if not valid:
        return f'<span class="sr-bar sr-{kind}">{arm}<span class="sr-track"></span><span class="sr-count">0/0</span></span>'
    rate = passes / valid
    low, high = s.get('primary_ci') or (rate, rate)
    title = f'{label + " " if label else ""}{passes}/{valid}: {rate * 100:.0f}%, 95% range {low * 100:.0f}–{high * 100:.0f}%'
    return (f'<span class="sr-bar sr-{kind}" title="{escape(title)}">{arm}'
            f'<span class="sr-track" style="--lo:{_pct(low)};--w:{_pct(high - low)};--pt:{_pct(rate)}">'
            '<span class="sr-band"></span><span class="sr-tick"></span></span>'
            f'<span class="sr-count">{passes}/{valid}</span></span>')


def _results(summary):
    return [(case_id, host, entry, result) for case_id, entry in report.case_order(summary)
            for host, result in entry['hosts'].items()]


def _verdict(result):
    decision = result.get('decision') or {}
    return None if decision.get('reason') else decision.get('verdict')


def _assertions(summary, entry, result, arms, compared):
    """Per assertion: passes in each arm, and the p-value of the comparison. Only a compared pair marks the
    after arm up or down against the before arm."""
    decision = result.get('decision') or {}
    p_values = decision.get('adjusted_p_values') or decision.get('p_values') or {}
    names = list(entry.get('assertions') or arms[0][1]['assertion_passes'])
    head = ''.join(f'<th>{escape(report.arm_label(summary, arm))}</th>' for arm, _ in arms)
    rows = []
    for name in names:
        counts = [s['assertion_passes'].get(name) for _, s in arms]
        cells = []
        for index, ((arm, s), passes) in enumerate(zip(arms, counts)):
            trend = ''
            if compared and index == 1 and None not in counts and s['valid'] and arms[0][1]['valid']:
                before, after = counts[0] / arms[0][1]['valid'], passes / s['valid']
                trend = ' class="sr-down"' if after < before else ' class="sr-up"' if after > before else ''
            text = '-' if passes is None else f"{passes}/{s['valid']}"
            cells.append(f'<td{trend}>{text}</td>')
        p = p_values.get(name)
        label = escape(name) + (' <span class="sr-dim">(primary)</span>' if name == entry['primary'] else '')
        rows.append(f'<tr><td>{label}</td>{"".join(cells)}'
                    f'<td class="sr-dim">{f"p {p:.2g}" if p is not None else ""}</td></tr>')
    return (f'<table class="sr-assertions"><thead><tr><th>Assertions</th>{head}<th></th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def _numbers(summary, arms):
    """Valid trials, all pass, pass^k, cost, turns, and wall time per arm."""
    # k is min(3, valid trials), so arms with few valid trials can differ; then each value names its own k.
    ks = {s['pass_pow_k']['k'] for _, s in arms}

    def pow_k(s):
        value = s['pass_pow_k']
        if value['value'] is None:
            return '-'
        return f"{value['value']:.2f}" + ('' if len(ks) == 1 else f" (k={value['k']})")

    lines = (('valid trials', lambda s: f"{s['valid']}/{s['trials']}"),
             ('all assertions pass', lambda s: f"{s['all_pass']}/{s['valid']}"),
             (f'pass^{next(iter(ks))}' if len(ks) == 1 else 'pass^k', pow_k),
             ('cost median, USD', lambda s: report.median_text(s, 'cost_usd', 4)),
             ('turns median', lambda s: report.median_text(s, 'num_turns')),
             ('mean wall s', lambda s: f"{s['wall_s_mean'] or '-'}"))
    head = ''.join(f'<th>{escape(report.arm_label(summary, arm))}</th>' for arm, _ in arms)
    rows = ''.join(f'<tr><td class="sr-dim">{escape(name)}</td>'
                   + ''.join(f'<td>{escape(str(get(s)))}</td>' for _, s in arms) + '</tr>' for name, get in lines)
    return f'<table class="sr-numbers"><thead><tr><th>More numbers</th>{head}</tr></thead><tbody>{rows}</tbody></table>'


def _rows(summary):
    """One <details> per case and host: the summary line, then assertions, numbers, and the reading.
    Regressed rows start open."""
    pair = report.arms_pair(summary)
    alpha = report.gate_alpha(summary)
    rows = []
    for number, (case_id, host, entry, result) in enumerate(_results(summary), 1):
        verdict = _verdict(result)
        primary = entry['primary']
        arms = list(result['arms'].items())
        compared = bool(pair) and len(arms) == 2 and all(arm in pair for arm, _ in arms)
        if compared:
            arms.sort(key=lambda item: pair.index(item[0]))
            bars = _bar(arms[0][1], primary, 'base') + _bar(arms[1][1], primary, 'head')
            label = ', '.join(f"{word} {s['assertion_passes'][primary]}/{s['valid']}"
                              for word, (_, s) in zip(('before', 'after'), arms))
        else:
            many = len(arms) > 1
            bars = ''.join(_bar(s, primary, 'rate', report.arm_label(summary, arm) if many else None)
                           for arm, s in arms)
            label = ', '.join(f"{report.arm_label(summary, arm)} {s['assertion_passes'][primary]}/{s['valid']}"
                              for arm, s in arms)
        decision = result.get('decision') or {}
        effect = report.effect_text(result) if decision else ''
        if verdict:
            chip = f'<span class="sr-verdict" data-verdict="{verdict}">{escape(report.verdict_text(result))}</span>'
        else:
            chip = f'<span class="sr-verdict">{escape(decision.get("verdict") or "no verdict")}</span>' if decision else ''
        reading = report.reading(result, alpha) or decision.get('reason')
        token = VERDICT_TOKENS.get(verdict, 'muted' if compared else 'accent')
        rows.append(
            f'<details class="sr-row" data-case="{escape(case_id)}" data-host="{escape(host)}" '
            f'data-arm="{escape(report.arm_label(summary, arms[-1][0]))}" data-verdict="{verdict or ""}" '
            f'style="--sr-c:var(--sr-{token})"{" open" if verdict == "regressed" else ""}>'
            f'<summary><span class="sr-n">{number}</span><span class="sr-case">{escape(case_id)}</span>'
            f'<span class="sr-host">{escape(host)}</span>'
            f'<span class="sr-bars" aria-label="{escape(label)}">{bars}</span>'
            f'<span class="sr-effect">{escape(effect)}</span><span class="sr-chipcell">{chip}</span></summary>'
            f'<div class="sr-more"><div>{_assertions(summary, entry, result, arms, compared)}'
            + (f'<p class="sr-reading">{_inline(reading)}</p>' if reading else '')
            + f'</div><div>{_numbers(summary, arms)}</div></div></details>')
    return rows


def _sonar(summary):
    """An SVG placing each compared case by its primary effect: farther out is better, inside the dashed core
    is worse, a hollow blip is not settled. Numbers match the result rows. None without a comparison."""
    found = _results(summary)
    effects = [((r.get('decision') or {}).get('effect_primary') or {}).get('estimate') for *_, r in found]
    if not report.arms_pair(summary) or all(e is None for e in effects):
        return None
    n = len(found)
    parts = ['<svg class="sr-sonar" width="320" height="320" viewBox="0 0 320 320" role="img" '
             'aria-label="Sonar: each case placed by its effect">',
             '<circle class="sr-ring sr-outer" cx="160" cy="160" r="150"/><circle class="sr-ring" cx="160" cy="160" r="105"/>']
    for i in range(n):
        angle = i / n * 2 * math.pi - math.pi / 2 - math.pi / n
        parts.append(f'<line class="sr-spoke" x1="160" y1="160" x2="{160 + 150 * math.cos(angle):.1f}" '
                     f'y2="{160 + 150 * math.sin(angle):.1f}"/>')
    parts += ['<circle class="sr-core" cx="160" cy="160" r="60"/>',
              '<text class="sr-scale" x="155" y="20">+100</text>', '<text class="sr-scale" x="155" y="53">+50</text>',
              '<text class="sr-scale" x="155" y="98">0</text>']
    for i, ((case_id, host, _, result), e) in enumerate(zip(found, effects)):
        if e is None:
            continue
        points = max(-100.0, min(100.0, e * 100))
        radius = 60 + 0.9 * points if points >= 0 else 60 + 0.6 * points
        angle = i / n * 2 * math.pi - math.pi / 2
        x, y = 160 + radius * math.cos(angle), 160 + radius * math.sin(angle)
        verdict = _verdict(result)
        hollow = verdict not in ('improved', 'regressed', 'non-inferior')
        name = f'{i + 1}. {case_id} on {host}: {report.effect_text(result)}, {verdict or "no verdict"}'
        parts.append(f'<g class="sr-blip{" sr-hollow" if hollow else ""}" '
                     f'style="--sr-c:var(--sr-{VERDICT_TOKENS.get(verdict, "muted")})">'
                     f'<title>{escape(name)}</title><circle cx="{x:.1f}" cy="{y:.1f}" r="7"/>'
                     f'<text x="{x + 16 * math.cos(angle):.1f}" y="{y + 16 * math.sin(angle) + 4:.1f}">{i + 1}</text></g>')
    parts.append('</svg>')
    return ('<figure class="sr-radar">' + ''.join(parts)
            + '<figcaption>Farther out = better. Inside the dashed core = worse. Hollow = not settled.</figcaption>'
            '</figure>')


def _setup(summary):
    """Facts about the run as (label, value) pairs, leaving out local paths so the page can be shared."""
    facts = []
    arms = summary.get('arms') or []
    pair = report.arms_pair(summary)
    if arms:
        facts.append(('Arms', ' → '.join(report.arm_label(summary, a) for a in pair) if pair
                      else ', '.join(report.arm_label(summary, a) for a in arms)))
    who = headline.subject(summary) or ''
    if who.startswith('Your change to '):
        facts.append(('Changed', who[len('Your change to '):]))
    elif who.startswith('Switching from') or who == 'The model change':
        facts.append(('Changed', 'the model'))
    hosts = sorted({h for e in summary['cases'].values() for h in e['hosts']})
    if hosts:
        facts.append(('Hosts', ', '.join(hosts)))
    models = {}
    for found in report.run_models(summary):
        for host, model in (found or {}).items():
            if model and model not in models.setdefault(host, []):
                models[host].append(model)
    if models:
        facts.append(('Models', '; '.join(f"{h}: {', '.join(m)}" for h, m in sorted(models.items()))))
    if summary.get('n'):
        facts.append(('Trials', f"{summary['n']} per side" if pair else str(summary['n'])))
    total = summary.get('cost_usd_total')
    if total is not None:
        facts.append(('Cost', f'${total:.2f}'))
    return facts


def _counts(summary):
    """Verdict counts for the tally; a decision with a reason, such as too few valid trials, is no verdict,
    as in the headline and the badge."""
    found = [_verdict(r) for e in summary['cases'].values() for r in e['hosts'].values()]
    return [(v, found.count(v)) for v in report.VERDICT_ORDER if v != 'none' and found.count(v)]


def _notes(summary):
    notes = []
    for case_id, entry in report.case_order(summary):
        for host, result in entry['hosts'].items():
            for arm, s in result['arms'].items():
                label = report.arm_label(summary, arm)
                invalid = {k: v for k, v in s['statuses'].items() if k not in report.GRADED}
                if invalid:
                    shown = ', '.join(f'{v} {k}' for k, v in invalid.items())
                    notes.append(f'`{case_id}` on {host}, {label}: invalid trials ({shown}).')
                if s.get('isolation_warnings'):
                    notes.append(f"`{case_id}` on {host}, {label}: {s['isolation_warnings']} trials used skills "
                                 'from outside the plugin or of unknown source, or named the project path.')
    for note in (report.model_note(summary), report.noise_note(summary), report.correction_note(summary),
                 report.sequential_note(summary)):
        if note:
            notes.append(f'{note[0].upper()}{note[1:]}.')
    return notes


GUIDE_ITEMS = (
    ('Pass rate and its band', 'Trials where the main assertion passed, with a Wilson 95% range drawn as the '
     'band. Read the band, not the count: 7/10 fits anything from 40% to 89%.'),
    ('Verdict', 'Fisher\'s exact test on each assertion, the only gate. improved: the main assertion is better '
     'with p &lt; 0.05. regressed: any assertion is worse, or a zero-tolerance assertion newly failed. '
     'non-inferior: nothing dropped by more than two trials. inconclusive: anything else.'),
    ('Effect', 'After minus before, in percentage points, with a Newcombe 95% range. A range that spans zero '
     'cannot tell the direction.'),
    ('Underpowered', 'Too few trials to detect the change seen. The reading says how many per side would settle '
     'it. No detected effect is not evidence that both sides behave the same.'),
    ('All pass, pass^k', 'Trials where every assertion passed, and the chance that k runs in a row all pass: '
     'reliability, not only average success.'),
    ('Noise floor', 'How far the same setup drifts from itself in an A/A run. A change inside it may be chance.'),
)

DARK = ('--sr-bg:#07111F;--sr-grid:#0B1A2C;--sr-card:#0C1B2E;--sr-open:#0F2138;--sr-line:#1C3350;--sr-fg:#E6F1FF;'
        '--sr-soft:#B6C7DD;--sr-muted:#8BA3C1;--sr-accent:#4FD1FF;--sr-good:#4FD1FF;--sr-hold:#B6C7DD;'
        '--sr-safe:#7CF5C8;--sr-warn:#FFD166;--sr-bad:#FF7A59;--sr-on-color:#07111F;--sr-track:#07111F;'
        '--sr-base-band:#24507A;--sr-band:45%;--sr-core:10%')
LIGHT = ('--sr-bg:#F3F6FA;--sr-grid:#E6ECF3;--sr-card:#FFFFFF;--sr-open:#EAF3FA;--sr-line:#CBD6E3;--sr-fg:#0B1B2E;'
         '--sr-soft:#334A63;--sr-muted:#56697F;--sr-accent:#0A6E9C;--sr-good:#0A7DB4;--sr-hold:#56697F;'
         '--sr-safe:#0B7A5E;--sr-warn:#9A6700;--sr-bad:#C2410C;--sr-on-color:#FFFFFF;--sr-track:#EDF1F6;'
         '--sr-base-band:#C5D2E0;--sr-band:35%;--sr-core:7%')

# Every rule is scoped to .seatrial-report and every token is a --sr- custom property, so the report can be
# embedded in another page (the fragment) and restyled by overriding the tokens, without clashing either way.
# Dark is the default; light comes from prefers-color-scheme or data-theme="light".
STYLE = """
.seatrial-report{%(dark)s;
--sr-display:'Space Grotesk',ui-sans-serif,system-ui,-apple-system,'Segoe UI',sans-serif;
--sr-mono:ui-monospace,'IBM Plex Mono',SFMono-Regular,Menlo,Consolas,monospace}
@media (prefers-color-scheme:light){.seatrial-report:not([data-theme=dark]){%(light)s}}
.seatrial-report[data-theme=light]{%(light)s}
.seatrial-report{background-color:var(--sr-bg);color:var(--sr-fg);font:13px/1.55 var(--sr-mono);
background-image:linear-gradient(var(--sr-grid) 1px,transparent 1px),linear-gradient(90deg,var(--sr-grid) 1px,transparent 1px);
background-size:40px 40px;font-variant-numeric:tabular-nums}
.seatrial-report *{box-sizing:border-box}
.seatrial-report .sr-in{max-width:1100px;margin:0 auto;padding:40px;display:flex;flex-direction:column;gap:28px}
.seatrial-report h2{margin:0;font:700 22px/1.3 var(--sr-display)}
.seatrial-report a{color:var(--sr-accent)}
.seatrial-report a:focus-visible,.seatrial-report summary:focus-visible{outline:2px solid var(--sr-accent);outline-offset:2px}
.seatrial-report code{font:inherit;color:var(--sr-fg)}
.seatrial-report .sr-top{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
border-bottom:1px solid var(--sr-line);padding-bottom:16px}
.seatrial-report .sr-brand{display:flex;align-items:center;gap:12px}
.seatrial-report .sr-brand b{font:700 18px var(--sr-display)}
.seatrial-report .sr-tag{font-size:10px;letter-spacing:2px;text-transform:uppercase;color:var(--sr-muted);
border:1px solid var(--sr-line);padding:2px 8px}
.seatrial-report .sr-where{font-size:12px;color:var(--sr-muted)}
.seatrial-report .sr-hero{display:grid;grid-template-columns:minmax(0,1fr) 320px;gap:32px;align-items:center}
.seatrial-report .sr-hero.sr-solo{grid-template-columns:minmax(0,1fr)}
.seatrial-report .sr-headline{display:flex;flex-direction:column;gap:14px;background:var(--sr-card);
border:1px solid var(--sr-line);border-top:3px solid var(--sr-s);padding:22px 24px}
.seatrial-report .sr-headline p{margin:0;line-height:1.6}
.seatrial-report .sr-status{align-self:flex-start;font-size:11px;font-weight:700;letter-spacing:2px;
color:var(--sr-on-color);background:var(--sr-s);padding:3px 8px}
.seatrial-report .sr-headline .sr-result{font:700 26px/1.25 var(--sr-display)}
.seatrial-report .sr-sure{color:var(--sr-soft)}
.seatrial-report .sr-next{color:var(--sr-warn)}
.seatrial-report .sr-tally{display:flex;flex-wrap:wrap;gap:8px}
.seatrial-report .sr-tally span{display:flex;align-items:center;gap:6px;font-size:12px;border:1px solid var(--sr-line);
padding:4px 10px}
.seatrial-report .sr-tally i{width:8px;height:8px;border-radius:50%%;background:var(--sr-c)}
.seatrial-report .sr-radar{margin:0;display:flex;flex-direction:column;gap:8px;align-items:center}
.seatrial-report .sr-radar figcaption{font-size:11px;color:var(--sr-muted);text-align:center}
.seatrial-report .sr-ring,.seatrial-report .sr-spoke{fill:none;stroke:var(--sr-line)}
.seatrial-report .sr-ring.sr-outer{stroke:var(--sr-base-band)}
.seatrial-report .sr-core{fill:color-mix(in srgb,var(--sr-bad) var(--sr-core),transparent);stroke:var(--sr-bad);
stroke-dasharray:4 4}
.seatrial-report .sr-scale{font-size:10px;fill:var(--sr-muted);text-anchor:end}
.seatrial-report .sr-blip circle{fill:var(--sr-c);stroke:var(--sr-c);stroke-width:2}
.seatrial-report .sr-blip.sr-hollow circle{fill:var(--sr-card)}
.seatrial-report .sr-blip text{font-size:11px;fill:var(--sr-fg);text-anchor:middle}
.seatrial-report .sr-facts{margin:0;display:grid;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr);
border:1px solid var(--sr-line);background:var(--sr-card)}
.seatrial-report .sr-facts div{padding:12px 14px;border-right:1px solid var(--sr-line);display:flex;
flex-direction:column;gap:4px;min-width:0}
.seatrial-report .sr-facts div:last-child{border-right:0}
.seatrial-report .sr-facts dt{font-size:10px;letter-spacing:2px;text-transform:uppercase;color:var(--sr-muted)}
.seatrial-report .sr-facts dd{margin:0;font-weight:600;overflow-wrap:anywhere}
.seatrial-report .sr-section{display:flex;flex-direction:column;gap:12px}
.seatrial-report .sr-section>header{display:flex;justify-content:space-between;align-items:baseline;gap:12px;
flex-wrap:wrap}
.seatrial-report .sr-key{font-size:12px;color:var(--sr-muted)}
.seatrial-report .sr-key b{font-weight:400;color:var(--sr-fg)}
.seatrial-report .sr-key b.sr-was{color:var(--sr-muted)}
.seatrial-report .sr-table{display:flex;flex-direction:column;border:1px solid var(--sr-line);background:var(--sr-card)}
.seatrial-report .sr-cols,.seatrial-report .sr-row summary{display:grid;
grid-template-columns:34px minmax(0,1.3fr) 80px minmax(0,1.6fr) 150px 170px;gap:12px;align-items:center;
padding:12px 16px}
.seatrial-report .sr-cols{font-size:10px;letter-spacing:2px;color:var(--sr-muted);padding:10px 16px;
border-bottom:1px solid var(--sr-line)}
.seatrial-report .sr-row{border-bottom:1px solid var(--sr-line)}
.seatrial-report .sr-row:last-child{border-bottom:0}
.seatrial-report .sr-row[open]{background:var(--sr-open)}
.seatrial-report .sr-row summary{cursor:pointer;list-style:none}
.seatrial-report .sr-row summary::-webkit-details-marker{display:none}
.seatrial-report .sr-n{color:var(--sr-muted);white-space:nowrap}
.seatrial-report .sr-n::before{content:'▸ '}
.seatrial-report .sr-row[open] .sr-n::before{content:'▾ '}
.seatrial-report .sr-case{overflow-wrap:anywhere}
.seatrial-report .sr-host{color:var(--sr-soft)}
.seatrial-report .sr-bars{display:flex;flex-direction:column;gap:6px;min-width:0}
.seatrial-report .sr-bar{display:flex;align-items:center;gap:8px}
.seatrial-report .sr-arm{font-size:11px;color:var(--sr-muted);min-width:5em;overflow-wrap:anywhere}
.seatrial-report .sr-track{position:relative;flex:1;height:8px;background:var(--sr-track);
border:1px solid var(--sr-line)}
.seatrial-report .sr-band{position:absolute;top:0;bottom:0;left:var(--lo);width:var(--w);
background:color-mix(in srgb,var(--sr-c) var(--sr-band),transparent)}
.seatrial-report .sr-tick{position:absolute;top:-3px;bottom:-3px;width:3px;left:var(--pt);margin-left:-1.5px;
background:var(--sr-c)}
.seatrial-report .sr-base .sr-band{background:var(--sr-base-band)}
.seatrial-report .sr-base .sr-tick{background:var(--sr-muted)}
.seatrial-report .sr-rate{--sr-c:var(--sr-accent)}
.seatrial-report .sr-count{width:48px;text-align:right;font-size:12px}
.seatrial-report .sr-base .sr-count{color:var(--sr-muted)}
.seatrial-report .sr-head .sr-count{font-weight:700}
.seatrial-report .sr-effect{font-size:12px;color:var(--sr-c)}
.seatrial-report .sr-verdict{display:inline-block;font-size:11px;font-weight:700;padding:2px 8px;
border:1px solid var(--sr-c,var(--sr-muted));color:var(--sr-c,var(--sr-muted))}
.seatrial-report .sr-verdict[data-verdict=improved]{--sr-c:var(--sr-good)}
.seatrial-report .sr-verdict[data-verdict=regressed]{--sr-c:var(--sr-bad)}
.seatrial-report .sr-verdict[data-verdict=non-inferior]{--sr-c:var(--sr-hold)}
.seatrial-report .sr-verdict[data-verdict=inconclusive]{--sr-c:var(--sr-warn)}
.seatrial-report .sr-verdict[data-verdict=improved],.seatrial-report .sr-verdict[data-verdict=regressed]{
background:var(--sr-c);color:var(--sr-on-color)}
.seatrial-report .sr-more{display:grid;grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);gap:28px;
padding:4px 16px 20px 62px}
.seatrial-report .sr-more table{border-collapse:collapse;width:100%%;font-size:12px}
.seatrial-report .sr-more th{font-weight:400;font-size:10px;letter-spacing:2px;text-transform:uppercase;
color:var(--sr-muted);text-align:left;padding:0 8px 6px 0}
.seatrial-report .sr-more td{padding:6px 8px 6px 0;border-bottom:1px dotted var(--sr-line)}
.seatrial-report .sr-dim{color:var(--sr-muted)}
.seatrial-report td.sr-down{color:var(--sr-bad)}
.seatrial-report td.sr-up{color:var(--sr-good)}
.seatrial-report .sr-reading{margin:12px 0 0;font-size:12px;line-height:1.7;color:var(--sr-soft)}
.seatrial-report ul{margin:0;padding-left:18px;color:var(--sr-soft);line-height:1.7}
.seatrial-report .sr-guide{margin:0;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;
background:var(--sr-line);border:1px solid var(--sr-line)}
.seatrial-report .sr-guide div{background:var(--sr-bg);padding:14px 16px;display:flex;flex-direction:column;gap:6px}
.seatrial-report .sr-guide dt{font-weight:600}
.seatrial-report .sr-guide dd{margin:0;font-size:12px;line-height:1.6;color:var(--sr-muted)}
.seatrial-report .sr-guide-fold{display:none}
.seatrial-report .sr-small{margin:0;font-size:12px;color:var(--sr-muted)}
.seatrial-report footer{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;
border-top:1px solid var(--sr-line);padding-top:12px;font-size:12px;color:var(--sr-muted)}
.seatrial-report .sr-badge{display:flex;font-size:11px;font-weight:700}
.seatrial-report .sr-badge span{padding:3px 8px;background:#0C1B2E;color:#E6F1FF}
.seatrial-report .sr-badge span+span{color:#07111F}
@media (max-width:640px){
.seatrial-report .sr-in{padding:24px 16px;gap:22px}
.seatrial-report .sr-hero{grid-template-columns:minmax(0,1fr)}
.seatrial-report .sr-radar{display:none}
.seatrial-report .sr-headline{padding:18px}
.seatrial-report .sr-headline .sr-result{font-size:21px}
.seatrial-report .sr-facts{grid-auto-flow:row;grid-template-columns:repeat(2,minmax(0,1fr))}
.seatrial-report .sr-facts div{border-right:0;border-bottom:1px solid var(--sr-line)}
.seatrial-report .sr-cols{display:none}
.seatrial-report .sr-row{order:5}
.seatrial-report .sr-row[data-verdict=regressed]{order:1}
.seatrial-report .sr-row[data-verdict=inconclusive]{order:2}
.seatrial-report .sr-row[data-verdict=improved]{order:3}
.seatrial-report .sr-row[data-verdict=non-inferior]{order:4}
.seatrial-report .sr-row summary{grid-template-columns:auto minmax(0,1fr) auto;gap:8px 10px;padding:14px}
.seatrial-report .sr-host{grid-column:2;grid-row:2;font-size:12px}
.seatrial-report .sr-chipcell{grid-column:3;grid-row:1}
.seatrial-report .sr-bars,.seatrial-report .sr-effect{grid-column:1/-1}
.seatrial-report .sr-more{grid-template-columns:minmax(0,1fr);padding:4px 14px 18px}
.seatrial-report .sr-guide{display:none}
.seatrial-report .sr-guide-fold{display:block;border:1px solid var(--sr-line);background:var(--sr-card);padding:12px 14px}
.seatrial-report .sr-guide-fold summary{cursor:pointer;font-weight:600}
.seatrial-report .sr-guide-fold dl{margin:8px 0 0}
.seatrial-report .sr-guide-fold dd{margin:0 0 10px;font-size:12px;color:var(--sr-muted)}
}
""" % {'dark': DARK, 'light': LIGHT}


def fragment(summary):
    """The report as one <article> with its scoped <style>, to embed in another page. No scripts, no
    external files, no local paths. The root carries data-status and data-badge, each result row data-case,
    data-host, data-arm and data-verdict, so a host page can restyle or filter it; data-theme="light" or
    "dark" fixes the theme."""
    what, sure, step = headline.lines(summary)
    status = headline.status(summary)
    tag, token = STATUSES[status][2:]
    shield = badge(summary)
    message = shield['message']
    where = ' · '.join(x for x in (summary.get('project'), f"run {summary['created_at']}"
                                   if summary.get('created_at') else None) if x)
    parts = [f'<style>{STYLE}</style>',
             f'<article class="seatrial-report" data-status="{status}" data-badge="{escape(message)}" '
             f'style="--sr-s:var(--sr-{token})">', '<div class="sr-in">',
             '<header class="sr-top"><div class="sr-brand">'
             '<svg width="26" height="26" viewBox="0 0 28 28" aria-hidden="true"><g fill="none" '
             'stroke="var(--sr-accent)" stroke-width="1.5"><circle cx="14" cy="14" r="12"/>'
             '<circle cx="14" cy="14" r="7" opacity=".6"/></g><circle cx="14" cy="14" r="2.5" fill="var(--sr-accent)"/>'
             '</svg><b>seatrial</b><span class="sr-tag">Agent setup report</span></div>'
             + (f'<span class="sr-where">{escape(where)}</span>' if where else '') + '</header>']
    sonar = _sonar(summary)
    counts = dict(_counts(summary))
    tally = ''.join(f'<span><i style="--sr-c:var(--sr-{VERDICT_TOKENS[v]})"></i>{counts[v]} {v}</span>'
                    for v in TALLY if counts.get(v))
    parts += [f'<section class="sr-hero{"" if sonar else " sr-solo"}">', '<div class="sr-headline">',
              f'<span class="sr-status">{tag}</span>', f'<p class="sr-result">{_inline(what)}</p>',
              f'<p class="sr-sure">{_inline(sure)}</p>', f'<p class="sr-next">Next: {_inline(step)}</p>']
    if tally:
        parts.append(f'<div class="sr-tally">{tally}</div>')
    parts.append('</div>')
    if sonar:
        parts.append(sonar)
    parts.append('</section>')
    facts = _setup(summary)
    if facts:
        parts.append('<dl class="sr-facts">' + ''.join(f'<div><dt>{escape(k)}</dt><dd>{escape(v)}</dd></div>'
                                                       for k, v in facts) + '</dl>')
    rows = _rows(summary)
    if rows:
        compared = bool(report.arms_pair(summary))
        key = ('pass rate 0–100% · <b class="sr-was">▬ before</b> · <b>▬ after</b> · bands are 95% ranges'
               if compared else 'pass rate 0–100% · bands are 95% ranges')
        parts += ['<section class="sr-section"><header><h2>Results</h2>'
                  f'<span class="sr-key">{key}</span></header>', '<div class="sr-table">',
                  '<div class="sr-cols" aria-hidden="true"><span>#</span><span>CASE</span><span>HOST</span>'
                  f'<span>{"BEFORE → AFTER" if compared else "PASS RATE"}</span><span>EFFECT, 95%</span>'
                  '<span>VERDICT</span></div>'] + rows + ['</div></section>']
    pooled = report.pooled_lines(summary)
    if pooled:
        parts += ['<section class="sr-section"><header><h2>Pooled by skill</h2>'
                  '<span class="sr-key">reported, not gated</span></header><ul>'] + [
            f'<li>{_inline(line)}</li>' for line in pooled] + ['</ul></section>']
    notes = _notes(summary)
    if notes:
        parts += ['<section class="sr-section"><header><h2>Notes</h2></header><ul>'] + [
            f'<li>{_inline(n)}</li>' for n in notes] + ['</ul></section>']
    guide = ''.join(f'<div><dt>{escape(term)}</dt><dd>{text}</dd></div>' for term, text in GUIDE_ITEMS)
    folded = ''.join(f'<dt>{escape(term)}</dt><dd>{text}</dd>' for term, text in GUIDE_ITEMS)
    parts += ['<section class="sr-section"><h2>How to read this report</h2>', f'<dl class="sr-guide">{guide}</dl>',
              f'<details class="sr-guide-fold"><summary>Pass rate, verdict, effect and more</summary><dl>{folded}'
              '</dl></details>',
              f'<p class="sr-small">The method, the math and every rule: <a href="{GUIDE}">the statistics guide</a>.</p>',
              '</section>',
              f'<footer><span>Generated by <a href="{REPO}">seatrial</a> {escape(__version__)} from summary.json.'
              f'</span><span class="sr-badge" aria-label="badge: seatrial, {escape(message)}"><span>seatrial</span>'
              f'<span style="background:#{shield["color"]}">{escape(message)}</span></span></footer>', '</div>', '</article>']
    return '\n'.join(parts) + '\n'


def html(summary):
    """The run as one self-contained HTML page around the fragment: no scripts, no external files."""
    title = f"seatrial: {summary.get('project') or 'run'}" + (f" {summary['created_at']}"
                                                              if summary.get('created_at') else '')
    return '\n'.join(['<!doctype html>', '<html lang="en">', '<head>', '<meta charset="utf-8">',
                      '<meta name="viewport" content="width=device-width, initial-scale=1">',
                      f'<title>{escape(title)}</title>',
                      '<style>html{color-scheme:dark light}body{margin:0;background:#07111F}'
                      '@media (prefers-color-scheme:light){body{background:#F3F6FA}}'
                      '.seatrial-report{min-height:100vh}</style>',
                      '</head>', '<body>', fragment(summary) + '</body>', '</html>']) + '\n'
