"""`seatrial status`: the journey state and the next command, with no model calls."""
import json
import os
import shlex
import unittest
from unittest import mock

from seatrial import __version__, cli, config, history, status
from seatrial.checks import git
from tests.test_runner import FakeProject


class StatusTests(FakeProject, unittest.TestCase):
    def setUp(self):
        super().setUp()
        (self.root / '.gitignore').write_text('.state/\n')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '--quiet', '-m', 'test: add cases')
        ci = mock.patch.dict(os.environ, {'GITHUB_BASE_REF': ''})
        ci.start()
        self.addCleanup(ci.stop)

    def status(self):
        ok, out = self.cli('status', '--json')
        data = json.loads(out)
        if data.get('next_command'):  # Every command status offers must parse.
            cli.build_parser().parse_args(shlex.split(data['next_command'])[1:])
        return ok, data

    def baseline_arms(self):
        with self.cfg.file.open('a') as handle:
            handle.write('\n[arms.no-setup]\nrevision = "NONE"\n\n[arms.current]\nrevision = "HEAD"\n')
        git(self.root, 'commit', '--quiet', '-am', 'test: add the baseline arms')

    def graded(self, commit, version=__version__):
        history.append([{'schema': history.SCHEMA, 'date': '2026-12-01T00:00:00+00:00', 'root': str(self.cfg.root),
                         'run_dir': 'r1', 'case_id': 'demo-001', 'host': 'fake', 'arm': 'current',
                         'arm_name': 'current', 'revision': {'name': 'HEAD', 'sha': commit}, 'label': 'a/b',
                         'valid': 5, 'primary_passes': 4, 'all_pass': 4, 'seatrial_version': version}])

    def test_without_a_configuration_the_next_step_is_init(self):
        with mock.patch.object(config, 'active', return_value=None), mock.patch.object(config, 'find', return_value=None):
            found = status.read()
        self.assertEqual((found['state'], found['next_command']), ('no_config', 'seatrial init --json'))

    def test_a_project_with_only_the_smoke_case_needs_cases(self):
        with mock.patch.object(status.case_index, 'discover', return_value={}):
            found = status.read(self.cfg)
        self.assertEqual(found['state'], 'no_cases')
        self.assertIn('--from-commit', found['next_command'])

    def test_only_the_case_init_writes_counts_as_the_smoke_case(self):
        from types import SimpleNamespace
        found = {'agent-smoke-001': SimpleNamespace(skill='agent', holdout=False),
                 'deploy-smoke-001': SimpleNamespace(skill='deploy', holdout=False)}
        self.assertEqual(status._own_cases(found), ['deploy-smoke-001'])

    def test_a_configuration_that_cannot_be_read_is_reported_as_json(self):
        self.cfg.file.write_text('[[not toml\n')
        config.deactivate()
        ok, out = self.cli('status', '--json')
        data = json.loads(out)
        self.assertFalse(ok)
        self.assertEqual((data['ok'], data['state'], data['next_command']), (False, None, 'seatrial doctor --json'))
        self.assertIn('seatrial.toml cannot be read', data['error'])

    def test_without_arms_or_a_graded_run_the_next_step_adds_the_arms(self):
        ok, data = self.status()
        self.assertTrue(ok, data)
        self.assertEqual((data['state'], data['next_command']), ('no_baseline', 'seatrial init --arms --json'))
        self.assertEqual(data['cases'], ['demo-001', 'demo-002'])
        self.assertEqual(data['change']['base_ref'], 'main')

    def test_a_setup_against_none_counts_as_the_baseline_without_arms(self):
        sha = git(self.root, 'rev-parse', 'HEAD')
        row = {'schema': history.SCHEMA, 'date': '2026-12-01T00:00:00+00:00', 'root': str(self.cfg.root),
               'run_dir': 'r2', 'case_id': 'demo-001', 'host': 'fake', 'label': None, 'seatrial_version': __version__,
               'valid': 5, 'primary_passes': 4, 'all_pass': 4}
        history.append([row | {'arm': 'base', 'revision': {'name': 'NONE'}},
                        row | {'arm': 'head', 'revision': {'name': 'WORKTREE', 'sha': sha}}])
        ok, data = self.status()
        self.assertEqual((data['state'], data['next_command']), ('up_to_date', None))
        self.assertEqual(data['baseline']['run_dir'], 'r2')

    def test_with_one_baseline_arm_status_names_the_missing_arm(self):
        with self.cfg.file.open('a') as handle:
            handle.write('\n[arms.current]\nrevision = "HEAD"\n')
        git(self.root, 'commit', '--quiet', '-am', 'test: add one arm')
        ok, data = self.status()
        self.assertEqual((data['state'], data['next_command']), ('no_baseline', None))
        self.assertIn('no-setup', data['next'])

    def test_with_the_arms_a_compare_against_none_is_not_the_baseline(self):
        self.baseline_arms()
        sha = git(self.root, 'rev-parse', 'HEAD')
        row = {'schema': history.SCHEMA, 'date': '2026-12-01T00:00:00+00:00', 'root': str(self.cfg.root),
               'run_dir': 'r3', 'case_id': 'demo-001', 'host': 'fake', 'label': None, 'seatrial_version': __version__,
               'valid': 5, 'primary_passes': 4, 'all_pass': 4}
        history.append([row | {'arm': 'base', 'revision': {'name': 'NONE'}},
                        row | {'arm': 'head', 'revision': {'name': 'WORKTREE', 'sha': sha}}])
        ok, data = self.status()
        self.assertEqual(data['state'], 'no_baseline')
        self.assertIsNone(data['baseline'])

    def test_init_arms_refuses_the_flags_it_does_not_take(self):
        before = self.cfg.file.read_text()
        for flags in (['--example', 'demo'], ['--host', 'fake'], ['--no-baseline']):
            with self.assertRaises(SystemExit):
                self.cli('init', '--arms', *flags)
        self.assertEqual(self.cfg.file.read_text(), before)

    def test_a_baseline_from_another_seatrial_version_is_stale(self):
        self.baseline_arms()
        self.graded(git(self.root, 'rev-parse', 'HEAD'), version=None)
        ok, data = self.status()
        self.assertEqual(data['state'], 'stale_baseline')
        self.assertEqual(data['baseline_changes'], [f'seatrial a version before 0.7.2 -> {__version__}'])
        self.assertTrue(data['next_command'].startswith('seatrial compare --base no-setup --head current'))

    def test_init_arms_adds_the_baseline_arms_and_keeps_the_file(self):
        before = self.cfg.file.read_text()
        ok, out = self.cli('init', '--arms', '--json')
        self.assertTrue(ok, out)
        data = json.loads(out)
        text = self.cfg.file.read_text()
        self.assertTrue(text.startswith(before))
        self.assertIn('[arms.no-setup]', text)
        self.assertIn('[arms.current]', text)
        self.assertTrue(data['baseline_command'].startswith('seatrial compare --base no-setup --head current'))
        self.assertTrue(data['baseline_command'].endswith('--dry-run'))
        config.deactivate()
        ok, out = self.cli('init', '--arms', '--json')
        self.assertFalse(ok)
        self.assertIn('already has arm', out)

    def test_a_skill_change_on_a_branch_is_a_change_to_check(self):
        git(self.root, 'checkout', '--quiet', '-b', 'feat/change')
        (self.root / 'plugin/skills/demo/SKILL.md').write_text('---\nname: demo\ndescription: Edited.\n---\n')
        ok, data = self.status()
        self.assertEqual(data['state'], 'change_to_check')
        self.assertEqual(data['next_command'], 'seatrial check --base main --dry-run --json')
        self.assertEqual(data['change']['cases'], ['demo-001', 'demo-002'])
        self.assertEqual(data['change']['changed'], ['skill demo'])

    def test_baseline_arms_without_a_graded_run_need_the_baseline(self):
        self.baseline_arms()
        ok, data = self.status()
        self.assertEqual(data['state'], 'no_baseline')
        self.assertTrue(data['next_command'].startswith('seatrial compare --base no-setup --head current'))
        self.assertTrue(data['next_command'].endswith('--dry-run'))

    def test_a_setup_change_after_the_baseline_makes_it_stale(self):
        self.baseline_arms()
        self.graded(git(self.root, 'rev-parse', 'HEAD'))
        self.assertEqual(self.status()[1]['state'], 'up_to_date')
        (self.root / 'plugin/skills/demo/SKILL.md').write_text('---\nname: demo\ndescription: Edited.\n---\n')
        git(self.root, 'commit', '--quiet', '-am', 'feat: edit the skill')
        ok, data = self.status()
        self.assertEqual(data['state'], 'stale_baseline')
        self.assertEqual(data['baseline_changes'], ['skill demo'])
        self.assertEqual(data['baseline']['run_dir'], 'r1')


if __name__ == '__main__':
    unittest.main()
