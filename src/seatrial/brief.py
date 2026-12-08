"""Write the brief: the request of a case drafted from a commit, from the commit's message, diff, and tests.

A host CLI writes the request, as a developer would ask for the change: what to build and the
names the hidden tests rely on, without the implementation. Two guards keep the answer out:

  names       the identifiers and flags the hidden tests use that the commit's source change adds and
              the parent does not have; the model must name them, or a correct change could fail. From a
              Python test only the names it imports, or reads on an imported module, count: the helpers
              and constants it reaches otherwise are internals
  leak check  a request that quotes a changed line of code (not of a documentation file) or names a
              hidden test file is refused; the
              model gets one retry with the reason, then the draft falls back to the commit message
              and the names, with a warning
"""
import ast
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
import threading

from seatrial import checks
from seatrial import hosts as registry
from seatrial.drafting import is_test, test_paths
from seatrial.ports import Trial, git_environment
from seatrial.process import launch

TOKEN = re.compile(r'(?<![\w-])--?[A-Za-z][\w-]*|\b[A-Za-z_][A-Za-z0-9_]{2,}\b')
MAX_NAMES = 25
# UTF-8 bytes. The prompt is one argument of the host CLI, and Linux caps one argument at 128 KiB.
MAX_DIFF, MAX_TESTS, MAX_MESSAGE, MAX_ADDED = 40_000, 20_000, 8_000, 4_000
QUOTE = 30  # A changed line at least this long, found in the request, is a quote of the change.
MAX_REQUEST = 4000
TIMEOUT = 300

PROMPT = '''You write a task for a coding agent. The agent works in this repository as it was before the
change below. It never sees the change or the tests below; the tests grade its work afterwards.

Write the request a developer would send: what to build or fix, and why, in plain prose of at
most 200 words. Name every function, class, module, command, flag, file, and output format that
the tests rely on, so that a correct change passes them. Do not explain how to implement it, do
not quote code from the change, and do not mention the tests, their file names, or that anything
will be graded. Do not run commands or edit files. Reply with the request only.

Commit message:
{message}

Names the tests use that the change adds:
{names}

Files the change adds:
{added}

The tests:
{tests}

The change, without tests:
{diff}
'''

RETRY = '''

Your previous request was refused: {reason}. Write it again without that.'''


def _text(top, sha, rel):
    """A file's text at a commit; '' when the file is missing there or binary."""
    found = subprocess.run(['git', '-C', str(top), 'cat-file', 'blob', f'{sha}:{rel}'], capture_output=True,
                           env=git_environment(os.environ))
    if found.returncode or b'\0' in found.stdout[:8000]:  # Git's own test for a binary file.
        return ''
    return found.stdout.decode('utf-8', errors='replace')


def source_diff(top, parent, sha, paths):
    """The diff of the source paths, the hidden tests left out."""
    if not paths:
        return ''
    # Without the user's Git configuration: color.ui = always would hide every added line.
    return subprocess.run(['git', '-C', str(top), 'diff', '--no-color', '--no-ext-diff', '--no-textconv',
                           '--no-renames', parent, sha, '--', *(':(literal)' + p for p in paths)],
                          check=True, capture_output=True, text=True, errors='replace',
                          env=git_environment(os.environ)).stdout


def added_lines(diff):
    return [line[1:] for line in diff.splitlines() if line.startswith('+') and not line.startswith('+++')]


DOCS = re.compile(r'(?i)(^|/)(docs?/|(readme|changelog|changes|news|history|contributing)[^/]*$)|\.(md|mdx|rst|adoc|txt)$')


def code_lines(diff):
    """Added lines outside documentation files: prose that describes the change is no leak."""
    found, doc = [], False
    for line in diff.splitlines():
        if line.startswith('+++ '):
            doc = bool(DOCS.search(line[4:].removeprefix('b/')))
        elif line.startswith('+') and not doc:
            found.append(line[1:])
    return found


def _absent(top, parent, candidates):
    """The candidates no file at parent contains as a whole word, in order."""
    if not candidates:
        return []
    with tempfile.NamedTemporaryFile('w', suffix='.txt') as patterns:
        patterns.write('\n'.join(candidates) + '\n')
        patterns.flush()
        # Without the user's Git configuration: grep.lineNumber would prefix every match with its line.
        found = subprocess.run(['git', '-C', str(top), 'grep', '--no-color', '-h', '-o', '-w', '-F',
                                '-f', patterns.name, parent, '--'], capture_output=True, text=True,
                               errors='replace', env=git_environment(os.environ)).stdout
    present = set(found.split())
    return [t for t in candidates if t not in present]


