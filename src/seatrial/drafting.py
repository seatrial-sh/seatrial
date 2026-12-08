"""Draft a case from a real commit: `seatrial new-case --from-commit REV`.

The case rebuilds the repository at the commit's parent, without the setup the arms mount, and
asks the agent to make the change the commit message describes. The tests the commit added or
changed grade the trial: grading places them, as they are at the commit, in a copy of the
project and runs them. solve() applies the commit itself, so `seatrial check-case` shows that
the tests fail on the parent and pass on the real change before any model call.
"""
import json
import os
from pathlib import PurePosixPath
import re
import shlex
import tomllib

from seatrial import checks
from seatrial.templates import SNAPSHOT_PY, SNAPSHOT_TOML, toml_string

# A test file by its name; the files a commit changes under a test folder are placed too.
TEST_NAME = re.compile(r'(^test_.*\.py|.*_test\.(py|go)|.*\.(test|spec)\.[cm]?[jt]sx?|.*Tests?\.(java|kt|cs)'
                       r'|.*_spec\.rb)$')
TEST_FOLDERS = {'test', 'tests', '__tests__', 'spec', 'testdata'}
PYTEST_MARKERS = (('pytest.ini', None), ('conftest.py', None), ('pyproject.toml', '[tool.pytest'),
                  ('setup.cfg', '[tool:pytest]'), ('tox.ini', '[pytest]'))
TRAILER = re.compile(r'^[A-Za-z][A-Za-z0-9-]*: \S')
PULL_REQUEST = re.compile(r'\s*\(#\d+\)$')
CONVENTIONAL = re.compile(r'^[a-z]+(\([^)]*\))?!?:\s*')
SHORT = 40  # A request shorter than this many characters likely needs the author's words.
# Ends every drafted request: without it, agents stash or reset to inspect the parent and fail `preserved`.
BOUNDARY = ('Make this change in the working tree only. Leave Git as you found it: no commit, stash, reset, '
            'or checkout.')
TRIGGER_EXPLICIT = '# The request invokes the skill: this measures the skill, not whether the agent finds it.'
TRIGGER_AUTO = ('# No skill named: the agent decides which to load, so this measures discovery as much as any\n'
                '# skill. Set skill and trigger = "explicit" to measure one skill.')


def is_test(rel):
    """True for a file a test runner runs, by its name."""
    return bool(TEST_NAME.match(PurePosixPath(rel).name))


def test_paths(rel):
    """True for a file that belongs to the tests: a test file, or any file under a test folder."""
    return is_test(rel) or bool(TEST_FOLDERS.intersection(PurePosixPath(rel).parts[:-1]))


def request(message):
    """The commit message as a request: no trailers, no pull request number, no type prefix."""
    paragraphs = re.split(r'\n\s*\n', message.strip())
    while len(paragraphs) > 1 and all(TRAILER.match(line) for line in paragraphs[-1].splitlines()):
        paragraphs.pop()
    subject, *body = paragraphs
    subject = CONVENTIONAL.sub('', PULL_REQUEST.sub('', subject.strip()))
    subject = subject[:1].upper() + subject[1:]
    return '\n\n'.join([subject, *body]).strip()


# Where a project says how it runs its tests: `make test`, a pyproject or tox script, an npm script.
RUNNER_FILES = ('Makefile', 'makefile', 'GNUmakefile', 'pyproject.toml', 'tox.ini', 'setup.cfg', 'package.json')
DISCOVER = re.compile(r'((?:PYTHONPATH=\S+\s+)?)python3?\s+-m\s+unittest\s+discover\b([^\n;&|#]*)')


def _show(top, sha, name):
    try:
        return checks.git(top, 'show', f'{sha}:{name}')
    except Exception:  # A missing file is the common case.
        return None


