"""Results across runs: one history row per case, host, and arm, and the trend series built from them.

Each finished `run` or `compare` appends its rows to `<state>/history.jsonl`. Projects
can share a state directory, so every row names its project root and `trend` reads only
the current project's rows. A row is a summary of one arm, not its trials; the run
directory, while it is retained, holds the trials.
"""
import datetime
import json
import math
from pathlib import Path

from seatrial import arms as named, config, stats

FILENAME = 'history.jsonl'
SCHEMA = 1
# Identity fields whose change `trend` marks, in the order the markers print.
MARKED = (('setup', 'arm'), ('mcp', 'mcp'), ('skill_tree', 'skill'), ('files_sha256', 'files'),
          ('grader_sha256', 'case'), ('fixture_sha256', 'fixture'), ('model', 'model'), ('cli_version', 'cli'))
FORMATS = ('table', 'markdown', 'markdown-tables')
# Marked fields older rows lack; a row that first carries one is not a change. Absent, not None:
# None means no servers or no files, so an arm that starts mounting files is marked.
ADDED = ('setup', 'mcp', 'files_sha256')
# Marked only in the series of a named arm: an unnamed arm's setup is its revision, already in the row.
NAMED_ONLY = ('setup',)
# Fields trend needs; a row without them is counted as unreadable.
REQUIRED = ('date', 'root', 'case_id', 'host', 'arm', 'valid', 'primary_passes', 'all_pass')


def path():
    """The history file of the active configuration."""
    return Path(config.current().state) / FILENAME


def _first(records, key):
    """The value most trials of a group report; trials of one arm share it unless a run was edited."""
    values = [r.get(key) for r in records if r.get(key) is not None]
    return max(values, key=values.count) if values else None  # A tie keeps the first trial's value.


def rows(summary, records, work, command, date=None):
    """The history rows of one finished run: one per case, host, and arm in its summary."""
    date = date or datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')
    trees = summary.get('skill_trees') or {}
    setups = summary.get('setups') or {}
    head = (named.pair(summary) or (None, None))[1]
    found = []
    for case_id, entry in summary['cases'].items():
        for host, result in entry['hosts'].items():
            verdict = (result.get('decision') or {}).get('verdict')
            for arm, s in result['arms'].items():
                group = [r for r in records if r['case_id'] == case_id and r['host'] == host and r['arm'] == arm]
                revision = (summary.get('revisions') or {}).get(arm) or {}
                primary = entry['primary']
                found.append({
                    'schema': SCHEMA, 'date': date, 'root': summary.get('root'), 'project': summary.get('project'),
                    'command': command, 'run_dir': str(work), 'stopped_early': bool(summary.get('stopped_early')),
                    'case_id': case_id, 'arm_name': (setups.get(arm) or {}).get('name'),
                    'setup': named.fields(setups[arm]) if arm in setups else None, 'skill': entry['skill'], 'case_version': entry['identity']['version'],
                    'grader_sha256': entry['identity']['grader_sha256'],
                    'fixture_sha256': entry['identity'].get('fixture_sha256'), 'host': host, 'arm': arm,
                    'revision': {k: revision.get(k) for k in ('name', 'sha', 'dirty') if k in revision},
                    'files_sha256': revision.get('instructions'),
                    'skill_tree': (trees.get(arm) or {}).get(entry['skill']),
                    'mcp': revision.get('mcp'),  # The arm's MCP configuration and server files, hashed.
                    'model': _first(group, 'model') or ((summary.get('arm_models') or {}).get(arm) or {}).get(host)
                             or (summary.get('models') or {}).get(host),  # A trial that never started has no model.
                    'cli_version': _first(group, 'cli_version') or (summary.get('cli_versions') or {}).get(host),
                    'effort': _first(group, 'effort'), 'trigger': _first(group, 'trigger'),
                    'trials': s['trials'], 'valid': s['valid'], 'primary': primary,
                    'primary_passes': s['assertion_passes'][primary], 'primary_ci': s['primary_ci'],
                    'assertion_passes': s['assertion_passes'], 'all_pass': s['all_pass'],
                    'cost_usd_total': s.get('cost_usd_total'), 'cost_usd_median': s.get('cost_usd_median'),
                    'seatrial_version': summary.get('seatrial_version'),  # None for runs before 0.7.2.
                    'label': summary.get('label'),  # 'a/a' marks a noise-floor run: its verdict measures noise.
                    'verdict': verdict if arm == head else None})  # The verdict judges head against base.
    return found


def append(found):
    """Append rows in one write, so concurrent runs never interleave inside a line."""
    if not found:
        return None
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('a', encoding='utf-8') as handle:
        handle.write(''.join(json.dumps(row, sort_keys=True) + '\n' for row in found))
    return target


def typical_cost(host, model):
    """The median host-reported cost of one trial of `model` on `host` in past runs of any project in this
    state directory, or None without such runs. Each row holds its arm's median; this is their median."""
    target = path()
    if not target.is_file():
        return None
    found = []
    for line in target.read_text(encoding='utf-8').splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):  # An edited or damaged line, such as a bare list: skip it, as read() does.
            continue
        cost = row.get('cost_usd_median')
        if (row.get('host') == host and row.get('model') == model and isinstance(cost, (int, float))
                and not isinstance(cost, bool) and math.isfinite(cost)):
            found.append(cost)
    found.sort()
    if not found:
        return None
    middle = len(found) // 2
    return found[middle] if len(found) % 2 else (found[middle - 1] + found[middle]) / 2


