"""Runner and CLI end to end with a fake host; no native model calls."""
import contextlib
import io
import json
from pathlib import Path
import os
import random
import subprocess
import sys
import concurrent.futures
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from seatrial import cases, cli, hosts, report, runner, stats
from seatrial.checks import commit_all, init_repo
from seatrial.ports import HostAdapter, git_environment, new_evidence
from seatrial.workspace import manifest
from tests.support import ProjectCase
from tests.test_cases import GOOD_TOML, write_case

# The fake agent writes one file and a trace. 'fail' in the prompt skips the file.
AGENT = '''import json, pathlib, sys
prompt = sys.argv[-1]
if 'fail' not in prompt:
    pathlib.Path('hello.txt').write_text('hello\\n')
json.dump({'final': 'done', 'commands': ['echo hello']}, open(sys.argv[1], 'w'))
'''
CASE_PY = '''from seatrial.checks import commit_all, init_repo, preserved


def build(project):
    init_repo(project)
    (project / 'README.md').write_text('demo\\n')
    commit_all(project, 'Initial project')
    return 'Write hello.txt.' if CASE.id == 'demo-001' else 'Write hello.txt and report.'


def grade(project, evidence):
    return {'behavior': ((project / 'hello.txt').is_file(), 'hello.txt'),
            'preserved': preserved(evidence, allow=['hello.txt'])}
'''

# A negative case: the request is off-topic, so the skill must stay unloaded.
NEGATIVE_PY = '''from seatrial.checks import skill_triggered


def build(project):
    project.mkdir(parents=True, exist_ok=True)
    return 'List the files.'


def grade(project, evidence):
    triggered, note = skill_triggered(evidence, CASE.skill)
    return {'quiet': (not triggered, note)}
'''


class Fake(HostAdapter):
    name = 'fake'
    default_model = 'fake-model'
    supports_no_plugin = True

    def version(self):
        return 'fake 1.0'

    def invocation(self, skill):
        return f'/{skill}'

    def prepare(self, trial):
        return trial.plugin

    def command(self, trial):
        return [sys.executable, '-c', AGENT, str(trial.trace), trial.prompt]

    def collect(self, trial):
        evidence = new_evidence()
        if trial.trace.exists():
            data = json.loads(trial.trace.read_text())
            evidence.update(final_message=data['final'], commands=data['commands'], terminal=True,
                            tool_errors=int(not (trial.project / 'hello.txt').exists()))
        return evidence


def concrete_paths(path):
    """A documented summary path with its placeholders filled in for the fake runs below."""
    path = path.replace('<id>', 'demo-001').replace('<host>', 'fake').replace('<arm>', 'head').replace('<skill>', 'demo')
    return [path.replace('<metric>', name) for name in report.EFFICIENCY] if '<metric>' in path else [path]


class FakeProject(ProjectCase):
    """A project with two fake-host cases, and the CLI run inside it."""

    def setUp(self):
        super().setUp()
        root = self.cfg.cases
        write_case(root, py=CASE_PY)
        write_case(root, GOOD_TOML.replace('demo-001', 'demo-002'), CASE_PY, name='demo-002')
        for directory in root.glob('demo/*'):
            toml = directory / 'case.toml'
            toml.write_text(toml.read_text() + 'hosts = ["fake"]\n')
        fake = Fake()
        patch = mock.patch.object(hosts, 'get', lambda name: fake if name == 'fake' else hosts.available()[name])
        patch.start()
        self.addCleanup(patch.stop)

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(['--no-color', '--config', str(self.cfg.file), *argv])
        return code == 0, out.getvalue()


