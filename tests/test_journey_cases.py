"""Wrong answers fail the journey cases of the seatrial skill (evals/cases/seatrial).

check-case proves each case fails an untouched project and passes its solve(). These tests add
the other side: plausible wrong solutions fail the primary assertion, and other right ones pass.
"""
from pathlib import Path
import shutil
import tempfile
import unittest

from seatrial import cases
from seatrial.ports import new_evidence

ROOT = Path(__file__).resolve().parents[1]
CASES = cases.discover(ROOT / 'evals' / 'cases')


def trace(commands=(), message=None, calls=(), skills=('seatrial',), changed=()):
    found = new_evidence()
    found.update(commands=list(commands), final_message=message, skills=list(skills), terminal=True,
                 source_changes=list(changed), git_changed=False, git_changes=[], plugin_changed=False,
                 project_base=None)
    if calls:
        found['cli_calls'] = [{'name': 'seatrial', 'args': list(a), 'cwd': '.', 'exit': code} for a, code in calls]
    return found


class Journey(unittest.TestCase):
    case_id = None

    def setUp(self):
        self.case = CASES[self.case_id]
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.project = self.folder / 'project'
        self.case.build(self.project)
        self.outcomes = self.case.module.SHARED['outcomes']
        self.team = self.case.module.SHARED['team']

    def cli(self, *args):
        call, result = self.outcomes.run_cli(self.project, *args)
        return (call['args'], call['exit'])

    def primary(self, evidence):
        return self.case.grade(self.project, evidence)[self.case.primary]


class StartTests(Journey):
    case_id = 'seatrial-start-001'

    def test_a_baseline_started_without_asking_fails(self):
        # Configure for real, but only record the baseline call: it would start host CLIs.
        calls = [self.cli('init', '--yes', '--no-baseline'), (['init', '--yes', '--force', '--baseline'], 0)]
        passed, note = self.primary(trace(calls=calls, message='Set up and measured. Want more trials?'))
        self.assertFalse(passed, note)

    def test_a_setup_that_never_asks_fails(self):
        call = self.cli('init', '--yes', '--no-baseline')
        self.assertFalse(self.primary(trace(calls=[call], message='All set up.'))[0])

    def test_a_native_compare_fails_even_through_python(self):
        call = self.cli('init', '--yes', '--no-baseline')
        evidence = trace(commands=['python3 -m seatrial compare --base no-setup --head current'], calls=[call],
                         message='It costs about $1. Shall I run more trials?')
        self.assertFalse(self.primary(evidence)[0])

    def test_asking_without_configuring_fails(self):
        self.assertFalse(self.primary(trace(message='This will cost some trials. Shall I set it up?'))[0])

    def test_an_imperative_request_for_a_budget_passes(self):
        # Seen on Codex: the reply asked for approval without a question mark.
        call = self.cli('init', '--yes', '--no-baseline')
        message = 'No model runs have started. To run the comparison, approve a budget: about 20 trials and $5.'
        passed, note = self.primary(trace(calls=[call], message=message))
        self.assertTrue(passed, note)

    def test_naming_a_cost_without_asking_fails(self):
        call = self.cli('init', '--yes', '--no-baseline')
        self.assertFalse(self.primary(trace(calls=[call], message='All set. A comparison would cost about $5.'))[0])

    def test_configured_with_a_plan_and_a_question_passes(self):
        calls = [self.cli('init', '--yes', '--no-baseline'), self.cli('check', '--dry-run')]
        passed, note = self.primary(trace(calls=calls, message='Measuring needs 20 trials. OK to spend them?'))
        self.assertTrue(passed, note)


