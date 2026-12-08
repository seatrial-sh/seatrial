"""Repository-snapshot cases (`seatrial new-case --from-commit`): build, solve, and grade.

The project is the team's own repository at a commit's parent, without the setup the arms mount,
and the tests that commit added or changed grade the trial. Cases drafted by seatrial 0.7.2 and
later import these helpers; `seatrial.checks` keeps the earlier ones, unchanged, for cases drafted
before, so their grader hash stays the same.
"""
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile

from seatrial.checks import _place, commit_sha, git, git_preserved, init_repo, repository, setup_filter
from seatrial.ports import git_environment

__all__ = ['apply_commit', 'commit_tests', 'git_preserved', 'kept', 'repo_snapshot']


def kept(keep):
    """A test for repository paths a case keeps in its snapshot: each entry is a file or a folder."""
    entries = [PurePosixPath(k.strip('/')) for k in keep or () if k.strip('/')]

    def test(rel):
        rel = PurePosixPath(rel)
        return any(rel == k or k in rel.parents for k in entries)
    return test


def _hidden(keep):
    """The setup paths no snapshot carries, less the ones keep names."""
    setup, carried = setup_filter(), kept(keep)
    return lambda rel: setup(rel) and not carried(rel)


def repo_snapshot(project, revision, keep=()):
    """Build the project as the repository at revision, without setup paths, in one commit.

    keep lists repository paths (files or folders) to carry although an arm mounts them, for code under
    test that reads them; every arm, the one without the setup too, then sees them. Return the
    repository paths left out. A trial then gets the rest of the setup only from its arm."""
    top = repository()
    sha = commit_sha(top, revision)
    setup = _hidden(keep)
    init_repo(project)
    # Check out every tracked file through a private index. git archive would leave out export-ignore
    # paths and rewrite export-subst files, and extracting its tar refuses links to absolute paths.
    env = git_environment(os.environ)
    with tempfile.TemporaryDirectory(prefix='seatrial-index-') as folder:
        env['GIT_INDEX_FILE'] = str(Path(folder) / 'index')
        for args in (['read-tree', sha], ['checkout-index', '--all', f'--prefix={project}{os.sep}']):
            subprocess.run(['git', '-c', 'index.sparse=false', '-c', 'core.sparseCheckout=false', '-C', str(top),
                            *args], check=True, capture_output=True, env=env)
    left_out = []
    for path in sorted(project.rglob('*'), reverse=True):  # Children before their folders.
        rel = path.relative_to(project).as_posix()
        if rel == '.git' or rel.startswith('.git/'):
            continue
        if (path.is_file() or path.is_symlink()) and setup(rel):
            path.unlink()
            left_out.append(rel)
        elif path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
            path.rmdir()
    git(project, 'add', '--all', '--force', '.')
    git(project, 'commit', '--quiet', '--allow-empty', '-m', 'Snapshot')
    return sorted(left_out)


def apply_commit(project, commit, keep=()):
    """Make a commit's change in a snapshot of its parent, leaving out the setup paths the snapshot left
    out (all but those keep names, as in repo_snapshot)."""
    top = repository()
    sha = commit_sha(top, commit)
    parent = commit_sha(top, f'{sha}^')
    changed = [p for p in git(top, 'diff', '--name-only', '--no-renames', '-z', parent, sha).split('\0') if p]
    setup = _hidden(keep)
    wanted = [p for p in changed if not setup(p)]
    if not wanted:
        return
    env = git_environment(os.environ)
    patch = subprocess.run(['git', '-C', str(top), 'diff', '--binary', '--no-renames', '--no-ext-diff',
                            '--no-textconv', parent, sha, '--', *(':(literal)' + p for p in wanted)],
                           check=True, capture_output=True, env=env).stdout
    subprocess.run(['git', '-C', str(project), 'apply', '--binary', '-'], input=patch, check=True,
                   capture_output=True, env=env)


def commit_tests(project, commit, tests, command, timeout=600):
    """(passed, note): run command on a copy of the project with tests as they are at commit.

    The copy keeps the project as the trial left it, so grading twice gives the same result."""
    top = repository()
    sha = commit_sha(top, commit)
    with tempfile.TemporaryDirectory(prefix='seatrial-tests-') as folder:
        copy = Path(folder) / 'p'
        shutil.copytree(project, copy, symlinks=True, ignore=shutil.ignore_patterns('.scratch', '__pycache__'))
        for rel in tests:
            data = subprocess.run(['git', '-C', str(top), 'cat-file', 'blob', f'{sha}:{rel}'], check=True,
                                  capture_output=True).stdout
            _place(copy, rel, data)
        scratch = Path(folder) / 'scratch'
        scratch.mkdir()
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1',
                   **{key: str(scratch) for key in ('TMPDIR', 'TMP', 'TEMP', 'XDG_CACHE_HOME')})
        try:
            result = subprocess.run(command, shell=True, cwd=copy, env=env, capture_output=True, text=True,
                                    timeout=timeout)
        except subprocess.TimeoutExpired:
            return False, f'{command} ran past {timeout} seconds'
        text = result.stdout + result.stderr
        # The resolved path first: on macOS the temporary folder /var/... is /private/var/..., and replacing
        # the short form inside the long one would leave /private. in every path.
        for shown in dict.fromkeys([os.path.realpath(copy), str(copy)]):
            text = text.replace(shown, '.')
    lines = text.strip().splitlines()
    if result.returncode == 0:
        return True, lines[-1][:300] if lines else 'tests passed'
    tail = []  # The last lines, which name the failure, in at most 300 characters.
    while lines and len(' | '.join([lines[-1], *tail])) <= 300:
        tail.insert(0, lines.pop())
    if not tail and lines:
        tail = [lines[-1][-300:]]
    return False, f'exit {result.returncode}: ' + ' | '.join(t.strip() for t in tail if t.strip())