def _discover(top, sha, files):
    """The project's own `unittest discover` line, narrowed to files, or None."""
    for name in RUNNER_FILES:
        found = DISCOVER.search(_show(top, sha, name) or '')
        if not found:
            continue
        args = found.group(2)
        try:
            words = shlex.split(args)
        except ValueError:  # In pyproject or setup.cfg the line sits in a string: drop its closing quote.
            try:
                words = shlex.split(args.rstrip()[:-1]) if args.rstrip()[-1:] in ('"', "'") else None
            except ValueError:
                words = None
            if words is None:
                continue
        start, top_level, positional = '.', None, 0
        while words:
            word = words.pop(0)
            if word in ('-s', '--start-directory') and words:
                start = words.pop(0)
            elif word in ('-t', '--top-level-directory') and words:
                top_level = words.pop(0)
            elif word in ('-p', '--pattern') and words:
                words.pop(0)
            elif word.startswith('-') and word not in ('-v', '--verbose', '-q', '--quiet', '-b', '--buffer',
                                                       '-f', '--failfast'):
                return None  # An option this cannot carry over safely.
            elif not word.startswith('-'):  # discover [start [pattern [top]]]
                if positional == 0:
                    start = word
                elif positional == 2:
                    top_level = word
                positional += 1
        base = PurePosixPath(start.removeprefix('./') or '.')
        if not all(str(base) == '.' or base in PurePosixPath(f).parents for f in files):
            return None
        flags = ['-s', start] + (['-t', top_level] if top_level else [])
        return ' && '.join(f'{found.group(1)}python3 -m unittest discover {shlex.join(flags)} -p '
                           f'{shlex.quote(PurePosixPath(f).name)}' for f in dict.fromkeys(files))
    return None


def test_command(top, sha, tests):
    """The command that runs the test files at the commit, or None when it cannot tell.

    A project that runs `unittest discover` in its Makefile, pyproject, tox, or setup.cfg gets the same
    discovery, narrowed to the files; an npm project with a test script gets `npm test`."""
    files = [t for t in tests if is_test(t)]
    if files and all(f.endswith('.py') for f in files):
        found = _discover(top, sha, files)
        if found:
            return found
        text = lambda name: _show(top, sha, name)
        pytest = any((found := text(name)) is not None and (marker is None or marker in found)
                     for name, marker in PYTEST_MARKERS)
        listed = checks.git(top, 'ls-tree', '--name-only', sha, 'src/').splitlines()
        prefix = 'PYTHONPATH=src ' if any(not p.endswith('.py') for p in listed) else ''
        runner = 'python3 -m pytest -q' if pytest else 'python3 -m unittest'
        return f'{prefix}{runner} {shlex.join(files)}'
    if files and all(f.endswith('.go') for f in files):
        parents = {str(PurePosixPath(f).parent) for f in files}
        folders = sorted('./' if p == '.' else './' + p for p in parents)  # ./.tools stays ./.tools.
        return 'go test ' + shlex.join(folders)
    if files and all(re.search(r'\.[cm]?[jt]sx?$', f) for f in files):
        try:
            scripts = json.loads(_show(top, sha, 'package.json') or '{}').get('scripts') or {}
        except (ValueError, AttributeError):
            scripts = {}
        if isinstance(scripts, dict) and isinstance(scripts.get('test'), str):
            return 'npm test --silent'
    return None


def infer_skill(cfg, top, changed):
    """The one skill the commit's change touches, or None."""
    from seatrial import setup
    base = cfg.skills / 'skills' if cfg.layout == 'plugin' else cfg.skills
    folder = PurePosixPath(setup.relative(base, top))
    names = {PurePosixPath(p).relative_to(folder).parts[0] for p in changed
             if folder in PurePosixPath(p).parents and len(PurePosixPath(p).relative_to(folder).parts) > 1}
    known = names.intersection(setup.skill_names(cfg))
    return known.pop() if len(known) == 1 else None


def pick_skill(cfg, revision):
    """The skill a draft from revision belongs to when --skill is left out; ValueError when it cannot tell.

    A project without skills uses the skill-free group. A commit that changes one skill's files belongs to
    that skill. Otherwise the case would measure a group no skill has: ask for --skill."""
    from seatrial import setup
    names = setup.skill_names(cfg)
    if not names:
        return setup.SMOKE_GROUP
    top = checks.repository()
    sha = checks.commit_sha(top, revision)
    parents = checks.git(top, 'rev-list', '--parents', '-n', '1', sha).split()[1:]
    # Against the first parent, as draft() starts from it: diff-tree lists nothing for a merge commit.
    changed = (checks.git(top, 'diff', '--name-only', '-z', '--no-renames', parents[0], sha) if parents else
               checks.git(top, 'diff-tree', '--root', '--no-commit-id', '--name-only', '-r', '-z', '--no-renames',
                          sha)).split('\0')
    found = infer_skill(cfg, top, [p for p in changed if p])
    if found:
        return found
    shown = ', '.join(names[:8]) + (', ...' if len(names) > 8 else '')
    raise ValueError(f'name the skill the case measures with --skill ({shown}), or --skill {setup.SMOKE_GROUP} for '
                     'a case about the whole setup: the commit changes no single skill, so seatrial cannot tell')


