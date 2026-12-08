"""seatrial: run evaluation cases for agent skills on agent CLIs and compare revisions.

  seatrial                      interactive mode on a terminal
  seatrial init                 take stock of the agent setup, write seatrial.toml, offer a baseline
  seatrial init --example NAME  copy an example project: instructions, mcp, model-upgrade, skill
  seatrial status               where the project is in the journey, and the command to run next
  seatrial doctor               check the configuration, cases, and host CLIs
  seatrial list [selectors]     list cases
  seatrial check                what this branch changed: affected cases, base against working tree, verdict
  seatrial check-case [selectors] check case graders; no model calls
  seatrial ci                   write a GitHub Actions workflow that checks each pull request; no model calls
  seatrial preregister --claim ID   lock cases, grader hashes, and the trial plan before a change
  seatrial new-case --skill S --id NAME-001
  seatrial new-case --from-commit REV   draft a case from a commit and the tests it added
  seatrial run [--rev REV] [selectors] [options]
  seatrial compare --base REV [--head REV] [selectors] [options]
  seatrial compare --base REV --head REV --base-model HOST=MODEL --head-model HOST=MODEL
  seatrial runs                 list retained run directories
  seatrial report [RUN_DIR|latest]
  seatrial regrade [RUN_DIR|latest]
  seatrial trend [selectors]    pass rates of each case across runs, changes marked, drift tested
  seatrial hosts                list host adapters and CLI versions
  seatrial schema               print the case, evidence, and exit-code contract

Selectors pick cases: case IDs (`seatrial run demo-001` or --case demo-001), --skill,
--rule, --suite, --host, --holdout, and --changed REF; trend takes case IDs, --skill,
--host, and --arm.

REV is a Git revision, WORKTREE (the default head) for the skill files in this
checkout, including uncommitted changes, or NONE for a baseline with no skill loaded
and the plain request. `run` and `compare` call host CLIs and spend
quota; use --dry-run to see the trial plan first. Add --json for machine-readable output.
"""
import argparse
import contextlib
import io
import json
import math
import os
from pathlib import Path
import sys
import tempfile

from seatrial import __version__, arm_mcp, arms, casecheck, check, ci, config, inventory, drift, headline, history, preregistration, report, runner, setup, stats, status, stub_mcp, ui, workspace
from seatrial import cases as case_index
from seatrial import hosts as registry
from seatrial.ports import EVIDENCE_KEYS, OPTIONAL_EVIDENCE_KEYS, reads_instructions
from seatrial.workspace import NONE, WORKTREE

# Exit codes. Agents and CI can branch on them.
EXIT = {'ok': 0, 'failed': 1, 'usage': 2, 'config': 3, 'regressed': 4, 'no_cases': 5, 'drifted': 6}
NEEDS_CONFIG = {'doctor': False, 'init': False, 'schema': False, 'status': False}


class Parser(argparse.ArgumentParser):
    """Usage errors become one JSON document on stdout when the command line has --json."""
    json_errors = False

    def error(self, message):
        if Parser.json_errors:
            fail(message, 'usage')
        super().error(message)


def report_error(message, code):
    """Print an error: JSON on stdout under --json, a marked line on stderr otherwise. Return its exit code."""
    if Parser.json_errors:
        print(json.dumps({'ok': False, 'error': message, 'exit': EXIT[code]}))
    else:
        print(ui.bad(message), file=sys.stderr)
    return EXIT[code]


def fail(message, code):
    sys.exit(report_error(message, code))


def add_selectors(parser):
    parser.add_argument('case_ids', nargs='*', default=[], metavar='CASE', help='Case ID; the same as --case ID')
    parser.add_argument('--case', action='append', default=[], help='Case ID; repeatable')
    parser.add_argument('--skill', action='append', default=[], help='Skill name; repeatable')
    parser.add_argument('--rule', action='append', default=[], help='Rule ID from case.toml; repeatable')
    parser.add_argument('--suite', action='append', default=[], choices=case_index.SUITES)
    parser.add_argument('--host', action='append', default=[], help='Host adapter; repeatable')
    parser.add_argument('--holdout', action='store_true',
                        help='Select only held-out cases; without it, run and compare skip them')
    parser.add_argument('--changed', metavar='REF',
                        help='Cases affected by files changed between REF and the working tree')


def add_run_options(parser):
    add_selectors(parser)
    parser.add_argument('--n', type=int, default=None, help='Trials per case, host, and arm (default from config)')
    parser.add_argument('--model', action='append', default=[], metavar='HOST=MODEL',
                        help='Model for one host, for every arm without a model of its own; defaults to '
                             '[hosts.models] or the adapter default. `run` takes a comma-separated list, such as '
                             'HOST=A,B, and reports each model without a verdict')
    parser.add_argument('--effort', default=None, help='Override every case effort')
    parser.add_argument('--trigger', choices=case_index.TRIGGERS, default=None,
                        help='Override every case trigger: explicit invokes the skill, auto sends the request alone')
    parser.add_argument('--timeout', type=int, default=None, help='Seconds per trial; overrides case timeouts')
    parser.add_argument('--jobs', type=int, default=None, help='Parallel trials (default from config)')
    parser.add_argument('--max-runs', type=int, default=None, help='Refuse plans with more trials')
    parser.add_argument('--max-minutes', type=int, default=None, help='Stop scheduling after this')
    parser.add_argument('--max-cost-usd', type=float, default=None,
                        help='Stop scheduling once host-reported cost reaches this total; trials on a host '
                             'that reports no cost spend nothing, so even a cap of 0 lets them run')
    parser.add_argument('--budget-usd', type=float, default=None,
                        help='Per-trial spend cap, for hosts that support one (Claude)')
    parser.add_argument('--dry-run', action='store_true', help='Print the trial plan; make no native calls')
    parser.add_argument('--fail-on-regression', action='store_true',
                        help=f'Exit {EXIT["regressed"]} when a comparison verdict is "regressed"')
    add_correction(parser)
    add_format(parser)
    add_json(parser, pages=True)


def add_correction(parser, default='none'):
    parser.add_argument('--correction', choices=stats.CORRECTIONS, default=default,
                        help='Adjust Fisher p-values across all cases and hosts: holm (family-wise) or bh '
                             '(false discovery rate); default ' + (default or 'as stored'))


def add_format(parser):
    parser.add_argument('--format', choices=report.FORMATS, default='table',
                        help='Summary text: an aligned table, a Markdown table, comment Markdown for a pull '
                             'request or job summary, badge JSON for a shields.io endpoint badge, or a '
                             'self-contained HTML page to share')
    parser.add_argument('--details', action='store_true',
                        help='With the table format: every arm of every case, with valid trials, pass^k, wall '
                             'time, turns, and tool errors')
    parser.add_argument('--summary-file', metavar='PATH',
                        help='Also append the comment Markdown to PATH, such as a CI job summary file; works with '
                             'any --format and with --json')


def add_noise_floor(parser):
    parser.add_argument('--noise-floor', action='append', default=[], metavar='RUN_DIR',
                        help='Read each primary change against the noise floor of an A/A run, such as '
                             '`compare --base main --head main`; repeatable, the largest drift per case wins')


def add_json(parser, pages=False):
    parser.add_argument('--json', action='store_true',
                        help='Print JSON to stdout; progress goes to stderr' +
                             ('. With --format badge or html, stdout holds the badge or page, and only errors and '
                              '--dry-run plans are JSON' if pages else ''))