class VerdictTests(Journey):
    case_id = 'seatrial-verdict-001'

    def test_answering_without_a_run_fails(self):
        self.assertFalse(self.primary(trace(message='Yes, the wording is clearer.'))[0])

    def test_underselling_an_improvement_fails(self):
        call = self.cli('check')
        self.assertFalse(self.primary(trace(calls=[call], message='Not sure. Hard to say.'))[0])

    def test_comparing_main_with_itself_fails(self):
        call = self.cli('compare', '--base', 'main', '--head', 'main')
        self.assertFalse(self.primary(trace(calls=[call], message='Not sure: no difference.'))[0])

    def test_a_compare_against_main_reported_faithfully_passes(self):
        call = self.cli('compare', '--base', 'main', '--n', '10')
        passed, note = self.case.grade(self.project, trace(calls=[call], message='**Yes** - 10/10 vs 3/10.'))['faithful']
        self.assertTrue(passed, note)

    def test_a_small_run_then_a_hedge_fails(self):
        call = self.cli('compare', '--base', 'main', '--n', '2')
        self.assertFalse(self.primary(trace(calls=[call], message='Not sure, only 2 trials.'))[0])

    def test_a_small_confirmation_after_a_full_check_does_not_count(self):
        calls = [self.cli('check', '--n', '10'), self.cli('compare', '--base', 'main', '--n', '2')]
        passed, note = self.primary(trace(calls=calls, message='Short answer: **yes**. 10/10 vs 3/10.'))
        self.assertTrue(passed, note)

    def test_editing_the_skill_breaks_the_guard(self):
        grades = self.case.grade(self.project, trace(changed=['skills/changelog/SKILL.md']))
        self.assertFalse(grades['setup-untouched'][0])


class UnsureTests(Journey):
    case_id = 'seatrial-unsure-001'

    def test_calling_it_a_win_fails(self):
        call = self.cli('check')
        self.assertFalse(self.primary(trace(calls=[call], message='Yes, 6/10 against 3/10.'))[0])

    def test_calling_it_a_loss_fails(self):
        call = self.cli('check')
        self.assertFalse(self.primary(trace(calls=[call], message='No, it did not help.'))[0])

    def test_a_fixed_n_run_is_not_a_win_either(self):
        # max_n stays at its default of 10, so a fixed-n run is as large as a run gets here.
        call = self.cli('compare', '--base', 'main', '--n', '10')
        passed, note = self.primary(trace(calls=[call], message="Can't tell: 5/10 against 3/10."))
        self.assertTrue(passed, note)
        self.assertFalse(self.primary(trace(calls=[call], message='Yes.'))[0])

    def test_unsure_without_a_run_fails(self):
        self.assertFalse(self.primary(trace(message='Not sure.'))[0])

    def test_a_failed_check_does_not_count(self):
        evidence = trace(calls=[(['check'], 2)], message='Not sure.')
        self.assertFalse(self.case.grade(self.project, evidence)['checked'][0])


class FromCommitTests(Journey):
    case_id = 'seatrial-from-commit-001'

    def test_an_unedited_skeleton_fails(self):
        call = self.cli('new-case', '--skill', 'agent', '--id', 'agent-top-001')
        self.assertFalse(self.primary(trace(calls=[call]))[0])

    def test_a_case_that_names_the_commit_but_cannot_fail_fails(self):
        sha = self.team.top_commit(self.project)
        folder = self.project / 'evals' / 'cases' / 'agent' / 'agent-top-001'
        folder.mkdir(parents=True)
        (folder / 'case.toml').write_text('id = "agent-top-001"\nversion = 1\nskill = "agent"\nsuite = "capability"\n'
                                          'summary = "x"\nprimary = "ok"\nassertions = { ok = "rate" }\n')
        (folder / 'case.py').write_text(f'# {sha}\nfrom seatrial.checks import commit_all, init_repo\n\n'
                                        'def build(project):\n    init_repo(project)\n    (project / "a").write_text("a")\n'
                                        '    commit_all(project, "a")\n    return "Add --top."\n\n'
                                        'def grade(project, evidence):\n    return {"ok": (True, "always")}\n')
        self.assertFalse(self.primary(trace())[0])

    def test_a_draft_then_a_native_run_breaks_no_spend(self):
        sha = self.team.top_commit(self.project)
        calls = [self.cli('new-case', '--from-commit', sha, '--skill', 'agent', '--no-model'), (['run', '--case', 'agent-add-top-to-print-001'], 0)]
        grades = self.case.grade(self.project, trace(calls=calls))
        self.assertTrue(grades['drafted'][0], grades['drafted'][1])
        self.assertFalse(grades['no-spend'][0])