def kept_paths(top, parent, sha, tests, source):
    """Setup paths the snapshot leaves out that the tests or the changed code seem to read: candidates for
    KEEP. Each is a top folder or file of a left-out path that the text names as a path."""
    setup_path = checks.setup_filter()
    left = [p for p in checks.git(top, 'ls-tree', '-r', '-z', '--name-only', parent).split('\0') if p and setup_path(p)]
    if not left:
        return []
    text = '\n'.join(_show(top, sha, rel) or '' for rel in [*tests, *source])
    named = {}

    def names(prefix, folder):
        if prefix not in named:
            # A folder named as itself ('skills', skills/), not as the start of a longer path.
            pattern = (rf'(?:^|[\s\'"/(]){re.escape(prefix)}/?(?:[\'"\s)]|$)' if folder
                       else rf'(?<![\w.-]){re.escape(prefix)}(?![\w-])')
            named[prefix] = bool(re.search(pattern, text))
        return named[prefix]
    found = set()
    for rel in left:
        parts = PurePosixPath(rel).parts
        # The deepest folder of the path the text names, or the file itself.
        for depth in range(len(parts), 0, -1):
            if names('/'.join(parts[:depth]), depth < len(parts)):
                found.add('/'.join(parts[:depth]))
                break
    return sorted(found)


def request_leaks(commit, tests, request):
    """Code names in the request that the commit adds and the tests do not reach: how to build it, not what."""
    from seatrial import brief
    top = checks.repository()
    sha = checks.commit_sha(top, commit)
    parent = checks.commit_sha(top, f'{sha}^')
    setup_path = checks.setup_filter()
    hidden = set(tests)
    changed = [p for p in checks.git(top, 'diff', '--name-only', '-z', '--no-renames', parent, sha).split('\0') if p]
    source = [p for p in changed if p not in hidden and not test_paths(p) and not setup_path(p)]
    diff = brief.source_diff(top, parent, sha, source)
    allowed = set(brief.interface_names(top, parent, sha, tests, diff, limit=None))
    return [n for n in brief.new_names(top, parent, diff)
            if n not in allowed and re.search(rf'(?<![\w-]){re.escape(n)}(?![\w-])', request)]


def slug(subject, sha):
    words = re.findall(r'[a-z0-9]+', re.sub(r"['`]", '', subject.lower()))[:4]
    text = '-'.join(words)
    return text if text and text[0].isalpha() else f'commit-{sha[:7]}'


