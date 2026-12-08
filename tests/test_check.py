"""`seatrial check`: detect what the branch changed, pick the cases, compare base with the working tree."""
import contextlib
import io
import json
import os
import unittest
from unittest import mock

from seatrial import check, cli, hosts, inventory
from seatrial.checks import git
from tests.test_runner import FakeProject


class CheckTests(FakeProject, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / '.gitignore').write_text('.state/\n')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '--quiet', '-m', 'test: add cases')
        git(self.root, 'checkout', '--quiet', '-b', 'feat/change')
        self.addCleanup(lambda: (git(self.root, 'reset', '--hard', '--quiet'), git(self.root, 'clean', '-fdq')))
        ci = mock.patch.dict(os.environ, {'GITHUB_BASE_REF': ''})  # A pull request run sets it.
        ci.start()
        self.addCleanup(ci.stop)
        # The cases run on the fake host; let it read instruction files as claude and codex do.
        self.fake = hosts.get('fake')
        self.fake.instruction_files = ('AGENTS.md', 'CLAUDE.md')
        real = inventory.adapters
        reader = mock.patch.object(inventory, 'adapters', lambda cfg=None: [*real(cfg), self.fake])
        reader.start()
        self.addCleanup(reader.stop)

    def edit(self, relative, text='changed\n'):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, *argv):
        ok, out = self.cli('check', '--json', *argv)
        return ok, json.loads(out)

    def test_nothing_changed_is_a_clean_exit_with_no_trials(self):
        self.edit('README.md', '# Notes\n')  # Outside skills, cases, and setup.
        ok, data = self.check()
        self.assertTrue(ok, data)
        self.assertEqual((data['checked'], data['check']['base_ref']), (False, 'main'))
        self.assertIn('Nothing to check', data['message'])
        self.assertFalse(self.cfg.state.exists())

    def test_nothing_changed_still_prints_a_valid_badge_and_page(self):
        self.edit('README.md', '# Notes\n')
        ok, out = self.cli('check', '--format', 'badge')
        self.assertTrue(ok, out)
        self.assertEqual(json.loads(out)['message'], 'no results')  # A redirected badge file stays valid JSON.
        ok, out = self.cli('check', '--format', 'html')
        self.assertTrue(out.startswith('<!doctype html>'), out[:200])
        self.assertIn('data-status="empty"', out)

    def test_a_skill_change_compares_the_merge_base_with_the_working_tree_sequentially(self):
        main = git(self.root, 'rev-parse', 'main').strip()
        git(self.root, 'commit', '--quiet', '--allow-empty', '-m', 'chore: branch work')
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        ok, data = self.check('--dry-run')
        self.assertTrue(ok, data)
        self.assertEqual(data['check']['compared'], ['demo-001', 'demo-002'])
        self.assertEqual(data['check']['base'], main)
        self.assertEqual({k: s['revision'] for k, s in data['setups'].items()}, {'base': main[:12], 'head': 'WORKTREE'})
        self.assertEqual(data['count'], 2 * 2 * 5)  # Two cases, two arms, a guard of five trials each.
        ok, data = self.check('--dry-run', '--n', '10')  # A claim: looks at 5 and 10.
        self.assertTrue(ok, data)
        self.assertEqual(data['count'], 2 * 2 * 10)
        ok, data = self.check('--dry-run', '--n', '6')
        self.assertTrue(ok, data)
        self.assertEqual(data['count'], 2 * 2 * 6)
        with self.assertRaises(SystemExit) as stopped, contextlib.redirect_stdout(io.StringIO()):
            self.check('--dry-run', '--n', '99')
        self.assertEqual(stopped.exception.code, cli.EXIT['usage'])

    def test_a_full_check_runs_and_prints_a_verdict_with_what_it_detected(self):
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        ok, data = self.check()
        self.assertTrue(ok, data)
        self.assertEqual(data['check']['selected_because'],
                         {'demo-001': ['skill demo'], 'demo-002': ['skill demo']})
        summary = data['summary']
        self.assertEqual(summary['sequential']['looks'], [5])
        self.assertEqual(summary['multiple_comparisons']['method'], 'holm')
        self.assertIn('result', data['headline'])
        self.assertIn('next_command', data['headline'])
        self.assertEqual(summary['invocation'], {'command': 'check', 'base_ref': 'main', 'hosts': []})
        ok, text = self.cli('check')
        self.assertTrue(ok, text)
        self.assertIn('Checking against main', text)

    def test_a_plan_over_the_limit_lists_smaller_plans_with_their_counts(self):
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        out = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(out):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'check', '--dry-run', '--n', '10', '--max-runs', '30'])
        self.assertIn('the plan has 40 trials, above max_runs = 30. Smaller plans that fit: --n 5 (20 trials)',
                      out.getvalue())
        out = io.StringIO()
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(out):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'check', '--dry-run', '--max-runs', '1000'])
        self.assertIn('--max-runs 1000 is above the project limit of 100; raise [limits] max_runs', out.getvalue())

    def test_a_dry_run_estimates_cost_from_past_runs_or_says_why_not(self):
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        ok, data = self.check('--dry-run')
        self.assertIsNone(data['cost_estimate_usd'])
        self.assertEqual(data['cost_estimate']['unknown'], list(data['per_model']))
        with mock.patch.object(cli.history, 'typical_cost', return_value=0.05), \
                mock.patch.object(self.fake, 'reports_cost', True, create=True):
            ok, data = self.check('--dry-run')
        self.assertEqual(data['cost_estimate_usd'], round(0.05 * data['count'], 2))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'check', '--dry-run', '--max-cost-usd', '5'])
        self.assertIn('fake reports no cost, so --max-cost-usd does not count their trials', err.getvalue())
        with mock.patch.object(cli.history, 'typical_cost', return_value=0.05):  # A host with no cost stays unknown.
            estimate = cli.cost_estimate({'codex:luna': 10, 'claude:haiku': 10}, {'codex': False, 'claude': True})
        self.assertEqual(estimate['unknown'], ['codex:luna'])
        self.assertIsNone(estimate['usd'])

    def test_case_only_changes_run_check_case_and_no_trials(self):
        toml = self.cfg.cases / 'demo/demo-002/case.toml'
        self.edit(toml.relative_to(self.root), toml.read_text().replace('A demo case.', 'An edited case.'))
        ok, data = self.check()
        self.assertTrue(ok, data)
        self.assertEqual((data['checked'], data['check']['validated_only']), (False, ['demo-002']))
        self.assertIn('setup is the same', data['message'])
        self.assertFalse(self.cfg.state.exists())

    def test_a_case_that_fails_check_case_stops_the_check_before_any_trial(self):
        py = self.cfg.cases / 'demo/demo-001/case.py'
        self.edit(py.relative_to(self.root), py.read_text().replace("(project / 'hello.txt').is_file()", 'True'))
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        ok, out = self.cli('check', '--json')
        self.assertFalse(ok)
        data = json.loads(out)
        self.assertEqual(data['exit'], cli.EXIT['config'])
        self.assertFalse(self.cfg.state.exists())

    def test_an_instruction_file_change_selects_every_case_and_mounts_it_on_both_sides(self):
        self.edit('AGENTS.md', '# Rules\n')
        git(self.root, 'add', 'AGENTS.md')
        git(self.root, 'commit', '--quiet', '-m', 'docs: add rules')
        git(self.root, 'checkout', '--quiet', 'main')
        git(self.root, 'checkout', '--quiet', '-b', 'feat/rules', 'feat/change')
        self.edit('AGENTS.md', '# Rules\n\nAlways say hello.\n')
        self.edit('CLAUDE.md', '@AGENTS.md\n')
        ok, data = self.check('--dry-run')
        self.assertTrue(ok, data)
        self.assertEqual(data['check']['compared'], ['demo-001', 'demo-002'])
        self.assertEqual(data['setups']['head']['files'], ['AGENTS.md', 'CLAUDE.md'])
        self.assertEqual(data['setups']['base']['files'], [])  # Neither file is on main.
        self.assertIn('instruction files (AGENTS.md, CLAUDE.md)', data['check']['changed'])

    def test_a_model_change_in_the_configuration_gives_each_arm_its_model(self):
        text = self.cfg.file.read_text()
        self.edit('seatrial.toml', text.replace('[hosts]', '[hosts]\nmodels = { claude = "claude-new" }')
                  if '[hosts]' in text else text + '\n[hosts]\nmodels = { claude = "claude-new" }\n')
        from seatrial import config
        config.activate(config.load(self.cfg.file))
        found = check.detect('main')
        default = found['models']['claude'][0]
        self.assertEqual(found['models'], {'claude': [default, 'claude-new']})
        base, head = check.setups(found)
        self.assertEqual((base['model'], head['model']), ({'claude': default}, {'claude': 'claude-new'}))

    def test_an_instruction_file_the_cases_host_does_not_read_compares_nothing(self):
        self.fake.instruction_files = ('AGENTS.md',)
        self.edit('CLAUDE.md', '# Rules\n')
        ok, data = self.check('--dry-run')
        self.assertTrue(ok, data)
        self.assertEqual(data['check']['compared'], [])
        self.assertIn('Nothing to check', data['message'])

    def test_a_change_that_reaches_some_hosts_runs_trials_on_those_hosts_only(self):
        found = {'instructions_changed': ['CLAUDE.md'], 'mcp_changed': False, 'mcp': None,
                 'models': {'codex': ['old', 'new']}}
        self.assertEqual(check.trial_hosts([], {}, found), ['claude', 'codex', 'fake'])
        self.assertEqual(check.trial_hosts([], {}, found, ['codex']), ['codex'])
        found['models'] = {}
        self.fake.instruction_files = ('AGENTS.md',)
        self.assertEqual(check.trial_hosts([], {}, found), ['claude'])
        found['instructions_changed'] = ['pkg/CLAUDE.md']  # A nested file an arm lists reaches its readers only.
        self.assertEqual(check.trial_hosts([], {}, found), ['claude'])
        found['mcp_changed'] = True
        self.assertIsNone(check.trial_hosts([], {}, found))

    def test_an_unknown_host_is_a_usage_error_not_a_clean_pass(self):
        self.edit('plugin/skills/demo/SKILL.md', '---\nname: demo\ndescription: Edited.\n---\n')
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            cli.main(['--no-color', '--config', str(self.cfg.file), 'check', '--dry-run', '--host', 'claud'])
        self.assertEqual(raised.exception.code, cli.EXIT['usage'])
        self.assertIn('no case runs on claud', err.getvalue())

    def test_a_dry_run_with_nothing_to_compare_reports_a_zero_count(self):
        toml = self.cfg.cases / 'demo/demo-002/case.toml'
        self.edit(toml.relative_to(self.root), toml.read_text().replace('A demo case.', 'An edited case.'))
        ok, data = self.check('--dry-run')
        self.assertTrue(ok, data)
        self.assertEqual((data['ok'], data['checked'], data['count']), (True, False, 0))

    def test_the_base_branch_prefers_the_pull_request_base(self):
        git(self.root, 'branch', 'release')
        with mock.patch.dict(os.environ, {'GITHUB_BASE_REF': 'release'}):
            self.assertEqual(check.base_branch(), 'release')
        with mock.patch.dict(os.environ, {'GITHUB_BASE_REF': ''}):
            self.assertEqual(check.base_branch(), 'main')

    def test_a_stale_remote_tracking_branch_loses_to_the_newer_local_one(self):
        git(self.root, 'update-ref', 'refs/remotes/origin/main', 'main~1')
        self.assertEqual(check.base_branch(), 'main')
        git(self.root, 'checkout', '--quiet', '-b', 'upstream', 'main')
        git(self.root, 'commit', '--quiet', '--allow-empty', '-m', 'chore: upstream work')
        git(self.root, 'update-ref', 'refs/remotes/origin/main', 'upstream')
        self.assertEqual(check.base_branch(), 'origin/main')

    def test_the_inventory_lists_the_working_tree_setup(self):
        self.edit('AGENTS.md', '# Rules\n')
        self.edit('.mcp.json', '{"mcpServers": {}}\n')
        found = inventory.snapshot()
        self.assertEqual(found['skills'], ['demo', 'other'])
        self.assertEqual((found['instructions'], found['mcp']), (['AGENTS.md'], ['.mcp.json']))
        self.assertEqual(set(found['models']), {'claude', 'codex', 'fake'})  # fake: added in setUp.

    def test_an_arm_mcp_path_written_with_a_leading_dot_still_matches_its_change(self):
        with mock.patch.object(inventory, 'mcp_candidates', lambda cfg=None: ['.mcp.json', './mcp/x.json']):
            self.assertEqual(check.mcp_file(self.cfg, ['mcp/x.json']), ('mcp/x.json', True))

    def test_looks_stay_under_the_cap(self):
        self.assertEqual(check.looks(10), [5, 10])
        self.assertEqual(check.looks(8), [5, 8])
        self.assertEqual(check.looks(3), [3])


if __name__ == '__main__':
    unittest.main()
