"""File templates for `init` and `new-case`."""


def toml_string(value):
    """Quote text as a TOML basic string; escape quotes, backslashes, and control characters."""
    escaped = ''.join(f'\\u{ord(c):04x}' if ord(c) < 0x20 or ord(c) == 0x7f else
                      '\\' + c if c in '"\\' else c for c in value)
    return f'"{escaped}"'


# Values are inserted with toml_string.
CASE_TOML = '''id = {id}
version = 1
skill = {skill}
suite = "capability"
summary = {summary}
rules = []
primary = "{primary}"
# rate: compared as a pass rate. zero: any failure is a regression.
assertions = {{ {primary} = "rate", preserved = "zero" }}
'''

CASE_PY = '''"""TODO: describe the scenario and what a passing trial does."""
from seatrial.checks import commit_all, copy_fixture, init_repo, preserved


def build(project):
    """Create the project and return the prompt, without the skill invocation."""
    init_repo(project)
    copy_fixture(FIXTURE, project)
    commit_all(project, 'Initial project')
    return 'TODO: the request the agent receives.'


def grade(project, evidence):
    """Map each assertion in case.toml to (passed, note)."""
    return {
        'behavior': (False, 'TODO: check the behavior'),
        'preserved': preserved(evidence),
    }


# Optional: make the change a correct agent would make, and return the evidence it needs.
# `seatrial check-case` then checks, with no model calls, that every assertion passes.
# def solve(project):
#     (project / 'README.md').write_text('TODO')
#     return {'final_message': 'TODO: what a correct agent reports'}
'''

# A runnable first case: it passes when the host loads the skill and changes nothing.
EXAMPLE_PY = '''"""Smoke case: the host loads the skill and leaves the project unchanged.

Replace the prompt and the checks with the behavior your skill promises.
"""
from seatrial.checks import commit_all, copy_fixture, init_repo, preserved, skill_loaded


def build(project):
    """Create the project and return the prompt, without the skill invocation."""
    init_repo(project)
    copy_fixture(FIXTURE, project)
    commit_all(project, 'Initial project')
    return 'Describe what this project does in one sentence. Do not change any file.'


def grade(project, evidence):
    """Map each assertion in case.toml to (passed, note)."""
    return {
        'skill-loaded': skill_loaded(evidence, CASE.skill),
        'preserved': preserved(evidence),
    }


def solve(project):
    """The evidence of a correct run, for `seatrial check-case`: the skill loads, and no file changes."""
    return {'skills': [f'{CASE.skill}/SKILL.md'], 'final_message': 'Tally counts words in text files.'}
'''

FIXTURE_README = '''# Tally

Tally counts words in text files and prints the ten most common words.
'''

# A runnable first case for a project without skills: it passes when the agent answers
# and changes nothing. The docstring names what the arms compare; init fills it in.
SETUP_PY = '''"""Smoke case: the agent answers and leaves the project unchanged.

{about}
Replace the prompt and the checks with the behavior the change should produce.
"""
from seatrial.checks import commit_all, copy_fixture, init_repo, preserved


def build(project):
    """Create the project and return the prompt."""
    init_repo(project)
    copy_fixture(FIXTURE, project)
    commit_all(project, 'Initial project')
    return 'Describe what this project does in one sentence. Do not change any file.'


def grade(project, evidence):
    """Map each assertion in case.toml to (passed, note)."""
    answer = (evidence['final_message'] or '').strip()
    return {
        'answered': (bool(answer), answer[:200] or 'no final message'),
        'preserved': preserved(evidence),
    }


def solve(project):
    """The evidence of a correct run, for `seatrial check-case`: an answer, and no file changes."""
    return {'final_message': 'Tally counts words in text files.'}
'''

# What the smoke case's arms compare; the SETUP_PY docstring quotes it.
SETUP_ABOUT = ('Arm current mounts the setup init found; arm no-setup mounts none. A smoke case\n'
               'passes on both, so it shows the case runs, not that the setup helps. Write a case\n'
               'from real work, where the setup should make the difference.')

# A case drafted from a commit by `new-case --from-commit`. With a real skill the request invokes it
# (trigger explicit); with the skill-free group the agent decides (trigger auto), which measures
# discovery more than the skill. A change to a real repository takes longer than a fixture task.
SNAPSHOT_TOML = '''id = {id}
version = 1
skill = {skill}
suite = "capability"
summary = {summary}
rules = []
{trigger_comment}
trigger = {trigger}
# Effort for every trial of this case unless --effort or [run] effort overrides it.
effort = "low"
timeout = 600
primary = "tests-pass"
# rate: compared as a pass rate. zero: any failure is a regression.
assertions = {{ tests-pass = "rate", preserved = "zero" }}
'''

# Filled with str.format; literal braces are doubled.
SNAPSHOT_PY = '''"""Redo {short} from this repository's history: {subject}

The project is this repository at the commit's parent, as one new commit, without the setup the
arms mount (skills, instruction files, MCP files) or the evaluation's own files. The agent gets
REQUEST. Grading places TESTS, as they are at COMMIT, in a copy of the project and runs
TEST_COMMAND there; the agent never sees them. Trials and check-case need the commit in the
local history, so CI checks out with fetch-depth: 0.
"""
from seatrial.snapshot import apply_commit, commit_tests, git_preserved, repo_snapshot

COMMIT = {commit}
TESTS = {tests}
TEST_COMMAND = {command}
# The request: {origin}. Names the tests rely on: {names}.
# Read it before a trial: it must say what to build, but not how.
REQUEST = {request}
# Repository paths the snapshot keeps although an arm mounts them (skills, instruction files): the
# code under test reads them. Every arm, the one without the setup too, then sees these files.
KEEP = {keep}


def build(project):
    """The repository at the commit's parent; the request is the commit message."""
    repo_snapshot(project, COMMIT + '^', keep=KEEP)
    return REQUEST


def grade(project, evidence):
    """Map each assertion in case.toml to (passed, note)."""
    return {{
        'tests-pass': commit_tests(project, COMMIT, TESTS, TEST_COMMAND),
        'preserved': git_preserved(evidence),
    }}


def solve(project):
    """The real commit's change, for `seatrial check-case`: the tests must pass after it."""
    apply_commit(project, COMMIT, keep=KEEP)
    return {{'final_message': 'Made the change.'}}
'''