def parse_since(value):
    """A date or ISO date-time as an aware datetime; a value without a zone is UTC."""
    moment = datetime.datetime.fromisoformat(value)
    return moment if moment.tzinfo else moment.replace(tzinfo=datetime.timezone.utc)


def read(root=None, cases=(), skills=(), hosts=(), arms=()):
    """The current project's rows, oldest first, filtered; unreadable lines are skipped and counted.

    Return (rows, skipped)."""
    root = str(root or config.current().root)
    target = path()
    if not target.is_file():
        return [], 0
    found, skipped = [], 0
    for line in target.read_text(encoding='utf-8').splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            parse_since(row['date'])
            if any(key not in row for key in REQUIRED):
                raise KeyError('missing fields')
        except (ValueError, KeyError, TypeError, AttributeError):
            skipped += 1
            continue
        if row.get('root') != root or (cases and row.get('case_id') not in cases) or \
                (skills and row.get('skill') not in skills) or (hosts and row.get('host') not in hosts) or \
                (arms and row.get('arm') not in arms):
            continue
        found.append(row)
    found.sort(key=lambda row: parse_since(row['date']))  # Stable: rows of one run keep their order.
    return found, skipped


def series(found):
    """Rows grouped by case, host, and arm, each with `changes`: the marked fields that differ from the
    previous row of its series. The first row of a series has none."""
    grouped = {}
    for row in found:
        grouped.setdefault((row['case_id'], row['host'], row['arm']), []).append(row)
    for group in grouped.values():
        previous = None
        for row in group:
            row['changes'] = [] if previous is None else [
                {'field': key, 'label': label, 'from': previous.get(key), 'to': row.get(key)}
                for key, label in MARKED if previous.get(key) != row.get(key)
                and not (key in ADDED and key not in previous)  # Absent, not None: None means none set.
                and not (key in NAMED_ONLY and not row.get('arm_name'))]
            previous = row
    return grouped


def _setup_value(value):
    """One setup field for a trend marker: `files=AGENTS.md+docs`, `skills=false`, `model=claude:...`."""
    if isinstance(value, dict):  # A host table such as a setup's model.
        return '+'.join(f'{h}:{m}' for h, m in value.items())
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, list):
        return '+'.join(value) or 'none'
    return value


def _short(value, key):
    if value is None:
        return 'none'
    if isinstance(value, dict):
        return ','.join(f'{k}={_setup_value(v)}' for k, v in value.items() if v is not None) or 'none'
    if key == 'files_sha256':
        return value.removeprefix('files:')[:8]
    return value[:8] if key in ('skill_tree', 'mcp', 'grader_sha256', 'fixture_sha256') else str(value)


def change_text(row):
    """The markers of one row, for example `skill a1b2c3d4→e5f6a7b8; model m1→m2`, or ''."""
    return '; '.join(f"{c['label']} {_short(c['from'], c['field'])}→{_short(c['to'], c['field'])}"
                     for c in row.get('changes') or [])


def _cells(row):
    rate = stats.percent({'passes': row['primary_passes'], 'valid': row['valid'], 'ci': row.get('primary_ci')})
    revision = row.get('revision') or {}
    name = revision.get('name') or '-'
    if revision.get('sha') and name != revision['sha']:
        name += f" ({revision['sha'][:7]}{'+' if revision.get('dirty') else ''})"
    cost = row.get('cost_usd_median')
    return [row['date'][:16].replace('T', ' '), name, row.get('model') or '-', rate,
            f"{row['all_pass']}/{row['valid']}", '-' if cost is None else f'{cost:.4f}',
            ('A/A ' if row.get('label') == 'a/a' and row.get('verdict') else '') + (row.get('verdict') or '-')
            + (', partial' if row.get('stopped_early') else ''), change_text(row)]


HEADERS = ['Date (UTC)', 'Revision', 'Model', 'Primary pass (95% CI)', 'All pass', 'Cost USD median', 'Verdict',
           'Changed']


def markdown_tables(grouped):
    """The series as Markdown: one heading and table per case, host, and arm, every run a row."""
    if not grouped:
        return 'No trend history for this project yet.'
    lines = []
    for (case_id, host, arm), group in grouped.items():
        lines += [f'#### `{case_id}` on {host}, {arm}', '', '| ' + ' | '.join(HEADERS) + ' |',
                  '|' + '---|' * len(HEADERS)]
        for row in group:
            lines.append('| ' + ' | '.join(cell.replace('|', '\\|') for cell in _cells(row)) + ' |')
        lines.append('')
    return '\n'.join(lines).rstrip()


# Runs per series in the compact summary's pass-count column.
RECENT = 5
# Keeps a job summary far below GitHub's 1 MiB step summary limit, as the comment report does.
DETAILS_LIMIT = 50000
SUMMARY_HEADERS = ['Case', 'Host', 'Arm', 'Primary pass, recent runs', 'Last change', 'Verdict', 'Drift']