def build_parser():
    parser = Parser(prog='seatrial', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--version', action='version', version=f'seatrial {__version__}')
    parser.add_argument('--config', type=Path, default=None, help=f'Path to {config.FILENAME}')
    parser.add_argument('--no-color', action='store_true', help='Plain output without color')
    commands = parser.add_subparsers(dest='command')
    init = commands.add_parser('init', help='Set up seatrial.toml and an example case')
    init.add_argument('--skills', help='Folder with the skills (a plugin root or a folder of <name>/SKILL.md)')
    init.add_argument('--layout', choices=config.LAYOUTS)
    init.add_argument('--namespace', help='Claude plugin namespace (/<namespace>:<skill>)')
    init.add_argument('--cases', default='evals/cases', help='Case folder (default: evals/cases)')
    init.add_argument('--host', action='append', default=[], help='Host to enable; repeatable')
    init.add_argument('--name', help='Project name')
    init.add_argument('--no-example', action='store_true', help='Do not create the example case')
    init.add_argument('--example', metavar='NAME',
                      help=f"Copy an example project into this folder instead: {', '.join(setup.example_names())}")
    init.add_argument('--force', action='store_true', help='Replace an existing seatrial.toml')
    init.add_argument('--arms', action='store_true',
                      help='Add the baseline arms (current and no-setup) to an existing seatrial.toml and print the '
                           'compare that grades them; changes nothing else and runs no trials')
    init.add_argument('--yes', '-y', action='store_true', help='Accept detected values; never prompt')
    baseline = init.add_mutually_exclusive_group()
    baseline.add_argument('--baseline', action='store_true',
                          help='Grade the baseline now without asking: compare arm current with arm no-setup '
                               'on your cases; calls the host CLIs and spends quota')
    baseline.add_argument('--no-baseline', action='store_true', help='Do not offer to grade the baseline')
    init.add_argument('--max-cost-usd', type=float, default=None,
                      help='Stop the baseline once host-reported cost reaches this total; trials on a host '
                           'that reports no cost spend nothing, so even a cap of 0 lets them run')
    add_json(init)
    state = commands.add_parser('status', help='Where this project is: no config, no cases, no baseline, a change '
                                'to check, a stale baseline, or up to date; and the command to run next. No model calls')
    add_json(state)
    doctor = commands.add_parser('doctor', help='Check the configuration, cases, and host CLIs')
    doctor.add_argument('--no-probe', action='store_true', help='Skip host CLI version calls')
    add_json(doctor)
    listing = commands.add_parser('list', help='List cases')
    add_selectors(listing)
    add_json(listing)
    verdict = commands.add_parser('check', help='Check what this branch changed against its base branch: pick the '
                                  'affected cases, compare, and print a verdict')
    verdict.add_argument('--base', metavar='REF',
                         help='Branch to compare against (default: the pull request base in CI, else origin/HEAD, '
                              'main, or master); the base arm is its merge base with HEAD')
    verdict.add_argument('--host', action='append', default=[], help='Host adapter; repeatable')
    verdict.add_argument('--n', type=int, default=None,
                         help=f'Most trials per side (default {check.GUARD_N}, a guard against regressions); '
                              f'--n {check.LOOKS[-1]} claims an improvement, stopping at {check.LOOKS[0]} when the '
                              'verdict is clear (at most max_n)')
    verdict.add_argument('--max-runs', type=int, default=None, help='Refuse plans with more trials')
    verdict.add_argument('--max-cost-usd', type=float, default=None,
                         help='Stop scheduling once host-reported cost reaches this total; trials on a host '
                             'that reports no cost spend nothing, so even a cap of 0 lets them run')
    verdict.add_argument('--dry-run', action='store_true', help='Print what changed and the trial plan; make no '
                                                                'native calls')
    add_format(verdict)
    add_json(verdict, pages=True)
    checking = commands.add_parser('check-case', help='Check case graders without model calls: the untouched '
                                   'project must fail, solve() must pass')
    add_selectors(checking)
    checking.add_argument('--verbose', action='store_true',
                          help='List every check of every case; by default only failures and warnings, and a '
                               'warning many cases share once')
    add_json(checking)
    workflow = commands.add_parser('ci', help='Write a GitHub Actions workflow that runs `seatrial check` on each '
                                   'pull request and comments the verdict. Runs no trials')
    workflow.add_argument('--host', action='append', default=[],
                          help='Host to install and sign in; repeatable; default: [cases] hosts')
    workflow.add_argument('--max-cost-usd', type=float, default=5.0,
                          help='Cost cap for each check run, in host-reported US dollars; default 5')
    workflow.add_argument('--output', type=Path, metavar='PATH',
                          help=f'Where to write the workflow; default {ci.PATH} in the repository root')
    workflow.add_argument('--force', action='store_true', help='Replace a workflow file that differs')
    workflow.add_argument('--dry-run', action='store_true', help='Show the workflow; write nothing')
    add_json(workflow)
    prereg = commands.add_parser('preregister', help='Lock the cases and the trial plan before the change they '
                                 'will judge: case and grader hashes, claims and guards, n, and correction')
    add_selectors(prereg)
    prereg.add_argument('--claim', action='append', default=[], metavar='ID',
                        help='A case the change is expected to improve; repeatable. Other selected cases are guards')
    prereg.add_argument('--n', type=int, default=10, help='Trials per side for claim cases (default 10)')
    prereg.add_argument('--guard-n', type=int, default=5, help='Trials per side for guard cases (default 5)')
    prereg.add_argument('--correction', choices=stats.CORRECTIONS, default='holm',
                        help='Correction the verdicts will use (default holm)')
    prereg.add_argument('--note', help='The written expectation, such as which cases should improve and why')
    prereg.add_argument('--file', type=Path, default=None,
                        help='Pre-registration file (default: preregistration.json beside the case folder)')
    prereg.add_argument('--reason', help='Why a locked file is written again; required to replace one')
    prereg.add_argument('--verify', action='store_true',
                        help=f'Check the locked cases are unchanged; exit {EXIT["config"]} when one changed or is gone')
    add_json(prereg)
    new = commands.add_parser('new-case', help='Create a case skeleton, or draft a case from a real commit')
    new.add_argument('--skill', help='Skill folder of the case. With --from-commit: the skill the commit changes, '
                                     'or agent in a project without skills; required otherwise')
    new.add_argument('--id')
    new.add_argument('--summary')
    new.add_argument('--from-commit', metavar='REV',
                     help="Draft a case from this commit: the repository at its parent, the commit message as "
                          "the request, and the commit's tests as the grader")
    new.add_argument('--tests', action='append', default=[], metavar='PATH',
                     help='With --from-commit: a test file the commit added or changed; repeatable '
                          '(default: every one it touched)')
    new.add_argument('--draft-host', metavar='HOST',
                     help='With --from-commit: the host that writes the request from the commit (default: the '
                          'first configured host, on its configured model)')
    new.add_argument('--no-model', action='store_true',
                     help='With --from-commit: use the commit message as the request; no model call')
    new.add_argument('--test-command', metavar='CMD',
                     help='With --from-commit: the shell command that runs the tests (default: detected from '
                          'the Makefile, pyproject, tox, or package.json, else per file for Python and Go)')
    add_json(new)
    single = commands.add_parser('run', help='Run cases against one skill revision')
    single.add_argument('--rev', default=WORKTREE,
                        help='Arm name from seatrial.toml, or a skill revision, or NONE for no skill (default: WORKTREE)')
    add_run_options(single)
    pair = commands.add_parser('compare', help='Compare two arms: named setups or skill revisions')
    pair.add_argument('--base', required=True,
                      help='Arm before the change: an arm name from seatrial.toml, a revision such as main, '
                           'or NONE for no skill')
    pair.add_argument('--head', default=WORKTREE, help='Arm after the change: an arm name or a revision (default: WORKTREE)')
    pair.add_argument('--base-model', action='append', default=[], metavar='HOST=MODEL',
                      help="Model for one host on the base arm; overrides the arm's model and --model; repeatable")
    pair.add_argument('--head-model', action='append', default=[], metavar='HOST=MODEL',
                      help="Model for one host on the head arm; overrides the arm's model and --model; repeatable")
    pair.add_argument('--sequential', action='store_true',
                      help='Run trials in batches and stop each case once its verdict is clear')
    # init --baseline or --yes already has the user's go-ahead: its compare never asks after the pilot.
    pair.add_argument('--no-prompt', action='store_true', help=argparse.SUPPRESS)
    pair.add_argument('--pilot', action='store_true',
                      help='With --sequential: run one trial per arm and host first, project the cost of the whole '
                           'plan from what they cost, and stop there when it exceeds --max-cost-usd; on a terminal, '
                           'ask before the rest. The pilot trials count toward the first look')
    pair.add_argument('--looks', default=None, metavar='N,N,...',
                      help='Trials per revision at each check, increasing; the last is the maximum '
                           '(default: every 5 trials up to --n)')
    add_run_options(pair)
    add_noise_floor(pair)
    runs = commands.add_parser('runs', help='List retained run directories, newest first')
    runs.add_argument('--limit', type=int, default=20)
    add_json(runs)
    for name in ('report', 'regrade'):
        sub = commands.add_parser(name, help=f'{name.capitalize()} a retained run directory')
        sub.add_argument('run_dir', nargs='?', default='latest', help='Run directory, or latest (default)')
        if name == 'report':
            add_format(sub)
            add_noise_floor(sub)
        add_correction(sub, default=None)
        add_json(sub, pages=name == 'report')
    trend = commands.add_parser('trend', help='Show results of each case across runs, with identity changes marked')
    trend.add_argument('case_ids', nargs='*', default=[], metavar='CASE', help='Case ID; the same as --case ID')
    trend.add_argument('--case', action='append', default=[], help='Case ID; repeatable')
    trend.add_argument('--skill', action='append', default=[], help='Skill name; repeatable')
    trend.add_argument('--host', action='append', default=[], help='Host adapter; repeatable')
    trend.add_argument('--arm', action='append', default=[],
                       help='Arm: a named arm, or run, base, or head for an unnamed one; repeatable')
    trend.add_argument('--since', metavar='DATE', help='Only rows from DATE on, such as 2026-11-01 (UTC unless given)')
    trend.add_argument('--last', type=int, default=None, metavar='N', help='Only the last N rows of each series')
    trend.add_argument('--format', choices=history.FORMATS, default='table',
                       help='Aligned tables with drift readings; compact Markdown for a job summary, with the '
                            'per-run tables written to trend.md in the newest run directory; or the per-run '
                            'tables as Markdown')
    trend.add_argument('--window', type=int, default=drift.WINDOW, metavar='N',
                       help=f'Earlier runs since the last change that the drift baseline pools; default {drift.WINDOW}')
    add_correction(trend, default='holm')
    add_noise_floor(trend)
    trend.add_argument('--fail-on-drift', action='store_true',
                       help=f"Exit {EXIT['drifted']} when a corrected drift test finds a significant decline in a "
                            'series that ran in the newest run')
    add_json(trend)
    hosts = commands.add_parser('hosts', help='List host adapters')
    hosts.add_argument('--no-probe', action='store_true', help='Skip host CLI version calls')
    add_json(hosts)
    schema = commands.add_parser('schema', help='Print the case, evidence, and exit-code contract')
    add_json(schema)
    commands.add_parser('interactive', help='Start interactive mode')
    return parser


PAGES = ('badge', 'html')  # Formats that are a file of their own: they print as asked, even with --json.


def emit(args, data, text):
    print(json.dumps(data, indent=2, default=str) if getattr(args, 'json', False) else text)


def progress(args):
    """The per-trial callback: JSON lines on stderr with --json, a progress bar otherwise."""
    stream = chatter(args)

    def show(record, finished, scheduled):
        if args.json:
            keys = ('case_id', 'host', 'arm', 'trial_index', 'status', 'pass', 'wall_s', 'cost_usd')
            print(json.dumps({'event': 'trial', 'finished': finished, 'scheduled': scheduled,
                              **{k: record.get(k) for k in keys}}), file=sys.stderr, flush=True)
        else:
            # Trials that fail or do not complete stay on screen; the rest update one line.
            keep = record.get('pass') is False or record.get('status') != 'completed' or finished == scheduled
            ui.live(ui.trial_line(record, finished, scheduled), stream, keep)
    return show


def chatter(args):
    """Progress output stays off stdout when stdout carries Markdown to post."""
    return sys.stdout if getattr(args, 'format', 'table') == 'table' else sys.stderr


def selected(parser, args, holdout):
    """The selected cases. With --changed, also set args.because to {case id: reasons}."""
    args.because = None
    try:
        cases = case_index.discover()
        if args.changed is not None:
            top, paths, unseen = workspace.changed_files(args.changed)
            for path in unseen:
                print(ui.warn(f'--changed cannot see changes to {path}: it is outside the Git repository'),
                      file=sys.stderr)
            args.because = case_index.affected(cases, paths, top)
        found = case_index.select(cases, args.case, args.skill, args.rule, args.suite, args.host,
                                  holdout, args.because)
    except ValueError as error:
        parser.error(str(error))
    if not found and args.changed is not None and \
            case_index.select(cases, args.case, args.skill, args.rule, args.suite, args.host, holdout):
        fail('no affected cases', 'no_cases')
    if not found:
        parser.error('no case matches the selectors; run `seatrial list`')
    return found


def command_list(parser, args):
    try:
        empty = not case_index.discover()
    except ValueError as error:
        parser.error(str(error))
    if not any((args.case, args.skill, args.rule, args.suite, args.host, args.holdout, args.changed)) and empty:
        emit(args, [], ui.info('no cases yet; run `seatrial new-case`'))
        return EXIT['ok']
    # Listing shows held-out cases too, marked, so they are never forgotten.
    found = selected(parser, args, True if args.holdout else None)
    errors = {c.id: c.load_error() for c in found}
    because = args.because
    rows = [[c.id, c.skill, c.suite + (' holdout' if c.holdout else ''), ','.join(c.hosts),
             ui.style(errors[c.id], 'red') if errors[c.id] else c.summary]
            + (['; '.join(because[c.id])] if because is not None else []) for c in found]
    data = [{'id': c.id, 'skill': c.skill, 'suite': c.suite, 'holdout': c.holdout, 'hosts': c.hosts,
             'rules': c.rules,
             'summary': c.summary, 'assertions': c.assertions, 'primary': c.primary,
             'path': str(c.path), 'error': errors[c.id]}
            | ({'selected_because': because[c.id]} if because is not None else {}) for c in found]
    headers = ['Case', 'Skill', 'Suite', 'Hosts', 'Summary'] + (['Changed'] if because is not None else [])
    emit(args, data, ui.table(headers, rows) + '\n' + ui.style(ui.count(len(found), 'case'), 'dim'))
    return EXIT['ok']


def command_check_case(parser, args):
    found = selected(parser, args, args.holdout)  # Held-out cases stay unread unless --holdout asks.
    with tempfile.TemporaryDirectory(prefix='seatrial-layouts-') as work:
        setups, problems = casecheck.layouts(config.current(), work)
        for problem in problems:  # doctor reports broken arms; check the cases against the rest.
            print(ui.warn(f'check-case cannot lay out {problem}'), file=sys.stderr)
        results = casecheck.check_all(found, setups)
    failed = [r for r in results if not r['ok']]
    if args.json:
        print(json.dumps({'ok': not failed, 'cases': results}, indent=2))
    else:
        print(check_case_text(results, args.verbose))
    return EXIT['config'] if failed else EXIT['ok']


FOLD = 3  # A warning that this many cases share prints once, with its count.


def check_case_text(results, verbose=False):
    """Each case and its checks. Without verbose, only failures and warnings print under a case, and a
    warning that FOLD or more cases share prints once at the end: real failures stay in sight."""
    marks = {'ok': ui.ok, 'warn': ui.warn, 'fail': ui.bad, 'skip': ui.info}
    shared = {}
    for result in results:
        for item in result['checks']:
            if item['level'] == 'warn':
                cases = shared.setdefault((item['check'], item['detail']), [])
                if result['case'] not in cases:  # A case that repeats a warning counts once.
                    cases.append(result['case'])
    folded = {key for key, cases in shared.items() if len(cases) >= FOLD and not verbose}
    lines = []
    for result in results:
        head = ui.ok if result['ok'] else ui.bad
        lines.append(head(ui.style(result['case'], 'bold')))
        for item in result['checks']:
            if not verbose and (item['level'] in ('ok', 'skip')
                                or (item['level'] == 'warn' and (item['check'], item['detail']) in folded)):
                continue
            lines.append('  ' + marks[item['level']](f"{item['check']}  {item['detail']}"))
    for key in sorted(folded):
        lines.append(ui.warn(f'{key[0]}  {key[1]}  ({len(shared[key])} cases; '
                             '`seatrial check-case --verbose` lists each)'))
    failed = sum(not r['ok'] for r in results)
    solved = sum(any(c['check'] == 'reference' and c['level'] == 'ok' for c in r['checks']) for r in results)
    lines.append(ui.style(f"{ui.count(len(results), 'case')} checked, {failed} failed, "
                          f"{solved} with a passing solve(); no model calls", 'dim'))
    return '\n'.join(lines)


def emit_nothing(args, data, text):
    """Print a `check` that compared nothing. Badge and HTML still print a `no results` badge or page on
    stdout, so a file it is redirected to stays valid, and the message goes to stderr."""
    fmt = getattr(args, 'format', 'table')
    if fmt not in PAGES or (args.json and data.get('dry_run')):  # Under --json, a dry run prints its plan, no page.
        emit(args, data, text)
        return
    print(text, file=sys.stderr)
    print(report.render({'arms': [], 'cases': {}}, fmt))


def command_check(parser, args):
    """Detect what the branch changed, pick the affected cases, and compare base with the working tree."""
    cap = runner.limits()['max_n']
    if args.n is not None and not 1 <= args.n <= cap:
        parser.error(f'--n must be between 1 and {cap} (limits in {config.FILENAME})')
    try:
        cases = case_index.discover()
    except ValueError as error:
        parser.error(str(error))
    if not cases:
        fail('no cases yet; run `seatrial new-case`, then `seatrial check`', 'no_cases')
    try:
        # A misspelled host would select nothing and pass as "nothing to check".
        if args.host and not case_index.select(cases, hosts=args.host, holdout=False):
            raise ValueError(f'no case runs on {", ".join(args.host)}; run `seatrial list`')
        ref = args.base or check.base_branch()
        found = check.detect(ref)
        because = check.reasons(cases, found, args.host)
        chosen = case_index.select(cases, hosts=args.host, holdout=False, changed=because)
    except ValueError as error:
        parser.error(str(error))
    for path in found['unseen']:
        print(ui.warn(f'check cannot see changes to {path}: it is outside the Git repository'), file=sys.stderr)
    short = found['base'][:7]
    against = f'{ref} ({short})'
    compared = [c for c in chosen if check.setup_changed(because[c.id], found)]
    info = {'base_ref': ref, 'base': found['base'], 'changed': check.describe(found),
            'selected_because': {c.id: because[c.id] for c in chosen},
            'compared': [c.id for c in compared], 'validated_only': [c.id for c in chosen if c not in compared]}
    if not chosen:
        message = f'Nothing to check: no change since {against} touches your skills, instruction files, ' \
                  'MCP file, model, or cases.'
        data = {'ok': True, 'checked': False, 'check': info, 'message': message}
        emit_nothing(args, data | ({'dry_run': True, 'count': 0} if args.dry_run else {}), ui.info(message))
        return EXIT['ok']
    stream = sys.stderr if args.json else chatter(args)
    what = sorted({r for c in chosen for r in because[c.id]})
    if ui.color_enabled(stream):
        print(ui.facts([('Checking against', against), ('Changed', '; '.join(what)),
                        ('Affected', ', '.join(c.id for c in chosen))]), file=stream)
    else:
        print(ui.info(f'Checking against {against}: ' + '; '.join(what)), file=stream)
    if not args.dry_run:
        # A broken grader would waste every trial; check-case costs no model calls.
        with tempfile.TemporaryDirectory(prefix='seatrial-layouts-') as work:
            layouts, problems = casecheck.layouts(config.current(), work)
            for problem in problems:
                print(ui.warn(f'check cannot lay out {problem}'), file=sys.stderr)
            results = casecheck.check_all(chosen, layouts)
        failed = [r for r in results if not r['ok']]
        if failed:
            if args.json:
                print(json.dumps({'ok': False, 'checked': False, 'check': info, 'cases': results,
                                  'error': 'cases failed check-case', 'exit': EXIT['config']}, indent=2))
            else:
                print(check_case_text(failed), file=sys.stderr)
                print(ui.bad('Fix these cases before spending trials on them: `seatrial check-case` shows why.'),
                      file=sys.stderr)
            return EXIT['config']
        if not compared:
            message = (f'Your agent setup is the same as on {against}, so there is no change to compare. '
                       f'{ui.count(len(chosen), "affected case")} passed check-case without model calls; '
                       'run `seatrial run --case ID` to see pass rates.')
            emit_nothing(args, {'ok': True, 'checked': False, 'check': info, 'cases': results, 'message': message},
                         ui.ok(message))
            return EXIT['ok']
    elif not compared:
        message = (f'Your agent setup is the same as on {against}; check would run check-case on '
                   f'{ui.count(len(chosen), "affected case")}, with no model calls.')
        emit_nothing(args, {'ok': True, 'checked': False, 'dry_run': True, 'count': 0, 'check': info,
                            'message': message}, ui.info(message))
        return EXIT['ok']
    try:
        setups = arms.keyed(check.setups(found))
    except ValueError as error:
        parser.error(str(error))
    args.check_hosts = list(args.host)  # As given, so a rerun selects the same; the plan narrows args.host.
    hosts = check.trial_hosts(compared, because, found, args.host)
    if hosts is not None:  # Leave out hosts the change does not reach: their arms would be the same.
        args.host = hosts
    looks = check.looks(runner.limits()['max_n'], args.n or check.GUARD_N)
    defaults = {'case': [c.id for c in compared], 'skill': [], 'rule': [], 'suite': [], 'holdout': False,
                'changed': None, 'n': None, 'model': [], 'effort': None, 'trigger': None, 'timeout': None,
                'jobs': None, 'max_minutes': None, 'budget_usd': None, 'fail_on_regression': True,
                'correction': 'holm', 'sequential': True, 'looks': ','.join(map(str, looks)), 'noise_floor': [],
                'check_info': info}
    for key, value in defaults.items():
        setattr(args, key, value)
    return command_trials(parser, args, None, setups)


def command_new_case(parser, args):
    cfg = config.current()
    if args.from_commit:
        return new_case_from_commit(parser, args, cfg)
    if args.tests or args.test_command or args.draft_host or args.no_model:
        parser.error('--tests, --test-command, --draft-host, and --no-model need --from-commit')
    skill, case_id = args.skill, args.id
    if (not skill or not case_id) and ui.interactive() and not args.json:
        names = setup.skill_names(cfg)
        if not skill:
            skill = ui.choose('Which skill does the case evaluate?', [(n, n) for n in names]) if names else \
                ui.ask('Skill name')
        if not case_id:
            existing = case_index.discover()
            number = 1
            while f'{skill}-{number:03d}' in existing:
                number += 1
            valid = lambda v: None if case_index.ID.match(v) and v not in existing else \
                'use name-001 and an unused id'
            case_id = ui.ask('Case id', f'{skill}-{number:03d}', valid)
        args.summary = args.summary or ui.ask('One sentence on the behavior it checks', '')
    if not skill or not case_id:
        parser.error('new-case needs --skill and --id (or a terminal for prompts)')
    try:
        written = setup.new_case(cfg, skill, case_id, args.summary or None)
    except ValueError as error:
        parser.error(str(error))
    note = '' if skill in setup.skill_names(cfg) else '\n' + ui.warn(f'{skill} is not in {cfg.skills}')
    emit(args, {'case': case_id, 'skill': skill, 'written': written},
         ui.ok(f'created {setup.relative(Path(written[0]).parent, cfg.root)}') +
         '\n' + ui.info('edit case.toml, case.py, and fixture/, then run `seatrial run --case ' +
                        case_id + ' --dry-run`') + note)
    return EXIT['ok']


def new_case_from_commit(parser, args, cfg):
    from seatrial import drafting
    if args.no_model and args.draft_host:
        parser.error('--no-model and --draft-host exclude each other')
    host = None if args.no_model else args.draft_host or (cfg.hosts[0] if cfg.hosts else None)
    if host is not None and host not in registry.available():
        parser.error(f'--draft-host {host!r}: registered hosts are {", ".join(sorted(registry.available()))}')
    if host is not None and not args.json:
        print(ui.info(f'{host} is writing the request from the commit...'), file=sys.stderr, flush=True)
    try:
        drafted = drafting.draft(cfg, args.from_commit, args.skill, args.id, args.test_command, args.tests or None,
                                 host)
    except ValueError as error:
        parser.error(str(error))
    folder = setup.relative(Path(drafted['written'][0]).parent, cfg.root)
    lines = [ui.ok(f'drafted {folder} from {drafted["commit"][:12]}'),
             ui.info(f'graded by {drafted["command"]}' + (' (detected; override with --test-command)'
                                                          if drafted['command_detected'] else '')),
             ui.info(f'skill {drafted["skill"]}, trigger {drafted["trigger"]}' +
                     (': the agent decides which skills to load, so this measures discovery as much as a skill'
                      if drafted['trigger'] == 'auto' else '')),
             ui.info(f'request written by {drafted["request_by"]}' if drafted['request_by'] else
                     'request: the commit message'),
             *(ui.warn(w) for w in drafted['warnings'])]
    if not drafted['known_skill']:
        lines.append(ui.warn(f'{drafted["skill"]} is not in {cfg.skills}'))
    lines.append(ui.info(f'read REQUEST in case.py, then run `seatrial check-case --case {drafted["case"]}`: '
                         'the tests must fail on the parent and pass on the commit'))
    emit(args, drafted, '\n'.join(lines))
    return EXIT['ok']


def parse_models(parser, values, hosts, lists=False, flag='--model'):
    """{host: [model, ...]} from HOST=MODEL values over the configured models; lists allows HOST=A,B."""
    models, given = {h: [registry.model(h)] for h in hosts}, set()
    for value in values:
        host, _, text = value.partition('=')
        names = [name.strip() for name in text.split(',')]
        if host not in hosts or not text or not all(names):
            parser.error(f'{flag} {value!r}: use HOST=MODEL for one of {", ".join(hosts)}')
        if len(names) > 1 and not lists:
            parser.error(f'{flag} {value!r}: compare takes one model per host on each arm; set the arms\' models '
                         'with --base-model and --head-model, or a model table under [arms.<name>]')
        # On run, repeating a host adds its models; elsewhere the last value wins, as before.
        earlier = models[host] if lists and host in given else []
        models[host] = list(dict.fromkeys(earlier + names))
        given.add(host)
    return models


def model_overrides(parser, values, flag):
    """{host: model} from --base-model or --head-model; hosts are checked once the plan knows them."""
    found = {}
    for value in values:
        host, _, model = value.partition('=')
        if not host or not model or ',' in model:
            parser.error(f'{flag} {value!r}: use HOST=MODEL, one model per value')
        found[host] = model
    return found


def split_by_model(parser, setups, models):
    """One arm per model when a run lists several models for a host; else the setups as given.

    Return ({key: setup}, {key: [host]} or None). Each arm is keyed by its model and runs only
    the hosts that model belongs to; a host with one model gets one arm too."""
    if all(len(names) == 1 for names in models.values()):
        return setups, None
    (key, setup), = setups.items()
    own = setup.get('model') or {}
    clash = [h for h, names in models.items() if len(names) > 1 and h in own]
    if clash:
        parser.error(f'arm {setup["name"]!r} sets the model for {", ".join(clash)}; list several models for a '
                     'host on a bare revision, or drop the host from the arm\'s model table')
    split, arm_hosts = {}, {}
    for host, names in models.items():
        for name in names if host not in own else [own[host]]:
            entry = split.setdefault(name, {**setup, 'model': {}})
            entry['model'][host] = name
            arm_hosts.setdefault(name, []).append(host)
    return split, arm_hosts


def resolve_options(parser, args):
    cfg, caps = config.current(), runner.limits()
    def pick(value, default):
        return default if value is None else value
    values = {'n': pick(args.n, cfg.defaults['n']), 'jobs': pick(args.jobs, cfg.defaults['jobs']),
              'max_runs': pick(args.max_runs, caps['max_runs']),
              'max_minutes': pick(args.max_minutes, caps['max_minutes'])}
    checks = [('n', values['n'], 'max_n'), ('jobs', values['jobs'], 'max_jobs'),
              ('max-runs', values['max_runs'], 'max_runs'), ('max-minutes', values['max_minutes'], 'max_minutes')]
    if args.timeout is not None:
        checks.append(('timeout', args.timeout, 'max_timeout'))
    split = '--host' if args.command == 'check' else '--host or --case'  # check picks its own cases.
    for name, value, key in checks:
        cap = caps[key]
        if value > cap:  # The limit is the project's own: say where to raise it, not only that it is exceeded.
            parser.error(f'--{name} {value} is above the project limit of {cap}; raise [limits] '
                         f'{key} in {config.FILENAME} to allow it'
                         + (f', or split the run with {split}' if name == 'max-runs' else ''))
        if value < 1:
            parser.error(f'--{name} must be between 1 and {cap} (limits in {config.FILENAME})')
    if getattr(args, 'max_cost_usd', None) is not None and not 0 <= args.max_cost_usd < math.inf:
        parser.error('--max-cost-usd must be a number, 0 or more')
    return values


def parse_looks(parser, args, values):
    """The sequential looks, or None for a fixed-n run. The last look becomes --n."""
    if getattr(args, 'pilot', False) and not getattr(args, 'sequential', False):
        parser.error('--pilot needs --sequential: its trials start the first look')
    if not getattr(args, 'sequential', False):
        if getattr(args, 'looks', None):
            parser.error('--looks needs --sequential')
        return None
    if args.looks:
        try:
            looks = [int(part) for part in args.looks.split(',')]
        except ValueError:
            parser.error(f'--looks {args.looks!r}: use increasing whole numbers such as 5,10')
        if args.n is not None and looks[-1] != args.n:
            parser.error(f'--looks ends at {looks[-1]} but --n is {args.n}; drop --n or make them match')
    else:
        looks = list(range(5, values['n'], 5)) + [values['n']]
    cap = runner.limits()['max_n']
    if any(b <= a for a, b in zip(looks, looks[1:])) or looks[0] < 1 or looks[-1] > cap:
        parser.error(f'--looks must increase and stay between 1 and {cap} (limits in {config.FILENAME})')
    values['n'] = looks[-1]
    return looks


def plan(parser, args, setups):
    """Validate a run request and return (cases, hosts, setups, models, arm_hosts, jobs, values).

    models is {host: model} for every arm without its own; setups may come back split by model."""
    revisions = {key: setup['revision'] for key, setup in setups.items()}
    values = resolve_options(parser, args)
    values['looks'] = parse_looks(parser, args, values)
    args.effort = args.effort or config.current().defaults['effort']
    chosen = selected(parser, args, args.holdout)
    broken = [error for error in (case.load_error() for case in chosen) if error]
    trigger = getattr(args, 'trigger', None)
    changed = [case.id for case in chosen if trigger and case.trigger != trigger]
    if changed:  # An explicit prompt names the skill, so skill_triggered no longer measures the description.
        print(ui.warn(f'--trigger {trigger} changes the mode of {", ".join(changed)}'), file=sys.stderr)
    if broken:
        parser.error('; '.join(broken))
    try:
        hosts = args.host or sorted({h for c in chosen for h in c.hosts})
        for host in hosts:
            adapter = registry.get(host)
            if args.effort and args.effort not in adapter.efforts:
                parser.error(f'{host} supports efforts {adapter.efforts}')
            if NONE in revisions.values() and not adapter.supports_no_plugin:
                parser.error(f'{host} does not support the NONE revision')
            if any(not arms.mounts_skills(s) for s in setups.values()) and not adapter.supports_no_plugin:
                parser.error(f'{host} does not support an arm without skills (skills = false)')
            stubbed = [c.id for c in chosen if c.mcp and host in c.hosts]
            if stubbed and not adapter.supports_mcp:
                parser.error(f'{host} does not support stub MCP servers ([[mcp]] in {", ".join(stubbed)})')
        for setup in setups.values():
            for host in setup.get('model') or {}:
                registry.get(host)  # An unknown host in an arm's model table is a usage error.
    except ValueError as error:
        parser.error(str(error))
    listed = parse_models(parser, args.model, hosts, lists=args.command == 'run')
    setups, arm_hosts = split_by_model(parser, setups, listed)
    models = {host: names[0] for host, names in listed.items()}
    jobs = runner.schedule(chosen, hosts, list(setups), values['n'], arm_hosts=arm_hosts)
    if not jobs:
        parser.error('no trial matches: the selected cases do not run on the selected hosts')
    if len(jobs) > values['max_runs']:
        parser.error(over_limit(args, jobs, values['max_runs'], values['n']))
    return chosen, hosts, setups, models, arm_hosts, jobs, values


def over_limit(args, jobs, limit, n):
    """Why the plan is refused, with smaller plans that fit and their trial counts."""
    def count(keep):
        return sum(1 for job in jobs if keep(job))
    smaller = []
    hosts = sorted({job['host'] for job in jobs})
    # A model flag for another host would refuse the narrower run, so offer only hosts that keep them all.
    named = {value.partition('=')[0] for flag in ('model', 'base_model', 'head_model')
             for value in getattr(args, flag, None) or []}
    if len(hosts) > 1:
        smaller += [(f'--host {h}', count(lambda job, h=h: job['host'] == h)) for h in hosts if named <= {h}]
    if args.command != 'check':  # check picks its own cases.
        suites = {job['case'].id: job['case'].suite for job in jobs}
        if 'regression' in suites.values() and len(set(suites.values())) > 1:
            smaller.append(('--suite regression', count(lambda job: job['case'].suite == 'regression')))
        cases = list(dict.fromkeys(job['case'].id for job in jobs))
        if len(cases) > 1:
            smaller.append((f'--case {cases[0]}', count(lambda job: job['case'].id == cases[0])))
    # Explicit --looks must end at --n, so a smaller --n alone would be refused; check sets its own looks.
    if n > check.GUARD_N and (args.command == 'check' or not getattr(args, 'looks', None)):
        smaller.append((f'--n {check.GUARD_N}', -(-len(jobs) * check.GUARD_N // n)))
    fits = [f'{flag} ({ui.count(trials, "trial")})' for flag, trials in smaller if trials <= limit]
    rest = [f'{flag} ({ui.count(trials, "trial")})' for flag, trials in smaller if trials > limit]
    text = f'the plan has {len(jobs)} trials, above max_runs = {limit}'
    if fits:
        text += '. Smaller plans that fit: ' + ', '.join(fits)
    if rest:
        text += ('. Still above it: ' if fits else '. Narrower plans, still above it: ') + ', '.join(rest)
    if len(jobs) <= runner.limits()['max_runs']:  # A lower --max-runs refused it: the project limit allows it.
        return text + f'. Or pass --max-runs {len(jobs)}'
    # Without --max-runs the plan takes the project limit, so raising it is enough.
    return text + f'. Or raise [limits] max_runs in {config.FILENAME}' + (
        f', then pass --max-runs {len(jobs)}' if getattr(args, 'max_runs', None) is not None else '')


def cost_estimate(per_model, reported):
    """{usd, per_model, unknown, basis} for a dry run: the median recorded cost of one trial of each model,
    times its planned trials. usd is None unless every model has a recorded cost."""
    found, unknown = {}, []
    for name, trials in per_model.items():
        host, _, model = name.partition(':')
        each = history.typical_cost(host, model) if reported.get(host, True) else None
        found[name] = each * trials if each is not None else None
        if each is None:
            unknown.append(name)
    total = None if unknown else round(sum(found.values()), 2)  # Sum before rounding, so cents do not drift.
    found = {name: None if part is None else round(part, 2) for name, part in found.items()}
    return {'usd': total, 'per_model': found, 'unknown': unknown,
            'basis': 'the median host-reported cost of one trial of the model in past runs on this machine, times '
                     'the most trials the plan can run'}


def cost_lines(estimate, reported):
    lines = []
    if estimate['usd'] is not None:
        lines.append(ui.info(f'about {estimate["usd"]:.2f} USD at most, from past runs of the same models'))
    for name in estimate['unknown']:
        host = name.partition(':')[0]
        lines.append(ui.info(f'{name}: cost unknown, ' + ('the host reports no cost' if not reported.get(host, True)
                                                          else 'no past run of this model here')))
    return lines


def no_cost_hosts(hosts):
    return [h for h in hosts if not registry.get(h).reports_cost]


def plan_view(jobs, setups, models, trigger=None):
    revisions = {key: setup['revision'] for key, setup in setups.items()}
    arm_models = {key: arms.models(setup, models) for key, setup in setups.items()}
    return [{'case': j['case'].id, 'host': j['host'], 'model': arm_models[j['arm']][j['host']], 'arm': j['arm'],
             'revision': revisions[j['arm']], 'index': j['index'],
             'trigger': runner.effective_trigger(trigger or j['case'].trigger, not arms.mounts_skills(setups[j['arm']]))}
            for j in jobs]


def resolve_arms(parser, values, overrides=None):
    """Resolve (role, value) pairs to arms, with {role: {host: model}} laid over their models.

    Return {key: setup}, or exit before any trial."""
    overrides = overrides or {}
    try:
        setups = arms.keyed([arms.with_model(arms.resolve(value, role), overrides.get(role))
                             for role, value in values])
    except ValueError as error:
        parser.error(str(error))
    return setups


def check_arm_servers(parser, setups, chosen, hosts):
    """Exit before any trial when an arm's MCP servers cannot run as configured."""
    for key, setup in setups.items():
        if not setup.get('mcp'):
            continue
        servers = arm_mcp.read(setup)[0]  # resolve() already read it once, so it parses.
        for host in hosts:
            if not registry.get(host).supports_mcp:
                parser.error(f'{host} does not support MCP servers (arm {key}: mcp = {setup["mcp"]!r})')
        for case in chosen:
            clash = sorted({stub['name'] for stub in case.mcp} & set(servers))
            if clash:
                parser.error(f'arm {key}: MCP server {", ".join(clash)} has the name of a [[mcp]] stub in '
                             f'case {case.id}; rename one of them')
        missing = arm_mcp.unlisted(servers, arm_mcp.pass_patterns())
        if missing:
            parser.error(f'arm {key}: ' + '; '.join(f'server {name} reads {", ".join(variables)}'
                                                    for name, variables in missing.items())
                         + ', which [run] pass_env does not list, so the trial environment never holds them')


def command_trials(parser, args, values, setups=None):
    """Run or compare arms. values are (role, arm or revision) pairs; setups, when given, are resolved already."""
    overrides = {role: model_overrides(parser, getattr(args, f'{role}_model', None) or [], f'--{role}-model')
                 for role in ('base', 'head')}
    setups = setups or resolve_arms(parser, values, overrides)
    chosen, hosts, setups, models, arm_hosts, jobs, values = plan(parser, args, setups)
    for role, found in overrides.items():  # A flag for a host the run leaves out would be silently ignored.
        unused = sorted(set(found) - set(hosts))
        if unused:
            parser.error(f'--{role}-model names {", ".join(unused)}, which this run does not use '
                         f'(hosts: {", ".join(hosts)})')
    revisions = {key: setup['revision'] for key, setup in setups.items()}
    check_arm_servers(parser, setups, chosen, hosts)
    # Read the A/A runs before any trial, so a wrong --noise-floor fails fast.
    args.noise_reference = noise_reference(parser, args.noise_floor) if getattr(args, 'noise_floor', None) else None
    blind = no_cost_hosts(hosts)
    if blind and args.max_cost_usd is not None:  # The cap counts reported cost only, so it never stops these hosts.
        print(ui.warn(f'{", ".join(blind)} report{"s" if len(blind) == 1 else ""} no cost, so --max-cost-usd does not '
                      'count their trials; bound them with --n or --max-runs'), file=sys.stderr)
    if args.dry_run:
        trials = plan_view(jobs, setups, models, args.trigger)
        lines = [f"{t['case']} {t['host']}:{t['model']} {t['arm']}={t['revision']} #{t['index']}"
                 + (' trigger=auto' if t['trigger'] == 'auto' else '') for t in trials]
        per_model = {}
        for t in trials:
            per_model[f"{t['host']}:{t['model']}"] = per_model.get(f"{t['host']}:{t['model']}", 0) + 1
        lines = [f'arm {key}: {arms.describe(setup)}' for key, setup in setups.items()] + lines
        if len(per_model) > len(hosts):  # Several models on one host: say how the plan splits.
            lines += [ui.info(f'{name}: {ui.count(count, "trial")}') for name, count in per_model.items()]
        reported = {h: registry.get(h).reports_cost for h in hosts}
        estimate = cost_estimate(per_model, reported)
        lines += cost_lines(estimate, reported)
        data = {'dry_run': True, 'arms': list(setups), 'setups': setups, 'trials': trials, 'count': len(trials),
                'per_model': per_model, 'cost_estimate_usd': estimate['usd'], 'cost_estimate': estimate} | extra(args)
        if args.because is not None:
            data['selected_because'] = {c.id: args.because[c.id] for c in chosen}
            lines = [ui.info(f"{c.id}: {'; '.join(args.because[c.id])}") for c in chosen] + lines
        emit(args, data, '\n'.join(lines + [ui.info(f'{len(jobs)} trials' + (' at most' if values['looks'] else '') +
                                                      '; no native calls made')]))
        return EXIT['ok']
    options = {'n': values['n'], 'models': models, 'effort': args.effort, 'timeout': args.timeout,
               'jobs': values['jobs'], 'max_minutes': values['max_minutes'], 'max_cost_usd': args.max_cost_usd,
               'budget_usd': args.budget_usd, 'trigger': args.trigger, 'correction': args.correction,
               'looks': values['looks'], 'arm_hosts': arm_hosts, 'invocation': invocation(args, values)}
    if getattr(args, 'pilot', False):
        options['pilot'] = pilot_decision(args, jobs)
    if not args.json:
        print(ui.banner('seatrial', f'{len(jobs)} trials' + (' at most' if values['looks'] else '') +
                        f' on {", ".join(hosts)}'), file=chatter(args))
    try:
        try:
            meta, records, work = runner.execute(chosen, hosts, revisions, options, on_record=progress(args),
                                                 setups=setups)
        finally:  # Also on Ctrl-C, so the message that follows starts on its own line.
            ui.end_live(chatter(args))
    except SystemExit as error:
        return report_error(str(error), 'failed')
    if meta.get('pilot_only'):
        # A pilot of one trial per arm judges nothing; keep it out of the trend history.
        code = publish(args, meta, records, chosen, work)
        return EXIT['ok'] if meta.get('pilot_declined') else code
    return publish(args, meta, records, chosen, work, command=args.command)


def trial_tokens(usage):
    """The tokens a trial used. Codex counts cached input in input_tokens and reasoning in
    output_tokens, so those two are the total when present; else every top-level token count."""
    if any(key in usage for key in ('input_tokens', 'output_tokens')):
        keys = ('input_tokens', 'output_tokens')
    else:
        keys = [key for key in usage if 'token' in key]
    return sum(usage[key] for key in keys
               if isinstance(usage.get(key), (int, float)) and not isinstance(usage.get(key), bool))


def pilot_projection(records, jobs):
    """{host: {trials, planned, cost_usd, per_trial_usd, projected_usd, tokens_per_trial}} from the pilot.

    per_trial_usd is the mean host-reported cost of the host's pilot trials, or None when the host
    reports none; projected_usd is that times the trials the plan can run on the host."""
    found = {}
    for host in dict.fromkeys(job['host'] for job in jobs):
        mine = [r for r in records if r['host'] == host]
        costs = [r['cost_usd'] for r in mine if isinstance(r.get('cost_usd'), (int, float))]
        tokens = [trial_tokens(r['usage']) for r in mine if isinstance(r.get('usage'), dict)]
        planned = sum(1 for job in jobs if job['host'] == host)
        per_trial = sum(costs) / len(costs) if costs else None
        found[host] = {'trials': len(mine), 'planned': planned, 'cost_usd': round(sum(costs), 4) if costs else None,
                       'per_trial_usd': per_trial, 'projected_usd': round(per_trial * planned, 2) if costs else None,
                       'tokens_per_trial': round(sum(tokens) / len(tokens)) if tokens and any(tokens) else None}
    return found


def pilot_decision(args, jobs):
    """The runner's pilot callback: print what the pilot cost and what the plan would, and decide.

    Stop when the projection exceeds --max-cost-usd; on a terminal, ask; otherwise go on."""
    stream = sys.stderr if args.json else chatter(args)

    def decide(records):
        found = pilot_projection(records, jobs)
        lines = ['', ui.style('Pilot:', 'bold')]
        for host, row in found.items():
            if row['per_trial_usd'] is not None:
                lines.append(ui.info(f"{host}: {row['trials']} trials cost {row['cost_usd']:.4f} USD, "
                                     f"{row['per_trial_usd']:.4f} each; the {row['planned']} planned trials would cost "
                                     f"at most about {row['projected_usd']:.2f} USD"))
            else:
                tokens = f", about {row['tokens_per_trial']:,} tokens each" if row['tokens_per_trial'] else ''
                lines.append(ui.info(f"{host}: {row['trials']} trials, no cost reported{tokens}; the plan runs "
                                     f"at most {row['planned']}"))
        total = sum(row['projected_usd'] for row in found.values() if row['projected_usd'] is not None)
        print('\n'.join(lines), file=stream, flush=True)
        if args.max_cost_usd is not None and total > args.max_cost_usd:
            print(ui.warn(f'the projection, {total:.2f} USD, is above --max-cost-usd {args.max_cost_usd:g}; '
                          'stopping after the pilot'), file=stream)
            return False
        if ui.interactive() and not args.json and not getattr(args, 'no_prompt', False):
            go = ui.confirm('Run the rest? It stops early when the verdict is clear.', True)
            if not go:
                print(ui.info('Stopped after the pilot.'), file=stream)
            return go
        return True
    return decide


def invocation(args, values):
    """What the headline needs to repeat this run: the command, its arm values, and the flags that shape
    what a trial measures. Selection and n come from the summary itself."""
    found = {'command': args.command}
    if args.command == 'check':
        found['base_ref'] = (args.check_info or {}).get('base_ref')
        found['hosts'] = list(getattr(args, 'check_hosts', None) or [])
        return found
    flags = []
    for name in headline.KEPT_FLAGS:
        value = getattr(args, name[2:].replace('-', '_'), None)
        if name == '--correction' and value == 'none':
            continue
        for item in value if isinstance(value, list) else [value] if value is not None else []:
            flags += [name, str(item)]
    found['flags'] = flags
    found['sequential'] = bool(values.get('looks'))
    return found


def publish(args, meta, records, chosen, work, name='summary.json', command=None):
    """Write and print the summary. With command, also append the run's rows to the trend history."""
    correction = (getattr(args, 'correction', None) or meta.get('correction')
                  or (meta.get('multiple_comparisons') or {}).get('method') or 'none')
    if getattr(args, 'noise_reference', None):
        meta = dict(meta, noise_reference=args.noise_reference)
    summary = report.summarize(meta, records, chosen, correction)
    if any(r.get('zero_tolerance') for e in summary['cases'].values() for r in e['hosts'].values()):
        try:  # Earlier base failures of the assertion: is the rule flaky without the change?
            report.add_zero_history(summary, history.read()[0], str(work))
        except Exception as error:  # The history is context; a broken file never loses the run's result.
            print(ui.warn(f'could not read the trend history: {type(error).__name__}: {error}'), file=sys.stderr)
    (work / name).write_text(json.dumps(summary, indent=2) + '\n')
    if command:
        record_history(summary, records, work, command)
    regressed = [f'{c} {h}' for c, e in summary['cases'].items() for h, r in e['hosts'].items()
                 if (r.get('decision') or {}).get('verdict') == 'regressed']
    underpowered = [f'{c} {h}' for c, e in summary['cases'].items() for h, r in e['hosts'].items()
                    if (r.get('interpretation') or {}).get('underpowered')]
    fmt = getattr(args, 'format', 'table')
    if args.json and fmt not in PAGES:
        print(json.dumps({'run_dir': str(work), 'stopped_early': bool(meta.get('stopped_early')),
                          'headline': headline.as_dict(summary),
                          'regressed': regressed, 'underpowered': underpowered, 'summary': summary} | extra(args),
                         indent=2, default=str))
    else:
        print(report.render(summary, fmt, getattr(args, 'details', False)))
        # Keep Markdown on stdout free of the local path, so it can be posted as is.
        print(f'\nrun directory (local only): {work}', file=chatter(args))
    append_summary(args, summary)
    if meta.get('stopped_early'):
        return EXIT['failed']
    if regressed and getattr(args, 'fail_on_regression', False):
        return EXIT['regressed']
    return EXIT['ok']


def extra(args):
    """Fields a command adds to the run's JSON document: `check` adds what it detected."""
    found = getattr(args, 'check_info', None)
    return {'check': found} if found else {}


def run_directory(parser, value):
    if value != 'latest':
        path = Path(value).expanduser()
        if not (path / 'records.jsonl').is_file():
            parser.error(f'{path} is not a run directory')
        return path
    runs = report.runs(config.current().state, config.current().root)
    if not runs:
        parser.error('no retained runs for this project yet; run `seatrial run`')
    return Path(runs[0]['path'])


def command_regrade(parser, args):
    work = run_directory(parser, args.run_dir)
    root = runner.run_meta(work).get('root')
    if root and root != str(config.current().root):
        parser.error(f'{work} belongs to the project at {root}; regrade it from there')
    try:
        cases = case_index.discover()
        meta, records = runner.regrade(work, cases)
    except ValueError as error:
        parser.error(str(error))
    chosen = [cases[c] for c in dict.fromkeys(r['case_id'] for r in records) if c in cases]
    return publish(args, meta, records, chosen, work, 'summary-regraded.json')


def stored_summary(parser, work):
    """The run's regraded summary if there is one, else its summary."""
    path = work / 'summary-regraded.json'
    if not path.exists():
        path = work / 'summary.json'
    if not path.exists():
        parser.error(f'{work} has no summary; the run may still be going, or it stopped: run `seatrial regrade {work}`')
    return json.loads(path.read_text())


def noise_reference(parser, values):
    """The noise floor of the A/A runs named by --noise-floor; a run that is not A/A is a usage error."""
    runs, seen = [], set()
    for value in values:
        work = run_directory(parser, value)
        if work.resolve() in seen:  # The same run named twice is one measurement, not two.
            continue
        seen.add(work.resolve())
        runs.append((work.name, stored_summary(parser, work)))
    try:
        return report.noise_reference(runs)
    except ValueError as error:
        parser.error(str(error))


def command_report(parser, args):
    work = run_directory(parser, args.run_dir)
    summary = stored_summary(parser, work)
    if args.noise_floor:
        summary['noise_reference'] = noise_reference(parser, args.noise_floor)
    if args.correction or args.noise_floor:  # Rebuilds the interpretation, so a reading is never added twice.
        summary = report.correct(summary, args.correction or (summary.get('multiple_comparisons') or {}).get('method')
                                 or 'none')
    text = report.render(summary, args.format, getattr(args, 'details', False))
    if args.format in PAGES:  # What the user asked for: badge JSON or an HTML page, with or without --json.
        print(text)
    else:
        emit(args, {'run_dir': str(work), 'headline': headline.as_dict(summary), 'summary': summary}, text)
    append_summary(args, summary)
    return EXIT['ok']


def record_history(summary, records, work, command):
    """Append the run's rows to the history file; a write failure warns and keeps the run's result."""
    try:
        history.append(history.rows(summary, records, work, command))
    except Exception as error:  # Never lose a finished run's result to its history row.
        print(ui.warn(f'could not append to the trend history: {type(error).__name__}: {error}'), file=sys.stderr)


def command_trend(parser, args):
    since = None
    if args.since:
        try:
            since = history.parse_since(args.since)
        except ValueError:
            parser.error(f'--since {args.since!r}: use a date such as 2026-11-01 or an ISO date-time')
    if args.last is not None and args.last < 1:
        parser.error('--last must be at least 1')
    if args.window < 1:
        parser.error('--window must be at least 1')
    reference = noise_reference(parser, args.noise_floor) if args.noise_floor else None
    found, skipped = history.read(cases=args.case, hosts=args.host, arms=args.arm)
    # A/A rows from any arm measure the floor, so read them past the --case, --host, and --arm filters.
    every = history.read()[0] if args.case or args.host or args.arm else found
    # A case ID no row names, such as a stray word read as one, would print nothing and pass --fail-on-drift.
    # Look in every row, so a real case that --host or --arm filters out is not called a wrong ID.
    unseen = sorted(set(args.case) - {row.get('case_id') for row in every})
    if unseen:
        print(ui.warn(f"no trend rows for {', '.join(unseen)}; check the case IDs"), file=sys.stderr)
    # Mark changes before the skill and date filters, so a row's marker compares it with the run before it.
    grouped = history.series(found)
    if args.skill:
        grouped = {key: [r for r in group if r.get('skill') in args.skill] for key, group in grouped.items()}
        grouped = {key: group for key, group in grouped.items() if group}
    # Drift tests the full series, so --since and --last narrow what prints, not the baseline.
    # A --noise-floor run that also wrote history rows is one A/A run, so read it from the run only.
    floors = drift.merge_floors(drift.floors_from_history(every, skip_runs=(reference or {}).get('runs', ())),
                                drift.floors_from_reference(reference))
    full = grouped
    if since:
        grouped = {key: [r for r in group if history.parse_since(r['date']) >= since] for key, group in grouped.items()}
    if args.last:
        grouped = {key: group[-args.last:] for key, group in grouped.items()}
    grouped = {key: group for key, group in grouped.items() if group}
    # The correction family is the series that print; each still tests its full history.
    tested, family = drift.analyze({key: full[key] for key in grouped}, args.window, args.correction, floors)
    # Only series that ran in the newest run are current: a retired case keeps its last result, and
    # --fail-on-drift must not fail every later run on it.
    latest = newest_row(full[key] for key in grouped)
    drift.mark_current(tested, {key: full[key] for key in grouped}, latest and latest.get('run_dir'))
    if skipped:
        print(ui.warn(f'skipped {ui.count(skipped, "unreadable line")} in {history.path()}'), file=sys.stderr)
    tables = write_tables(grouped) if args.format == 'markdown' and not args.json else None
    for key, group in grouped.items():
        for row in group:
            row['drift'] = tested.get(key) if row is group[-1] else None
    emit(args, [row for group in grouped.values() for row in group],
         history.render(grouped, args.format, tested, args.correction, family, args.window, tables))
    if args.fail_on_drift and drift.declined(tested):
        return EXIT['drifted']
    return EXIT['ok']


def newest_row(groups):
    """The row of the newest run among these series; dates have one-second resolution, so on a tie the
    row appended last wins."""
    newest = None
    for row in (row for group in groups for row in group):
        if newest is None or history.parse_since(row['date']) >= history.parse_since(newest['date']):
            newest = row
    return newest


def write_tables(grouped):
    """Write the per-run tables to trend.md in the newest run directory, so a CI artifact keeps them.

    Return the path, or None when the newest row's run directory no longer exists."""
    newest = newest_row(grouped.values())
    work = Path(newest['run_dir']) if newest and newest.get('run_dir') else None
    if not work or not work.is_dir():
        return None
    try:
        target = work / 'trend.md'
        target.write_text(history.markdown_tables(grouped) + '\n', encoding='utf-8')
        return target
    except OSError as error:
        print(ui.warn(f'could not write the per-run trend tables: {error}'), file=sys.stderr)
        return None


def append_summary(args, summary):
    """Append the comment Markdown to --summary-file; a write failure warns and keeps the run's result."""
    path = getattr(args, 'summary_file', None)
    if path:
        try:
            with open(path, 'a', encoding='utf-8') as handle:
                handle.write(report.comment(summary) + '\n\n')
        except OSError as error:
            print(ui.warn(f'could not append to --summary-file: {error}'), file=sys.stderr)


def command_runs(parser, args):
    found = report.runs(config.current().state, config.current().root)[:args.limit]
    rows = [[r['name'], r['finished'], ','.join(r['hosts']), len(r['cases']),
             '-' if r['cost_usd'] is None else f"{r['cost_usd']:.2f}", r['path']] for r in found]
    emit(args, found, ui.table(['Run', 'Trials', 'Hosts', 'Cases', 'Cost USD', 'Path'], rows)
         if found else ui.info('no retained runs yet'))
    return EXIT['ok']


def command_hosts(parser, args):
    data = []
    for name, adapter in sorted(registry.available().items()):
        version = None if args.no_probe else adapter.version()
        data.append({'name': name, 'default_model': adapter.default_model, 'model': registry.model(name),
                     'efforts': list(adapter.efforts), 'cli_version': version,
                     'enabled': name in config.current().hosts})
    rows = [[d['name'], d['model'], ','.join(d['efforts']),
             ui.style(d['cli_version'] or ('not probed' if args.no_probe else 'not found'),
                      'green' if d['cli_version'] else 'yellow'), 'yes' if d['enabled'] else 'no'] for d in data]
    emit(args, data, ui.table(['Host', 'Model', 'Efforts', 'CLI', 'Enabled'], rows))
    return EXIT['ok']


def command_schema(parser, args):
    from seatrial.ports import HostAdapter
    data = {
        'config_file': config.FILENAME,
        'config_sections': {**{k: sorted(v) for k, v in config.SECTIONS.items()},
                            'arms.<name>': list(arms.FIELDS)},
        'case_layout': '<cases>/<skill>/<case-id>/{case.toml, case.py, fixture/}',
        'case_toml': {'required': list(case_index.REQUIRED),
                      'optional': sorted(set(case_index.Case.__dataclass_fields__) - set(case_index.REQUIRED)
                                         - {'path', 'module'}),
                      'suites': list(case_index.SUITES), 'assertion_kinds': list(case_index.KINDS),
                      'id_pattern': case_index.ID.pattern,
                      'mcp': {'name': f'stub server name; pattern {stub_mcp.SERVER_NAME.pattern}; tools appear '
                                      'as mcp__<name>__<tool>',
                              'responses': 'path inside the case folder to a response file'},
                      'cli': 'list of command names put first on the trial PATH; each call is logged to '
                             'evidence cli_calls as {name, args, cwd, exit}; "seatrial" runs this seatrial'},
        'mcp_responses': {'<tool name>': {'description': 'str (optional)',
                                          'input_schema': 'JSON Schema object with "type": "object" (optional)',
                                          'responses': [{'match': '{input field: regular expression} (optional; '
                                                                  'first fitting response answers)',
                                                         'result': 'str, or any JSON value sent as JSON text',
                                                         'is_error': 'bool (optional)'}]},
                          'unmatched': 'a call no response fits gets an error result',
                          'log': '<trial>/mcp/<name>.jsonl, copied into evidence mcp_calls'},
        'case_py': {'build(project)': 'create the project under `project`; return the prompt without the skill '
                                      'invocation',
                    'grade(project, evidence)': 'return {assertion: (passed, note)}; may return '
                                                '{"_status": "control", "_note": ...}',
                    'solve(project)': 'optional; make the change a correct agent makes and return None or a '
                                      'dict of evidence keys; only `check-case` calls it',
                    'globals': ['CASE', 'ID', 'FIXTURE', 'SHARED']},
        'check_case': {'checks': list(casecheck.CHECKS), 'levels': ['ok', 'warn', 'fail', 'skip'],
                       'exit': 'config when a case fails a check; no host calls'},
        'preregister': {'json': '{ok, file, schema, locked_at, note, plan: {claim_n, guard_n, correction, hosts, '
                                'models}, cases: {id: {role, skill, identity}}, amendments: [{date, reason, cases, '
                                'plan_changed, before}]}',
                        'verify_json': '{file, locked_at, ok, changed: [{case, role, fields}], missing, unlocked}',
                        'exit': 'config when --verify finds a locked case changed or gone, or the file cannot be '
                                'read; usage when the file is locked and --reason is missing'},
        'check': {'base': '--base REF, else origin/<GITHUB_BASE_REF>, origin/HEAD, origin/main, origin/master, main, '
                          'or master, taking the local branch when the remote-tracking one is behind it; the base '
                          'arm is the merge base with HEAD, the head arm the working tree',
                  'detects': {'skills': 'a skill folder changed: that skill\'s cases',
                              'instruction files': 'a file a host reads (' + ', '.join(sorted(
                                  {p for a in registry.available().values() for p in a.instruction_files}))
                                  + ') at the project root, or in a subfolder when an arm lists it: every '
                                    'case on a host that reads it; another file under an arm\'s files path: '
                                    'every case; both arms mount them, each '
                                    'from its revision',
                              'mcp': f'{", ".join(inventory.MCP_FILES)} or an arm\'s mcp file: every case',
                              'model': '[hosts.models] changed in seatrial.toml: every case on that host, and trials '
                                       'on that host only; each arm runs its side\'s model',
                              'cases': 'only case files, shared paths, identity_files, or python_path changed: '
                                       'check-case on those cases, no trials'},
                  'run': f'check-case first, then a guard compare with {check.GUARD_N} trials per arm (--n '
                         f'{check.LOOKS[-1]}: sequential looks {list(check.LOOKS)}, to claim an improvement; capped '
                         'at max_n), holm correction, and the configured model of each host',
                  'json': '{check: {base_ref, base, changed, selected_because, compared, validated_only}} beside '
                          'the compare document; {ok: true, checked: false, message} when nothing needs trials, '
                          'with dry_run: true and count: 0 under --dry-run; with --format badge or html, the '
                          'badge or page instead, unless --dry-run',
                  'exit': 'ok when nothing changed; config when a case fails check-case; regressed on a '
                          'regressed verdict; failed when the run stopped early; no_cases when the project has '
                          'no cases; usage on a bad --base or --host'},
        'evidence_keys': {k: getattr(v, '__name__', str(v)) for k, v in EVIDENCE_KEYS.items()} | {
            k: f"{v.__name__} (optional)" for k, v in OPTIONAL_EVIDENCE_KEYS.items()} | {
            'project_base': 'str | None', 'source_changes': 'list', 'git_changed': 'bool', 'git_changes': 'list',
            'plugin_changed': 'bool'},
        'statuses': {'graded': list(report.GRADED),
                     'invalid': ['incomplete', 'trace_incomplete', 'timeout', 'host_stall', 'usage_limit',
                                 'auth_error', 'harness_error', 'stale', 'control', 'contaminated', 'wrong_model',
                                 'grader_timeout']},
        'status_notes': {'contaminated': 'a NONE trial loaded a skill',
                         'grader_timeout': 'the grader ran past its time limit; seatrial regrade grades it again',
                         'wrong_model': 'the host reported a session model other than the one the arm asked for; '
                                        'the record keeps both as model and reported_model'},
        'revisions': {'<git revision>': 'the skills folder at that commit',
                      WORKTREE: 'the skills folder in the checkout, uncommitted changes included',
                      NONE: 'no plugin and no skill invocation; the prompt is the request from build()'},
        'arms': {'[arms.<name>]': 'a named setup in seatrial.toml; --base, --head, and --rev take its name, '
                                  'which wins over a Git ref of the same name',
                 'fields': {'revision': 'a Git revision, WORKTREE, or NONE (required)',
                            'skills': 'bool, default true; false mounts no skills, and the trials run like NONE '
                                      'trials while the revision still supplies files',
                            'files': '[str]: repository paths relative to seatrial.toml, files or folders, copied '
                                     'from the revision into each trial project at the same path; a host whose '
                                     'project instructions need a switch (Claude Code) loads them for this arm. '
                                     'A fixture that writes the same path is an error before any trial',
                            'mcp': 'path, relative to seatrial.toml, of an MCP configuration file read at the '
                                   "arm's revision (the checkout for WORKTREE and NONE), or false for no servers "
                                   '(the default)',
                            'model': '{host: model} (optional); overrides --model, [hosts.models], and the adapter '
                                     'default for those hosts on this arm'},
                 'mcp_file': {'mcpServers': {'<server name>': {
                     'command': 'str; relative paths resolve from the repository root at the arm\'s revision',
                     'args': '[str] (optional)', 'env': '{name: str} (optional)', 'type': '"stdio" (optional)'}},
                     'server_name': f'pattern {arm_mcp.SERVER_NAME.pattern}; tools appear as mcp__<name>__<tool>; '
                                    'a name a case [[mcp]] stub also uses is a usage error',
                     'variables': '${NAME} in command, args, or env reads NAME from the trial environment; '
                                  'NAME must match [run] pass_env and be set, except the built-in '
                                  + ', '.join(arm_mcp.BUILT_IN),
                     'identity': 'summary.revisions.<arm>.mcp hashes the parsed file and every repository path '
                                 'its command and args name'},
                 'model_flags': {'--base-model HOST=MODEL': "compare: the base arm's model for one host; overrides "
                                                            "the arm's model table; repeatable",
                                 '--head-model HOST=MODEL': 'compare: the same for the head arm',
                                 '--model HOST=A,B': 'run: one arm per model, keyed by the model name, each on its '
                                                     'own host only; pass rates per model, no verdict'},
                 'keys': 'records, summaries, and trend rows key an arm on its name, or on its role (run, base, '
                         'head) when it is a bare revision or both sides name the same arm',
                 'unknown': 'a value that is neither a configured arm nor a revision is a usage error before '
                            'any trial; the message lists the known arms'},
        'triggers': {'explicit': 'the prompt starts with the host skill invocation (default)',
                     'auto': 'the prompt is the request alone; the plugin stays mounted'},
        'built_in_assertions': {'skill_triggered': 'the trace shows the case skill; declare it under assertions to use it'},
        'verdicts': ['improved', 'non-inferior', 'regressed', 'inconclusive'],
        'cost_notes': {'cheaper': 'non-inferior, and head cost is lower with Mann-Whitney p < 0.05',
                       'costlier': 'any verdict with p-values, and head cost is higher with Mann-Whitney p < 0.05'},
        'corrections': {'none': 'raw Fisher p-values (default)',
                        'holm': 'Holm step-down; controls the family-wise error rate',
                        'bh': 'Benjamini-Hochberg; controls the false discovery rate'},
        'stop_reasons': {'zero_tolerance': 'a zero-tolerance assertion newly failed',
                         'significant': 'a Fisher test passed the per-look threshold',
                         'futility': 'the remaining trials could not reach a significant result',
                         'max_n': 'the last look was reached'},
        'summary_fields': {
            'seatrial_version': 'str: the seatrial that ran it; absent in runs before 0.7.2. status reports '
                                'stale_baseline when the newest baseline run has another',
            'invocation': '{command: "run"|"compare"|"check", base_ref?, hosts?, flags?, sequential?}: how the '
                          'run started, so headline.next_command can repeat it; absent in older runs',
            'arms': '[str]: the arm keys, base first and head second in a compare; ["run"] or [<name>] for a run',
            'setups': '{arm: {name: str|null, role: "run"|"base"|"head", revision: str, skills?: bool, '
                      'files?: [str], mcp?: str|false, model?: {host: str}}}: each arm\'s resolved setup; name is '
                      'null for a bare revision; skills, files, mcp, and model only when the arm sets them. An arm '
                      'with MCP servers also has revisions.<arm>.mcp, the hash of its MCP configuration and server files',
            'revisions.<arm>': '{name: str, sha: str|None, tree: str|None, files?: str, dirty?: bool, skills?: false, '
                               'instructions?: str, mcp?: str}: what the arm mounted. skills is false for an arm with '
                               'skills = false; instructions is "files:<sha256>" of the instruction files an arm '
                               'with files mounted',
            'models': '{host: model}: the run-wide model of each host, for arms without a model of their own',
            'arm_models': '{arm: {host: model}}: the model each arm ran on each of its hosts; present with arm '
                          'models: when an arm set its own model or a run listed several',
            'arm_hosts': '{arm: [host]}: the hosts each arm ran on; present with arm models, for a run over '
                         'several models only',
            'skill_trees': '{arm: {skill: str|None}}: the skill_tree hash of each selected skill as mounted',
            'label': "'a/a' when both arms mounted the same skills, instruction files, and MCP servers on the same "
                     "models (a noise-floor run), 'a/b' when they differ in any of them, null for one arm or a run "
                     "over several models",
            'aa': '{comparisons: int, noisy: ["<case> <host>"], max_difference: float|null}; present for A/A runs',
            'cases.<id>.hosts.<host>.noise': '{difference: float|null, max_difference: float|null, '
                                             'max_assertion: str|null, verdict: str, noisy: bool}; absolute '
                                             'head-minus-base pass-rate differences, primary and largest; noisy '
                                             'when the verdict is not non-inferior or inconclusive; present for '
                                             'A/A runs; differences are null when the decision has a reason',
            'noise_reference': '{runs: [str], n: [int], models: [{host: model}], cases: {id: {host: {difference: float, noisy: bool, '
                               'runs: int, grader_sha256: str|null}}}}; the A/A runs a comparison is read against; '
                               'grader_sha256 is "mixed" when the runs graded different case versions; present with '
                               '--noise-floor',
            'cases.<id>.hosts.<host>.noise_floor': '{difference: float, noisy: bool, runs: int, observed: float, '
                                                   'within: bool}; the reference drift, this run\'s absolute primary '
                                                   'difference, and whether it is at or below the drift; never '
                                                   'changes the verdict; {stale: true} alone when the case changed since the A/A runs; present '
                                                   'with --noise-floor',
            'sequential': '{looks: [int], rule: str, alpha: float, threshold: float, stop_family: int, '
                          'trials_planned: int, trials_run: int, trials_saved: int, trials_skipped: int, '
                          'cases: {id: {host: <decision.sequential>}}}; present for --sequential runs',
            'cases.<id>.hosts.<host>.decision.sequential': '{looks: [{n: int, p_values: {assertion: float}, '
                                                           'threshold: float, outcome: str}], '
                                                           'stopped_at: int|null, stop_reason: str|null, '
                                                           'trials_saved: int, superseded: bool}; present for '
                                                           '--sequential runs',
            'multiple_comparisons': '{method: str, family_size: int, alpha: float}; the family leaves out '
                                    'tests whose pass counts cannot reach p < alpha',
            'cases.<id>.hosts.<host>.decision.p_values': '{assertion: float}, raw Fisher p-values; absent when '
                                                         'the decision has a reason',
            'cases.<id>.hosts.<host>.decision.adjusted_p_values': '{assertion: float}; present when p_values is '
                                                                  'and method is not none; equals the raw value '
                                                                  'for a test outside the family',
            'cases.<id>.hosts.<host>.decision.verdict_uncorrected': 'str; present only when the correction '
                                                                    'changed the verdict',
            'cases.<id>.hosts.<host>.decision.effect': '{assertion: {estimate: float, ci: [float, float], '
                                                       'level: float, metric: str}}; head minus base pass rate '
                                                       'with its 95% Newcombe interval, as fractions; metric is '
                                                       'rate_difference; absent when the decision has a reason',
            'cases.<id>.hosts.<host>.decision.effect_primary': 'the effect entry of the primary assertion; absent '
                                                               'when the decision has a reason',
            'cases.<id>.hosts.<host>.decision.cost': 'str | None: one of cost_notes; reported next to the verdict, '
                                                     'never changes it',
            'cases.<id>.hosts.<host>.efficiency': '{metric: {base_median: float|None, head_median: float|None, '
                                                  'shift: higher|lower|none|None, p_value: float|None}} for '
                                                  'cost_usd, num_turns, tool_errors, and wall_s over valid trials; '
                                                  'shift is where head values rank and p_value the Mann-Whitney '
                                                  'test, both None when an arm has no values; present with two arms',
            'cases.<id>.hosts.<host>.zero_tolerance': '{assertion: str, head_failed_trials: [str], head_failures: '
                                                      'int, head_valid: int, base_passes: int, base_valid: int, '
                                                      'base_failures_elsewhere: [{host, passes, valid}], history: '
                                                      '{failures, trials, runs}|None}; what a zero-tolerance '
                                                      'regression rests on; present for a new zero-tolerance '
                                                      'failure',
            'cases.<id>.hosts.<host>.arms.<arm>.zero_failures': '{assertion: [trial folder]}: the trials that '
                                                                'failed each zero-tolerance assertion, at most 5 '
                                                                'each; assertions without failures are left out',
            'cases.<id>.hosts.<host>.arms.<arm>.<metric>_values': '[number] for each efficiency metric over valid '
                                                                  'trials that report it',
            'cases.<id>.hosts.<host>.arms.<arm>.<metric>_median': 'number | None for each efficiency metric',
            'skills': '{skill: <pooled verdict>}: one exact stratified test per skill across its cases and hosts, '
                      'on each case\'s primary assertion; reported, never gated; empty without two arms',
            'skills.<skill>.verdict': 'one of pooled_verdicts, after any correction',
            'skills.<skill>.p_value': 'float | None: exact conditional (stratified Fisher) two-sided p-value; None '
                                      'when no case-host pair is informative',
            'skills.<skill>.odds_ratio': '{estimate: float|None, ci: [float, float]|None, level: float, method: '
                                         'mantel_haenszel} | None; head against base; estimate None when unbounded',
            'skills.<skill>.cmh': '{statistic: float, p_value: float} | None: Cochran-Mantel-Haenszel chi-square '
                                  'with continuity correction, reported beside the exact test',
            'skills.<skill>.cases': '[{case, host, assertion, base: [passes, valid], head: [passes, valid], shift}] '
                                    'for every pair in the test',
            'skills.<skill>.excluded': '[{case, host, reason}]; reason is one of pooled_exclusions',
            'skills.<skill>.strata': 'int: pairs in the test',
            'skills.<skill>.strata_excluded': 'int: pairs left out, the length of excluded',
            'skills.<skill>.base': '{passes, valid}: base passes and valid trials over the pairs in the test',
            'skills.<skill>.head': '{passes, valid}: head passes and valid trials over the pairs in the test',
            'skills.<skill>.shift': 'higher | lower | none | None: head passes against their expectation if the '
                                    'arms behaved the same; the direction of the verdict',
            'skills.<skill>.expected_head_passes': 'float | None',
            'skills.<skill>.directions': '{higher: int, lower: int, none: int}: pairs by head rate against base',
            'skills.<skill>.case_verdicts': '{verdict: int}: per-case verdicts of every compared pair',
            'skills.<skill>.alpha': 'float: multiple_comparisons.alpha',
            'skills.<skill>.family_size': 'int: pooled tests in the run\'s pooled correction family, apart from '
                                          'multiple_comparisons.family_size',
            'skills.<skill>.adjusted_p_value': 'float; present when p_value is not None and method is not none',
            'skills.<skill>.verdict_uncorrected': 'str; present only when the correction changed the pooled '
                                                  'verdict'},
        'pooled_verdicts': {'improved': 'exact stratified p < alpha with head above its expectation',
                            'regressed': 'exact stratified p < alpha with head below its expectation',
                            'inconclusive': 'otherwise, or no informative case-host pair'},
        'pooled_exclusions': {'insufficient_trials': 'the case decision has a reason, such as too few valid trials',
                              'no_variation': 'all passes or all failures in both arms; the pair cannot move the test'},
        'evidence_levels': list(stats.EVIDENCE),
        'interpretation_fields': {
            'verdict': 'the final decision verdict, after any correction', 'evidence': 'one of '
            'evidence_levels; strong is gate p < alpha / 5, significant is gate p < alpha, with '
            'multiple_comparisons.alpha',
            'deciding_assertion': 'str | None',
            'deciding_p_value': 'float | None: the gate p-value, adjusted when a correction ran, else Fisher',
            'primary': '{assertion, base, head, difference, p_value, intervals_overlap}; base and head are '
                       '{passes, valid, rate, ci: [low, high], margin}',
            'underpowered': 'bool: not significant, and the run had fewer trials than the observed change needs',
            'qualifiers': 'list of ' + ', '.join(stats.QUALIFIERS) + ': limits on what the verdict claims; '
                          'underpowered is a non-inferior that could have missed a drop over 50 points, '
                          'setup_unused is a head arm whose skills loaded in under half its valid trials, '
                          'flaky_base is a zero-tolerance regression whose assertion also failed without the change',
            'trials_needed': 'int | None: trials per revision to detect the observed change with 80% power at '
                             'alpha, on the primary assertion or, for inconclusive, on deciding_assertion',
            'detectable_change': 'float | None: smallest change the run could detect, on the trials_needed '
                                 'assertion',
            'alpha': 'float: per-test threshold for trials_needed; multiple_comparisons.alpha (0.05, or the '
                     'per-look threshold of a sequential run), divided by family_size under a correction',
            'explanation': 'str', 'recommendation': 'str | None'},
        'report_formats': list(report.FORMATS),
        'headline': '{result, certainty, next, next_command}: three plain-language sentences that open every '
                    'report and appear in the --json output of run, compare, check, and report; read from the '
                    'verdicts, never changing them. next_command is the exact seatrial command that carries out '
                    'next, or null when next is not a seatrial command or needs more than max_n trials',
        'history_file': f'<state>/{history.FILENAME}; one JSON row per case, host, and arm of each finished run '
                        'or compare; `trend` reads the rows whose root is this project',
        'history_fields': {
            'schema': 'int', 'date': 'str, ISO 8601 UTC, when the run finished', 'root': 'str, project root',
            'project': 'str', 'command': 'run | compare', 'run_dir': 'str', 'stopped_early': 'bool',
            'case_id': 'str', 'skill': 'str', 'case_version': 'int', 'grader_sha256': 'str',
            'fixture_sha256': 'str|None: hash of the case fixture and shared folders', 'host': 'str',
            'arm': 'str: the arm name, or run | base | head for an unnamed arm',
            'arm_name': 'str|None: the configured arm name; None for a bare revision',
            'setup': '{revision: str, skills?: false, files?: [str], mcp?: str, model?: {host: str}}|None: the arm\'s '
                     'resolved setup; None in rows written before named arms',
            'files_sha256': 'str|None: "files:<sha256>" of the instruction files the arm mounted; None without files',
            'mcp': 'str|None: SHA-256 of the arm\'s MCP configuration and the server files it names; None '
                   'without arm servers',
            'revision': '{name: str, sha: str|None, dirty: bool (WORKTREE only)}',
            'skill_tree': 'str|None: SHA-256 of the mounted skill folder and shared plugin files, other skills '
                          'left out; None for NONE',
            'model': 'str', 'cli_version': 'str', 'effort': 'str|None', 'trigger': 'explicit | auto',
            'trials': 'int', 'valid': 'int', 'primary': 'str', 'primary_passes': 'int',
            'primary_ci': '[float, float], 95% Wilson', 'assertion_passes': '{assertion: int}', 'all_pass': 'int',
            'cost_usd_total': 'float|None', 'cost_usd_median': 'float|None',
            'seatrial_version': 'str|None: the seatrial that ran it; None before 0.7.2',
            'verdict': 'str|None: the comparison verdict, on the head row of a compare',
            'label': "'a/a' | 'a/b' | None: the summary label; an a/a verdict measures noise, not a change",
            'changes': 'trend --json only: [{field, label, from, to}] for setup, mcp, skill_tree, files_sha256, '
                       'grader_sha256, fixture_sha256, model, and cli_version values that differ from the previous row '
                       'of the series; setup is marked for named arms only, and a setup, mcp, or files_sha256 first '
                       'recorded after an older row is not a change',
            'drift': 'trend --json only: the drift test object (drift_fields) on the latest row of each series; '
                     'null on earlier rows'},
        'drift_fields': {
            'baseline_runs': 'int: earlier runs pooled into the baseline, at most --window',
            'baseline_passes': 'int: primary passes over the baseline runs', 'baseline_valid': 'int',
            'latest_passes': 'int', 'latest_valid': 'int',
            'p_value': 'float|None: two-sided Fisher exact p, latest run against the pooled baseline',
            'adjusted_p_value': 'float|None: after --correction across every tested series; the raw p-value when '
                                'the test cannot reach alpha (Tarone) or the correction is none',
            'corrected': 'bool: adjusted_p_value is from the correction',
            'effect': '{estimate, ci: [low, high], level: 0.95, metric: rate_difference}|None: latest rate minus '
                      'baseline rate, Newcombe interval',
            'significant': 'bool: adjusted_p_value < 0.05 and the rate moved',
            'direction': 'decline | rise | none | None',
            'boundary': '[{field, label, from, to}]|None: the changes of the latest row when it is the first run '
                        'after them; the baseline is then the window before the change',
            'noise_floor': '{difference, noisy, runs, source: history|runs|history+runs, observed, within}|None: '
                           'the largest A/A primary difference for the case and host on the same grader',
            'reason': 'no_baseline | no_valid_trials | None: why p_value is None',
            'current': 'bool: the latest row of the series is from the newest run; --fail-on-drift gates only '
                       'current series',
            'reading': 'str: the result in one paragraph'},
        'host_adapter_methods': [m for m in ('version', 'invocation', 'prepare', 'command', 'environment',
                                             'collect', 'release', 'classify') if hasattr(HostAdapter, m)],
        'host_adapter_fields': {'instruction_files': '[str]: glob patterns, relative to the project, of the '
                                                      'instruction files the CLI reads; a pattern without "/" matches '
                                                      'a file name in any folder. doctor warns when an arm\'s files '
                                                      'match none'},
        'exit_codes': EXIT,
    }
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        for key, value in data.items():
            print(ui.style(key, 'bold'))
            print('  ' + json.dumps(value, indent=2).replace('\n', '\n  '))
    return EXIT['ok']


def command_preregister(parser, args):
    """Write the pre-registration, or with --verify compare it with the cases as they are now."""
    path = args.file or preregistration.default_path()
    if args.verify:
        try:
            document = preregistration.read(path)
            result = preregistration.verify(document, case_index.discover())
        except ValueError as error:
            return report_error(str(error), 'config')
        result = {'file': str(path), 'locked_at': document.get('locked_at')} | result
        lines = [ui.ok(f'{len(document["cases"])} locked cases unchanged since {document.get("locked_at")}')
                 if result['ok'] else ui.bad(f'locked cases changed since {document.get("locked_at")}')]
        lines += [ui.bad(f"{c['case']} ({c['role']}): {', '.join(c['fields'])} changed") for c in result['changed']]
        lines += [ui.bad(f'{c}: gone') for c in result['missing']]
        lines += [ui.info(f'{c}: not locked') for c in result['unlocked']]
        emit(args, result, '\n'.join(lines))
        return EXIT['ok'] if result['ok'] else EXIT['config']
    found = selected(parser, args, args.holdout)
    ids = {c.id for c in found}
    unknown = sorted(set(args.claim) - ids)
    if unknown:
        parser.error(f'--claim names cases that are not selected: {", ".join(unknown)}')
    cap = runner.limits()['max_n']
    for name, value in (('n', args.n), ('guard-n', args.guard_n)):
        if not 1 <= value <= cap:
            parser.error(f'--{name} must be between 1 and {cap} (limits in {config.FILENAME})')
    previous = None
    if path.exists():
        if not args.reason:
            parser.error(f'{path} is locked already; changing it needs a written reason: --reason TEXT')
        try:
            previous = preregistration.read(path)
        except ValueError as error:
            parser.error(str(error))
    hosts = sorted({h for c in found for h in c.hosts if not args.host or h in args.host})
    models = inventory.models()
    plan = {'claim_n': args.n, 'guard_n': args.guard_n, 'correction': args.correction, 'hosts': hosts,
            'models': {h: models[h] for h in hosts if h in models}}
    document = preregistration.build(found, set(args.claim), plan, args.note, previous, args.reason)
    preregistration.write(path, document)
    claims = sorted(c for c, e in document['cases'].items() if e['role'] == 'claim')
    emit(args, {'ok': True, 'file': str(path)} | document,
         ui.ok(f"locked {ui.count(len(found), 'case')} in {path}: {len(claims)} claim, "
               f"{len(found) - len(claims)} guard; n {args.n} per side for claims, {args.guard_n} for guards, "
               f"{args.correction} correction"))
    return EXIT['ok']


def command_ci(parser, args):
    """Write the pull request workflow; never spends quota."""
    try:
        result = ci.write(config.current(), hosts=args.host, max_cost_usd=args.max_cost_usd, output=args.output,
                          force=args.force, dry_run=args.dry_run)
    except ci.CiError as error:
        return report_error(str(error), 'usage')
    if args.dry_run:
        text = result['content'].rstrip('\n')
    else:
        done = 'is already up to date' if result['unchanged'] else 'written'
        text = '\n'.join([ui.ok(f"{result['path']} {done}"), '', 'Next:', result['next']])
    emit(args, result, text)
    return EXIT['ok']


def command_status(parser, args):
    """Report the journey state and the next command; never spends quota."""
    path = args.config or config.find()
    if config.active() is None and path is not None:  # main could not load it: report why as status JSON.
        try:
            config.activate(config.load(path))
        except config.ConfigError as error:
            found = status.unreadable(path, error)
        else:
            found = status.read(config.active())
    else:
        found = status.read(config.active())
    lines = [f"state: {found['state']}" if found.get('state') else ui.bad(found.get('error', '')), found['next']]
    if found.get('next_command'):
        lines.append(f"next: {found['next_command']}")
    emit(args, found, '\n'.join(lines))
    return EXIT['ok'] if found['ok'] else EXIT['config']


def init_arms(parser, args):
    others = [flag for flag, on in (('--force', args.force), ('--baseline', args.baseline),
                                    ('--no-baseline', args.no_baseline), ('--skills', args.skills),
                                    ('--layout', args.layout), ('--namespace', args.namespace),
                                    ('--cases', args.cases != 'evals/cases'), ('--host', args.host),
                                    ('--name', args.name), ('--no-example', args.no_example),
                                    ('--example', args.example), ('--max-cost-usd', args.max_cost_usd is not None))
              if on]
    if others:
        parser.error(f'--arms adds two arms to the existing file; it takes no {", ".join(others)}')
    try:
        # init reads no configuration of its own: load the one it changes, from --config or this folder up.
        found = args.config or config.find()
        if found is None or not Path(found).is_file():
            raise config.ConfigError(f'no {config.FILENAME} found here or above; run `seatrial init` first')
        cfg = config.activate(config.load(found))
        result = setup.add_arms(cfg)
        own = status._own_cases(case_index.discover())
    except (config.ConfigError, ValueError) as error:
        return report_error(str(error), 'config')
    looks = check.looks(runner.limits()['max_n'])
    result['baseline_command'] = setup.baseline_command(looks, own) + ' --dry-run'
    lines = [ui.ok(f'added arms {" and ".join(setup.BASELINE)} to {result["config"]}'),
             ui.info('arm current mounts ' + (', '.join(result['files']) or 'no files') +
                     (f', MCP {result["mcp"]}' if result['mcp'] else '') +
                     ('' if result['skills'] is not False else ', and no skills')),
             *([ui.warn(result['note'])] if result['note'] else []),
             ui.info(f'grade the baseline; this dry run shows the plan: {result["baseline_command"]}')]
    emit(args, result, '\n'.join(lines))
    return EXIT['ok']


def command_init(parser, args):
    root = (args.config.parent if args.config else Path.cwd())
    if args.arms:  # Before --example, so init_arms refuses the flags it does not take.
        return init_arms(parser, args)
    if args.example:
        return init_example(parser, args, root)
    if args.json and args.baseline:
        parser.error('--baseline runs trials and prints their report; with --json, run init, then the compare '
                     'in baseline.command')
    if args.max_cost_usd is not None and (args.json or args.no_baseline):
        parser.error('--max-cost-usd caps the baseline run; it takes no --json or --no-baseline')
    prompt = ui.interactive() and not args.yes and not args.json
    if prompt:
        print(ui.banner('seatrial init', 'set up evaluations for this project'))
    try:
        result = setup.init(root, skills=args.skills, layout=args.layout, namespace=args.namespace,
                            cases=args.cases, hosts=args.host or None, name=args.name,
                            example=not args.no_example, force=args.force, prompt=prompt)
    except (config.ConfigError, ValueError) as error:
        return report_error(str(error), 'config')
    plan = baseline_plan(result, probe=not args.json)
    result['baseline'] = plan
    if args.json:
        print(json.dumps(result, indent=2, default=str))
        return EXIT['ok']
    print('\n'.join(init_lines(result, root)))
    print('\n'.join(baseline_lines(plan)))
    run = plan['ready'] and not args.no_baseline and (
        args.baseline or (prompt and ui.confirm('Grade the baseline now? A pilot runs first; you can stop after it.',
                                                False)))
    if not run:
        steps = ['  seatrial doctor', '  seatrial check-case']
        if plan['command']:
            if not plan['cases']:  # Name the new cases: without --case, the example smoke case runs too.
                steps += ['  seatrial new-case   # a case from real work, where the setup should matter',
                          f"  {plan['command']} --case ID   # each case of your own"]
            else:
                steps.append(f"  {plan['command']}")
        print('\n' + '\n'.join([ui.style('Next:', 'bold'), *steps,
                                 '  seatrial check      # after each change: did it help?']))
        # --baseline asked for trials; none ran, so say so in the exit code. seatrial.toml is written.
        return EXIT['config'] if args.baseline else EXIT['ok']
    argv = ['--config', result['config'], *(['--no-color'] if args.no_color else []),
            *setup.baseline_args(plan['looks'], plan['cases'], plan['hosts']),
            *([] if prompt and not args.baseline else ['--no-prompt']),
            *(['--max-cost-usd', str(args.max_cost_usd)] if args.max_cost_usd is not None else [])]
    print('', flush=True)
    return main(argv)


def init_lines(result, root):
    """What init wrote and found, for the terminal."""
    found = result['inventory']
    lines = [ui.ok(f"wrote {setup.relative(result['config'], root)}"), ui.style('Your agent setup:', 'bold')]
    if result['setup'] == 'skills':
        lines.append(ui.info(f"skills: {', '.join(result['skills_found']) or 'none'} in "
                             f"{setup.relative(result['skills'], root)} ({result['layout']}, "
                             f"/{result['namespace']}:<skill>)"))
    else:
        lines.append(ui.info('skills: none; run init again with --skills PATH --force if they live elsewhere'))
    lines.append(ui.info('instruction files: ' + (', '.join(found['instructions']) or 'none')))
    if found['docs']:
        shown = found['docs'][:5]
        lines.append(ui.info(f"docs they point to: {', '.join(shown)}"
                             + (f" and {len(found['docs']) - len(shown)} more" if len(found['docs']) > 5 else '')))
    lines.append(ui.info('MCP servers: ' + (', '.join(found['mcp']) or 'none')))
    for host, model in found['models'].items():
        own = found['project_models'].get(host)
        lines.append(ui.info(f'{host} model: {model}' + (f' (your {host} settings choose {own}; see the '
                                                          '[hosts.models] comment)' if own and own != model else '')))
    lines.append(ui.info(f"arms: {result['arms'][1]} mounts this setup, {result['arms'][0]} mounts none of it"))
    if result['note']:
        lines.append(ui.warn(result['note']))
    lines.append(ui.info(f"cases: {setup.relative(result['cases'], root)}; hosts: {', '.join(result['hosts'])}"))
    lines += [ui.ok(f'created {setup.relative(p, root)}') for p in result['written'][1:]]
    return lines


def baseline_plan(result, probe=True):
    """The baseline compare init offers: {ready, reason, cases, hosts, looks, trials, cost_usd, command}.

    It uses the project's cases except the example init just wrote: a smoke case passes with or without
    the setup. Hosts are the enabled ones whose CLI answers (every enabled host when probe is False).
    The cost is the median cost per trial from past runs in this state directory, times the most
    trials the sequential compare can run, or None when no past run used the model."""
    plan = {'ready': False, 'reason': None, 'cases': [], 'hosts': [], 'looks': check.looks(runner.limits()['max_n']),
            'trials': 0, 'models': {}, 'cost_usd': None, 'cost_known': [], 'command': None}
    if result['setup'] == 'none':  # Both arms mount nothing: the compare would be an A/A run.
        plan['reason'] = ('arms current and no-setup are the same, since init found no agent setup; add one, '
                          'then run init again with --force')
        return plan
    hosts = [h for h in result['hosts'] if not probe or answers(h)]
    listening = reached_hosts(result, hosts)
    if hosts and not listening:
        plan['reason'] = (f"no host here reads the instruction files arm current mounts "
                          f"({', '.join(result['files'])}), so its arms would run the same setup")
        return plan
    hosts = listening
    try:
        cases = case_index.discover()
        chosen = [c for c in case_index.select(cases, hosts=hosts, holdout=False)
                  if c.id != result['example_case'] and c.load_error() is None] if hosts else []
    except ValueError as error:
        plan['reason'] = f'cases cannot be read: {error}'
        return plan
    if not hosts:
        plan['reason'] = f"no host CLI answers ({', '.join(result['hosts'])}); install one, then run `seatrial doctor`"
        return plan
    if not chosen:
        plan['reason'] = ('no cases to grade it on yet: a smoke case passes with or without your setup. Write a '
                          'case from real work, where the setup should make the difference')
        plan['command'] = setup.baseline_command(plan['looks'])
        return plan
    if result['note'] and 'commit the setup' in result['note']:
        plan['reason'] = 'arm current mounts HEAD, which lacks the setup: commit it first'
        return plan
    with tempfile.TemporaryDirectory(prefix='seatrial-layouts-') as work:
        layouts = casecheck.layouts(config.current(), work)[0]
        checked = casecheck.check_all(chosen, layouts)
    broken = {r['case'] for r in checked if not r['ok']}
    plan['skipped'] = sorted(broken)
    chosen = [c for c in chosen if c.id not in broken]
    if not chosen:
        plan['reason'] = f"every case fails check-case ({', '.join(sorted(broken))}); `seatrial check-case` shows why"
        return plan
    hosts = sorted({h for c in chosen for h in c.hosts} & set(hosts))
    per_host = {h: sum(1 for c in chosen if h in c.hosts) * 2 * plan['looks'][-1] for h in hosts}
    models = {h: registry.model(h) for h in hosts}
    costs = {h: history.typical_cost(h, models[h]) for h in hosts}
    known = [h for h in hosts if costs[h] is not None]
    plan.update(cases=[c.id for c in chosen], hosts=hosts, trials=sum(per_host.values()), models=models,
                cost_known=known, cost_usd=round(sum(per_host[h] * costs[h] for h in known), 2) if known else None,
                command=setup.baseline_command(plan['looks'], [c.id for c in chosen], hosts))
    cap = runner.limits()['max_runs']
    if plan['trials'] > cap:
        plan['reason'] = (f"it plans up to {plan['trials']} trials, above max_runs = {cap}; raise [limits] max_runs "
                          'in seatrial.toml, or grade fewer cases with --case')
        return plan
    refused = compare_refuses(result['config'], setup.baseline_args(plan['looks'], plan['cases'], plan['hosts']))
    if refused:
        plan['reason'] = f'compare refuses it: {refused}'
        return plan
    unset = unset_variables(result['mcp'])
    if unset:  # The dry run does not check these; the runner stops on them before the first trial.
        plan['reason'] = (f"MCP servers in {result['mcp']} read {', '.join(unset)}, which is not set here; set "
                          'it, then run the command')
        return plan
    plan['ready'] = True
    return plan


def reached_hosts(result, hosts):
    """The hosts whose trials differ between the baseline arms. Skills and an MCP file reach every host;
    instruction files alone reach only the hosts that read one of them, as in `seatrial check`."""
    if result['inventory']['skills'] or result['mcp']:
        return list(hosts)
    adapters = registry.available()
    mounted = [rel for rel in result['files'] if rel in result['inventory']['instructions']]
    return [h for h in hosts if any(reads_instructions(adapters[h], rel) for rel in mounted)]


def unset_variables(mcp):
    """Variables that arm current's MCP servers read and this environment does not set, sorted."""
    if not mcp:
        return []
    try:
        servers = arm_mcp.read(config.current().arms[setup.BASELINE[1]])[0]
    except ValueError:  # compare_refuses reports an unreadable file.
        return []
    return sorted({name for server in servers.values() for name in arm_mcp.references(server)
                   if name not in os.environ})


def answers(host):
    """True when the host CLI reports a version; a third-party adapter's error counts as no answer."""
    try:
        return bool(registry.get(host).version())
    except Exception:
        return False


def compare_refuses(config_path, argv):
    """Why `compare` would stop the baseline before its first trial, or None: its own checks, from a dry
    run that makes no native calls, such as an MCP file missing at HEAD or a variable pass_env lacks."""
    out, err = io.StringIO(), io.StringIO()
    saved = Parser.json_errors
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(['--config', str(config_path), *argv, '--dry-run', '--json'])
    except SystemExit as error:
        code = error.code
    finally:
        Parser.json_errors = saved
    if code == EXIT['ok']:
        return None
    try:
        return json.loads(out.getvalue())['error']
    except (ValueError, KeyError, TypeError):
        lines = (err.getvalue() or out.getvalue()).strip().splitlines()
        return lines[-1] if lines else f'compare --dry-run exits {code}'


def baseline_lines(plan):
    """The baseline plan, its cost, and why it cannot run yet, for the terminal."""
    lines = ['', ui.style('Baseline:', 'bold') + ' does your setup beat no setup at all?']
    if not plan['ready']:
        return lines + [ui.info(plan['reason'] + '.')]
    for case in plan.get('skipped') or ():
        lines.append(ui.warn(f'{case} fails check-case, so the baseline leaves it out'))
    looks = plan['looks']
    lines.append(ui.info(f"{ui.count(len(plan['cases']), 'case')} on "
                         + ', '.join(f'{h} ({m})' for h, m in plan['models'].items())
                         + f": at most {plan['trials']} trials. Each case stops at {looks[0]} trials per arm when "
                           f'the verdict is clear, else goes on to {looks[-1]}.'))
    unknown = [h for h in plan['hosts'] if h not in plan['cost_known']]
    # A host may never report a cost (Codex reports tokens only), so "no past run" is not "not yet".
    if plan['cost_usd'] is not None:
        lines.append(ui.info(f"cost: at most about {plan['cost_usd']:.2f} USD, from the median trial cost of past runs"
                             + (f"; {', '.join(unknown)} not counted: no past run on its model reported a cost"
                                if unknown else '')))
    else:
        lines.append(ui.info('cost: no past run on these models reported a cost'))
    pilot = 2 * len(plan['hosts'])
    lines.append(ui.info(f'pilot: {pilot} trials (one per arm and host) run first; then seatrial shows what they cost '
                         'and the projected total, and on a terminal asks before the rest. --max-cost-usd stops it '
                         'there when the projection is higher; it counts only the hosts that report a cost'))
    return lines


def init_example(parser, args, root):
    given = [flag for flag, value in (('--skills', args.skills), ('--layout', args.layout),
                                      ('--namespace', args.namespace), ('--host', args.host), ('--name', args.name),
                                      ('--no-example', args.no_example), ('--baseline', args.baseline),
                                      ('--no-baseline', args.no_baseline),
                                      ('--max-cost-usd', args.max_cost_usd is not None),
                                      ('--cases', args.cases != 'evals/cases')) if value]
    if given:
        parser.error(f'--example copies a ready project; it takes no {", ".join(given)}')
    try:
        result = setup.init_example(root, args.example, force=args.force)
    except (config.ConfigError, OSError) as error:
        return report_error(str(error), 'config')
    lines = [ui.ok(f"copied the {result['example']} example: {ui.count(len(result['written']), 'file')}"),
             ui.info(f"arms: {', '.join(result['arms'])}; hosts: {', '.join(result['hosts'])}"),
             '', ui.style('Next:', 'bold'), f"  read {setup.relative(result['readme'], root)}: the question, "
             'the compare command, and how to read the result', '  seatrial doctor']
    emit(args, result, '\n'.join(lines))
    return EXIT['ok']


def command_doctor(parser, args):
    # An explicit --config is checked as given; never fall back to a configuration found here.
    cfg = None if args.config else config.active()
    results = setup.doctor(cfg, probe_hosts=not args.no_probe, path=args.config)
    if args.json:
        print(setup.doctor_json(results))
    else:
        print(setup.doctor_text(results))
    return EXIT['config'] if any(r['level'] == 'fail' for r in results) else EXIT['ok']


def load_config(parser, args):
    try:
        path = args.config or config.find()
        if path is None:
            raise config.ConfigError(f'no {config.FILENAME} found here or above; run `seatrial init`')
        config.activate(config.load(path))
    except config.ConfigError as error:
        if args.command not in ('doctor', 'status'):  # Both report the configuration in their own output.
            report_error(str(error), 'config')
        return False
    return True


def main(argv=None):
    parser = build_parser()
    Parser.json_errors = '--json' in (sys.argv[1:] if argv is None else argv)
    args, rest = parser.parse_known_args(argv)
    # argparse takes positionals in one run, so `run demo-001 --n 3 demo-002` leaves demo-002 over: a case ID too.
    if rest and hasattr(args, 'case_ids') and not any(token.startswith('-') for token in rest):
        args.case_ids = [*args.case_ids, *rest]
    elif rest:
        parser.error(f"unrecognized arguments: {' '.join(rest)}")
    if getattr(args, 'case_ids', None):  # `seatrial run demo-001` reads as `--case demo-001`.
        args.case = [*args.case, *args.case_ids]
    if args.no_color:
        ui.set_color(False)
    if args.command in (None, 'interactive'):
        if args.command is None and not ui.interactive():
            parser.print_help()
            return EXIT['usage']
        from seatrial import interactive
        return interactive.main(args.config)
    if args.command in ('doctor', 'status') and (args.config or config.find()):
        load_config(parser, args)  # On failure, doctor reports it as a check and status as its JSON.
    elif NEEDS_CONFIG.get(args.command, True) and not load_config(parser, args):
        return EXIT['config']
    handlers = {'init': command_init, 'doctor': command_doctor, 'list': command_list,
                'check': command_check, 'check-case': command_check_case, 'new-case': command_new_case, 'runs': command_runs,
                'report': command_report, 'regrade': command_regrade, 'hosts': command_hosts, 'schema': command_schema,
                'trend': command_trend, 'status': command_status, 'preregister': command_preregister,
                'ci': command_ci}
    if args.command in handlers:
        return handlers[args.command](parser, args)
    if args.command == 'run':
        return command_trials(parser, args, [('run', args.rev)])
    return command_trials(parser, args, [('base', args.base), ('head', args.head)])


def entry():
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\n' + ui.warn('interrupted'), file=sys.stderr)
        sys.exit(130)


if __name__ == '__main__':
    entry()
