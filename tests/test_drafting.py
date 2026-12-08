"""new-case --from-commit: cases drafted from a real commit, checked with no model calls."""
import ast
import contextlib
import io
import json
import tempfile
import os
import unittest
from pathlib import Path
from unittest import mock

from seatrial import brief, casecheck, cases, checks, cli, drafting
from seatrial.checks import git
from tests.support import ProjectCase

CALC = 'def add(a, b):\n    return a + b\n'
CALC_SUB = CALC + '\n\ndef sub(a, b):\n    return a - b\n'
TEST = '''import unittest

from calc import sub


class SubTests(unittest.TestCase):
    def test_sub(self):
        self.assertEqual(sub(5, 3), 2)
'''
MESSAGE = '''feat: add sub() to calc, which subtracts its second argument from the first (#12)

Callers need the difference of two numbers.

Co-Authored-By: Someone <someone@example.com>
'''


class DraftTests(ProjectCase, unittest.TestCase):
    layout = 'skills'

    def commit(self, files, message):
        for rel, text in files.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text)
        git(self.root, 'add', '.')
        git(self.root, 'commit', '--quiet', '-m', message)
        return git(self.root, 'rev-parse', 'HEAD')

    def seed(self):
        self.commit({'calc.py': CALC, 'AGENTS.md': '# Rules\n'}, 'feat: calc')
        return self.commit({'calc.py': CALC_SUB, 'tests/test_calc.py': TEST, 'AGENTS.md': '# Rules\nMore.\n',
                            'skills/demo/SKILL.md': '---\nname: demo\ndescription: Demo.\n---\nChanged.\n'},
                           MESSAGE)

    def test_a_drafted_case_fails_on_the_parent_and_passes_on_the_commit(self):
        sha = self.seed()
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        self.assertEqual(drafted['commit'], sha)
        self.assertEqual(drafted['tests'], ['tests/test_calc.py'])
        self.assertEqual(drafted['command'], 'python3 -m unittest tests/test_calc.py')
        self.assertEqual(drafted['case'], 'agent-add-sub-to-calc-001')
        case = cases.discover()[drafted['case']]
        self.assertEqual((case.trigger, case.primary), ('auto', 'tests-pass'))
        result = casecheck.check(case)
        self.assertTrue(result['ok'], result)
        levels = {c['check']: c['level'] for c in result['checks']}
        self.assertEqual(levels['untouched'], 'ok')
        self.assertEqual(levels['reference'], 'ok')

    def test_the_request_is_the_message_without_trailers_number_or_type(self):
        self.assertEqual(drafting.request(MESSAGE), 'Add sub() to calc, which subtracts its second argument '
                                                    'from the first\n\nCallers need the difference of two numbers.')
        self.seed()
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        case = cases.discover()[drafted['case']]
        with tempfile.TemporaryDirectory() as folder:
            request = case.build(Path(folder) / 'p')
        self.assertTrue(request.startswith('Add sub() to calc'))
        self.assertTrue(request.endswith(drafting.BOUNDARY))

    def test_the_snapshot_is_the_parent_without_setup_history_or_tests(self):
        self.seed()
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / 'p'
            left_out = checks.repo_snapshot(project, 'HEAD^')
            self.assertIn('AGENTS.md', left_out)
            self.assertIn('seatrial.toml', left_out)
            self.assertIn('skills/demo/SKILL.md', left_out)
            self.assertEqual((project / 'calc.py').read_text(), CALC)
            self.assertFalse((project / 'tests').exists())
            self.assertFalse((project / 'skills').exists())
            self.assertEqual(git(project, 'rev-list', '--count', 'HEAD'), '1')
            self.assertEqual(git(project, 'status', '--porcelain'), '')
            checks.apply_commit(project, 'HEAD')
            self.assertEqual((project / 'calc.py').read_text(), CALC_SUB)
            self.assertFalse((project / 'AGENTS.md').exists())

    def test_grading_leaves_the_project_as_the_trial_left_it(self):
        self.seed()
        with tempfile.TemporaryDirectory() as folder:
            project = Path(folder) / 'p'
            checks.repo_snapshot(project, 'HEAD^')
            passed, note = checks.commit_tests(project, 'HEAD', ['tests/test_calc.py'],
                                               'python3 -m unittest tests/test_calc.py')
            self.assertFalse(passed)
            self.assertIn('sub', note)
            self.assertFalse((project / 'tests').exists())

    def test_a_commit_without_tests_or_without_source_is_refused(self):
        self.commit({'calc.py': CALC_SUB}, 'feat: add sub')
        with self.assertRaisesRegex(ValueError, 'no test files'):
            drafting.draft(self.cfg, 'HEAD', 'agent')
        self.commit({'tests/test_calc.py': TEST}, 'test: cover sub')
        with self.assertRaisesRegex(ValueError, 'only tests or setup files'):
            drafting.draft(self.cfg, 'HEAD', 'agent')

    def test_named_tests_must_be_in_the_commit_and_a_command_can_be_given(self):
        self.seed()
        with self.assertRaisesRegex(ValueError, 'not added or changed'):
            drafting.draft(self.cfg, 'HEAD', 'agent', tests=['tests/test_other.py'])
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent', 'agent-sub-001', 'make test', ['tests/test_calc.py'])
        self.assertEqual((drafted['case'], drafted['command']), ('agent-sub-001', 'make test'))
        self.assertIn("TEST_COMMAND = 'make test'", Path(drafted['written'][1]).read_text())

    def test_a_commit_outside_the_history_says_how_to_fetch_it(self):
        with self.assertRaisesRegex(ValueError, 'fetch-depth: 0'):
            drafting.draft(self.cfg, '0' * 40, 'agent')

    def test_the_test_command_follows_the_runner_the_repository_uses(self):
        self.seed()
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['tests/test_calc.py', 'tests/data.txt']),
                         'python3 -m unittest tests/test_calc.py')
        self.commit({'pyproject.toml': '[tool.pytest.ini_options]\n', 'src/pkg/__init__.py': ''}, 'chore: pytest')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['tests/test_calc.py']),
                         'PYTHONPATH=src python3 -m pytest -q tests/test_calc.py')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['a/b_test.go', 'c_test.go']), 'go test ./ ./a')
        self.assertIsNone(drafting.test_command(self.root, 'HEAD', ['web/app.test.ts']))

    def test_cli_drafts_with_json_and_refuses_test_flags_without_a_commit(self):
        self.seed()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['--config', str(self.cfg.file), 'new-case', '--from-commit', 'HEAD', '--no-model', '--json'])
        self.assertEqual(code, cli.EXIT['ok'])
        data = json.loads(out.getvalue())
        # The commit changes one skill, demo, so the case is demo's, and the request invokes it.
        self.assertEqual((data['skill'], data['trigger'], data['tests']), ('demo', 'explicit', ['tests/test_calc.py']))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(['--config', str(self.cfg.file), 'new-case', '--skill', 'demo', '--id', 'demo-001', '--tests', 'tests/test_calc.py'])


    def test_without_skill_a_draft_takes_the_changed_skill_or_asks_for_one(self):
        self.seed()
        self.assertEqual(drafting.pick_skill(self.cfg, 'HEAD'), 'demo')
        self.commit({'calc.py': CALC_SUB + '\n# More.\n', 'tests/test_calc.py': TEST + '\n'}, 'fix: calc')
        with self.assertRaisesRegex(ValueError, r'--skill \(demo, other\), or --skill agent'):
            drafting.draft(self.cfg, 'HEAD')
        drafted = drafting.draft(self.cfg, 'HEAD', 'demo')
        case = cases.discover()[drafted['case']]
        self.assertEqual((case.skill, case.trigger, case.effort), ('demo', 'explicit', 'low'))
        text = Path(drafted['written'][0]).read_text()
        self.assertIn('measures the skill, not whether the agent finds it', text)
        # A merge commit: the skill its change against the first parent touches.
        main = git(self.root, 'rev-parse', '--abbrev-ref', 'HEAD')
        git(self.root, 'checkout', '--quiet', '-b', 'side', 'HEAD^')
        self.commit({'skills/demo/SKILL.md': '---\nname: demo\ndescription: Demo.\n---\nSide.\n'}, 'docs: demo')
        git(self.root, 'checkout', '--quiet', main)
        git(self.root, 'merge', '--quiet', '--no-ff', '--no-edit', 'side')
        self.assertEqual(drafting.pick_skill(self.cfg, 'HEAD'), 'demo')

    def test_the_test_command_follows_the_projects_unittest_discover(self):
        self.seed()
        self.commit({'Makefile': 'test:\n\tPYTHONPATH=src python3 -m unittest discover -s tests -v\n'}, 'chore: make')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['tests/test_calc.py', 'tests/unit/test_b.py']),
                         'PYTHONPATH=src python3 -m unittest discover -s tests -p test_calc.py && '
                         'PYTHONPATH=src python3 -m unittest discover -s tests -p test_b.py')
        # A test outside the start folder cannot run through it: per file, as before.
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['other/test_c.py']),
                         'python3 -m unittest other/test_c.py')
        # Positionals are discover's [start [pattern [top]]]; a pyproject string ends with its quote.
        self.commit({'Makefile': "test:\n\tpython3 -m unittest discover tests 'test_*.py' .\n"}, 'chore: make')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['tests/test_calc.py']),
                         'python3 -m unittest discover -s tests -t . -p test_calc.py')
        self.commit({'Makefile': 'all:\n', 'pyproject.toml': '[tool.x]\ntest = "python -m unittest discover -s tests"\n'},
                    'chore: pyproject')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['tests/test_calc.py']),
                         'python3 -m unittest discover -s tests -p test_calc.py')
        self.commit({'package.json': '{"scripts": {"test": "vitest run"}}'}, 'chore: npm')
        self.assertEqual(drafting.test_command(self.root, 'HEAD', ['web/app.test.ts']), 'npm test --silent')

    def test_the_names_are_only_what_the_tests_import(self):
        self.commit({'calc.py': CALC}, 'feat: calc')
        test = TEST.replace('from calc import sub', 'import calc\nfrom calc import sub')
        sha = self.commit({'calc.py': CALC_SUB + '\nSCALE_FACTOR = 3\n_helper_value = 4\n',
                           'tests/test_calc.py': test + '\nSCALE_FACTOR = calc.SCALE_FACTOR\n_helper_value = 4\n'},
                          MESSAGE)
        parent = git(self.root, 'rev-parse', 'HEAD^')
        diff = brief.source_diff(self.root, parent, sha, ['calc.py'])
        self.assertEqual(brief.interface_names(self.root, parent, sha, ['tests/test_calc.py'], diff),
                         ['sub', 'SCALE_FACTOR'])
        self.assertEqual(brief.imported('import a.b as c\nfrom d import e\nc.f()\ne.g\nx.h'),
                         {'a', 'b', 'c', 'd', 'e', 'f', 'g'} - {'c'})
        # Through attribute chains and calls: pkg.mod.new_func(), Thing().new_method().
        self.assertEqual(brief.imported('import pkg.mod\nfrom t import Thing\npkg.mod.new_func()\n'
                                        'Thing().new_method()\nx.y.z'),
                         {'pkg', 'mod', 't', 'Thing', 'new_func', 'new_method'})

    def test_check_case_warns_when_the_request_names_what_only_the_change_has(self):
        self.commit({'calc.py': CALC}, 'feat: calc')
        self.commit({'calc.py': CALC_SUB + '\n\ndef _check_operands(a, b):\n    return True\n',
                     'tests/test_calc.py': TEST}, MESSAGE)
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        self.assertEqual(drafting.request_leaks(drafted['commit'], drafted['tests'], 'Add sub; call _check_operands.'),
                         ['_check_operands'])
        path = Path(drafted['written'][1])
        path.write_text(path.read_text().replace(drafting.BOUNDARY, 'Use _check_operands. ' + drafting.BOUNDARY))
        result = casecheck.check(cases.discover()[drafted['case']])
        warned = [c['detail'] for c in result['checks'] if c['check'] == 'build' and c['level'] == 'warn']
        self.assertTrue(warned and '_check_operands' in warned[0], result)

    def test_a_draft_names_setup_paths_the_tests_read_and_keep_carries_them(self):
        self.commit({'calc.py': CALC, 'skills/demo/SKILL.md': '---\nname: demo\ndescription: Demo.\n---\nBody.\n'},
                    'feat: calc')
        reads = TEST + ("\n\nclass SkillTests(unittest.TestCase):\n    def test_skill(self):\n"
                        "        self.assertTrue(open('skills/demo/SKILL.md').read())\n")
        self.commit({'calc.py': CALC_SUB, 'tests/test_calc.py': reads}, MESSAGE)
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        self.assertEqual(drafted['keep_candidates'], ['skills/demo/SKILL.md'])
        self.assertTrue(any('KEEP in case.py' in w for w in drafted['warnings']))
        case_py = Path(drafted['written'][1])
        levels = {c['check']: c['level'] for c in casecheck.check(cases.discover()[drafted['case']])['checks']}
        self.assertEqual((levels['untouched'], levels['reference']), ('warn', 'fail'))  # Unverified: SKILL.md is gone.
        case_py.write_text(case_py.read_text().replace('KEEP = []', "KEEP = ['skills/demo']"))
        result = casecheck.check(cases.discover()[drafted['case']])
        levels = {c['check']: c['level'] for c in result['checks']}
        self.assertEqual((levels['untouched'], levels['reference']), ('ok', 'ok'), result)

    def test_the_names_are_what_the_tests_use_that_the_change_adds(self):
        sha = self.seed()
        parent = git(self.root, 'rev-parse', 'HEAD^')
        diff = brief.source_diff(self.root, parent, sha, ['calc.py'])
        self.assertEqual(brief.interface_names(self.root, parent, sha, ['tests/test_calc.py'], diff), ['sub'])
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        self.assertEqual(drafted['names'], ['sub'])
        self.assertTrue(drafted['request'].endswith('The change must provide: sub.'))
        self.assertIsNone(drafted['request_by'])

    def test_a_request_that_gives_the_answer_away_is_refused(self):
        diff = '+++ b/calc.py\n+def subtract_numbers(first, second):\n+    return first - second\n'
        tests = ['tests/test_calc.py']
        self.assertIsNone(brief.leak('Add subtract_numbers(first, second) to calc.', tests, diff))
        self.assertIn('quotes', brief.leak('Write def subtract_numbers(first, second): in calc.', tests, diff))
        self.assertIn('test_calc.py', brief.leak('Make test_calc.py pass.', tests, diff))
        self.assertIn('empty', brief.leak('  ', tests, diff))
        docs = '+++ b/README.md\n+Subtract the second number from the first with sub().\n' + diff
        self.assertIsNone(brief.leak('Subtract the second number from the first with sub().', tests, docs))

    def test_the_host_gets_one_retry_then_the_draft_falls_back(self):
        self.seed()
        replies = iter([('Make tests/test_calc.py pass.', 'm'), ('Add sub(a, b) to calc; it returns a - b.', 'm')])
        with mock.patch.object(brief, 'ask', side_effect=lambda *a, **k: next(replies)) as ask:
            drafted = drafting.draft(self.cfg, 'HEAD', 'agent', host='claude')
        self.assertEqual(drafted['request'], 'Add sub(a, b) to calc; it returns a - b.')
        self.assertEqual(drafted['request_by'], 'claude/m')
        self.assertIn('refused: it names the hidden test file', ask.call_args_list[1].args[1])
        self.assertIn('def sub(a, b)', ask.call_args_list[0].args[1])  # The diff is in the prompt.
        self.assertIn('written by claude/m', Path(drafted['written'][1]).read_text())
        with mock.patch.object(brief, 'ask', return_value=('Make test_calc.py pass.', 'm')):
            drafted = drafting.draft(self.cfg, 'HEAD', 'agent', 'agent-sub-002', host='claude')
        self.assertIsNone(drafted['request_by'])
        self.assertIn('gave the answer away', drafted['warnings'][0])
        self.assertTrue(drafted['request'].startswith('Add sub() to calc'))

    def test_a_host_that_fails_leaves_the_commit_message(self):
        self.seed()
        with mock.patch.object(brief, 'ask', side_effect=ValueError('host CLI unavailable: claude')):
            drafted = drafting.draft(self.cfg, 'HEAD', 'agent', host='claude')
        self.assertIsNone(drafted['request_by'])
        self.assertIn('host CLI unavailable', drafted['warnings'][0])
        with mock.patch.object(brief, 'ask', side_effect=OSError(7, 'Argument list too long')):
            drafted = drafting.draft(self.cfg, 'HEAD', 'agent', 'agent-sub-002', host='claude')
        self.assertIn('Argument list too long', drafted['warnings'][0])

    def test_binary_files_odd_paths_and_subjects_still_draft_a_loadable_case(self):
        self.commit({'calc.py': CALC}, 'feat: calc')
        self.commit({'calc.py': CALC_SUB, 'tests/test_café.py': TEST, 'tests/data/logo.png': '\x89PNG\x00'},
                    'fix: read \\x escapes in sub() input, for callers that pass them')
        (self.root / 'tests/data/logo.png').write_bytes(b'\x89PNG\r\n\x1a\n\xff\x00')
        git(self.root, 'commit', '--quiet', '--amend', '--no-edit', '--all')
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent')
        self.assertEqual(drafted['tests'], ['tests/data/logo.png', 'tests/test_café.py'])
        module = ast.parse(Path(drafted['written'][1]).read_text())
        self.assertIn('Read \\x escapes', ast.get_docstring(module))

    def test_tests_named_with_any_file_name_are_hidden_and_run(self):
        self.commit({'calc.py': CALC}, 'feat: calc')
        self.commit({'calc.py': CALC_SUB, 'app/tests.py': TEST}, 'feat: add sub() to calc for callers')
        drafted = drafting.draft(self.cfg, 'HEAD', 'agent', tests=['app/tests.py'],
                                 command='python3 -m unittest app/tests.py')
        self.assertEqual(drafted['tests'], ['app/tests.py'])
        with self.assertRaisesRegex(ValueError, 'cannot tell how to run app/tests.py'):
            drafting.draft(self.cfg, 'HEAD', 'agent', 'agent-sub-002', tests=['app/tests.py'])

    def test_support_files_beside_the_tests_are_not_test_names(self):
        tests = ['tests/test_calc.py', 'tests/__init__.py', 'tests/fixtures/config.json']
        self.assertIsNone(brief.leak('Export sub from calc/__init__.py; read the default from the config.',
                                     tests, ''))
        self.assertIn('test_calc', brief.leak('Run tests/test_calc to check.', tests, ''))

    def test_the_names_ignore_the_users_git_configuration(self):
        sha = self.seed()
        parent = git(self.root, 'rev-parse', 'HEAD^')
        home = Path(self._tmp.name) / 'home'
        home.mkdir()
        (home / '.gitconfig').write_text('[grep]\n\tlineNumber = true\n[color]\n\tui = always\n')
        with mock.patch.dict(os.environ, {'HOME': str(home)}):
            diff = brief.source_diff(self.root, parent, sha, ['calc.py'])
            self.assertEqual(brief.interface_names(self.root, parent, sha, ['tests/test_calc.py'], diff), ['sub'])

    def test_the_snapshot_keeps_every_tracked_file_and_grading_writes_inside_its_copy(self):
        (self.root / 'link').symlink_to('/nonexistent/target')
        self.commit({'calc.py': CALC, '.gitattributes': 'calc.py export-ignore\n'}, 'feat: calc')
        self.commit({'calc.py': CALC_SUB, 'tests/test_calc.py': TEST}, 'feat: add sub')
        with tempfile.TemporaryDirectory() as folder:
            project, outside = Path(folder) / 'p', Path(folder) / 'outside'
            checks.repo_snapshot(project, 'HEAD^')
            self.assertEqual((project / 'calc.py').read_text(), CALC)
            self.assertTrue((project / 'link').is_symlink())
            outside.mkdir()
            (project / 'tests').symlink_to(outside)
            passed, _ = checks.commit_tests(project, 'HEAD', ['tests/test_calc.py'],
                                            'python3 -m unittest tests/test_calc.py')
            self.assertFalse(passed)
            self.assertEqual(list(outside.iterdir()), [])

    def test_a_shallow_clone_says_how_to_fetch_the_history(self):
        self.seed()
        clone = Path(self._tmp.name) / 'clone'
        git(self.root, 'clone', '--quiet', '--depth', '1', f'file://{self.root}', str(clone))
        from seatrial import config
        cfg = config.activate(config.load(clone / config.FILENAME))
        with self.assertRaisesRegex(ValueError, 'shallow clone'):
            drafting.draft(cfg, 'HEAD', 'agent')

    def test_cli_drafts_the_request_with_a_host(self):
        self.seed()
        fake = Path(__file__).resolve().parent / 'fake-host'
        out = io.StringIO()
        with mock.patch.dict(os.environ, {'PATH': f'{fake}{os.pathsep}{os.environ["PATH"]}'}), \
                contextlib.redirect_stdout(out):
            code = cli.main(['--config', str(self.cfg.file), 'new-case', '--from-commit', 'HEAD',
                             '--draft-host', 'claude', '--json'])
        self.assertEqual(code, cli.EXIT['ok'])
        data = json.loads(out.getvalue())
        self.assertEqual((data['request'], data['request_by'].split('/')[0]), ('A sample project.', 'claude'))
        self.assertIn('leaves out sub', data['warnings'][0])


if __name__ == '__main__':
    unittest.main()