def _summary_cells(key, group, found, correction):
    from seatrial import drift
    case_id, host, arm = key
    recent = ' → '.join(f"{r['primary_passes']}/{r['valid']}" for r in group[-RECENT:])
    if len(group) > RECENT:
        recent = '… → ' + recent
    marked = next((r for r in reversed(group) if r.get('changes')), None)
    change = f"{change_text(marked)} ({marked['date'][:10]})" if marked else '-'
    verdict = next((r['verdict'] for r in reversed(group) if r.get('verdict')), None)
    if verdict and next(r for r in reversed(group) if r.get('verdict')).get('label') == 'a/a':
        verdict = 'A/A ' + verdict
    return [f'`{case_id}`', host, arm, recent, change, verdict or '-',
            drift.short(found[key], correction) if key in found else '-']


def _summary_table(keys, grouped, found, correction):
    lines = ['| ' + ' | '.join(SUMMARY_HEADERS) + ' |', '|' + '---|' * len(SUMMARY_HEADERS)]
    for key in keys:
        cells = _summary_cells(key, grouped[key], found, correction)
        lines.append('| ' + ' | '.join(cell.replace('|', '\\|') for cell in cells) + ' |')
    return '\n'.join(lines)


def markdown(grouped, found=None, correction='holm', family=0, window=None, tables=None):
    """A compact job summary: one row per case, host, and arm, series with significant drift first
    under "Needs attention" with their readings, every other series in a collapsed block.

    found is drift.analyze()'s result; tables names the file that holds the per-run tables."""
    if not grouped:
        return 'No trend history for this project yet.'
    from seatrial import drift
    found = found or {}
    attention = [k for k in grouped if (found.get(k) or {}).get('significant')]
    attention.sort(key=lambda k: (found[k]['direction'] != 'decline', found[k]['adjusted_p_value']))
    rest = [k for k in grouped if k not in attention]
    tested = sum(1 for k in grouped if (found.get(k) or {}).get('p_value') is not None)
    method = drift.CORRECTION_NAMES.get(correction)
    lines = [f"**{len(grouped)} series, {len(attention)} with significant drift.** Each series tests its latest "
             f"run's primary pass count against up to {window or drift.WINDOW} earlier runs since the last change "
             f"with Fisher's exact test; {tested} tested"
             + (f', p-values {method}-adjusted across {family} tests' if method and family else '') + '.']
    if attention:
        # The most urgent series first, as many as fit the same limit the collapsed block keeps.
        shown, size = [], 0
        for key in attention:
            size += len(_summary_table([key], grouped, found, correction)) + len(found[key]['reading'])
            if shown and size > DETAILS_LIMIT:
                break
            shown.append(key)
        lines += ['', '#### Needs attention', '', _summary_table(shown, grouped, found, correction), '']
        for key in shown:
            case_id, host, arm = key
            lines.append(f"- `{case_id}` on {host}, {arm}: {found[key]['reading']}")
        if len(shown) < len(attention):
            lines += ['', f'{len(attention) - len(shown)} more series with significant drift are too many for one '
                          'summary. Read them with `seatrial trend --json`' + (f', or in `{tables}`' if tables else '')
                      + '.']
    if rest:
        table = _summary_table(rest, grouped, found, correction)
        if len(table) > DETAILS_LIMIT:
            table = ('The other series are too many for one summary. Read them with `seatrial trend --json`'
                     + (f', or in `{tables}`' if tables else '') + '.')
        title = f'{len(rest)} series without significant drift'
        lines += ['', '<details>', f'<summary>{title}</summary>', '', table, '', '</details>']
    if tables:
        lines += ['', f'Per-run tables: `{tables}`.']
    return '\n'.join(lines)


def terminal(grouped, found=None, correction='holm'):
    """The series as aligned tables for a terminal, with changed rows marked and the drift reading below."""
    from seatrial import ui
    if not grouped:
        return ui.info('no trend history for this project yet; finished `run` and `compare` commands add it')
    found = found or {}
    blocks = []
    for key, group in grouped.items():
        case_id, host, arm = key
        rows = []
        for row in group:
            cells = _cells(row)
            if cells[-1]:
                cells[-1] = ui.style(cells[-1], 'yellow')
            rows.append(cells)
        block = ui.style(f'{case_id} {host} {arm}', 'bold') + '\n' + ui.table(HEADERS, rows)
        d = found.get(key)
        if d:
            color = 'red' if d['significant'] and d['direction'] == 'decline' else 'green' if d['significant'] else None
            text = 'drift: ' + d['reading']
            block += '\n' + (ui.style(text, color) if color else text)
        blocks.append(block)
    return '\n\n'.join(blocks)


def render(grouped, fmt, found=None, correction='holm', family=0, window=None, tables=None):
    if fmt == 'markdown':
        return markdown(grouped, found, correction, family, window, tables)
    if fmt == 'markdown-tables':
        return markdown_tables(grouped)
    return terminal(grouped, found, correction)