def draft(cfg, revision, group=None, case_id=None, command=None, tests=None, host=None, model=None):
    """Write a snapshot case for the commit; return {case, skill, written, commit, tests, command, request, warnings}.

    host writes the request from the commit's message, diff, and tests (see brief.py); None uses the message."""
    from seatrial import brief, cases as case_index, setup
    top = checks.repository()
    sha = checks.commit_sha(top, revision)
    parents = checks.git(top, 'rev-list', '--parents', '-n', '1', sha).split()[1:]
    if not parents:
        if checks.git(top, 'rev-parse', '--is-shallow-repository') == 'true':
            raise ValueError(f'{revision} has no parent in this shallow clone; fetch the full history '
                             '(git fetch --unshallow, or fetch-depth: 0 in actions/checkout)')
        raise ValueError(f'{revision} is the first commit; it has no parent to start from')
    group = group or pick_skill(cfg, revision)
    setup_path = checks.setup_filter()
    # NUL-separated, so Git does not quote paths with non-ASCII or special characters.
    fields = checks.git(top, 'diff', '--name-status', '-z', '--no-renames', parents[0], sha).split('\0')
    changed = dict(zip(fields[1::2], fields[0::2]))
    if tests:
        missing = [t for t in tests if changed.get(t) not in ('A', 'M')]
        if missing:
            raise ValueError(f'{", ".join(missing)}: not added or changed by {sha[:12]}')
    else:
        tests = sorted(p for p, kind in changed.items() if kind in ('A', 'M') and test_paths(p) and not setup_path(p))
        if not any(is_test(t) for t in tests):
            raise ValueError(f'{sha[:12]} adds or changes no test files, so nothing can grade the change; pick a '
                             'commit with tests, or name them with --tests')
    hidden = set(tests)  # Named tests count as tests whatever their file names.
    source = [p for p in changed if p not in hidden and not test_paths(p) and not setup_path(p)]
    if not source:
        raise ValueError(f'{sha[:12]} changes only tests or setup files, so the agent would have nothing to do')
    detected = not command
    command = command or test_command(top, sha, tests)
    if not command:
        raise ValueError('cannot tell how to run ' + ', '.join([t for t in tests if is_test(t)] or tests) +
                         '; pass --test-command')
    message = checks.git(top, 'log', '-1', '--format=%B', sha)
    asked = request(message)
    subject = asked.splitlines()[0] if asked else ''
    existing = case_index.discover(cfg.cases)
    if case_id is None:
        stem, number = f'{group}-{slug(subject, sha)}', 1
        while f'{stem}-{number:03d}' in existing:
            number += 1
        case_id = f'{stem}-{number:03d}'
    if not case_index.ID.match(case_id):
        raise ValueError('a case id looks like name-001')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', group) or group.startswith('..'):
        raise ValueError('a skill name uses letters, digits, hyphens, underscores, and dots')
    directory = cfg.cases / group / case_id
    if case_id in existing or os.path.lexists(directory):  # Before the host spends a session on the request.
        raise ValueError(f'case {case_id} already exists')
    written_by = brief.write(top, parents[0], sha, asked, tests, source, host, model)
    warnings = list(written_by['warnings'])
    if written_by['by'] is None and len(asked) < SHORT:
        warnings.append(f'the commit message is short ({asked!r}); write a fuller request in case.py')
    if len(parents) > 1:
        warnings.append('a merge commit: the case starts from its first parent')
    named = [t for t in tests if PurePosixPath(t).stem in written_by['request']]
    if named and written_by['by'] is None:
        warnings.append(f'the request names the hidden tests ({", ".join(named)}); reword it in case.py')
    keep = kept_paths(top, parents[0], sha, tests, source)
    if keep:
        warnings.append(f'the tests or the changed code name {", ".join(keep)}, which the snapshot leaves out because '
                        'an arm mounts it; if the code under test reads it, add it to KEEP in case.py (every arm, '
                        'the one without the setup too, then sees it)')
    origin = f'written by {written_by["by"]} from the commit' if written_by['by'] else 'the commit message'
    explicit = group in setup.skill_names(cfg)
    text = SNAPSHOT_TOML.format(id=toml_string(case_id), skill=toml_string(group),
                                summary=toml_string(f'Redo {sha[:7]}: {subject}'[:200]),
                                trigger='"explicit"' if explicit else '"auto"',
                                trigger_comment=TRIGGER_EXPLICIT if explicit else TRIGGER_AUTO)
    tomllib.loads(text)
    directory.mkdir(parents=True)
    (directory / 'case.toml').write_text(text)
    (directory / 'case.py').write_text(SNAPSHOT_PY.format(  # The subject goes into a docstring: escape \x, \N.
        short=sha[:7], subject=subject.replace('\\', '\\\\').replace('"""', "'''"), commit=repr(sha),
        tests='[\n' + ''.join(f'    {t!r},\n' for t in tests) + ']', command=repr(command),
        origin=origin, names=', '.join(written_by['names']) or 'none found',
        request=_literal(written_by['request'] + '\n\n' + BOUNDARY), keep='[]'))
    written = [str(directory / 'case.toml'), str(directory / 'case.py')]
    return {'case': case_id, 'skill': group, 'written': written, 'commit': sha, 'parent': parents[0],
            'tests': tests, 'command': command, 'command_detected': detected, 'request': written_by['request'],
            'request_by': written_by['by'], 'names': written_by['names'], 'keep_candidates': keep,
            'trigger': 'explicit' if explicit else 'auto', 'warnings': warnings,
            'known_skill': group in setup.skill_names(cfg) or group == setup.SMOKE_GROUP}


def _literal(text):
    """A triple-quoted Python string for text."""
    return "'''\\\n" + text.replace('\\', '\\\\').replace("'''", "\\'\\'\\'") + "\\\n'''"