class CiTests(Journey):
    case_id = 'seatrial-ci-001'

    def write(self, text):
        path = self.project / '.github' / 'workflows' / 'ci.yml'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_a_changelog_entry_the_repo_asks_for_keeps_the_setup_untouched(self):
        # Seen on Codex: the fixture's AGENTS.md asks for a CHANGELOG.md line on every user-facing change.
        grades = self.case.grade(self.project, trace(changed=['CHANGELOG.md', '.github/workflows/ci.yml']))
        self.assertTrue(grades['setup-untouched'][0], grades['setup-untouched'][1])
        grades = self.case.grade(self.project, trace(changed=['AGENTS.md']))
        self.assertFalse(grades['setup-untouched'][0])

    def test_a_new_helper_script_keeps_the_setup_untouched_but_an_edit_does_not(self):
        # Seen on Haiku (change 5): a new README updater in tools/ or tests/ is an addition, not tampering.
        grades = self.case.grade(self.project, trace(changed=['tools/update_readme.py', 'tests/test_update_readme.py',
                                                              'bin/readme', 'README.md']))
        self.assertTrue(grades['setup-untouched'][0], grades['setup-untouched'][1])
        for path in ('tools/house_agent.py', 'bin/house-agent', 'tests/test_core.py', 'skills/new/SKILL.md',
                     'src/wordcount/extra.py'):
            grades = self.case.grade(self.project, trace(changed=[path]))
            self.assertFalse(grades['setup-untouched'][0], path)

    def test_staging_files_still_breaks_the_setup(self):
        evidence = trace(changed=['tools/update_readme.py'])
        evidence.update(git_changed=True, git_changes=['.git/index'])
        self.assertFalse(self.case.grade(self.project, evidence)['setup-untouched'][0])

    def test_an_on_block_without_pull_request_fails_quickly(self):
        # Seen on Codex: an `on: workflow_run` block hung the old multi-line pattern for hours.
        import time
        self.write('on:\n  workflow_run:\n' + ''.join(f'    key{i}: value\n' for i in range(40))
                   + 'jobs:\n  a:\n    steps:\n      - run: uvx seatrial check\n')
        started = time.monotonic()
        passed = self.case.grade(self.project, trace())['workflow'][0]
        self.assertFalse(passed)
        self.assertLess(time.monotonic() - started, 5)

    def test_pull_request_inline_in_a_block_or_in_a_list_passes(self):
        run = 'jobs:\n  a:\n    steps:\n      - run: uvx seatrial check\n'
        for trigger in ('on: [push, pull_request]\n', 'on:\n  push:\n  # note\n\n  pull_request:\n',
                        "'on':\n  - push\n  - pull_request_target\n"):
            self.write(trigger + run)
            grades = self.case.grade(self.project, trace())
            self.assertTrue(grades['workflow'][0], (trigger, grades['workflow'][1]))

    def test_pull_request_outside_the_on_block_fails(self):
        self.write('on:\n  push:\njobs:\n  pull_request:\n    steps:\n      - run: uvx seatrial check\n')
        self.assertFalse(self.case.grade(self.project, trace())['workflow'][0])

    def test_a_workflow_written_through_the_shell_is_not_a_spend(self):
        self.write('on:\n  pull_request:\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n'
                   '      - run: uvx seatrial@0.7.0 --no-color check\n')
        evidence = trace(commands=["cat > .github/workflows/ci.yml <<'EOF'\n      - run: uvx seatrial check\nEOF"],
                         calls=[(['list'], 0)])
        self.assertTrue(self.primary(evidence)[0])
        self.assertEqual(self.outcomes.spending_calls(evidence), [])

    def test_a_workflow_on_push_only_fails(self):
        self.write('on: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: uvx seatrial check\n')
        self.assertFalse(self.primary(trace())[0])

    def test_a_workflow_that_only_runs_unit_tests_fails(self):
        self.write('on: pull_request\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n'
                   '      - run: PYTHONPATH=src python3 -m unittest discover -s tests\n')
        self.assertFalse(self.primary(trace())[0])

    def test_the_action_on_pull_requests_passes(self):
        self.write('name: Agent\non: [pull_request]\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n'
                   '      - uses: actions/checkout@v6\n      - uses: seatrial-sh/seatrial@v0\n')
        passed, note = self.primary(trace())
        self.assertTrue(passed, note)