class RunnerTests(FakeProject, unittest.TestCase):
    def assert_documented_types(self, summary, case_ids):
        """Fail when a documented effect or efficiency field is renamed or changes type."""
        for case_id in case_ids:
            result = summary['cases'][case_id]['hosts']['fake']
            decision = result['decision']
            self.assertIn(decision['cost'], (None, 'cheaper', 'costlier'))
            for entry in [decision['effect_primary'], *decision['effect'].values()]:
                self.assertEqual(set(entry), {'estimate', 'ci', 'level', 'metric'})
                self.assertIsInstance(entry['estimate'], float)
                self.assertTrue(len(entry['ci']) == 2 and all(isinstance(v, float) for v in entry['ci']))
                self.assertEqual((entry['level'], entry['metric']), (0.95, 'rate_difference'))
            self.assertEqual(decision['effect_primary'], decision['effect'][summary['cases'][case_id]['primary']])
            self.assertEqual(set(result['efficiency']), set(report.EFFICIENCY))
            for value in result['efficiency'].values():
                self.assertEqual(set(value), {'base_median', 'head_median', 'shift', 'p_value'})
                self.assertIn(value.pop('shift'), ('higher', 'lower', 'none', None))
                self.assertTrue(all(v is None or isinstance(v, (int, float)) for v in value.values()))
            for arm in result['arms'].values():
                for name in report.EFFICIENCY:
                    self.assertIsInstance(arm[f'{name}_values'], list)


    def test_dry_run_prints_the_interleaved_plan(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--case', 'demo-001', '--n', '2', '--dry-run')
        self.assertTrue(ok)
        arms = [line.split()[2].split('=')[0] for line in out.splitlines() if line.startswith('demo-001')]
        self.assertEqual(arms, ['base', 'head', 'head', 'base'])
        self.assertIn('4 trials; no native calls made', out)
        self.assertFalse(self.cfg.state.exists())

    def test_caps_and_selectors_are_enforced(self):
        for argv in (['--n', '11'], ['--n', '0'], ['--max-runs', '0'], ['--timeout', '601'], ['--jobs', '5'], ['--max-minutes', '91'],
                     ['--n', '3', '--max-runs', '5'], ['--case', 'missing-001'], ['--host', 'missing-host'],
                     ['--model', 'other=model']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--dry-run', *argv)
        ok, out = self.cli('compare', '--base', 'HEAD', '--head', 'HEAD', '--skill', 'demo', '--dry-run')
        self.assertTrue(ok, out)  # An A/A run compares a revision with itself.

    def test_identical_arms_label_the_run_a_a_and_report_each_difference(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--head', 'HEAD', '--skill', 'demo', '--host', 'fake',
                           '--n', '3', '--json')
        self.assertTrue(ok, out)
        summary = json.loads(out)['summary']
        self.assertEqual(summary['label'], 'a/a')
        self.assertEqual(summary['revisions']['base']['files'], summary['revisions']['head']['files'])
        self.assertEqual(summary['aa'], {'comparisons': 2, 'noisy': [], 'max_difference': 0.0})
        for case_id in ('demo-001', 'demo-002'):
            self.assertEqual(summary['cases'][case_id]['hosts']['fake']['noise'],
                             {'difference': 0.0, 'max_difference': 0.0, 'max_assertion': 'behavior',
                              'verdict': 'non-inferior', 'noisy': False})
        ok, out = self.cli('report', json.loads(self.cli('runs', '--json')[1])[0]['path'], '--format', 'markdown')
        self.assertIn('A/A run: both arms ran the same skills, so every difference is noise; 0 of 2 comparisons '
                      'noisy; largest primary difference 0 points.', out)
        # The badge and the page render from the same saved run, and the page names no local path.
        run = json.loads(self.cli('runs', '--json')[1])[0]['path']
        ok, out = self.cli('report', run, '--format', 'badge')
        self.assertEqual(json.loads(out)['message'], 'A/A stable')
        ok, out = self.cli('report', run, '--format', 'badge', '--json')  # The format asked for wins over --json.
        self.assertEqual(json.loads(out)['message'], 'A/A stable')
        ok, out = self.cli('report', run, '--format', 'html', '--json')
        self.assertTrue(out.lstrip().startswith('<!'), out[:80])
        ok, out = self.cli('report', run, '--format', 'html')
        self.assertTrue(ok, out)
        self.assertIn('data-status="stable"', out)
        self.assertNotIn(str(self.root), out)

    def test_seeded_random_outcomes_mark_a_noisy_case_and_report_lists_it_first(self):
        class Coin(Fake):  # Each trial fails with probability 0.5, seeded per arm, case, and trial.
            counts = {}

            def command(self, trial):
                key = (trial.plugin.name, trial.prompt)
                count = self.counts[key] = self.counts.get(key, -1) + 1
                coin = random.Random(f'106:{trial.plugin.name}:{trial.prompt}:{count}').random()
                prompt = 'fail ' + trial.prompt if coin < 0.5 else trial.prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        with mock.patch.object(hosts, 'get', lambda name: Coin()):
            ok, out = self.cli('compare', '--base', 'HEAD', '--head', 'HEAD', '--skill', 'demo', '--host', 'fake',
                               '--n', '10', '--json')
        self.assertTrue(ok, out)
        document = json.loads(out)
        summary = document['summary']
        noise = summary['cases']['demo-002']['hosts']['fake']['noise']
        self.assertEqual((noise['verdict'], noise['noisy'], noise['difference']), ('improved', True, 0.6))
        self.assertFalse(summary['cases']['demo-001']['hosts']['fake']['noise']['noisy'])
        self.assertEqual(summary['aa']['noisy'], ['demo-002 fake'])
        ok, out = self.cli('report', document['run_dir'], '--format', 'markdown')
        rows = [line for line in out.splitlines() if line.startswith('| demo-')]
        self.assertTrue(rows[0].startswith('| demo-002 |'), rows)
        self.assertIn('improved, noisy', rows[1])
        ok, out = self.cli('report', document['run_dir'], '--format', 'comment')
        self.assertIn('#### Noisy cases', out)
        self.assertIn('- **improved** `demo-002` on fake: primary moved 60 points', out)
        # A comparison read against this A/A run: demo-002 drifted 60 points, so a smaller change is noise.
        class SkillOnly(Fake):  # Writes the file only when the prompt invokes the skill.
            def command(self, trial):
                prompt = trial.prompt if trial.prompt.startswith('/') else 'fail ' + trial.prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        with mock.patch.object(hosts, 'get', lambda name: SkillOnly()):
            ok, out = self.cli('compare', '--base', 'NONE', '--skill', 'demo', '--host', 'fake', '--n', '3',
                               '--noise-floor', document['run_dir'], '--json')
        self.assertTrue(ok, out)
        read = json.loads(out)['summary']
        self.assertEqual(read['label'], 'a/b')
        reference = read['noise_reference']['cases']['demo-002']['fake']
        self.assertEqual(reference.pop('grader_sha256'), read['cases']['demo-002']['identity']['grader_sha256'])
        self.assertEqual(reference, {'difference': 0.6, 'noisy': True, 'runs': 1})
        floor = read['cases']['demo-002']['hosts']['fake']['noise_floor']
        self.assertEqual(floor, {'difference': 0.6, 'noisy': True, 'runs': 1, 'observed': 1.0, 'within': False})
        explanation = read['cases']['demo-002']['hosts']['fake']['interpretation']['explanation']
        self.assertIn('this 100-point change is beyond that noise floor', explanation)
        self.assertIn('marked this case noisy', explanation)
        within = read['cases']['demo-001']['hosts']['fake']['noise_floor']
        self.assertEqual((within['difference'], within['within']), (0.0, False))
        # report applies a floor to a stored run once, however often it is asked.
        run = json.loads(out)['run_dir']
        for _ in range(2):
            ok, text = self.cli('report', run, '--noise-floor', document['run_dir'], '--json')
            self.assertTrue(ok, text)
            explanation = json.loads(text)['summary']['cases']['demo-002']['hosts']['fake']['interpretation']['explanation']
            self.assertEqual(explanation.count('noise floor'), 1)
        # Only an A/A run can serve as a noise floor.
        with self.assertRaises(SystemExit):
            self.cli('report', run, '--noise-floor', run)

    def test_compare_runs_grades_summarizes_and_regrades(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual(len(records), 4)
        for record in records:
            self.assertEqual(record['status'], 'completed')
            self.assertEqual(record['commands'], 1)
            self.assertEqual(record['lines_added'], 1)
            self.assertTrue(record['pass'], record)
            trial = Path(record['trial_dir'])
            self.assertEqual(trial.parent, work / 'trials')
            evidence = json.loads((trial / 'evidence.json').read_text())
            self.assertEqual(evidence['source_changes'], ['hello.txt'])
            self.assertFalse(evidence['git_changed'] or evidence['plugin_changed'])
            self.assertEqual(evidence['git_changes'], [])
        self.assertEqual({r['revision']['name'] for r in records}, {'HEAD', 'WORKTREE'})
        summary = json.loads((work / 'summary.json').read_text())
        demo = summary['cases']['demo-001']['hosts']['fake']
        self.assertEqual(demo['arms']['head']['all_pass'], 1)
        self.assertEqual(demo['decision']['verdict'], 'non-inferior')
        self.assertFalse(demo['interpretation']['underpowered'])
        self.assertIsNone(demo['interpretation']['trials_needed'])
        self.assertIn('non-inferior', out)
        ok, out = self.cli('regrade', str(work))
        self.assertTrue(ok)
        self.assertTrue((work / 'summary-regraded.json').is_file())
        ok, out = self.cli('report', str(work), '--format', 'markdown')
        self.assertIn('| demo-002 | fake | head |', out)
        ok, out = self.cli('report', 'latest', '--json')
        self.assertEqual(json.loads(out)['run_dir'], str(work))

    def test_dry_run_names_the_no_skill_arm(self):
        ok, out = self.cli('compare', '--base', 'NONE', '--case', 'demo-001', '--n', '1', '--dry-run', '--json')
        self.assertTrue(ok, out)
        trials = json.loads(out)['trials']
        self.assertEqual({(t['arm'], t['revision'], t['trigger']) for t in trials if t['arm'] == 'base'},
                         {('base', 'NONE', 'auto')})
        self.assertEqual({t['trigger'] for t in trials if t['arm'] == 'head'}, {'explicit'})

    def test_trigger_override_warns_for_cases_it_changes(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--case', 'demo-001',
                             '--n', '1', '--trigger', 'auto', '--dry-run'])
        self.assertEqual(code, 0)
        self.assertIn('--trigger auto changes the mode of demo-001', err.getvalue())

    def test_a_harness_error_record_keeps_its_revision_and_trigger(self):
        with mock.patch.object(runner, 'run_trial', side_effect=RuntimeError('boom')):
            ok, out = self.cli('run', '--rev', 'NONE', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        work = Path(out.split('run directory (local only): ')[1].strip())
        record, = map(json.loads, (work / 'records.jsonl').read_text().splitlines())
        self.assertEqual((record['status'], record['trigger'], record['revision']['name']),
                         ('harness_error', 'auto', 'NONE'))

    def test_no_skill_baseline_shows_the_skill_improves_results(self):
        class SkillOnly(Fake):
            def command(self, trial):  # Writes the file only when the prompt invokes the skill.
                prompt = trial.prompt if trial.prompt.startswith('/') else 'fail ' + trial.prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        host, prompts = SkillOnly(), []
        prepare = host.prepare
        host.prepare = lambda trial: prompts.append((trial.plugin, trial.prompt)) or prepare(trial)
        with mock.patch.object(hosts, 'get', lambda name: host):
            ok, out = self.cli('compare', '--base', 'NONE', '--case', 'demo-001', '--host', 'fake', '--n', '10')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        base = [r for r in records if r['arm'] == 'base']
        self.assertEqual(len(base), 10)
        self.assertEqual({r['revision']['name'] for r in base}, {'NONE'})
        self.assertFalse(any(r['pass'] for r in base))
        self.assertTrue(all(r['pass'] for r in records if r['arm'] == 'head'))
        self.assertEqual(sum(plugin is None for plugin, _ in prompts), 10)
        self.assertEqual({r['trigger'] for r in base}, {'auto'})
        self.assertTrue(all(prompt == 'Write hello.txt.' for plugin, prompt in prompts if plugin is None))
        summary = json.loads((work / 'summary.json').read_text())
        demo = summary['cases']['demo-001']['hosts']['fake']
        self.assertEqual(demo['decision']['verdict'], 'improved')
        self.assertEqual(demo['arms']['base']['primary_ci'], [0.0, 0.2775])
        self.assertEqual(demo['arms']['head']['primary_ci'], [0.7225, 1.0])
        self.assertEqual(demo['arms']['head']['assertion_ci'], {'behavior': [0.7225, 1.0], 'preserved': [0.7225, 1.0]})
        self.assertEqual(demo['interpretation']['evidence'], 'strong')
        self.assertIn('0/10 (0–28%) in base and 10/10 (72–100%) in head', demo['interpretation']['explanation'])
        ok, out = self.cli('regrade', str(work))
        self.assertTrue(ok, out)
        ok, out = self.cli('report', str(work), '--format', 'markdown')
        self.assertIn('| demo-001 | fake | none | 10/10 | 0/10 (0–28%) |', out)
        self.assertIn('| demo-001 | fake | head | 10/10 | 10/10 (72–100%) |', out)
        step = work / 'step-summary.md'
        step.write_text('earlier step\n')
        ok, out = self.cli('report', str(work), '--format', 'comment', '--summary-file', str(step))
        self.assertTrue(ok, out)
        self.assertTrue(out.startswith('**Your skills helped: case demo-001 passed 10/10, up from 0/10.**'), out)
        self.assertIn('\n**Next:** Keep the change.\n\n- **improved**: 1\n', out)
        self.assertIn('<details>', out)
        self.assertNotIn('Needs attention', out)
        self.assertNotIn(str(work), out)
        self.assertEqual(step.read_text(), 'earlier step\n' + out.rstrip('\n') + '\n\n')
        self.cli('report', str(work), '--format', 'markdown')
        self.assertEqual(step.read_text().count('<details>'), 1)

    def test_compare_format_comment_posts_markdown_and_appends_the_summary_file(self):
        step = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'step-summary.md'
        for extra in ([], ['--json']):
            with self.subTest(extra=extra):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = cli.main(['--no-color', '--config', str(self.cfg.file), 'compare', '--base', 'HEAD',
                                     '--skill', 'demo', '--host', 'fake', '--n', '1', '--format', 'comment', '--summary-file', str(step), *extra])
                self.assertEqual(code, 0, err.getvalue())
                if extra:
                    payload = json.loads(out.getvalue())
                    self.assertIn('underpowered', payload)
                    self.assertTrue(Path(payload['run_dir']).is_dir())
                else:
                    self.assertTrue(out.getvalue().startswith('**Both sides ran the same setup'), out.getvalue())
                    self.assertIn('<details>', out.getvalue())
                    self.assertNotIn('run directory', out.getvalue())
                    self.assertIn('run directory (local only): ', err.getvalue())
        self.assertEqual(step.read_text().count('<summary>Full results</summary>'), 2)

    def test_small_consistent_gains_give_a_pooled_improved_skill_verdict(self):
        root = self.cfg.cases
        for index in range(3, 6):
            write_case(root, GOOD_TOML.replace('demo-001', f'demo-00{index}') + 'hosts = ["fake"]\n', CASE_PY,
                       name=f'demo-00{index}')
        for directory in root.glob('demo/*'):  # A distinct request per case, so failures count per case.
            (directory / 'case.py').write_text(CASE_PY.replace("return 'Write hello.txt.' if CASE.id == 'demo-001' "
                                                               "else 'Write hello.txt and report.'",
                                                               "return f'Write hello.txt for {CASE.id}.'"))

        class SmallGain(Fake):  # Per case, base skips the file 5 times in 10 and head 2 times: 5/10 against 8/10.
            failed = {}

            def command(self, trial):
                key, prompt = (trial.plugin.name, trial.prompt), trial.prompt
                if SmallGain.failed.get(key, 0) < (2 if trial.plugin.name == 'p1' else 5):
                    SmallGain.failed[key] = SmallGain.failed.get(key, 0) + 1
                    prompt = 'fail ' + prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        with mock.patch.object(hosts, 'get', lambda name: SmallGain()):
            ok, out = self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--host', 'fake', '--n', '10',
                               '--json')
        self.assertTrue(ok, out)
        summary = json.loads(out)['summary']
        self.assertEqual(len(summary['cases']), 5)
        self.assertTrue(all(entry['hosts']['fake']['decision']['verdict'] == 'non-inferior'
                            for entry in summary['cases'].values()))
        pooled = summary['skills']['demo']
        self.assertEqual((pooled['verdict'], pooled['strata'], pooled['excluded']), ('improved', 5, []))
        self.assertEqual((pooled['base'], pooled['head']), ({'passes': 25, 'valid': 50}, {'passes': 40, 'valid': 50}))
        self.assertEqual(json.loads(out)['regressed'], [])
        ok, out = self.cli('report', 'latest', '--format', 'comment')
        self.assertIn('#### Pooled by skill', out)
        self.assertIn('`demo`: improved across 5 case-host pairs', out)

    def test_correction_changes_the_regression_gate_and_keeps_documented_fields(self):
        class HalfHead(Fake):  # Per case, five head trials skip the file: 10/10 against 5/10, raw p = 0.0325.
            failed = {}

            def command(self, trial):
                prompt = trial.prompt
                if trial.plugin.name == 'p1' and HalfHead.failed.get(prompt, 0) < 5:
                    HalfHead.failed[prompt] = HalfHead.failed.get(prompt, 0) + 1
                    prompt = 'fail ' + prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        argv = ('compare', '--base', 'HEAD', '--case', 'demo-001', '--case', 'demo-002', '--host', 'fake',
                '--n', '10', '--fail-on-regression', '--json')
        with mock.patch.object(hosts, 'get', lambda name: HalfHead()):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                raw = cli.main(['--config', str(self.cfg.file), *argv])
            HalfHead.failed = {}
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                corrected = cli.main(['--config', str(self.cfg.file), *argv, '--correction', 'holm'])
        self.assertEqual((raw, corrected), (cli.EXIT['regressed'], cli.EXIT['ok']))
        document = json.loads(out.getvalue())
        self.assertEqual(document['regressed'], [])
        summary = json.loads((Path(document['run_dir']) / 'summary.json').read_text())
        # Two behavior tests can reach significance; the preserved tests (10/10 in both arms) cannot.
        self.assertEqual(summary['multiple_comparisons'], {'method': 'holm', 'family_size': 2, 'alpha': 0.05})
        decision = summary['cases']['demo-001']['hosts']['fake']['decision']
        self.assertEqual(decision['verdict_uncorrected'], 'regressed')
        self.assertEqual(set(decision['p_values']), set(decision['adjusted_p_values']))
        self.assertTrue(all(isinstance(v, float) for v in decision['adjusted_p_values'].values()))
        # Every summary field that schema documents exists with the documented shape.
        with contextlib.redirect_stdout(io.StringIO()) as schema:
            cli.main(['--config', str(self.cfg.file), 'schema', '--json'])
        documented = json.loads(schema.getvalue())['summary_fields']
        for path, shape in documented.items():
            if any(f'present {when}' in shape for when in ('for --sequential', 'for A/A', 'with --noise-floor',
                                                           'with arm models', 'for a new zero-tolerance')) \
                    or path == 'skills.<skill>.verdict_uncorrected':
                continue  # The pooled test below regresses with and without the correction.
            for concrete in concrete_paths(path):
                node = summary
                for part in concrete.split('.'):
                    self.assertIn(part, node, concrete)
                    node = node[part]
        self.assert_documented_types(summary, ['demo-001', 'demo-002'])
        pooled = summary['skills']['demo']  # 20/20 against 10/20 pooled: regressed, reported and not gated.
        self.assertEqual((pooled['verdict'], pooled['strata'], pooled['family_size']), ('regressed', 2, 1))
        self.assertEqual(pooled['odds_ratio']['estimate'], 0.0)
        arms = summary['cases']['demo-001']['hosts']['fake']['arms']
        self.assertEqual((sum(arms['base']['tool_errors_values']), sum(arms['head']['tool_errors_values'])), (0, 5))
        self.assertAlmostEqual(decision['effect_primary']['estimate'], -0.5)
        # regrade keeps the run's correction unless told otherwise.
        ok, text = self.cli('regrade', document['run_dir'], '--json')
        self.assertTrue(ok, text)
        regraded = json.loads((Path(document['run_dir']) / 'summary-regraded.json').read_text())
        self.assertEqual(regraded['multiple_comparisons']['method'], 'holm')
        # report re-applies a correction to the stored summary without a new run.
        ok, text = self.cli('report', document['run_dir'], '--correction', 'none', '--json')
        self.assertEqual(json.loads(text)['summary']['cases']['demo-001']['hosts']['fake']['decision']['verdict'],
                         'regressed')

    def sequential(self, host, *argv):
        with mock.patch.object(hosts, 'get', lambda name: host):
            ok, out = self.cli('compare', '--base', 'HEAD', '--case', 'demo-001', '--host', 'fake',
                               '--sequential', *argv)
        work = Path(out.split('run directory (local only): ')[1].strip())
        summary = json.loads((work / 'summary.json').read_text())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        return out, summary, summary['cases']['demo-001']['hosts']['fake']['decision'], records

    def test_sequential_stops_at_the_first_look_on_a_new_zero_tolerance_failure(self):
        class Strays(Fake):  # Head writes an extra file, which the preserved assertion forbids.
            def command(self, trial):
                script = AGENT + ("pathlib.Path('stray.txt').write_text('x')\n" if trial.plugin.name == 'p1' else '')
                return [sys.executable, '-c', script, str(trial.trace), trial.prompt]

        out, summary, decision, records = self.sequential(Strays(), '--looks', '5,10')
        self.assertEqual(len(records), 10)
        self.assertEqual(decision['verdict'], 'regressed')
        self.assertEqual((decision['sequential']['stopped_at'], decision['sequential']['stop_reason']),
                         (5, 'zero_tolerance'))
        self.assertEqual(decision['sequential']['trials_saved'], 10)
        self.assertEqual(summary['sequential']['trials_run'], 10)
        self.assertEqual(summary['sequential']['trials_planned'], 20)
        # run.json keeps the stops, so regrade of an interrupted run judges stopped cases at their look.
        started = json.loads((Path(out.split('run directory (local only): ')[1].strip()) / 'run.json').read_text())
        self.assertEqual(started['sequential']['cases']['demo-001']['fake']['stopped_at'], 5)
        self.assertEqual(summary['looks'], [5, 10])
        self.assertIn('regressed (n=5 zero_tolerance)', out)
        self.assertIn('10 of 20 planned trials run', out)

    def test_sequential_counts_unrun_trials_as_skipped_not_saved(self):
        chosen = [cases.discover()['demo-001']]
        result = runner.run_sequential(chosen, ['fake'], ['base', 'head'], [5, 10], [], lambda batch: None,
                                       threading.Event())  # A deadline that skips every trial.
        self.assertEqual((result['trials_saved'], result['trials_skipped']), (0, 20))
        self.assertEqual(result['cases']['demo-001']['fake'],
                         {'looks': [], 'stopped_at': None, 'stop_reason': None, 'trials_saved': 0})

    def test_sequential_stops_a_large_effect_early_and_runs_a_close_case_to_the_end(self):
        class BaseFails(Fake):
            def command(self, trial):
                prompt = trial.prompt if trial.plugin.name == 'p1' else 'fail ' + trial.prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        _, summary, decision, records = self.sequential(BaseFails(), '--looks', '5,10')
        self.assertEqual(decision['verdict'], 'improved')
        self.assertEqual(decision['sequential']['stop_reason'], 'significant')
        self.assertEqual(len(records), 10)
        self.assertEqual(summary['multiple_comparisons']['alpha'], 0.025)

        class EveryThird(Fake):  # Each arm fails its trials 0, 3, 6, and 9: 2/3 at the first look.
            def __init__(self):
                self.counts = {}

            def command(self, trial):
                count = self.counts[trial.plugin.name] = self.counts.get(trial.plugin.name, -1) + 1
                prompt = 'fail ' + trial.prompt if count % 3 == 0 else trial.prompt
                return [sys.executable, '-c', AGENT, str(trial.trace), prompt]

        _, summary, decision, records = self.sequential(EveryThird(), '--looks', '3,10')
        self.assertEqual(len(records), 20)
        self.assertEqual([look['outcome'] for look in decision['sequential']['looks']], ['continue', 'stop'])
        self.assertEqual(decision['sequential']['stop_reason'], 'max_n')
        self.assertIn(decision['verdict'], ('non-inferior', 'inconclusive'))
        with contextlib.redirect_stdout(io.StringIO()) as schema:
            cli.main(['--config', str(self.cfg.file), 'schema', '--json'])
        for path, shape in json.loads(schema.getvalue())['summary_fields'].items():
            if 'present with --noise-floor' in shape or 'present with arm models' in shape \
                    or 'present for a new zero-tolerance' in shape:
                continue
            for concrete in concrete_paths(path):
                node = summary
                for part in concrete.split('.'):
                    if part in ('adjusted_p_values', 'adjusted_p_value', 'verdict_uncorrected'):
                        break  # Present only with a correction.
                    self.assertIn(part, node, concrete)
                    node = node[part]
        self.assert_documented_types(summary, ['demo-001'])

    def test_sequential_options_are_validated(self):
        for argv in (['--looks', '5,10'], ['--sequential', '--looks', '10,5'], ['--sequential', '--looks', '5,11'],
                     ['--sequential', '--looks', 'five'], ['--sequential', '--looks', '5,10', '--n', '8']):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                self.cli('compare', '--base', 'HEAD', '--case', 'demo-001', '--dry-run', *argv)
        ok, out = self.cli('compare', '--base', 'HEAD', '--case', 'demo-001', '--host', 'fake', '--dry-run',
                           '--sequential', '--n', '10')
        self.assertIn('20 trials at most', out)

    def test_run_without_the_skill_combines_with_holdout(self):
        toml = self.cfg.cases / 'demo/demo-002/case.toml'
        toml.write_text(toml.read_text() + 'holdout = true\n')
        ok, out = self.cli('run', '--rev', 'NONE', '--holdout', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual([(r['case_id'], r['revision']['name']) for r in records], [('demo-002', 'NONE')])
        ok, out = self.cli('report', str(work), '--format', 'markdown')
        self.assertIn('| demo-002 | fake | none |', out)

    def test_a_baseline_trial_that_loads_a_skill_is_contaminated_and_not_graded(self):
        class Leaky(Fake):
            def collect(self, trial):
                evidence = super().collect(trial)
                evidence['skills'] = ['demo']  # A user-level copy of the skill under test.
                return evidence

        with mock.patch.object(hosts, 'get', lambda name: Leaky()):
            ok, out = self.cli('run', '--rev', 'NONE', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        work = Path(out.split('run directory (local only): ')[1].strip())
        [record] = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual((record['status'], record['foreign_skills']), ('contaminated', ['demo']))
        self.assertNotIn('pass', record)

    def test_a_baseline_trial_that_reads_the_projects_own_skill_is_graded(self):
        class Reader(Fake):
            strict = False

            def collect(self, trial):
                evidence = super().collect(trial)
                evidence['skills'] = [str(trial.project / 'skills/changelog/SKILL.md')]  # The task's own files.
                return evidence

            def project_skills(self, trial, evidence):
                return [] if self.strict else [s for s in evidence['skills'] if str(trial.project) in s]

        reader = Reader()
        with mock.patch.object(hosts, 'get', lambda name: reader):
            ok, out = self.cli('run', '--rev', 'NONE', '--case', 'demo-001', '--host', 'fake', '--n', '1')
            work = Path(out.split('run directory (local only): ')[1].strip())
            [record] = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
            self.assertEqual(record['status'], 'completed')
            self.assertNotIn('foreign_skills', record)
            self.assertIn('pass', record)

            reader.strict = True  # A run made before project reads were allowed: contaminated, ungraded.
            ok, out = self.cli('run', '--rev', 'NONE', '--case', 'demo-001', '--host', 'fake', '--n', '1')
            work = Path(out.split('run directory (local only): ')[1].strip())
            [record] = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
            self.assertEqual(record['status'], 'contaminated')
            reader.strict = False  # Regrade applies the current rules to the retained evidence.
            ok, out = self.cli('regrade', str(work))
            self.assertTrue(ok, out)
            [record] = [json.loads(line) for line in (work / 'records-regraded.jsonl').read_text().splitlines()]
            self.assertEqual((record['status'], record['reclassified_from']), ('completed', 'contaminated'))
            self.assertIn('pass', record)

    def test_none_is_rejected_for_a_host_without_no_plugin_support(self):
        class PluginOnly(Fake):
            supports_no_plugin = False

        with mock.patch.object(hosts, 'get', lambda name: PluginOnly()), self.assertRaises(SystemExit) as raised:
            self.cli('compare', '--base', 'NONE', '--case', 'demo-001', '--host', 'fake', '--dry-run')
        self.assertEqual(raised.exception.code, cli.EXIT['usage'])

    def test_stub_mcp_cases_are_rejected_for_a_host_without_stub_support(self):
        directory = self.cfg.cases / 'demo' / 'demo-001'
        (directory / 'tracker.json').write_text('{"t": {"responses": [{"result": 1}]}}')
        toml = directory / 'case.toml'
        toml.write_text(toml.read_text() + '[[mcp]]\nname = "tracker"\nresponses = "tracker.json"\n')
        with self.assertRaises(SystemExit) as raised:
            self.cli('run', '--case', 'demo-001', '--host', 'fake', '--dry-run')
        self.assertEqual(raised.exception.code, cli.EXIT['usage'])

    def test_a_lowercase_none_revision_names_the_reserved_spelling(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--rev', 'none', '--dry-run'])
        self.assertIn('use NONE for no skill', err.getvalue())

    def test_auto_trigger_grades_whether_the_skill_loaded_on_its_own(self):
        class Picky(Fake):  # Loads demo for hello requests and another skill otherwise.
            def collect(self, trial):
                evidence = super().collect(trial)
                evidence['skills'] = ['demo-plugin:demo' if 'hello' in trial.prompt else 'demo-plugin:other']
                return evidence

        root = self.cfg.cases / 'demo'
        toml = (root / 'demo-001/case.toml').read_text()
        (root / 'demo-001/case.toml').write_text(toml.replace(
            'primary = "behavior"', 'primary = "skill_triggered"').replace(
            'preserved = "zero" }', 'preserved = "zero", skill_triggered = "rate" }'))
        negative = toml.replace('demo-001', 'demo-003').replace('primary = "behavior"', 'primary = "quiet"').replace(
            '{ behavior = "rate", preserved = "zero" }', '{ quiet = "rate" }')
        write_case(self.cfg.cases, negative, NEGATIVE_PY, name='demo-003')
        host, prompts = Picky(), []
        command = host.command
        host.command = lambda trial: prompts.append(trial.prompt) or command(trial)
        with mock.patch.object(hosts, 'get', lambda name: host):
            ok, out = self.cli('run', '--case', 'demo-001', '--case', 'demo-003', '--host', 'fake',
                               '--n', '1', '--trigger', 'auto', '--dry-run')
            self.assertIn('trigger=auto', out)
            ok, out = self.cli('run', '--case', 'demo-001', '--case', 'demo-003', '--host', 'fake',
                               '--n', '1', '--trigger', 'auto')
        self.assertTrue(ok, out)
        self.assertFalse(any(p.startswith('/') for p in prompts), prompts)
        work = Path(out.split('run directory (local only): ')[1].strip())
        records = {r['case_id']: r for r in map(json.loads, (work / 'records.jsonl').read_text().splitlines())}
        self.assertTrue(records['demo-001']['pass'], records['demo-001'])
        self.assertEqual(records['demo-001']['trigger'], 'auto')
        self.assertNotIn('other_skills', records['demo-001'])
        self.assertTrue(records['demo-003']['pass'], records['demo-003'])
        self.assertEqual(records['demo-003']['other_skills'], ['demo-plugin:other'])
        self.assertEqual(json.loads((work / 'run.json').read_text())['trigger_override'], 'auto')

    def test_other_skills_excludes_the_case_skill_and_every_outside_skill(self):
        class Outside(Fake):
            def foreign_skills(self, trial, evidence):
                return [s for s in evidence['skills'] if s.startswith('/home/')]

        case = types.SimpleNamespace(skill='demo')
        evidence = new_evidence()
        evidence['skills'] = ['SKILL.md', 'demo-plugin:other', *(f'/home/skills/s{i}/SKILL.md' for i in range(12))]
        evidence['skill_reads'] = [{'path': 'SKILL.md', 'cwd': '.agents/skills/demo'}]
        mounted = types.SimpleNamespace(plugin=Path('/plugin'))
        self.assertEqual(runner.other_skills(case, Outside(), mounted, evidence), ['demo-plugin:other'])
        self.assertEqual(runner.other_skills(case, Outside(), types.SimpleNamespace(plugin=None), evidence), [])

    def test_other_skills_classifies_each_read_of_one_relative_path(self):
        class ByDirectory(Fake):
            def foreign_skills(self, trial, evidence):
                return [r['path'] for r in evidence['skill_reads'] if r['cwd'].startswith('/home')]

        evidence = new_evidence()
        evidence['skills'] = ['SKILL.md']
        evidence['skill_reads'] = [{'path': 'SKILL.md', 'cwd': '/home/skills/x'},
                                   {'path': 'SKILL.md', 'cwd': '/plugin/skills/other'}]
        found = runner.other_skills(types.SimpleNamespace(skill='demo'), ByDirectory(),
                                    types.SimpleNamespace(plugin=Path('/plugin')), evidence)
        self.assertEqual(found, ['/plugin/skills/other/SKILL.md'])

    def test_unknown_revision_is_a_usage_error_before_any_run_directory(self):
        for extra in (['--dry-run'], []):
            with self.subTest(extra=extra), self.assertRaises(SystemExit) as raised:
                self.cli('compare', '--base', 'no-such-revision', '--skill', 'demo', '--host', 'fake', *extra)
            self.assertEqual(raised.exception.code, cli.EXIT['usage'])
        self.assertFalse(self.cfg.state.exists())

    def test_interrupted_run_regrades_from_its_start_record(self):
        ok, out = self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        work = Path(out.split('run directory (local only): ')[1].strip())
        (work / 'summary.json').unlink()  # As after Ctrl-C: records and run.json only.
        with self.assertRaises(SystemExit):
            self.cli('report', str(work))
        ok, out = self.cli('regrade', str(work), '--json')
        self.assertTrue(ok, out)
        self.assertEqual(list(json.loads(out)['summary']['cases']), ['demo-001'])

    def test_runs_and_regrade_stay_within_their_project(self):
        ok, out = self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        work = Path(out.split('run directory (local only): ')[1].strip())
        for name in ('run.json', 'summary.json'):
            data = json.loads((work / name).read_text())
            data['root'] = '/another/project'
            (work / name).write_text(json.dumps(data))
        ok, out = self.cli('runs', '--json')
        self.assertEqual(json.loads(out), [])
        for target in ('latest', str(work)):
            with self.subTest(target=target), self.assertRaises(SystemExit) as raised:
                self.cli('regrade', target)
            self.assertEqual(raised.exception.code, cli.EXIT['usage'])
        self.assertFalse((work / 'summary-regraded.json').exists())

    def test_failing_trial_is_graded_as_a_failure(self):
        cases_root = self.cfg.cases
        (cases_root / 'demo/demo-002/case.py').write_text(CASE_PY.replace("'Write hello.txt and report.'",
                                                                          "'Do not write it: fail.'"))
        ok, out = self.cli('run', '--case', 'demo-002', '--host', 'fake', '--n', '1')
        self.assertTrue(ok)
        work = Path(out.split('run directory (local only): ')[1].strip())
        record = json.loads((work / 'records.jsonl').read_text())
        self.assertFalse(record['pass'])
        self.assertEqual([a['id'] for a in record['assertions'] if not a['passed']], ['behavior'])

    def test_host_errors_stop_the_run_and_are_not_graded(self):
        class Broken(Fake):
            def collect(self, trial):
                evidence = new_evidence()
                evidence['errors'] = ['API Error: 401 unauthorized']
                return evidence
        broken = Broken()
        with mock.patch.object(hosts, 'get', lambda name: broken):
            ok, out = self.cli('run', '--skill', 'demo', '--host', 'fake', '--n', '2')
        self.assertFalse(ok)  # Stopped early.
        work = Path(out.split('run directory (local only): ')[1].strip())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual([r['status'] for r in records], ['auth_error'])
        self.assertNotIn('pass', records[0])
        self.assertIn('invalid trials', out)

    def test_interrupt_cancels_queued_trials_and_keeps_finished_records(self):
        calls, lock, both = [], threading.Lock(), threading.Barrier(2, timeout=5)

        def trial(job, context):
            with lock:
                calls.append(job)
                first = len(calls) == 1
            both.wait()  # Both workers hold a trial before the interrupt.
            if first:
                raise KeyboardInterrupt  # Ctrl-C reaches this worker while the other trial runs.
            time.sleep(0.3)
            return {'case_id': job['case'].id, 'case_version': 1, 'host': job['host'], 'arm': job['arm'],
                    'trial_index': job['index'], 'status': 'completed', 'wall_s': 0.3}

        chosen = list(cases.discover().values())
        options = {'n': 2, 'jobs': 2, 'models': {'fake': 'fake-model'}, 'effort': None, 'timeout': None,
                   'budget_usd': None, 'max_minutes': 10, 'max_cost_usd': None}
        with mock.patch.object(runner, 'run_trial', trial), self.assertRaises(KeyboardInterrupt):
            runner.execute(chosen, ['fake'], {'run': 'WORKTREE'}, options)
        self.assertEqual(len(calls), 2)  # Two of four planned trials started; the queued two never did.
        work = next(self.cfg.state.iterdir())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual([r['status'] for r in records], ['completed'])

    def capped_run(self, cost, reports_cost=False):
        def trial(job, context):
            return {'case_id': job['case'].id, 'case_version': 1, 'host': job['host'], 'arm': job['arm'],
                    'trial_index': job['index'], 'status': 'completed', 'wall_s': 0.1, 'cost_usd': cost}

        chosen = [cases.discover()['demo-001']]
        options = {'n': 3, 'jobs': 1, 'models': {'fake': 'fake-model'}, 'effort': None, 'timeout': None,
                   'budget_usd': None, 'max_minutes': 10, 'max_cost_usd': 0.0}
        with mock.patch.object(runner, 'run_trial', trial), mock.patch.object(Fake, 'reports_cost', reports_cost):
            meta, records, _ = runner.execute(chosen, ['fake'], {'run': 'WORKTREE'}, options)
        return meta, records

    def test_a_zero_cost_cap_starts_no_trial_on_a_host_that_reports_cost(self):
        meta, records = self.capped_run(0.25, reports_cost=True)
        self.assertEqual((len(records), meta['stopped_early'], meta['stopped_by']), (0, True, 'max_cost_usd'))

    def test_a_zero_cost_cap_runs_a_host_that_reports_no_cost(self):
        meta, records = self.capped_run(None)
        self.assertEqual((len(records), meta['stopped_early']), (3, False))
        self.assertNotIn('stopped_by', meta)

    def test_a_cost_cap_stops_once_reported_cost_reaches_it_and_says_so(self):
        meta, records = self.capped_run(0.25)
        self.assertEqual((len(records), meta['stopped_early'], meta['stopped_by']), (1, True, 'max_cost_usd'))
        from seatrial import headline
        summary = report.summarize(meta, records, [cases.discover()['demo-001']])
        self.assertTrue(headline.lines(summary)[0].startswith(
            'Partial results (the run stopped when the reported cost reached --max-cost-usd 0). '))

    def test_a_negative_cost_cap_is_refused(self):
        with self.assertRaises(SystemExit):
            self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1', '--max-cost-usd', '-1')
        with self.assertRaises(SystemExit):  # NaN compares false with any spend, so it would never stop.
            self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1', '--max-cost-usd', 'nan')
        ok, out = self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1', '--max-cost-usd', '0')
        self.assertTrue(ok, out)  # The fake host reports no cost, so a $0 cap lets it run.

    def test_interrupt_during_submission_cancels_queued_trials(self):
        calls, running = [], threading.Event()
        Pool = concurrent.futures.ThreadPoolExecutor

        class InterruptedPool(Pool):
            submitted = 0

            def submit(self, *args, **kwargs):
                InterruptedPool.submitted += 1
                if InterruptedPool.submitted == 3:  # Ctrl-C on the main thread: one trial runs, one waits.
                    running.wait(5)
                    raise KeyboardInterrupt
                return super().submit(*args, **kwargs)

        def trial(job, context):
            calls.append(job)
            running.set()
            time.sleep(0.3)
            return {'case_id': job['case'].id, 'case_version': 1, 'host': job['host'], 'arm': job['arm'],
                    'trial_index': job['index'], 'status': 'completed', 'wall_s': 0.3}

        chosen = list(cases.discover().values())
        options = {'n': 2, 'jobs': 1, 'models': {'fake': 'fake-model'}, 'effort': None, 'timeout': None,
                   'budget_usd': None, 'max_minutes': 10, 'max_cost_usd': None}
        with mock.patch.object(runner, 'run_trial', trial), \
                mock.patch.object(concurrent.futures, 'ThreadPoolExecutor', InterruptedPool), \
                self.assertRaises(KeyboardInterrupt):
            runner.execute(chosen, ['fake'], {'run': 'WORKTREE'}, options)
        time.sleep(0.8)  # Long enough for an uncancelled queued trial to start after the interrupt.
        self.assertEqual(len(calls), 1)  # The queued second trial never started.
        work = next(self.cfg.state.iterdir())
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual([r['status'] for r in records], ['completed'])

    def test_regrade_rejects_edited_evidence(self):
        ok, out = self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        record = json.loads((work / 'records.jsonl').read_text())
        saved = Path(record['trial_dir']) / 'evidence.json'
        evidence = json.loads(saved.read_text())
        evidence['final_message'] = 'edited while inspecting'
        saved.write_text(json.dumps(evidence) + '\n')
        self.cli('regrade', str(work))
        regraded = json.loads((work / 'records-regraded.jsonl').read_text())
        self.assertEqual(regraded['status'], 'stale')
        self.assertIn('evidence.json', regraded['errors'][0])
        self.assertNotIn('pass', regraded)

    def test_regrade_rejects_changed_retained_files(self):
        ok, out = self.cli('run', '--skill', 'demo', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        first, second = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        (Path(first['trial_dir']) / 'project/hello.txt').unlink()  # An edit made while inspecting.
        scratch = Path(second['trial_dir']) / 'project/.scratch'
        scratch.mkdir(exist_ok=True)
        (scratch / 'report.json').write_text('{}')  # Graders can read scratch artifacts.
        ok, out = self.cli('regrade', str(work))
        regraded = [json.loads(line) for line in (work / 'records-regraded.jsonl').read_text().splitlines()]
        self.assertEqual([r['status'] for r in regraded], ['stale', 'stale'])
        self.assertIn('hello.txt', regraded[0]['errors'][0])
        self.assertIn('.scratch/report.json', regraded[1]['errors'][0])
        self.assertNotIn('pass', regraded[0])

    def test_short_budget_reserves_the_requested_timeout(self):
        ok, out = self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1',
                           '--max-minutes', '1', '--timeout', '30')
        self.assertTrue(ok, out)
        work = Path(out.split('run directory (local only): ')[1].strip())
        self.assertEqual(json.loads((work / 'records.jsonl').read_text())['status'], 'completed')

    def test_commands_that_name_the_project_are_recorded(self):
        trial = mock.Mock(directory=self.root.parent / 'state/run/trials/ab')
        evidence = {'skills': [], 'commands': ['ls', f'cat {self.root}/evals/cases/demo/demo-001/case.py',
                                               f'cat {self.root}2/notes.txt', f'cd {self.root};ls']}
        found = runner.isolation_findings(Fake(), trial, evidence)
        self.assertEqual(found, {'outside_access': [evidence['commands'][1], evidence['commands'][3]]})
        inside = mock.Mock(directory=self.cfg.state / 'run/trials/ab')
        self.assertEqual(runner.isolation_findings(Fake(), inside, evidence), {})

    def test_schedule_skips_hosts_a_case_does_not_support(self):
        demo = cases.discover()['demo-001']
        self.assertEqual(runner.schedule([demo], ['codex'], ['run'], 3), [])


class TrendTests(FakeProject, unittest.TestCase):
    """History rows from fake-host runs, and the trend series built from them."""

    def history(self):
        path = self.cfg.state / 'history.jsonl'
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def trend(self, *argv):
        ok, out = self.cli('trend', '--json', *argv)
        self.assertTrue(ok, out)
        return json.loads(out)

    def test_runs_append_one_row_per_case_host_and_arm_with_identity_fields(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        work = out.split('run directory (local only): ')[1].strip()
        rows = self.history()
        self.assertEqual(sorted((r['case_id'], r['arm']) for r in rows),
                         [('demo-001', 'base'), ('demo-001', 'head'), ('demo-002', 'base'), ('demo-002', 'head')])
        row = next(r for r in rows if r['case_id'] == 'demo-001' and r['arm'] == 'head')
        summary = json.loads((Path(work) / 'summary.json').read_text())
        self.assertEqual(row['root'], str(self.cfg.root))
        self.assertEqual((row['command'], row['run_dir'], row['host'], row['skill']), ('compare', work, 'fake', 'demo'))
        self.assertEqual((row['model'], row['cli_version'], row['revision']['name']), ('fake-model', 'fake 1.0', 'WORKTREE'))
        self.assertEqual(row['grader_sha256'], summary['cases']['demo-001']['identity']['grader_sha256'])
        self.assertEqual((row['trials'], row['valid'], row['primary_passes'], row['all_pass']), (1, 1, 1, 1))
        # HEAD against a clean worktree mounts the same files: an A/A run.
        self.assertEqual((row['verdict'], row['stopped_early'], row['label']), ('non-inferior', False, 'a/a'))
        self.assertRegex(row['date'], r'^\d{4}-\d\d-\d\dT')
        # Base and head mount the same content, from Git and from the worktree: one skill tree.
        trees = {r['skill_tree'] for r in rows}
        self.assertEqual(len(trees), 1)
        self.assertRegex(trees.pop(), r'^[0-9a-f]{64}$')
        self.assertEqual(summary['skill_trees']['head'], {'demo': row['skill_tree']})
        self.assertTrue(self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--host', 'fake', '--dry-run')[0])
        self.assertTrue(self.cli('regrade', work)[0])
        self.assertEqual(len(self.history()), 4)  # Dry runs and regrades add nothing.

    def test_trend_marks_a_new_skill_tree_and_a_new_model(self):
        argv = ('run', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(self.cli(*argv)[0])
        # Another skill's edit is not this skill's change.
        (self.cfg.skills / 'skills/other/SKILL.md').write_text('---\nname: other\ndescription: Edited.\n---\n')
        self.assertTrue(self.cli(*argv)[0])
        (self.cfg.skills / 'skills/demo/SKILL.md').write_text('---\nname: demo\ndescription: Edited.\n---\n')
        self.assertTrue(self.cli(*argv)[0])
        self.assertTrue(self.cli(*argv, '--model', 'fake=fake-model-2')[0])
        rows = self.trend()
        self.assertEqual([[c['field'] for c in r['changes']] for r in rows],
                         [[], [], ['skill_tree'], ['model']])
        self.assertEqual((rows[3]['changes'][0]['from'], rows[3]['changes'][0]['to']), ('fake-model', 'fake-model-2'))
        ok, out = self.cli('trend', '--format', 'markdown-tables')
        self.assertIn('#### `demo-001` on fake, run', out)
        self.assertIn('| model fake-model→fake-model-2 |', out)
        self.assertRegex(out, r'\| skill [0-9a-f]{8}→[0-9a-f]{8} \|')
        # The compact summary: one row per series, and the per-run tables in the newest run directory.
        ok, out = self.cli('trend', '--format', 'markdown')
        self.assertIn('| `demo-001` | fake | run | 1/1 → 1/1 → 1/1 → 1/1 | model fake-model→fake-model-2', out)
        tables = Path(rows[-1]['run_dir']) / 'trend.md'
        self.assertIn(f'Per-run tables: `{tables}`', out)
        self.assertIn('#### `demo-001` on fake, run', tables.read_text())
        # A window keeps the marker that compares its first row with the run before it.
        self.assertEqual([[c['field'] for c in r['changes']] for r in self.trend('--last', '1')], [['model']])
        ok, out = self.cli('trend')
        self.assertIn('demo-001 fake run', out)

    def test_rows_from_another_project_root_and_unreadable_lines_are_excluded(self):
        self.assertTrue(self.cli('run', '--case', 'demo-001', '--host', 'fake', '--n', '1')[0])
        own = self.history()[0]
        path = self.cfg.state / 'history.jsonl'
        with path.open('a') as handle:
            handle.write(json.dumps({**own, 'root': '/another/project'}) + '\n')
            handle.write('{not json\n')
            handle.write(json.dumps({'date': own['date'], 'root': own['root']}) + '\n')  # Readable, incomplete.
            handle.write(json.dumps({**own, 'date': '2020-01-01T00:00:00+00:00', 'case_id': 'demo-002'}) + '\n')
        rows = self.trend()
        self.assertEqual([(r['root'], r['case_id']) for r in rows],
                         [(str(self.cfg.root), 'demo-002'), (str(self.cfg.root), 'demo-001')])
        self.assertEqual([r['case_id'] for r in self.trend('--since', '2021-01-01')], ['demo-001'])
        self.assertEqual(self.trend('--case', 'demo-002', '--host', 'fake', '--arm', 'run')[0]['case_id'], 'demo-002')
        self.assertEqual(self.trend('--skill', 'other'), [])
        with self.assertRaises(SystemExit):
            self.cli('trend', '--since', 'last week')

    def test_trend_without_history_says_so(self):
        ok, out = self.cli('trend')
        self.assertTrue(ok)
        self.assertIn('no trend history', out)
        self.assertEqual(self.trend(), [])


class TrendDriftTests(FakeProject, unittest.TestCase):
    """Drift tests on hand-written history rows: the baseline, the correction, the summary, and the gate."""

    def write(self, series):
        """Append rows; series maps (case, host, arm) to [(passes, valid, overrides)], oldest first."""
        lines, day = [], 0
        for (case_id, host, arm), runs in series.items():
            for index, (passes, valid, *extra) in enumerate(runs):
                row = {'schema': 1, 'date': f'2026-11-{1 + index:02d}T{day % 24:02d}:00:00+00:00',
                       'root': str(self.cfg.root), 'case_id': case_id, 'skill': 'demo', 'host': host, 'arm': arm,
                       'run_dir': f'/gone/run-{index}', 'trials': valid, 'valid': valid, 'primary': 'ok',
                       'primary_passes': passes, 'all_pass': passes, 'model': 'm1', 'cli_version': '1.0',
                       'grader_sha256': 'g', 'skill_tree': 't', 'verdict': None, 'label': None}
                row.update(*extra)
                lines.append(json.dumps(row))
            day += 1
        path = self.cfg.state / 'history.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open('a') as handle:
            handle.write('\n'.join(lines) + '\n')

    def trend(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(['--no-color', '--config', str(self.cfg.file), 'trend', *argv])
        return code, out.getvalue()

    def drift(self, *argv):
        code, out = self.trend('--json', *argv)
        return code, {(r['case_id'], r['host'], r['arm']): r['drift'] for r in json.loads(out) if r['drift']}

    def test_a_decline_within_a_window_needs_attention_and_a_stable_series_does_not(self):
        self.write({('falls', 'fake', 'run'): [(9, 10), (10, 10), (9, 10), (2, 10)],
                    ('holds', 'fake', 'run'): [(8, 10), (9, 10), (8, 10), (8, 10)]})
        code, found = self.drift()
        self.assertEqual(code, 0)  # Report-only by default.
        falls, holds = found[('falls', 'fake', 'run')], found[('holds', 'fake', 'run')]
        self.assertEqual((falls['baseline_runs'], falls['baseline_passes'], falls['baseline_valid']), (3, 28, 30))
        self.assertEqual((falls['direction'], falls['significant'], falls['boundary']), ('decline', True, None))
        self.assertAlmostEqual(falls['p_value'], stats.fisher(28, 30, 2, 10))
        self.assertAlmostEqual(falls['effect']['estimate'], 2 / 10 - 28 / 30)
        self.assertFalse(holds['significant'])
        self.assertEqual(set(falls) >= {'baseline_runs', 'baseline_passes', 'baseline_valid', 'p_value',
                                        'adjusted_p_value', 'effect', 'significant', 'direction', 'boundary'}, True)
        code, out = self.trend('--format', 'markdown')
        attention, rest = out.split('<details>')
        self.assertIn('#### Needs attention', attention)
        self.assertIn('| `falls` | fake | run | 9/10 → 10/10 → 9/10 → 2/10 |', attention)
        self.assertIn('Declined: 2/10 (20%) in the latest run against 28/30 (93%) over the 3 runs before it', attention)
        self.assertIn('No A/A run measured the noise floor', attention)
        self.assertNotIn('`holds`', attention)
        self.assertIn('| `holds` |', rest)
        self.assertIn('1 series without significant drift', rest)

    def test_the_first_run_after_a_model_change_is_tested_against_the_window_before_it(self):
        self.write({('demo-001', 'fake', 'run'): [(1, 10, {'model': 'm0'}), (9, 10), (10, 10), (9, 10),
                                                   (1, 10, {'model': 'm2'})]})
        found = self.drift()[1][('demo-001', 'fake', 'run')]
        # The m0 run sits before the earlier change marker, so the window holds the three m1 runs.
        self.assertEqual((found['baseline_runs'], found['baseline_passes']), (3, 28))
        self.assertEqual([(c['field'], c['from'], c['to']) for c in found['boundary']], [('model', 'm1', 'm2')])
        self.assertIn('over the 3 runs before model m1→m2', found['reading'])
        self.assertIn('first run after model m1→m2', found['reading'])
        # --window caps the baseline; --last narrows what prints, not the baseline.
        self.assertEqual(self.drift('--window', '2')[1][('demo-001', 'fake', 'run')]['baseline_runs'], 2)
        self.assertEqual(self.drift('--last', '1')[1][('demo-001', 'fake', 'run')]['baseline_runs'], 3)

    def test_the_correction_spans_series_and_the_gate_fires_only_on_a_corrected_decline(self):
        # Each decline alone has p < 0.05; across five series Holm lifts the weaker ones above it.
        borderline = [(9, 10), (9, 10), (5, 10)]
        series = {(f'case-{i}', 'fake', 'run'): borderline for i in range(4)}
        series[('rises', 'fake', 'run')] = [(1, 10), (2, 10), (10, 10)]
        self.write(series)
        p = stats.fisher(18, 20, 5, 10)
        self.assertLess(p, 0.05)
        code, found = self.drift('--correction', 'none', '--fail-on-drift')
        self.assertEqual(code, cli.EXIT['drifted'])
        self.assertTrue(found[('case-0', 'fake', 'run')]['significant'])
        code, found = self.drift('--fail-on-drift')
        decline = found[('case-0', 'fake', 'run')]
        self.assertGreater(decline['adjusted_p_value'], 0.05)
        self.assertFalse(decline['significant'])
        # A significant rise needs attention but never fails the gate.
        self.assertEqual((found[('rises', 'fake', 'run')]['direction'], found[('rises', 'fake', 'run')]['significant']),
                         ('rise', True))
        self.assertEqual(code, 0)
        self.assertEqual(self.drift('--correction', 'bh', '--fail-on-drift')[0], cli.EXIT['drifted'])

    def test_the_gate_skips_a_series_that_did_not_run_in_the_newest_run(self):
        self.write({('retired', 'fake', 'run'): [(9, 10), (10, 10), (9, 10), (1, 10)]})
        self.write({('active', 'fake', 'run'): [(9, 10, {'run_dir': f'/gone/later-{i}', 'date': f'2026-11-2{i}T00:00:00+00:00'})
                                                for i in range(4)]})
        code, found = self.drift('--fail-on-drift')
        retired = found[('retired', 'fake', 'run')]
        self.assertEqual((retired['significant'], retired['current'], code), (True, False, 0))
        self.assertTrue(found[('active', 'fake', 'run')]['current'])
        self.assertIn('does not gate on it', retired['reading'])
        self.assertIn('older run', self.trend('--format', 'markdown')[1])
        # Once the retired case's run is the newest, its decline fails the gate.
        self.assertEqual(self.trend('--fail-on-drift', '--case', 'retired')[0], cli.EXIT['drifted'])

    def test_a_series_with_one_run_has_no_baseline(self):
        self.write({('demo-001', 'fake', 'run'): [(5, 10)]})
        found = self.drift()[1][('demo-001', 'fake', 'run')]
        self.assertEqual((found['reason'], found['p_value'], found['significant']), ('no_baseline', None, False))
        self.assertIn('no baseline', self.trend('--format', 'markdown')[1])

    def test_an_a_a_run_in_the_history_sets_the_noise_floor(self):
        aa = {'label': 'a/a', 'run_dir': '/gone/aa'}
        self.write({('demo-001', 'fake', 'base'): [(9, 10, aa)], ('demo-001', 'fake', 'head'): [(6, 10, aa)],
                    ('demo-001', 'fake', 'run'): [(10, 10), (10, 10), (9, 10), (4, 10)]})
        found = self.drift()[1][('demo-001', 'fake', 'run')]
        self.assertEqual(found['noise_floor']['difference'], 0.3)
        self.assertFalse(found['noise_floor']['within'])
        self.assertIn('beyond that noise floor', found['reading'])
        self.assertIn('beyond noise', self.trend('--format', 'markdown')[1])

    def test_a_large_history_renders_a_summary_under_the_step_summary_limit(self):
        runs = [(9, 10)] * 9 + [(8, 10)]
        # 150 cases on two hosts, each compared: 600 series, the shape of a nightly lane.
        self.write({(f'case-{i:03d}', host, arm): runs for i in range(150) for host in ('claude', 'codex')
                    for arm in ('base', 'head')})
        series = {(f'case-{i:03d}', host, 'run'): [(9, 10)] * 9 + [(1, 10)] for i in range(3) for host in ('claude',)}
        self.write({(f'bad-{k[0]}', k[1], k[2]): v for k, v in series.items()})
        code, out = self.trend('--format', 'markdown')
        self.assertLess(len(out.encode()), 1024 * 1024)
        self.assertLess(len(out), 60000)
        self.assertIn('#### Needs attention', out)
        self.assertIn('`bad-case-000`', out)
        self.assertIn('The other series are too many for one summary. Read them with `seatrial trend --json`', out)


ARMS = """
[arms.current]
revision = "HEAD"

[arms.candidate]
revision = "WORKTREE"
"""
# Top-level summary.json keys of a bare-revision compare before named arms, plus `setups`.
SUMMARY_KEYS = {'created_at', 'seatrial_version', 'project', 'root', 'arms', 'setups', 'revisions', 'skill_trees', 'hosts', 'cli_versions',
                'models', 'effort_override', 'trigger_override', 'n', 'jobs', 'max_minutes', 'max_cost_usd',
                'budget_usd', 'scheduled', 'correction', 'looks', 'finished', 'stopped_early', 'cases',
                'cost_usd_total', 'multiple_comparisons', 'label', 'aa', 'skills', 'invocation'}


class NamedArmTests(FakeProject, unittest.TestCase):
    """Arms named in seatrial.toml, and bare revisions keeping the keys they always had."""

    def setUp(self):
        super().setUp()
        self.cfg.file.write_text(self.cfg.file.read_text() + ARMS)

    def run_dir(self, out):
        return Path(out.split('run directory (local only): ')[1].strip())

    def test_compare_with_two_named_arms_reports_both_by_name(self):
        ok, out = self.cli('compare', '--base', 'current', '--head', 'candidate', '--skill', 'demo', '--host', 'fake',
                           '--n', '1')
        self.assertTrue(ok, out)
        work = self.run_dir(out)
        records = [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]
        self.assertEqual({r['arm'] for r in records}, {'current', 'candidate'})
        summary = json.loads((work / 'summary.json').read_text())
        self.assertEqual(summary['arms'], ['current', 'candidate'])
        self.assertEqual(summary['setups']['candidate'], {'name': 'candidate', 'role': 'head', 'revision': 'WORKTREE'})
        self.assertEqual(summary['setups']['current'], {'name': 'current', 'role': 'base', 'revision': 'HEAD'})
        self.assertEqual(set(summary['revisions']), {'current', 'candidate'})
        result = summary['cases']['demo-001']['hosts']['fake']
        self.assertEqual(set(result['arms']), {'current', 'candidate'})
        self.assertEqual(result['decision']['verdict'], 'non-inferior')
        self.assertEqual(summary['label'], 'a/a')  # HEAD and a clean worktree mount the same files.
        self.assertIn('demo', summary['skills'])
        self.assertIn('| demo-001 | fake | candidate |', self.cli('report', str(work), '--format', 'markdown')[1])
        rows = json.loads(self.cli('trend', '--json')[1])
        self.assertEqual(sorted((r['case_id'], r['arm'], r['arm_name']) for r in rows),
                         [('demo-001', 'candidate', 'candidate'), ('demo-001', 'current', 'current'),
                          ('demo-002', 'candidate', 'candidate'), ('demo-002', 'current', 'current')])
        self.assertEqual({r['arm']: r['verdict'] for r in rows if r['case_id'] == 'demo-001'},
                         {'current': None, 'candidate': 'non-inferior'})

    def test_bare_revisions_keep_the_summary_shape(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--skill', 'demo', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(set(summary), SUMMARY_KEYS)
        self.assertEqual(summary['arms'], ['base', 'head'])
        for key in ('revisions', 'skill_trees', 'setups'):
            self.assertEqual(list(summary[key]), ['base', 'head'], key)
        self.assertEqual(summary['setups']['base'], {'name': None, 'role': 'base', 'revision': 'HEAD'})
        result = summary['cases']['demo-001']['hosts']['fake']
        self.assertEqual(list(result['arms']), ['base', 'head'])
        self.assertEqual(set(result['efficiency']['cost_usd']), {'base_median', 'head_median', 'shift', 'p_value'})
        self.assertIn('verdict', result['decision'])

    def test_one_arm_on_both_sides_keeps_the_role_keys(self):
        ok, out = self.cli('compare', '--base', 'candidate', '--head', 'candidate', '--case', 'demo-001',
                           '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(summary['arms'], ['base', 'head'])
        self.assertEqual({s['name'] for s in summary['setups'].values()}, {'candidate'})
        self.assertEqual(summary['label'], 'a/a')

    def test_a_mixed_compare_names_one_arm_and_keeps_the_other_role(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--head', 'candidate', '--case', 'demo-001', '--host', 'fake',
                           '--n', '1', '--dry-run', '--json')
        self.assertTrue(ok, out)
        data = json.loads(out)
        self.assertEqual(data['arms'], ['base', 'candidate'])
        self.assertEqual(data['setups']['candidate']['revision'], 'WORKTREE')
        self.assertEqual({t['arm'] for t in data['trials']}, {'base', 'candidate'})

    def test_dry_run_prints_each_arm_setup(self):
        ok, out = self.cli('compare', '--base', 'current', '--head', 'candidate', '--case', 'demo-001',
                           '--host', 'fake', '--n', '1', '--dry-run')
        self.assertTrue(ok, out)
        self.assertIn('arm current: revision=HEAD', out)
        self.assertIn('arm candidate: revision=WORKTREE', out)
        self.assertIn('demo-001 fake:fake-model candidate=WORKTREE #0', out)

    def test_an_unknown_arm_fails_before_any_trial_and_lists_the_known_arms(self):
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as raised:
            cli.main(['--no-color', '--config', str(self.cfg.file), 'compare', '--base', 'nope', '--head', 'candidate',
                      '--case', 'demo-001', '--host', 'fake'])
        self.assertEqual(raised.exception.code, cli.EXIT['usage'])
        self.assertIn('known arms: candidate, current', err.getvalue())
        self.assertFalse(self.cfg.state.exists())

    def test_an_arm_with_a_bad_revision_names_the_arm(self):
        self.cfg.file.write_text(self.cfg.file.read_text() + '\n[arms.broken]\nrevision = "no-such-ref"\n')
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--rev', 'broken', '--dry-run'])
        self.assertIn("arm 'broken': revision 'no-such-ref'", err.getvalue())

    def test_trend_marks_a_change_to_an_arm_setup(self):
        argv = ('run', '--rev', 'candidate', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(self.cli(*argv)[0])
        self.assertTrue(self.cli(*argv)[0])
        self.cfg.file.write_text(self.cfg.file.read_text().replace(
            '[arms.candidate]\nrevision = "WORKTREE"', '[arms.candidate]\nrevision = "HEAD"'))
        self.assertTrue(self.cli(*argv)[0])
        rows = json.loads(self.cli('trend', '--json', '--arm', 'candidate')[1])
        self.assertEqual([r['arm'] for r in rows], ['candidate'] * 3)
        # HEAD and the clean worktree hold the same skill files: only the arm's setup changed.
        self.assertEqual([[c['field'] for c in r['changes']] for r in rows], [[], [], ['setup']])
        self.assertEqual(rows[2]['changes'][0]['to'], {'revision': 'HEAD'})
        self.assertIn('arm revision=WORKTREE→revision=HEAD', self.cli('trend', '--format', 'markdown')[1])

    def test_doctor_lists_the_arms_and_warns_about_a_broken_one(self):
        out = self.cli('doctor', '--no-probe')[1]
        self.assertIn('current (revision=HEAD)', out)
        self.cfg.file.write_text(self.cfg.file.read_text() + '\n[arms.broken]\nrevision = "no-such-ref"\n')
        self.assertIn("broken: revision 'no-such-ref'", self.cli('doctor', '--no-probe')[1])

    def test_trend_leaves_a_bare_revision_change_to_the_revision_column(self):
        for rev in ('HEAD', 'WORKTREE'):
            self.assertTrue(self.cli('run', '--rev', rev, '--case', 'demo-001', '--host', 'fake', '--n', '1')[0])
        rows = json.loads(self.cli('trend', '--json', '--arm', 'run')[1])
        self.assertEqual([r['revision']['name'] for r in rows], ['HEAD', 'WORKTREE'])
        self.assertEqual([r['changes'] for r in rows], [[], []])

    def test_sequential_compare_reads_named_arms(self):
        ok, out = self.cli('compare', '--base', 'current', '--head', 'candidate', '--case', 'demo-001',
                           '--host', 'fake', '--sequential', '--looks', '1,2', '--correction', 'none')
        self.assertTrue(ok, out)
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(summary['sequential']['cases']['demo-001']['fake']['looks'][0]['n'], 1)


FILES_ARMS = """
[arms.current]
revision = "HEAD"
files = ["AGENTS.md", "rules"]

[arms.candidate]
revision = "WORKTREE"
files = ["AGENTS.md", "rules"]
"""


class InstructionFileTests(FakeProject, unittest.TestCase):
    """`files` in an arm: instruction files copied from the arm's revision into each trial project."""

    def setUp(self):
        super().setUp()
        (self.root / 'AGENTS.md').write_text('Answer in English.\n')
        (self.root / 'rules').mkdir()
        (self.root / 'rules' / 'style.md').write_text('Keep it short.\n')
        self.cfg.file.write_text(self.cfg.file.read_text() + FILES_ARMS)
        commit_all(self.root, 'docs: add instructions')

    def run_dir(self, out):
        return Path(out.split('run directory (local only): ')[1].strip())

    def records(self, out):
        return [json.loads(line) for line in (self.run_dir(out) / 'records.jsonl').read_text().splitlines()]

    def test_each_arm_mounts_its_own_version_of_the_files(self):
        (self.root / 'AGENTS.md').write_text('Answer in Portuguese.\n')  # Uncommitted: only the worktree arm sees it.
        seen = []

        class Seeing(Fake):
            def command(self, trial):
                seen.append(trial.instructions)
                return super().command(trial)

        with mock.patch.object(hosts, 'get', lambda name: Seeing()):
            ok, out = self.cli('compare', '--base', 'current', '--head', 'candidate', '--case', 'demo-001',
                               '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        texts = {}
        for record in self.records(out):
            project = Path(record['trial_dir']) / 'project'
            texts[record['arm']] = (project / 'AGENTS.md').read_text()
            self.assertEqual((project / 'rules' / 'style.md').read_text(), 'Keep it short.\n')
            status = subprocess.run(['git', '-C', str(project), 'status', '--porcelain', '--untracked-files=all'],
                                    capture_output=True, text=True).stdout
            self.assertNotIn('AGENTS.md', status)  # The mounted files stay out of the fixture's status.
            self.assertEqual(record['status'], 'completed')
            self.assertTrue(record['pass'], record)  # preserved() does not count the mounted files.
        self.assertEqual(texts, {'current': 'Answer in English.\n', 'candidate': 'Answer in Portuguese.\n'})
        # pin() hashes the flags with a probe trial that mounts nothing.
        self.assertEqual([s for s in seen if s is not None], [['AGENTS.md', 'rules/style.md']] * 2)
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(summary['setups']['candidate']['files'], ['AGENTS.md', 'rules'])
        instructions = {arm: summary['revisions'][arm]['instructions'] for arm in ('current', 'candidate')}
        self.assertNotEqual(instructions['current'], instructions['candidate'])
        self.assertEqual(summary['label'], 'a/b')  # The skills match; the instruction files do not.

    def test_an_arm_without_skills_mounts_only_the_files(self):
        self.cfg.file.write_text(self.cfg.file.read_text() + '\n[arms.bare]\nrevision = "HEAD"\nskills = false\n'
                                 'files = ["AGENTS.md"]\n')
        ok, out = self.cli('compare', '--base', 'bare', '--head', 'current', '--case', 'demo-001', '--host', 'fake',
                           '--n', '1', '--dry-run')
        self.assertTrue(ok, out)
        self.assertIn('arm bare: revision=HEAD skills=false files=AGENTS.md', out)
        self.assertIn('bare=HEAD #0 trigger=auto', out)
        ok, out = self.cli('run', '--rev', 'bare', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        record = self.records(out)[0]
        self.assertEqual(record['trigger'], 'auto')
        self.assertTrue((Path(record['trial_dir']) / 'project' / 'AGENTS.md').is_file())
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(summary['revisions']['bare']['skills'], False)
        self.assertEqual(summary['skill_trees']['bare'], {'demo': None})

    def test_two_arms_without_skills_and_the_same_files_are_a_a(self):
        summary = {'arms': ['base', 'head'], 'revisions': {
            'base': {'name': 'HEAD', 'skills': False, 'tree': None, 'instructions': 'files:1'},
            'head': {'name': 'main', 'skills': False, 'tree': None, 'instructions': 'files:1'}}}
        self.assertEqual(report.label(summary), 'a/a')
        summary['revisions']['head']['instructions'] = 'files:2'
        self.assertEqual(report.label(summary), 'a/b')
        summary['revisions']['head'] = {'name': 'NONE', 'tree': None}
        self.assertEqual(report.label(summary), 'a/b')

    def test_a_fixture_that_writes_a_mounted_file_fails_before_any_trial(self):
        fixture = self.cfg.cases / 'demo' / 'demo-001' / 'fixture'
        fixture.mkdir()
        (fixture / 'AGENTS.md').write_text('fixture\n')
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--rev', 'candidate',
                             '--case', 'demo-001', '--host', 'fake', '--n', '1'])
        self.assertNotEqual(code, 0)
        self.assertIn('demo-001: AGENTS.md', err.getvalue())
        self.assertFalse(any(self.cfg.state.glob('*/records.jsonl')))
        doctor = json.loads(self.cli('doctor', '--no-probe', '--json')[1])
        clash = next(c for c in doctor['checks'] if c['check'] == 'arm files')
        self.assertEqual(clash['level'], 'fail')
        self.assertIn('current: demo-001 writes AGENTS.md', clash['detail'])

    def test_a_case_that_builds_a_mounted_file_is_a_harness_error(self):
        case_py = self.cfg.cases / 'demo' / 'demo-001' / 'case.py'
        case_py.write_text(case_py.read_text().replace("(project / 'README.md')", "(project / 'AGENTS.md')"))
        ok, out = self.cli('run', '--rev', 'candidate', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        record = self.records(out)[0]
        self.assertEqual(record['status'], 'harness_error')
        self.assertIn('already has AGENTS.md', record['errors'][0])

    def test_a_missing_or_unsafe_path_fails_before_any_trial_and_names_the_arm(self):
        for files, message in (('["MISSING.md"]', "'MISSING.md' does not exist"),
                               ('["evals"]', 'would mount evaluation inputs'),
                               ('["seatrial.toml"]', 'would mount evaluation inputs')):
            with self.subTest(files=files):
                self.cfg.file.write_text(self.cfg.file.read_text().split('\n[arms.broken]')[0]
                                         + f'\n[arms.broken]\nrevision = "WORKTREE"\nfiles = {files}\n')
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit):
                    cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--rev', 'broken', '--dry-run'])
                self.assertIn("arm 'broken'", err.getvalue())
                self.assertIn(message, err.getvalue())
        self.cfg.file.write_text(self.cfg.file.read_text().split('\n[arms.broken]')[0]
                                 + '\n[arms.broken]\nrevision = "HEAD"\nfiles = ["NEW.md"]\n')
        (self.root / 'NEW.md').write_text('not committed\n')
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            cli.main(['--no-color', '--config', str(self.cfg.file), 'run', '--rev', 'broken', '--dry-run'])
        self.assertIn("'NEW.md' is not in revision 'HEAD'", err.getvalue())

    def test_invalid_files_and_skills_values_are_configuration_errors(self):
        from seatrial import config
        for table, message in (('files = "AGENTS.md"', 'must be a list'),
                               ('files = ["/etc/passwd"]', 'inside the repository'),
                               ('files = ["../AGENTS.md"]', 'inside the repository'),
                               ('files = [".git/config"]', 'inside the repository'),
                               ('files = ["rules", "rules/style.md"]', 'is inside'),
                               ('files = ["a.md", "a.md/"]', 'listed twice'),
                               ('skills = "no"', 'must be true or false')):
            with self.subTest(table=table), self.assertRaises(config.ConfigError) as raised:
                config.from_dict({'arms': {'x': {'revision': 'HEAD', **__import__('tomllib').loads(table)}}},
                                 self.root)
            self.assertIn(message, str(raised.exception))
        with self.assertRaises(config.ConfigError) as raised:
            config.from_dict({'arms': {'x': {'revision': 'NONE', 'files': ['AGENTS.md']}}}, self.root)
        self.assertIn('skills = false', str(raised.exception))

    def test_a_linked_file_mounts_the_content_it_names_at_a_revision(self):
        (self.root / 'docs').mkdir()
        (self.root / 'docs' / 'agents.md').write_text('Linked rules.\n')
        (self.root / 'AGENTS.md').unlink()
        (self.root / 'AGENTS.md').symlink_to('docs/agents.md')
        (self.root / 'OUT.md').symlink_to('../outside.md')
        commit_all(self.root, 'docs: link the instructions')
        from seatrial import workspace
        with tempfile.TemporaryDirectory() as tmp:
            files, digest = workspace.mount_files('HEAD', ['AGENTS.md'], Path(tmp) / 'f')
            self.assertEqual(files, ['AGENTS.md'])
            self.assertFalse((Path(tmp) / 'f' / 'AGENTS.md').is_symlink())
            self.assertEqual((Path(tmp) / 'f' / 'AGENTS.md').read_text(), 'Linked rules.\n')
            _, worktree = workspace.mount_files('WORKTREE', ['AGENTS.md'], Path(tmp) / 'g')
            self.assertEqual(digest, worktree)  # A revision and its clean worktree hash alike.
            (self.root.parent / 'outside.md').write_text('outside\n')
            for revision in ('HEAD', 'WORKTREE'):
                with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, 'links outside the repository'):
                    workspace.mount_files(revision, ['OUT.md'], Path(tmp) / revision)

    def test_trend_marks_a_change_to_the_mounted_files(self):
        argv = ('run', '--rev', 'candidate', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(self.cli(*argv)[0])
        self.assertTrue(self.cli(*argv)[0])
        (self.root / 'AGENTS.md').write_text('Answer in Portuguese.\n')
        self.assertTrue(self.cli(*argv)[0])
        rows = json.loads(self.cli('trend', '--json', '--arm', 'candidate')[1])
        self.assertEqual([[c['field'] for c in r['changes']] for r in rows], [[], [], ['files_sha256']])
        self.assertTrue(rows[2]['files_sha256'].startswith('files:'))

    def test_doctor_warns_when_no_selected_host_reads_the_files(self):
        checks = {c['check']: c for c in json.loads(self.cli('doctor', '--no-probe', '--json')[1])['checks']}
        self.assertNotIn('arm current on claude', checks)  # Claude Code reads AGENTS.md too.
        claude = type(hosts.get('claude'))
        with mock.patch.object(claude, 'instruction_files', ('CLAUDE.md',)):
            checks = {c['check']: c for c in json.loads(self.cli('doctor', '--no-probe', '--json')[1])['checks']}
        self.assertIn('arm current on claude', checks)
        self.assertIn('claude reads none of the files arm current mounts', checks['arm current on claude']['detail'])
        self.assertNotIn('arm current on codex', checks)
        self.assertEqual(checks['arms']['level'], 'ok')
        self.assertIn('current (revision=HEAD files=AGENTS.md,rules)', checks['arms']['detail'])


class Reporting(Fake):
    """Reports the requested model as the session model, unless the model asks for a substitute."""

    def collect(self, trial):
        evidence = super().collect(trial)
        evidence['model'] = 'fake-fallback' if trial.model == 'fake-retired' else trial.model + '-20261101'
        return evidence


HOSTS_GET = hosts.get  # The registry lookup before a test patches it; it rejects unknown hosts.
MODEL_ARMS = """
[arms.large]
revision = "HEAD"
model = { fake = "fake-large" }

[arms.small]
revision = "HEAD"
model = { fake = "fake-small" }
"""


class ModelArmTests(FakeProject, unittest.TestCase):
    """Arms that differ in model: compare gives a model-vs-model verdict, run reports each model."""

    def setUp(self):
        super().setUp()
        self.cfg.file.write_text(self.cfg.file.read_text() + MODEL_ARMS)
        fake, real = Reporting(), HOSTS_GET
        patch = mock.patch.object(hosts, 'get', lambda name: fake if name == 'fake' else real(name))
        patch.start()
        self.addCleanup(patch.stop)

    def run_dir(self, out):
        return Path(out.split('run directory (local only): ')[1].strip())

    def records(self, work):
        return [json.loads(line) for line in (work / 'records.jsonl').read_text().splitlines()]

    def test_same_revision_two_models_gives_a_verdict_per_case_and_says_only_the_model_differs(self):
        ok, out = self.cli('compare', '--base', 'HEAD', '--head', 'HEAD', '--base-model', 'fake=fake-large',
                           '--head-model', 'fake=fake-small', '--skill', 'demo', '--host', 'fake', '--n', '2')
        self.assertTrue(ok, out)
        work = self.run_dir(out)
        self.assertEqual({(r['arm'], r['model'], r['reported_model']) for r in self.records(work)},
                         {('base', 'fake-large', 'fake-large-20261101'), ('head', 'fake-small', 'fake-small-20261101')})
        summary = json.loads((work / 'summary.json').read_text())
        self.assertEqual(summary['arm_models'], {'base': {'fake': 'fake-large'}, 'head': {'fake': 'fake-small'}})
        self.assertEqual(summary['label'], 'a/b')  # The same skills on two models is not a noise-floor run.
        self.assertNotIn('aa', summary)
        for case_id in ('demo-001', 'demo-002'):
            self.assertIn(summary['cases'][case_id]['hosts']['fake']['decision']['verdict'],
                          ('non-inferior', 'inconclusive'))
        comment = self.cli('report', str(work), '--format', 'comment')[1]
        self.assertIn('differ only in model (fake: fake-large (base) against fake-small (head))', comment)
        self.assertTrue(comment.startswith('**No sign that switching from fake-large to fake-small hurt')
                        or comment.startswith('**Too early to tell whether switching from fake-large to fake-small'),
                        comment)
        self.assertIn('**Next:**', comment)
        self.assertIn('\n\nThe arms ran the same skills', comment)

    def test_named_arms_carry_their_model_tables(self):
        ok, out = self.cli('compare', '--base', 'large', '--head', 'small', '--case', 'demo-001', '--host', 'fake',
                           '--n', '1', '--dry-run')
        self.assertTrue(ok, out)
        self.assertIn('arm large: revision=HEAD model=fake:fake-large', out)
        self.assertIn('demo-001 fake:fake-small small=HEAD #0', out)
        ok, out = self.cli('compare', '--base', 'large', '--head', 'small', '--case', 'demo-001', '--host', 'fake',
                           '--n', '1', '--head-model', 'fake=fake-tiny', '--model', 'fake=ignored', '--dry-run',
                           '--json')
        data = json.loads(out)
        self.assertEqual({t['arm']: t['model'] for t in data['trials']}, {'large': 'fake-large', 'small': 'fake-tiny'})
        self.assertEqual(data['setups']['small']['model'], {'fake': 'fake-tiny'})

    def test_a_trial_on_another_model_is_flagged_and_left_out_of_the_verdict(self):
        ok, out = self.cli('compare', '--base', 'large', '--head', 'HEAD', '--head-model', 'fake=fake-retired',
                           '--case', 'demo-001', '--host', 'fake', '--n', '2')
        self.assertTrue(ok, out)
        work = self.run_dir(out)
        head = [r for r in self.records(work) if r['arm'] == 'head']
        self.assertEqual({r['status'] for r in head}, {'wrong_model'})
        self.assertIn('requested model fake-retired, the host reported fake-fallback', head[0]['errors'][0])
        self.assertNotIn('assertions', head[0])
        result = json.loads((work / 'summary.json').read_text())['cases']['demo-001']['hosts']['fake']
        self.assertEqual(result['arms']['head']['valid'], 0)
        self.assertEqual(result['arms']['head']['statuses'], {'wrong_model': 2})
        self.assertEqual(result['decision']['verdict'], 'inconclusive')
        self.assertTrue(result['decision'].get('reason'))

    def test_a_run_over_two_models_doubles_the_plan_and_lists_each_model(self):
        argv = ('run', '--rev', 'HEAD', '--case', 'demo-001', '--host', 'fake', '--n', '2')
        single = json.loads(self.cli(*argv, '--dry-run', '--json')[1])
        ok, out = self.cli(*argv, '--model', 'fake=fake-a,fake-b', '--dry-run', '--json')
        self.assertTrue(ok, out)
        data = json.loads(out)
        self.assertEqual(data['count'], 2 * single['count'])
        self.assertEqual(data['arms'], ['fake-a', 'fake-b'])
        self.assertEqual(data['per_model'], {'fake:fake-a': 2, 'fake:fake-b': 2})
        repeated = json.loads(self.cli(*argv, '--model', 'fake=fake-a', '--model', 'fake=fake-b', '--dry-run',
                                       '--json')[1])
        self.assertEqual(repeated['per_model'], data['per_model'])  # Repeating a host adds its models.
        text = self.cli(*argv, '--model', 'fake=fake-a,fake-b', '--dry-run')[1]
        self.assertIn('fake:fake-a: 2 trials', text)
        self.assertIn('fake:fake-b: 2 trials', text)
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit):
            cli.main(['--config', str(self.cfg.file), *argv, '--model', 'fake=fake-a,fake-b', '--max-runs', '3',
                      '--dry-run'])
        self.assertIn('the plan has 4 trials, above max_runs = 3', err.getvalue())  # The cap counts every model.

    def test_a_run_over_two_models_reports_each_model_without_a_verdict(self):
        ok, out = self.cli('run', '--rev', 'HEAD', '--case', 'demo-001', '--host', 'fake', '--n', '1',
                           '--model', 'fake=fake-a,fake-b')
        self.assertTrue(ok, out)
        work = self.run_dir(out)
        self.assertEqual(sorted((r['arm'], r['model']) for r in self.records(work)),
                         [('fake-a', 'fake-a'), ('fake-b', 'fake-b')])
        summary = json.loads((work / 'summary.json').read_text())
        self.assertEqual(summary['arm_hosts'], {'fake-a': ['fake'], 'fake-b': ['fake']})
        result = summary['cases']['demo-001']['hosts']['fake']
        self.assertEqual(set(result['arms']), {'fake-a', 'fake-b'})
        self.assertNotIn('decision', result)
        self.assertIsNone(summary['label'])
        self.assertEqual(summary['skills'], {})
        self.assertIn('**no verdict** (one revision): 1', self.cli('report', str(work), '--format', 'comment')[1])
        rows = json.loads(self.cli('trend', '--json')[1])
        self.assertEqual(sorted((r['arm'], r['model'], r['verdict']) for r in rows),
                         [('fake-a', 'fake-a', None), ('fake-b', 'fake-b', None)])

    def test_a_single_model_run_keeps_its_summary_shape(self):
        ok, out = self.cli('run', '--rev', 'HEAD', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(ok, out)
        summary = json.loads((self.run_dir(out) / 'summary.json').read_text())
        self.assertEqual(set(summary), SUMMARY_KEYS - {'aa'})
        self.assertEqual(summary['arms'], ['run'])
        self.assertEqual(summary['setups'], {'run': {'name': None, 'role': 'run', 'revision': 'HEAD'}})
        self.assertEqual(list(summary['cases']['demo-001']['hosts']['fake']['arms']), ['run'])

    def test_model_flags_are_validated_before_any_trial(self):
        base = ('--case', 'demo-001', '--host', 'fake', '--dry-run')
        for argv, reason in ((('compare', '--base', 'HEAD', '--model', 'fake=a,b'), '--base-model and --head-model'),
                             (('compare', '--base', 'HEAD', '--head-model', 'fake'), 'use HOST=MODEL'),
                             (('compare', '--base', 'HEAD', '--head-model', 'nohost=x'), "unknown host 'nohost'"),
                             (('run', '--rev', 'small', '--model', 'fake=a,b'), "arm 'small' sets the model for fake")):
            err = io.StringIO()
            with self.subTest(reason=reason), contextlib.redirect_stdout(io.StringIO()), \
                    contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as raised:
                cli.main(['--no-color', '--config', str(self.cfg.file), *argv, *base])
            self.assertEqual(raised.exception.code, cli.EXIT['usage'])
            self.assertIn(reason, err.getvalue())

    def test_trend_marks_a_change_of_an_arm_model(self):
        argv = ('run', '--rev', 'small', '--case', 'demo-001', '--host', 'fake', '--n', '1')
        self.assertTrue(self.cli(*argv)[0])
        self.cfg.file.write_text(self.cfg.file.read_text().replace('"fake-small"', '"fake-smaller"'))
        self.assertTrue(self.cli(*argv)[0])
        rows = json.loads(self.cli('trend', '--json', '--arm', 'small')[1])
        self.assertEqual([sorted(c['field'] for c in r['changes']) for r in rows], [[], ['model', 'setup']])
        self.assertEqual(rows[1]['setup'], {'revision': 'HEAD', 'model': {'fake': 'fake-smaller'}})


class ModelMatchTests(unittest.TestCase):
    def test_full_names_dated_names_and_aliases_match(self):
        adapter = Fake()
        for requested, reported, matches in (('claude-haiku-5-5', 'claude-haiku-5-5', True),
                                             ('claude-haiku-5-5', 'claude-haiku-5-5-20261101', True),
                                             ('claude-opus-5-5', 'claude-opus-5-5[1m]', True),
                                             ('haiku', 'claude-haiku-5-5', True),
                                             ('claude-sonnet-5-5', 'claude-haiku-5-5', False),
                                             ('claude-haiku-5', 'claude-haiku-5-5', False),
                                             ('claude-sonnet-4', 'claude-sonnet-4-5-20250929', False),
                                             ('claude-haiku-5-5', 'claude-haiku-5-5@20261101', True),
                                             ('claude-haiku-5-5', 'us.anthropic.claude-haiku-5-5-20261101-v1:0', True),
                                             ('sonnet', 'claude-haiku-5-5', False)):
            with self.subTest(requested=requested, reported=reported):
                self.assertEqual(adapter.model_matches(requested, reported), matches)


class GitManifestTests(unittest.TestCase):
    """Read-only Git commands rewrite the index; only staging should count as a Git change."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.project = Path(scratch.name) / 'p'
        init_repo(self.project)
        (self.project / 'a.txt').write_text('one\n')
        (self.project / 'b.txt').write_text('same\n')
        commit_all(self.project, 'Initial')
        # An uncommitted edit right after the commit, as a case build leaves it. The index is
        # dated no later than its entry, so the entry is racily clean whatever the clock does,
        # and the next `git status` rewrites the index.
        recorded = (self.project / 'a.txt').stat().st_mtime_ns
        os.utime(self.project / '.git' / 'index', ns=(recorded, recorded))
        (self.project / 'a.txt').write_text('two\n')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.project), *args], check=True, capture_output=True,
                       env=git_environment(os.environ))

    def test_status_and_diff_leave_it_unchanged(self):
        before = runner._git_manifest(self.project)
        raw = manifest(self.project / '.git')
        # A touched file with unchanged content: `git status` refreshes its stat data and must
        # rewrite the index, whatever the file system's timestamp granularity.
        touched = (self.project / 'b.txt').stat().st_mtime_ns + 5_000_000_000
        os.utime(self.project / 'b.txt', ns=(touched, touched))
        self.git('status', '--short')
        self.git('diff')
        self.assertNotEqual(manifest(self.project / '.git'), raw, 'git status did not rewrite the index')
        self.assertEqual(runner._git_manifest(self.project), before)

    def test_empty_files_that_set_nothing_are_not_a_change(self):
        # Claude Code's Linux sandbox creates these empty at start-up, in every trial.
        before = runner._git_manifest(self.project)
        worktree = self.project / '.git' / 'config.worktree'
        alternates = self.project / '.git' / 'objects' / 'info' / 'alternates'
        worktree.write_text('')
        alternates.write_text('')
        self.assertEqual(runner._git_manifest(self.project), before)
        worktree.write_text('[core]\n\thooksPath = /tmp/hooks\n')
        self.assertNotEqual(runner._git_manifest(self.project), before)
        worktree.write_text('')
        alternates.write_text('/tmp/objects\n')
        self.assertNotEqual(runner._git_manifest(self.project), before)

    def test_other_empty_files_still_count(self):
        before = runner._git_manifest(self.project)
        (self.project / '.git' / 'index.lock').write_text('')
        self.assertNotEqual(runner._git_manifest(self.project), before)

    def test_staging_changes_it(self):
        before = runner._git_manifest(self.project)
        self.git('add', 'a.txt')
        self.assertNotEqual(runner._git_manifest(self.project), before)

    def test_hiding_a_change_from_git_status_changes_it(self):
        for flag in ('--assume-unchanged', '--skip-worktree'):
            with self.subTest(flag=flag):
                before = runner._git_manifest(self.project)
                self.git('update-index', flag, 'a.txt')
                self.assertNotEqual(runner._git_manifest(self.project), before)
                self.git('update-index', flag.replace('--', '--no-', 1), 'a.txt')


if __name__ == '__main__':
    unittest.main()