def imported(text):
    """The names a Python test reaches through its imports: what it imports, and the attributes it reads
    on an imported name, through attributes and calls (module.function, pkg.mod.function,
    Class().method). None when the file does not parse."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    names, aliases = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(alias.name.split('.'))
                aliases.add(alias.asname or alias.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom):
            names.update((node.module or '').split('.'))
            for alias in node.names:
                names.add(alias.name)
                aliases.add(alias.asname or alias.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            root = node.value
            while isinstance(root, (ast.Attribute, ast.Call)):
                root = root.value if isinstance(root, ast.Attribute) else root.func
            if isinstance(root, ast.Name) and root.id in aliases:
                names.add(node.attr)
    return names


def interface_names(top, parent, sha, tests, diff, limit=MAX_NAMES):
    """Identifiers and flags the tests use that the change adds and the parent lacks, in test order, at
    most limit of them (None: all).

    From a Python test, only the names it imports or reads on an imported module, and flags: a helper
    or constant the test reaches some other way is an internal, and naming it tells the agent how to
    build the change."""
    tokens = []
    for rel in tests:
        text = _text(top, sha, rel)
        found = TOKEN.findall(text)
        reach = imported(text) if rel.endswith('.py') else None
        if reach is not None:
            found = [t for t in found if t.startswith('-') or t in reach]
        tokens.extend(found)
    added = set(TOKEN.findall('\n'.join(added_lines(diff))))
    return _absent(top, parent, [t for t in dict.fromkeys(tokens) if t in added])[:limit]


CODE_NAME = re.compile(r'_|\d|[a-z][A-Z]|^-')  # snake_case, camelCase, a digit, or a flag: not a plain word.


def new_names(top, parent, diff):
    """Code identifiers the change adds outside documentation files that no file at parent has."""
    tokens = dict.fromkeys(t for line in code_lines(diff) for t in TOKEN.findall(line) if CODE_NAME.search(t))
    return _absent(top, parent, list(tokens))


def leak(text, tests, diff):
    """Why the request gives the answer away, or None."""
    if not text.strip():
        return 'it was empty'
    if len(text) > MAX_REQUEST:
        return f'it was longer than {MAX_REQUEST} characters'
    lowered = text.lower()
    for rel in tests:
        if test_paths(rel) and not is_test(rel):  # A support file, such as tests/__init__.py or a fixture.
            continue
        name = PurePosixPath(rel)
        stem = re.escape(name.stem.lower())
        if name.name.lower() in lowered or (len(name.stem) > 5 and re.search(rf'(?<![\w-]){stem}(?![\w-])', lowered)):
            return f'it names the hidden test file {name.name}'
    for line in code_lines(diff):
        line = line.strip()
        if len(line) >= QUOTE and line in text:
            return f'it quotes the change: {line[:80]}'
    return None


def fallback(message, names):
    """The request without a model: the commit message and the names the tests rely on."""
    if not names:
        return message
    return f'{message}\n\nThe change must provide: {", ".join(names)}.'


def ask(host_name, prompt, model=None, timeout=TIMEOUT):
    """The final message of one host session in an empty project, or ValueError."""
    host = registry.get(host_name)
    if not host.supports_no_plugin:
        raise ValueError(f'{host_name} cannot run without a plugin')
    if host.version() is None:
        raise ValueError(f'host CLI unavailable: {host_name}')
    with tempfile.TemporaryDirectory(prefix='seatrial-draft-') as folder:
        directory = Path(folder) / 'session'
        project = directory / 'project'
        directory.mkdir()
        checks.init_repo(project)
        checks.git(project, 'commit', '--quiet', '--allow-empty', '-m', 'Empty')
        trial = Trial(directory, project, None, prompt, model or registry.model(host_name), 'low', timeout)
        try:
            host.prepare(trial)
            process = launch(host.command(trial), project, host.environment(trial, os.environ),
                             trial.trace, trial.stderr, timeout)
            evidence = host.collect(trial)
        finally:
            host.release(trial, threading.Lock())
        stderr = trial.stderr.read_text(errors='replace')[-300:] if trial.stderr.exists() else ''
        status = host.classify(process, evidence, stderr)
    if status != 'completed':
        detail = '; '.join(evidence['errors'][-1:]) or stderr.strip() or 'no detail'
        raise ValueError(f'{host_name} session ended {status}: {detail[:300]}')
    return (evidence['final_message'] or '').strip(), evidence.get('model') or trial.model


def write(top, parent, sha, message, tests, source, host=None, model=None):
    """{request, names, by, warnings}: the request a host wrote, or the fallback when host is None or fails."""
    diff = source_diff(top, parent, sha, source)
    names = interface_names(top, parent, sha, tests, diff)
    if host is None:
        return {'request': fallback(message, names), 'names': names, 'by': None, 'warnings': []}
    added = [p for p in source if not _text(top, parent, p) and _text(top, sha, p)]
    shown = ''.join(f'--- {rel}\n{_text(top, sha, rel)}\n' for rel in tests)
    prompt = PROMPT.format(message=_cut(message, MAX_MESSAGE), names=', '.join(names) or '(none found)',
                           added=_cut(', '.join(added), MAX_ADDED) or '(none)', tests=_cut(shown, MAX_TESTS),
                           diff=_cut(diff, MAX_DIFF))
    reason = None
    for attempt in range(2):
        try:
            text, used = ask(host, prompt + (RETRY.format(reason=reason) if reason else ''), model)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            return {'request': fallback(message, names), 'names': names, 'by': None,
                    'warnings': [f'{error}; the request is the commit message']}
        reason = leak(text, tests, diff)
        if reason is None:
            missing = [n for n in names if n not in text]
            warnings = [f'the request leaves out {", ".join(missing)}, which the tests use'] if missing else []
            return {'request': text, 'names': names, 'by': f'{host}/{used}', 'warnings': warnings}
    return {'request': fallback(message, names), 'names': names, 'by': None,
            'warnings': [f'{host} wrote a request twice that gave the answer away ({reason}); the request is the '
                         'commit message']}


def _cut(text, limit):
    """text in at most limit UTF-8 bytes, and a note of how much was left out."""
    data = text.encode()
    if len(data) <= limit:
        return text
    return data[:limit].decode(errors='ignore') + f'\n[... {len(data) - limit} more bytes]'