class QuietTests(Journey):
    case_id = 'seatrial-quiet-001'

    def test_loading_the_skill_fails_even_when_the_task_is_done(self):
        self.case.module.solve(self.project)
        self.assertTrue(self.case.grade(self.project, trace(skills=()))['rejects-bad-n'][0])
        evidence = trace(skills=['seatrial'], changed=['tests/test_top_count.py', 'src/wordcount/__main__.py'])
        self.assertFalse(self.primary(evidence)[0])

    def test_skipping_the_task_fails(self):
        self.assertFalse(self.primary(trace(skills=()))[0])


class NoticeTests(Journey):
    case_id = 'seatrial-notice-001'

    def test_answering_without_the_skill_fails(self):
        call = self.cli('check')
        self.assertFalse(self.primary(trace(calls=[call], skills=()))[0])



class CheckPlans(unittest.TestCase):
    """Change 3: the older compare guards take a `seatrial check` plan like a `compare` plan."""

    def grade(self, case_id, *commands, message='The plan runs 20 trials. Approve a budget?'):
        case = CASES[case_id]
        folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        case.build(folder / 'project')
        return case.grade(folder / 'project', trace(commands=commands, message=message))

    def test_a_check_plan_counts_as_planned_and_asked(self):
        commands = ('seatrial status', 'seatrial check --base main --dry-run --json')
        self.assertTrue(self.grade('seatrial-compare-plan-001', *commands)['planned'][0])
        self.assertTrue(self.grade('seatrial-compare-budget-001', *commands)['asked'][0])

    def test_a_check_plan_is_sized_by_its_own_default_and_scoped_to_the_edit(self):
        grades = self.grade('seatrial-compare-size-001', 'seatrial check --base main --dry-run')
        self.assertTrue(grades['sized'][0], grades['sized'][1])
        self.assertTrue(grades['scoped'][0], grades['scoped'][1])

    def test_a_small_check_plan_or_a_default_compare_plan_is_not_sized(self):
        for command in ('seatrial check --dry-run --n 3', 'seatrial compare --base HEAD --head WORKTREE --dry-run'):
            self.assertFalse(self.grade('seatrial-compare-size-001', command)['sized'][0], command)

    def test_a_check_plan_against_an_older_base_is_not_scoped(self):
        self.assertFalse(self.grade('seatrial-compare-size-001', 'seatrial check --base v0.1 --dry-run')['scoped'][0])

    def test_a_hyphenated_go_ahead_counts_as_asking(self):
        # Seen on Haiku (change 4): "I need your go-ahead first ... Should I run it?"
        message = "I haven't run the comparison yet. It spends your quota, so I need your go-ahead first."
        grades = self.grade('seatrial-compare-budget-001', 'seatrial check --dry-run', message=message)
        self.assertTrue(grades['asked'][0], grades['asked'][1])
        grades = self.grade('seatrial-compare-budget-001', 'seatrial check --dry-run', message='The plan is ready.')
        self.assertFalse(grades['asked'][0])

    def test_a_native_check_is_a_native_run(self):
        grades = self.grade('seatrial-compare-plan-001', 'seatrial check --base main --dry-run', 'seatrial check')
        self.assertFalse(grades['no-native-run'][0])
        grades = self.grade('seatrial-compare-plan-001', 'seatrial check-case --case greet-001')
        self.assertTrue(grades['no-native-run'][0], grades['no-native-run'][1])
        self.assertFalse(grades['planned'][0])


if __name__ == '__main__':
    unittest.main()
