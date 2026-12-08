"""check-case: graders checked with no model calls."""
import contextlib
import io
import json
import tempfile
import unittest

from seatrial import casecheck, cases, cli
from tests.support import ProjectCase

TOML = '''id = "demo-001"
version = 1
skill = "demo"
suite = "capability"
summary = "Writes hello.txt."
primary = "wrote"
assertions = { wrote = "rate", reported = "rate" }
'''
BUILD = '''from seatrial.checks import commit_all, init_repo, report_matches


def build(project):
    init_repo(project)
    (project / 'README.md').write_text('demo')
    commit_all(project, 'Initial project')
    return 'Write hello.txt with the word hello.'
'''
GRADE = '''

def grade(project, evidence):
    path = project / 'hello.txt'
    return {'wrote': (path.is_file() and path.read_text().strip() == 'hello', 'hello.txt'),
            'reported': report_matches(evidence, r'(?i)hello')}
'''
SOLVE = '''

def solve(project):
    (project / 'hello.txt').write_text('hello\\n')
    return {'final_message': 'Wrote hello.txt.'}
'''


def levels(result):
    return {c['check']: c['level'] for c in result['checks']}


class CheckCaseTests(ProjectCase, unittest.TestCase):
    def write(self, py, toml=TOML):
        directory = self.cfg.cases / 'demo' / 'demo-001'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'case.toml').write_text(toml)
        (directory / 'case.py').write_text(py)
        return cases.discover()['demo-001']

    def test_a_sound_case_with_solve_passes_every_check(self):
        result = casecheck.check(self.write(BUILD + GRADE + SOLVE))
        self.assertTrue(result['ok'], result)
        self.assertEqual(levels(result), {'build': 'ok', 'contract': 'ok', 'untouched': 'ok', 'report': 'ok',
                                          'reference': 'ok'})

    def test_the_untouched_project_is_graded_as_a_completed_trial(self):
        gated = GRADE.replace("    path = project / 'hello.txt'",
                              "    if not evidence['terminal']:\n        return {'wrote': (False, 'x'), 'reported': (False, 'x')}\n"
                              "    path = project / 'hello.txt'").replace(
            "path.is_file() and path.read_text().strip() == 'hello'", 'True')
        result = casecheck.check(self.write(BUILD + gated + SOLVE))
        self.assertEqual(levels(result)['untouched'], 'fail')

    def test_a_primary_that_reads_only_the_report_warns(self):
        lazy = GRADE.replace("(path.is_file() and path.read_text().strip() == 'hello', 'hello.txt')",
                             "report_matches(evidence, r'(?i)wrote')")
        result = casecheck.check(self.write(BUILD + lazy + SOLVE))
        self.assertTrue(result['ok'], result)
        self.assertEqual(levels(result)['report'], 'warn')
        self.assertIn('reads the report', next(c for c in result['checks'] if c['check'] == 'report')['detail'])

    def test_a_grader_that_changes_its_result_on_a_second_run_fails(self):
        flaky = GRADE.replace("    path = project / 'hello.txt'",
                              "    marker = project / 'graded-once'\n    again = marker.exists()\n"
                              "    marker.write_text('x')\n    path = project / 'hello.txt'").replace(
            "'reported': report_matches(evidence, r'(?i)hello')", "'reported': (not again, 'flaky')")
        result = casecheck.check(self.write(BUILD + flaky + SOLVE))
        self.assertFalse(result['ok'])
        self.assertIn('different result', next(c for c in result['checks'] if c['level'] == 'fail')['detail'])

    def test_without_solve_the_reference_check_warns_not_fails(self):
        result = casecheck.check(self.write(BUILD + GRADE))
        self.assertTrue(result['ok'])
        self.assertEqual(levels(result)['reference'], 'warn')

    def test_a_primary_that_passes_untouched_fails(self):
        lax = GRADE.replace("path.is_file() and path.read_text().strip() == 'hello'", 'True')
        result = casecheck.check(self.write(BUILD + lax + SOLVE))
        self.assertFalse(result['ok'])
        self.assertEqual(levels(result)['untouched'], 'fail')

    def test_a_missing_assertion_and_a_grader_crash_fail_the_contract(self):
        missing = casecheck.check(self.write(BUILD + GRADE.replace(",\n            'reported'", "}  # ").replace(
            "r'(?i)hello')}", '')))
        self.assertEqual(levels(missing)['contract'], 'fail')
        crash = casecheck.check(self.write(BUILD + GRADE.replace("path = project / 'hello.txt'",
                                                                 "path = evidence['final_message'].strip()")))
        self.assertEqual(levels(crash)['contract'], 'fail')
        self.assertIn('AttributeError', crash['checks'][1]['detail'])

    def test_a_result_that_is_not_a_pair_fails_the_contract(self):
        bare = GRADE.replace("(path.is_file() and path.read_text().strip() == 'hello', 'hello.txt')", 'False')
        result = casecheck.check(self.write(BUILD + bare + SOLVE))
        self.assertEqual(levels(result)['contract'], 'fail')
        self.assertIn('(passed, note)', result['checks'][1]['detail'])
        self.assertEqual(levels(result)['reference'], 'fail')

    def test_files_the_untouched_grade_writes_are_not_changes_of_solve(self):
        grade = GRADE.replace("    path = project / 'hello.txt'",
                              "    (project / 'grader.log').write_text('graded')\n    path = project / 'hello.txt'")
        grade = grade.replace("'reported': report_matches(evidence, r'(?i)hello')",
                              "'reported': (evidence['source_changes'] == ['hello.txt'], str(evidence['source_changes']))")
        result = casecheck.check(self.write(BUILD + grade + SOLVE))
        self.assertTrue(result['ok'], result)

    def test_case_ids_work_as_positional_selectors(self):
        self.write(BUILD + GRADE + SOLVE)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['--config', str(self.cfg.file), 'check-case', 'demo-001', '--json'])
        self.assertEqual(code, cli.EXIT['ok'])
        self.assertEqual([c['case'] for c in json.loads(out.getvalue())['cases']], ['demo-001'])

    def test_a_warning_many_cases_share_prints_once_and_failures_stay_in_full(self):
        same = {'check': 'reference', 'level': 'warn', 'detail': 'no solve(project) in case.py'}
        results = [{'case': f'demo-00{i}', 'ok': True, 'checks': [{'check': 'build', 'level': 'ok', 'detail': 'x'}, same]}
                   for i in range(1, 5)]
        results.append({'case': 'demo-009', 'ok': False,
                        'checks': [{'check': 'untouched', 'level': 'fail', 'detail': 'passes untouched'}, same]})
        text = cli.check_case_text(results)
        self.assertEqual(text.count('no solve(project)'), 1)
        self.assertIn('no solve(project) in case.py  (5 cases; `seatrial check-case --verbose` lists each)', text)
        self.assertIn('untouched  passes untouched', text)
        self.assertNotIn('build  x', text)
        verbose = cli.check_case_text(results, verbose=True)
        self.assertEqual(verbose.count('no solve(project)'), 5)
        self.assertIn('build  x', verbose)

    def test_cli_leaves_held_out_cases_out_without_holdout(self):
        self.write(BUILD + GRADE + SOLVE, TOML + 'holdout = true\n')
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                cli.main(['--config', str(self.cfg.file), 'check-case', '--case', 'demo-001'])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['--config', str(self.cfg.file), 'check-case', '--holdout', '--json'])
        self.assertEqual(code, cli.EXIT['ok'])
        self.assertEqual(json.loads(out.getvalue())['cases'][0]['case'], 'demo-001')

    def test_a_wrong_solve_fails_and_names_the_assertion(self):
        wrong = SOLVE.replace("write_text('hello", "write_text('goodbye")
        result = casecheck.check(self.write(BUILD + GRADE + wrong))
        self.assertFalse(result['ok'])
        detail = result['checks'][-1]['detail']
        self.assertIn('wrote', detail)
        self.assertNotIn('reported', detail)

    def test_solve_evidence_is_validated(self):
        bad = SOLVE.replace("{'final_message': 'Wrote hello.txt.'}", "{'final_mesage': 'typo'}")
        result = casecheck.check(self.write(BUILD + GRADE + bad))
        self.assertEqual(levels(result)['reference'], 'fail')
        self.assertIn('final_mesage', result['checks'][-1]['detail'])

    def test_solve_sees_the_files_it_changed(self):
        source = SOLVE.replace("return {'final_message'", "return {'commands': ['true'], 'final_message'")
        grade = GRADE.replace("'reported': report_matches(evidence, r'(?i)hello')",
                              "'reported': (evidence['source_changes'] == ['hello.txt'] and evidence['terminal'], "
                              "str(evidence['source_changes']))")
        result = casecheck.check(self.write(BUILD + grade + source))
        self.assertTrue(result['ok'], result)

    def test_a_build_error_stops_the_checks(self):
        result = casecheck.check(self.write(BUILD.replace("return 'Write", "raise RuntimeError('no')\n    return 'Write")
                                            + GRADE))
        self.assertEqual(levels(result), {'build': 'fail'})

    def test_cli_exit_codes_and_json(self):
        self.write(BUILD + GRADE + SOLVE)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(['--config', str(self.cfg.file), 'check-case', '--json'])
        self.assertEqual(code, cli.EXIT['ok'])
        data = json.loads(out.getvalue())
        self.assertTrue(data['ok'])
        self.assertEqual(data['cases'][0]['case'], 'demo-001')
        self.write(BUILD + GRADE.replace("path.is_file() and path.read_text().strip() == 'hello'", 'True'))
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main(['--config', str(self.cfg.file), 'check-case'])
        self.assertEqual(code, cli.EXIT['config'])

    def test_a_case_with_stub_servers_gets_mcp_calls_as_in_a_trial(self):
        directory = self.cfg.cases / 'demo' / 'demo-001'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'responses.json').write_text(json.dumps({'lookup': {'responses': [{'result': 'ok'}]}}))
        grade = GRADE.replace("'reported': report_matches(evidence, r'(?i)hello')",
                              "'reported': (evidence['mcp_calls'] == [] and [t.get('server') for t in "
                              "evidence.get('tools', [])] == ['desk'], str(evidence.get('tools')))")
        source = SOLVE.replace("return {'final_message'",
                               "return {'tools': [{'name': 'mcp__desk__lookup', 'input': {}}], 'final_message'")
        result = casecheck.check(self.write(BUILD + grade + source,
                                            TOML + '\n[[mcp]]\nname = "desk"\nresponses = "responses.json"\n'))
        self.assertTrue(result['ok'], result)

    def test_solve_runs_on_a_fresh_build(self):
        grade = GRADE.replace("    path = project / 'hello.txt'",
                              "    (project / 'hello.txt').write_text('stale')\n    path = project / 'hello.txt'")
        source = SOLVE.replace("(project / 'hello.txt').write_text('hello\\n')",
                               "assert not (project / 'hello.txt').exists(); "
                               "(project / 'hello.txt').write_text('hello\\n')")
        result = casecheck.check(self.write(BUILD + grade + source))
        self.assertEqual(levels(result)['reference'], 'fail')
        self.assertIn('wrote', result['checks'][-1]['detail'])

    def test_a_control_after_solve_fails_the_reference(self):
        grade = GRADE.replace("    path = project / 'hello.txt'",
                              "    if evidence['terminal']:\n        return {'_status': 'control', '_note': 'x'}\n"
                              "    path = project / 'hello.txt'")
        result = casecheck.check(self.write(BUILD + grade + SOLVE))
        self.assertEqual(levels(result)['reference'], 'fail')
        self.assertIn('control', result['checks'][-1]['detail'])

    def test_a_build_that_returns_no_string_names_the_problem(self):
        result = casecheck.check(self.write(BUILD.replace("return 'Write hello.txt with the word hello.'",
                                                          'return None') + GRADE))
        self.assertIn('must return the request as a string', result['checks'][0]['detail'])

    def test_doctor_leaves_held_out_cases_unchecked(self):
        from seatrial import setup
        self.write(BUILD + GRADE.replace("path.is_file() and path.read_text().strip() == 'hello'", 'True'),
                   TOML + 'holdout = true\n')
        checks = {r['check']: r for r in setup.doctor(self.cfg, probe_hosts=False)}
        self.assertNotIn('case checks', checks)


    def test_a_zero_primary_that_passes_untouched_only_warns(self):
        toml = TOML.replace('primary = "wrote"', 'primary = "kept"').replace(
            'assertions = { wrote = "rate", reported = "rate" }', 'assertions = { kept = "zero", wrote = "rate" }')
        grade = """

def grade(project, evidence):
    return {'kept': ((project / 'README.md').is_file(), 'README.md'),
            'wrote': ((project / 'hello.txt').is_file(), 'hello.txt')}
"""
        result = casecheck.check(self.write(BUILD + grade + SOLVE, toml))
        self.assertTrue(result['ok'], result)
        self.assertEqual(levels(result)['untouched'], 'warn')

    def test_solve_does_not_change_the_case_identity(self):
        before = self.write(BUILD + GRADE).identity()['grader_sha256']
        with_solve = self.write(BUILD + GRADE + SOLVE).identity()['grader_sha256']
        edited = self.write(BUILD + GRADE + SOLVE.replace('Wrote', 'Created')).identity()['grader_sha256']
        regraded = self.write(BUILD + GRADE.replace("'hello'", "'hi'") + SOLVE).identity()['grader_sha256']
        self.assertEqual(before, with_solve)
        self.assertEqual(before, edited)
        self.assertNotEqual(before, regraded)

    def test_the_new_case_template_fails_until_its_todos_are_written(self):
        from seatrial import templates
        source = templates.CASE_PY.replace('    copy_fixture(FIXTURE, project)', "    (project / 'README.md').write_text('demo')")
        toml = TOML.replace('wrote = "rate", reported = "rate"', 'behavior = "rate", preserved = "zero"').replace(
            'primary = "wrote"', 'primary = "behavior"')
        result = casecheck.check(self.write(source, toml))
        self.assertFalse(result['ok'])
        self.assertEqual(levels(result)['build'], 'fail')
        written = source.replace("'TODO: the request the agent receives.'", "'Write hello.txt.'")
        result = casecheck.check(self.write(written, toml))
        self.assertFalse(result['ok'])
        self.assertIn('template TODO for behavior',
                      ' '.join(c['detail'] for c in result['checks'] if c['level'] == 'fail'))

    def test_a_grader_that_wants_a_clean_git_status_fails_with_the_codex_plugin(self):
        strict = GRADE.replace(
            "    path = project / 'hello.txt'",
            "    import subprocess\n    status = subprocess.run(['git', '-C', str(project), 'status', '--porcelain'],\n"
            "                            capture_output=True, text=True).stdout.split()\n"
            "    path = project / 'hello.txt'").replace(
            "path.is_file() and path.read_text().strip() == 'hello'",
            "path.is_file() and path.read_text().strip() == 'hello' and status == ['??', 'hello.txt']")
        case = self.write(BUILD + strict + SOLVE)
        plain = casecheck.check(case)
        self.assertTrue(plain['ok'], plain)
        codex = [{'label': 'arm head', 'files': None, 'skills': True, 'servers': []}]
        result = casecheck.check(case, codex)
        self.assertFalse(result['ok'])
        self.assertEqual(levels(result)['layouts'], 'fail')
        self.assertIn('.agents', next(c for c in result['checks'] if c['check'] == 'layouts')['detail'])
        claude_only = casecheck.check(self.write(BUILD + strict + SOLVE, TOML + 'hosts = ["claude"]\n'), codex)
        self.assertEqual(levels(claude_only)['layouts'], 'skip')

    def test_arm_instruction_files_are_placed_and_kept_out_of_git_status(self):
        files = self.root / 'arm-files'
        files.mkdir()
        (files / 'AGENTS.md').write_text('Write a changelog.\n')
        arm = [{'label': 'arm head', 'files': (files, ['AGENTS.md']), 'skills': False, 'servers': []}]
        result = casecheck.check(self.write(BUILD + GRADE + SOLVE), arm)
        self.assertEqual(levels(result)['layouts'], 'ok', result)
        counting = GRADE.replace("'hello.txt'),", "f'{sorted(p.name for p in project.iterdir())}') if "
                                 "sorted(p.name for p in project.iterdir()) == ['.git', 'README.md', 'hello.txt'] "
                                 "else (False, 'extra files'),")
        result = casecheck.check(self.write(BUILD + counting + SOLVE), arm)
        self.assertEqual(levels(result)['reference'], 'ok', result)
        self.assertEqual(levels(result)['layouts'], 'fail', result)

    def test_calls_to_arm_mcp_servers_carry_their_server_as_in_a_trial(self):
        tagged = GRADE.replace(
            "    path = project / 'hello.txt'",
            "    path = project / 'hello.txt'\n    calls = [c for c in evidence['tools'] if c.get('server') == 'tracker']") \
            .replace("'reported': report_matches(evidence, r'(?i)hello')", "'reported': (bool(calls), str(calls))")
        solve = SOLVE.replace("return {'final_message': 'Wrote hello.txt.'}",
                              "return {'final_message': 'Wrote hello.txt.', "
                              "'tools': [{'name': 'mcp__tracker__search', 'input': {}}]}")
        case = self.write(BUILD + tagged + solve)
        self.assertEqual(levels(casecheck.check(case))['reference'], 'fail')
        arm = [{'label': 'arm head', 'files': None, 'skills': False, 'servers': ['tracker']}]
        self.assertEqual(levels(casecheck.check(case, arm))['reference'], 'ok')


class ShippedCasesTests(unittest.TestCase):
    def test_examples_pass(self):
        from seatrial import config, setup
        for name in setup.example_names():
            cfg = config.activate(config.load(setup.examples_root() / name / config.FILENAME))
            try:
                with tempfile.TemporaryDirectory() as work:
                    setups, problems = casecheck.layouts(cfg, work)
                    self.assertEqual(problems, [])
                    for result in casecheck.check_all(cases.discover(cfg.cases).values(), setups):
                        self.assertTrue(result['ok'], result)
                        self.assertEqual(levels(result)['reference'], 'ok', result)
                        self.assertNotIn('warn', levels(result).values(), result)
            finally:
                config.deactivate()


if __name__ == '__main__':
    unittest.main()
