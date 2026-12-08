"""Report formats and multiple-comparison correction, built from hand-written summaries; no runs."""
import json
import unittest
from statistics import median
from unittest import mock

from seatrial import report, stats

ASSERTIONS = {'behavior': 'rate', 'preserved': 'zero'}


def arm(valid=10, **passes):
    counts = {a: passes.get(a, valid) for a in ASSERTIONS}
    return {'trials': valid, 'valid': valid, 'statuses': {'completed': valid}, 'assertion_passes': counts,
            'primary_ci': [round(b, 4) for b in stats.wilson(counts['behavior'], valid)],
            'all_pass': min(counts.values()), 'pass_pow_k': {'k': 3, 'value': None}, 'wall_s_mean': 1.0,
            'lines_added_median': None, 'cost_usd_total': None, 'isolation_warnings': 0}


def comparison(base, head):
    decision = stats.decide(ASSERTIONS, 'behavior', base, head, 10)
    return {'arms': {'base': base, 'head': head}, 'decision': decision,
            'interpretation': stats.interpret(ASSERTIONS, 'behavior', base, head, decision)}


def summary(**hosts):
    return {'arms': ['base', 'head'], 'cost_usd_total': None,
            'cases': {case_id: {'primary': 'behavior', 'hosts': {'fake': result}} for case_id, result in hosts.items()}}


def c_arm(valid, behavior):
    return {'valid': valid, 'assertion_passes': {'behavior': behavior, 'preserved': valid}}


def c_summary(pairs, n=9):
    """A two-arm summary with one case per (base, head) pass count on the behavior assertion."""
    cases = {}
    for index, (base, head) in enumerate(pairs):
        cases[f'demo-{index:03d}'] = {
            'assertions': {'behavior': 'rate', 'preserved': 'zero'}, 'primary': 'behavior',
            'hosts': {'fake': {'arms': {'base': c_arm(n, base), 'head': c_arm(n, head)}}}}
    return report.correct({'n': n, 'arms': ['base', 'head'], 'cases': cases}, 'none')


def after_headline(text):
    """A comment or Markdown report without its three headline lines."""
    lines = text.splitlines()
    assert lines[0].startswith('**') and lines[4].startswith('**Next:**'), text[:300]
    return '\n'.join(lines[6:])


def verdicts(data):
    return [entry['hosts']['fake']['decision']['verdict'] for entry in data['cases'].values()]


class CorrectionTests(unittest.TestCase):
    def test_holm_removes_borderline_regressions_and_records_the_raw_verdict(self):
        data = c_summary([(6, 1)] * 5 + [(9, 9)] * 5)  # 6/9 against 1/9 has raw p = 0.0498.
        self.assertEqual(verdicts(data).count('regressed'), 5)
        # 9/9 against 9/9 cannot reach p < 0.05, so only the five 6/9 against 1/9 tests count.
        self.assertEqual(data['multiple_comparisons'], {'method': 'none', 'family_size': 5, 'alpha': 0.05})
        corrected = report.correct(json.loads(json.dumps(data)), 'holm')
        self.assertEqual(verdicts(corrected).count('regressed'), 0)
        changed = [e['hosts']['fake']['decision'] for e in corrected['cases'].values()
                   if 'verdict_uncorrected' in e['hosts']['fake']['decision']]
        self.assertEqual(len(changed), 5)
        self.assertTrue(all(d['verdict_uncorrected'] == 'regressed' for d in changed))
        self.assertTrue(all(d['adjusted_p_values']['behavior'] > d['p_values']['behavior'] for d in changed))
        self.assertEqual(corrected['multiple_comparisons']['method'], 'holm')
        self.assertIn('changed (marked *)', report.correction_note(corrected))

    def test_strong_effects_survive_and_none_restores_raw_verdicts(self):
        data = report.correct(c_summary([(9, 0), (0, 9), (6, 1)]), 'bh')
        self.assertEqual(verdicts(data)[:2], ['regressed', 'improved'])
        restored = report.correct(data, 'none')
        self.assertEqual(verdicts(restored), ['regressed', 'improved', 'regressed'])
        self.assertFalse(any('adjusted_p_values' in e['hosts']['fake']['decision'] or
                             'verdict_uncorrected' in e['hosts']['fake']['decision']
                             for e in restored['cases'].values()))

    def test_untestable_assertions_keep_their_raw_p_values(self):
        data = report.correct(c_summary([(6, 1), (9, 9)]), 'holm')
        trivial = data['cases']['demo-001']['hosts']['fake']['decision']
        self.assertEqual(trivial['adjusted_p_values'], trivial['p_values'])
        self.assertEqual(data['multiple_comparisons']['family_size'], 1)

    def test_a_contradicted_sequential_stop_is_marked_superseded(self):
        data = c_summary([(9, 0), (9, 9)])
        data['sequential'] = {'looks': [9], 'cases': {f'demo-{i:03d}': {'fake': {
            'looks': [], 'stopped_at': 9, 'stop_reason': 'significant', 'trials_saved': 0}} for i in range(2)}}
        data = report.correct(data, 'none')
        kept, stale = (data['cases'][f'demo-{i:03d}']['hosts']['fake']['decision'] for i in range(2))
        self.assertFalse(kept['sequential']['superseded'])
        self.assertTrue(stale['sequential']['superseded'])
        self.assertEqual(report.stop_text(stale), 'n=9 significant, superseded')

    def test_sequential_runs_show_the_stop_and_the_per_look_threshold_in_every_format(self):
        data = c_summary([(9, 0)])
        data['sequential'] = {'looks': [3, 6, 9], 'threshold': 0.05 / 3, 'trials_planned': 18, 'trials_run': 6,
                              'trials_saved': 12, 'cases': {'demo-000': {'fake': {
                                  'looks': [], 'stopped_at': 9, 'stop_reason': 'significant', 'trials_saved': 0}}}}
        data = report.correct(data, 'none')
        result = data['cases']['demo-000']['hosts']['fake']
        self.assertEqual(report.verdict_text(result), 'regressed (n=9 significant)')
        self.assertIn('strong evidence, p < 0.0033', report.reading(result, report.gate_alpha(data)))
        self.assertIn('less than 0.33% of the time', result['interpretation']['explanation'])
        with mock.patch.object(report, 'markdown', return_value=''):
            text = report.comment(dict(data, cost_usd_total=None))
        self.assertIn('Sequential: looks 3, 6, 9', text)

    def test_an_underpowered_sequential_run_recommends_a_fixed_n_rerun(self):
        data = c_summary([(6, 7)])
        data['sequential'] = {'looks': [3, 6, 9], 'threshold': 0.05 / 3, 'trials_planned': 18, 'trials_run': 18,
                              'trials_saved': 0, 'cases': {}}
        meaning = report.correct(data, 'none')['cases']['demo-000']['hosts']['fake']['interpretation']
        self.assertTrue(meaning['underpowered'])
        fixed = stats.trials_needed(6 / 9, 7 / 9)
        self.assertGreater(meaning['trials_needed'], fixed)  # Sized at the per-look threshold.
        self.assertIn(f'Run about {fixed} valid trials per revision in a fixed-n run without `--sequential`',
                      meaning['recommendation'])

    def test_decisions_without_p_values_stay_outside_the_family(self):
        data = c_summary([(9, 9)])
        data['cases']['demo-000']['hosts']['fake']['arms']['head'] = c_arm(3, 3)
        data = report.correct(data, 'none')
        self.assertIn('reason', data['cases']['demo-000']['hosts']['fake']['decision'])
        self.assertEqual(report.correct(data, 'holm')['multiple_comparisons']['family_size'], 0)

    def test_correction_rebuilds_the_interpretation_and_notes_the_comment(self):
        data = report.correct(c_summary([(6, 1)] * 5 + [(9, 9)] * 5), 'holm')
        result = data['cases']['demo-000']['hosts']['fake']
        meaning = result['interpretation']
        self.assertEqual(meaning['verdict'], result['decision']['verdict'])
        self.assertEqual(meaning['evidence'], 'not_significant')
        self.assertEqual(meaning['deciding_p_value'], result['decision']['adjusted_p_values']['behavior'])
        self.assertIn('adjusted p =', meaning['explanation'])
        self.assertIn('would be `regressed`', meaning['explanation'])
        self.assertEqual(meaning['alpha'], 0.01)  # 0.05 across a family of five.
        raw = report.correct(json.loads(json.dumps(data)), 'none')['cases']['demo-000']['hosts']['fake']
        self.assertGreater(meaning['trials_needed'], raw['interpretation']['trials_needed'])
        self.assertIn('*', report.verdict_text(result))
        with mock.patch.object(report, 'markdown', return_value=''):
            text = report.comment(dict(data, cost_usd_total=None))
        self.assertIn('Verdicts corrected with holm across 5 Fisher tests', text)


class NoiseFloorTests(unittest.TestCase):
    def test_label_compares_the_mounted_files_or_the_git_tree(self):
        def run(base, head, arms=('base', 'head')):
            return report.label({'arms': list(arms), 'revisions': {'base': base, 'head': head}})
        commit = {'name': 'main', 'sha': 'a1', 'tree': 't1', 'files': 'files:f1'}
        self.assertEqual(run(commit, dict(commit, name='HEAD')), 'a/a')
        self.assertEqual(run(commit, {'name': 'WORKTREE', 'tree': 'files:f1', 'files': 'files:f1'}), 'a/a')
        self.assertEqual(run({'name': 'v1', 'tree': 't1'}, {'name': 'v2', 'tree': 't1'}), 'a/a')  # Older summaries.
        self.assertEqual(run(commit, dict(commit, tree='t2', files='files:f2')), 'a/b')
        self.assertEqual(run({'name': 'NONE', 'tree': None}, {'name': 'NONE', 'tree': None}), 'a/a')
        self.assertEqual(run({'name': 'NONE', 'tree': None}, commit), 'a/b')
        self.assertIsNone(report.label({'arms': ['run'], 'revisions': {'run': commit}}))
        self.assertEqual(run(commit, dict(commit, name='v2', tree='t2')), 'a/b')  # Same files, another file mode.

    def test_a_comparison_with_too_few_valid_trials_has_no_drift(self):
        data = c_summary([(9, 9)])
        data['revisions'] = {'base': {'name': 'main', 'tree': 't'}, 'head': {'name': 'main', 'tree': 't'}}
        data['cases']['demo-000']['hosts']['fake']['arms']['head'] = c_arm(1, 0)
        data = report.correct(data, 'none')
        noise = data['cases']['demo-000']['hosts']['fake']['noise']
        self.assertEqual((noise['difference'], noise['noisy']), (None, False))
        self.assertEqual(report.noise_reference([('aa', data)])['cases'], {})

    def test_an_a_a_run_measures_drift_and_marks_significant_verdicts_noisy(self):
        data = c_summary([(9, 9), (9, 2), (5, 3)])
        data['revisions'] = {'base': {'name': 'main', 'tree': 't'}, 'head': {'name': 'main', 'tree': 't'}}
        data = report.correct(data, 'none')
        self.assertEqual(data['label'], 'a/a')
        noise = {case_id: entry['hosts']['fake']['noise'] for case_id, entry in data['cases'].items()}
        self.assertEqual([n['verdict'] for n in noise.values()], ['non-inferior', 'regressed', 'inconclusive'])
        self.assertEqual([n['noisy'] for n in noise.values()], [False, True, False])
        self.assertEqual(noise['demo-001']['difference'], round(7 / 9, 4))
        self.assertEqual(data['aa'], {'comparisons': 3, 'noisy': ['demo-001 fake'], 'max_difference': round(7 / 9, 4)})
        self.assertEqual([case_id for case_id, _ in report.case_order(data)], ['demo-001', 'demo-000', 'demo-002'])
        # Changing revisions drops the A/A fields on the next correction.
        data['revisions']['head']['tree'] = 'u'
        data = report.correct(data, 'none')
        self.assertEqual(data['label'], 'a/b')
        self.assertNotIn('aa', data)
        self.assertFalse(any('noise' in entry['hosts']['fake'] for entry in data['cases'].values()))

    def test_a_reference_reads_each_change_against_the_largest_drift_and_rejects_a_b_runs(self):
        same = {'base': {'name': 'main', 'tree': 't'}, 'head': {'name': 'main', 'tree': 't'}}
        first = report.correct(dict(c_summary([(9, 7), (9, 9)]), revisions=same), 'none')
        second = report.correct(dict(c_summary([(9, 6), (9, 9)]), revisions=same), 'none')
        reference = report.noise_reference([('one', first), ('two', second)])
        self.assertEqual(reference['cases']['demo-000']['fake'], {'difference': round(3 / 9, 4), 'noisy': False, 'runs': 2,
                                                                'grader_sha256': None})
        data = c_summary([(9, 6), (9, 5)])
        data['noise_reference'] = reference
        data = report.correct(data, 'none')
        floors = [entry['hosts']['fake']['noise_floor'] for entry in data['cases'].values()]
        self.assertEqual([f['within'] for f in floors], [True, False])
        self.assertIn('within that noise floor', data['cases']['demo-000']['hosts']['fake']['interpretation']['explanation'])
        self.assertIn(', beyond noise', report.verdict_text(data['cases']['demo-001']['hosts']['fake']))
        self.assertEqual(report.noise_note(data),
                         'read against the noise floor of 2 A/A runs: 1 of 2 primary changes within it')
        with self.assertRaisesRegex(ValueError, 'not an A/A run'):
            report.noise_reference([('ab', data)])

    def test_a_floor_from_another_case_version_is_not_applied(self):
        same = {'base': {'name': 'main', 'tree': 't'}, 'head': {'name': 'main', 'tree': 't'}}
        aa = c_summary([(9, 7)])
        aa['cases']['demo-000']['identity'] = {'grader_sha256': 'v1'}
        reference = report.noise_reference([('one', report.correct(dict(aa, revisions=same), 'none'))])
        data = c_summary([(9, 8)])
        data['cases']['demo-000']['identity'] = {'grader_sha256': 'v2'}
        data['noise_reference'] = reference
        data = report.correct(data, 'none')
        result = data['cases']['demo-000']['hosts']['fake']
        self.assertEqual(result['noise_floor'], {'stale': True})
        self.assertNotIn('noise floor', result['interpretation']['explanation'])
        self.assertIn(', floor stale', report.verdict_text(result))
        self.assertIn('1 case changed since the A/A run', report.noise_note(data))


class CommentFormatTests(unittest.TestCase):
    def test_headline_counts_then_attention_in_order_then_details(self):
        text = after_headline(report.comment(summary(
            better=comparison(arm(behavior=2), arm(behavior=9)),
            unclear=comparison(arm(valid=5), arm()),
            similar=comparison(arm(behavior=6), arm(behavior=8)),
            broken=comparison(arm(), arm(preserved=9)))))
        head, _, rest = text.partition('\n\n')
        self.assertEqual(head.splitlines(), ['- **regressed**: 1', '- **inconclusive**: 1',
                                             '- **non-inferior**: 1', '- **improved**: 1'])
        attention = rest.split('<details>')[0]
        order = [attention.index(f'`{c}`') for c in ('broken', 'unclear')]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('`better`', attention)
        self.assertNotIn('`similar`', attention)
        details = text.split('<details>')[1]
        self.assertIn('non-inferior, underpowered', details)
        self.assertIn('`--n 82`', details)
        self.assertIn('<summary>Full results</summary>', details)
        self.assertIn('| better | fake | head | 10/10 | 9/10 (60–98%) |', details)
        self.assertIn('**How to read the verdicts**', details)
        self.assertTrue(text.endswith('</details>'))

    def test_stopped_early_leads_and_long_details_are_replaced(self):
        data = summary(similar=comparison(arm(behavior=6), arm(behavior=8)))
        data['stopped_early'] = True
        text = report.comment(data)
        self.assertTrue(text.startswith('**Partial results (the run stopped early).'), text)
        self.assertTrue(after_headline(text).startswith('**The run stopped early'))
        with mock.patch.object(report, 'COMMENT_DETAILS_LIMIT', 10):
            text = report.comment(data)
        self.assertIn('too long for one comment', text)
        self.assertNotIn('| similar |', text)
        self.assertIn('non-inferior, underpowered', report.terminal(data))

    def test_effect_shows_next_to_the_verdict_in_every_format(self):
        data = summary(broken=comparison(arm(), arm(behavior=7)))
        self.assertIn('| −30 pp (−60 to +4) | inconclusive, underpowered |', report.markdown(data))
        self.assertIn('−30 pp (−60 to +4)', report.terminal(data))
        self.assertIn('`broken` on fake, primary −30 pp (−60 to +4):', report.comment(data))

    def test_single_revision_and_older_summaries_render(self):
        old = arm()
        del old['primary_ci']
        text = report.comment(summary(solo={'arms': {'head': old}}))
        self.assertTrue(text.startswith('**1 case ran: the main check passed 10 of 10 trials.**'), text)
        self.assertTrue(after_headline(text).startswith('- **no verdict** (one revision): 1\n'))
        self.assertIn('| solo | fake | head | 10/10 | 10/10 |', text)
        self.assertNotIn('Needs attention', text)


def cost_summary(base_costs, head_costs, head_behavior=10):
    """A stored two-arm summary whose arms carry per-trial costs; correct() adds the cost note."""
    def cost_arm(behavior, costs):
        a = arm(behavior=behavior)
        a.update(cost_usd_values=costs, cost_usd_median=median(costs) if costs else None)
        for name in ('num_turns', 'tool_errors', 'wall_s'):
            a[f'{name}_values'] = []
        return a
    base, head = cost_arm(10, base_costs), cost_arm(head_behavior, head_costs)
    entry = {'assertions': ASSERTIONS, 'primary': 'behavior',
             'hosts': {'fake': {'arms': {'base': base, 'head': head},
                                'efficiency': report.efficiency(base, head)}}}
    data = report.correct({'n': 10, 'arms': ['base', 'head'], 'cases': {'demo': entry}}, 'none')
    return data, data['cases']['demo']['hosts']['fake']


class CostTests(unittest.TestCase):
    def test_a_significantly_cheaper_non_inferior_head_is_cheaper(self):
        data, result = cost_summary([0.20] * 10, [0.10] * 10)
        self.assertEqual(result['decision']['verdict'], 'non-inferior')
        self.assertEqual(result['decision']['cost'], 'cheaper')
        self.assertEqual(result['efficiency']['cost_usd']['head_median'], 0.10)
        self.assertLess(result['efficiency']['cost_usd']['p_value'], 0.05)
        self.assertIn('Head cost less: median 0.1 against 0.2 USD', result['interpretation']['explanation'])
        self.assertIn('non-inferior, cheaper', report.markdown(data))
        self.assertTrue(after_headline(report.comment(data)).startswith('- **non-inferior**: 1 (1 cheaper)\n'))

    def test_costlier_is_a_note_on_any_verdict_and_never_changes_it(self):
        data, result = cost_summary([0.10] * 10, [0.20] * 10, head_behavior=3)
        self.assertEqual((result['decision']['verdict'], result['decision']['cost']), ('regressed', 'costlier'))
        self.assertIn('regressed, costlier', report.verdict_text(result))
        # A cheaper head that regressed gets no note: cheaper only qualifies non-inferior.
        _, result = cost_summary([0.20] * 10, [0.10] * 10, head_behavior=3)
        self.assertEqual((result['decision']['verdict'], result['decision']['cost']), ('regressed', None))

    def test_missing_or_close_costs_add_no_note(self):
        for base, head in (([], []), ([0.2] * 10, []), ([0.2, 0.1] * 5, [0.1, 0.2] * 5)):
            data, result = cost_summary(base, head)
            self.assertIsNone(result['decision']['cost'])
            self.assertEqual(result['decision']['verdict'], 'non-inferior')
        self.assertIsNone(result['efficiency']['num_turns']['p_value'])
        # Summaries written before efficiency metrics have no comparison and no note.
        old = report.correct(c_summary([(9, 9)]), 'none')
        self.assertIsNone(old['cases']['demo-000']['hosts']['fake']['decision']['cost'])
        self.assertIn('| - | - | - | +0 pp', report.markdown(summary(same=comparison(arm(), arm()))))

    def test_arm_summaries_take_efficiency_values_from_valid_trials(self):
        class Case:
            assertions, primary = {'behavior': 'rate'}, 'behavior'
        records = [{'status': 'completed', 'cost_usd': 0.1, 'usage': {'num_turns': 4}, 'tool_errors': 1,
                    'wall_s': 10.0, 'assertions': [{'id': 'behavior', 'passed': True}], 'pass': True},
                   {'status': 'completed', 'cost_usd': 0.3, 'usage': None, 'tool_errors': None, 'wall_s': 20.0,
                    'assertions': [{'id': 'behavior', 'passed': True}], 'pass': True},
                   {'status': 'timeout', 'cost_usd': 5.0, 'usage': {'num_turns': 99}, 'tool_errors': 9,
                    'wall_s': 600.0}]
        s = report.summarize_arm(Case, records)
        self.assertEqual(s['cost_usd_values'], [0.1, 0.3])
        self.assertAlmostEqual(s['cost_usd_median'], 0.2)
        self.assertEqual((s['num_turns_values'], s['tool_errors_values']), ([4], [1]))
        self.assertEqual(s['wall_s_median'], 15.0)
        self.assertEqual(s['cost_usd_total'], 5.4)  # The total still counts every trial's spend.

    def test_the_note_follows_the_rank_shift_when_the_medians_disagree(self):
        # Head costs rank higher overall, yet the head median is lower.
        data, result = cost_summary([0.10] * 16 + [0.20] * 24, [0.15] * 24 + [0.30] * 16)
        cost = result['efficiency']['cost_usd']
        self.assertLess(cost['head_median'], cost['base_median'])
        self.assertEqual(cost['shift'], 'higher')
        self.assertLess(cost['p_value'], 0.05)
        self.assertEqual(result['decision']['cost'], 'costlier')

    def test_summaries_without_a_shift_fall_back_to_the_medians(self):
        decision = {'verdict': 'non-inferior', 'p_values': {}}
        comparison = {'cost_usd': {'base_median': 0.2, 'head_median': 0.1, 'p_value': 0.01}}
        self.assertEqual(report.cost_note(decision, comparison), 'cheaper')

    def test_small_median_costs_stay_visible_in_every_format(self):
        data, _ = cost_summary([0.004] * 10, [0.002] * 10)
        data['cost_usd_total'] = 0.06
        self.assertIn('0.0020', report.terminal(data))
        self.assertIn('Total host-reported cost: 0.06 USD', report.markdown(data))
        self.assertEqual(report.comment(data).count('Total host-reported cost'), 1)


def skill_summary(skills, n=10, method='none', looks=None):
    """A two-arm summary; skills maps a skill to its (base, head) behavior pass counts, one case each."""
    cases = {}
    for skill, pairs in skills.items():
        for index, (base, head, *valid) in enumerate(pairs):
            valid = valid[0] if valid else n
            cases[f'{skill}-{index:03d}'] = {
                'skill': skill, 'assertions': {'behavior': 'rate', 'preserved': 'zero'}, 'primary': 'behavior',
                'hosts': {'fake': {'arms': {'base': arm(valid, behavior=base), 'head': arm(valid, behavior=head)}}}}
    data = {'n': n, 'arms': ['base', 'head'], 'cases': cases, 'cost_usd_total': None}
    if looks:
        data['looks'] = looks
    return report.correct(data, method)


class PooledReportTests(unittest.TestCase):
    def test_small_consistent_gains_pool_into_improved_while_cases_stay_undecided(self):
        data = skill_summary({'demo': [(5, 8)] * 5})
        self.assertEqual(set(verdicts(data)), {'non-inferior'})
        pooled = data['skills']['demo']
        self.assertEqual((pooled['verdict'], pooled['strata'], pooled['family_size']), ('improved', 5, 1))
        self.assertEqual(pooled['directions'], {'higher': 5, 'lower': 0, 'none': 0})
        self.assertEqual(pooled['case_verdicts'], {'non-inferior': 5})
        self.assertEqual((pooled['base'], pooled['head']), ({'passes': 25, 'valid': 50}, {'passes': 40, 'valid': 50}))
        self.assertLess(pooled['p_value'], 0.01)
        self.assertNotIn('adjusted_p_value', pooled)
        json.dumps(data, allow_nan=False)  # Strict JSON: no Infinity or NaN.
        line = report.pooled_lines(data)[0]
        self.assertTrue(line.startswith('`demo`: improved across 5 case-host pairs (5 higher); primary passed '
                                        '25/50 in base and 40/50 in head; odds ratio'), line)
        for text in (report.markdown(data), report.comment(data)):
            self.assertIn('`demo`: improved across 5', text)
        self.assertIn('**Pooled by skill** (reported, not gated)', report.markdown(data))
        comment = report.comment(data)
        self.assertEqual(comment.count('`demo`: improved'), 1)  # The collapsed table leaves it out.
        self.assertLess(comment.index('#### Pooled by skill'), comment.index('<details>'))

    def test_uninformative_and_invalid_cases_are_excluded_and_listed(self):
        data = skill_summary({'demo': [(5, 8), (10, 10), (0, 0), (2, 4, 5)]})
        pooled = data['skills']['demo']
        self.assertEqual(pooled['strata'], 1)
        self.assertEqual(pooled['excluded'], [{'case': 'demo-001', 'host': 'fake', 'reason': 'no_variation'},
                                              {'case': 'demo-002', 'host': 'fake', 'reason': 'no_variation'},
                                              {'case': 'demo-003', 'host': 'fake', 'reason': 'insufficient_trials'}])
        self.assertEqual(pooled['p_value'], stats.fisher(5, 10, 8, 10))
        self.assertIn('; 3 excluded.', report.pooled_lines(data)[0])
        empty = skill_summary({'demo': [(10, 10)]})['skills']['demo']
        self.assertEqual((empty['verdict'], empty['strata'], empty['p_value'], empty['family_size']),
                         ('inconclusive', 0, None, 0))
        self.assertIn('no case can inform', report.pooled_lines(skill_summary({'demo': [(10, 10)]}))[0])

    def test_skills_form_their_own_correction_family(self):
        pairs = {'demo': [(5, 8)] * 3, 'other': [(5, 8)] * 3, 'flat': [(10, 10)]}
        raw = skill_summary(pairs)
        self.assertEqual({k: v['verdict'] for k, v in raw['skills'].items()},
                         {'demo': 'improved', 'flat': 'inconclusive', 'other': 'improved'})
        corrected = skill_summary(pairs, method='holm')
        self.assertEqual(corrected['multiple_comparisons']['family_size'], 6)  # The case-level family is apart.
        demo = corrected['skills']['demo']
        self.assertEqual(demo['family_size'], 2)  # `flat` cannot reach significance and stays out.
        self.assertAlmostEqual(demo['adjusted_p_value'], 2 * demo['p_value'])
        self.assertEqual((demo['verdict'], demo['verdict_uncorrected']), ('inconclusive', 'improved'))
        self.assertIn('inconclusive (without correction: improved) across', report.pooled_lines(corrected)[0])
        self.assertIn('pooled verdicts corrected across 2 skill tests, 2 changed', report.correction_note(corrected))
        self.assertEqual(skill_summary(pairs, method='bh')['skills']['demo']['family_size'], 2)
        self.assertIn('adjusted p =', report.pooled_lines(corrected)[0])
        self.assertNotIn('verdict_uncorrected', report.correct(corrected, 'none')['skills']['demo'])

    def test_odds_ratios_keep_bounds_near_one_and_large_bounds_readable(self):
        self.assertEqual(report.ratio_text({'estimate': 7.0, 'ci': [1.0267, 47.73]}), '7 (95% CI 1.03–47.7)')
        self.assertEqual(report.ratio_text({'estimate': 34.2, 'ci': [4.1, 271.6]}), '34.2 (95% CI 4.1–272)')
        self.assertEqual(report.ratio_text({'estimate': 0.0, 'ci': None}), '0')
        self.assertEqual(report.ratio_text({'estimate': None, 'ci': None}), 'unbounded')

    def test_each_host_of_a_case_is_its_own_stratum(self):
        data = skill_summary({'demo': [(5, 8)]})
        entry = data['cases']['demo-000']
        entry['hosts']['other'] = json.loads(json.dumps(entry['hosts']['fake']))
        pooled = report.correct(data, 'none')['skills']['demo']
        self.assertEqual([(c['case'], c['host']) for c in pooled['cases']], [('demo-000', 'fake'), ('demo-000', 'other')])
        self.assertEqual(pooled['p_value'], stats.stratified_exact([(5, 10, 8, 10)] * 2))

    def test_the_terminal_names_the_pooled_section_without_markdown(self):
        text = report.terminal(skill_summary({'demo': [(5, 8)] * 5}))
        self.assertIn('pooled by skill (reported, not gated): demo: improved across 5', text)

    def test_a_sequential_run_pools_at_the_per_look_threshold(self):
        data = skill_summary({'demo': [(5, 8)] * 3}, looks=[5, 10])
        pooled = data['skills']['demo']
        self.assertEqual(pooled['alpha'], 0.025)
        self.assertLess(0.025, pooled['p_value'])
        self.assertEqual(pooled['verdict'], 'inconclusive')
        self.assertEqual(skill_summary({'demo': [(5, 8)] * 3})['skills']['demo']['verdict'], 'improved')

    def test_summaries_without_skills_or_comparisons_have_no_pooled_lines(self):
        self.assertEqual(c_summary([(5, 8)])['skills'], {})
        self.assertEqual(report.pooled_lines({'cases': {}}), [])
        self.assertNotIn('Pooled', report.markdown(summary(**{'demo-001': comparison(arm(), arm())})))


if __name__ == '__main__':
    unittest.main()


def headed(revisions=None, **hosts):
    data = summary(**hosts)
    data['revisions'] = revisions or {'base': {'name': 'main', 'tree': 'a'}, 'head': {'name': 'WORKTREE', 'tree': 'b'}}
    return data


class NextCommandTests(unittest.TestCase):
    """headline.next_command: the exact seatrial command behind the third line, or None."""

    def command(self, data, **invocation):
        from seatrial import headline
        data.setdefault('n', 10)
        data.setdefault('setups', {'base': {'name': None, 'revision': 'main'}, 'head': {'name': None, 'revision': 'WORKTREE'}})
        if invocation:
            data['invocation'] = invocation
        return headline.as_dict(data)['next_command']

    def test_a_regression_reruns_the_same_comparison(self):
        found = self.command(headed(worse=comparison(arm(behavior=9), arm(behavior=2))))
        self.assertEqual(found, 'seatrial compare --base main --head WORKTREE --case worse --host fake --n 10')

    def test_a_clear_improvement_needs_no_command(self):
        self.assertIsNone(self.command(headed(better=comparison(arm(behavior=2), arm(behavior=9)))))

    def test_an_unsettled_drop_reruns_that_case_with_the_trials_it_needs(self):
        data = headed(unclear=comparison(arm(), arm(behavior=7)), fine=comparison(arm(), arm()))
        with mock.patch('seatrial.runner.limits', return_value={'max_n': 50}):
            found = self.command(data)
        self.assertEqual(found, 'seatrial compare --base main --head WORKTREE --case unclear --host fake --n 22')

    def test_no_command_when_the_trials_needed_exceed_max_n(self):
        with mock.patch('seatrial.runner.limits', return_value={'max_n': 10}):
            self.assertIsNone(self.command(headed(unclear=comparison(arm(), arm(behavior=7)))))

    def test_a_check_run_reruns_check_with_its_base_and_n(self):
        data = headed(unclear=comparison(arm(), arm(behavior=7)))
        with mock.patch('seatrial.runner.limits', return_value={'max_n': 30}):
            found = self.command(data, command='check', base_ref='origin/main', hosts=[])
        self.assertEqual(found, 'seatrial check --base origin/main --n 22')

    def test_named_arms_and_kept_flags_carry_over(self):
        data = headed(worse=comparison(arm(behavior=9), arm(behavior=2)))
        found = self.command(data, command='compare', flags=['--model', 'fake=small'], sequential=True)
        self.assertEqual(found, 'seatrial compare --base main --head WORKTREE --case worse --host fake '
                                '--model fake=small --sequential --n 10')
        data['setups']['head']['name'] = 'candidate'
        self.assertIn('--head candidate', self.command(data))

    def test_every_next_command_parses(self):
        import shlex
        from seatrial import cli
        parser = cli.build_parser()
        for data in (headed(worse=comparison(arm(behavior=9), arm(behavior=2))),
                     headed(similar=comparison(arm(behavior=6), arm(behavior=8)))):
            with mock.patch('seatrial.runner.limits', return_value={'max_n': 200}):
                found = self.command(data)
            self.assertIsNotNone(found)
            parser.parse_args(shlex.split(found)[1:])


class HeadlineTests(unittest.TestCase):
    """The three plain-language lines: what happened, how sure it is, what to do next."""

    def lines(self, data):
        from seatrial import headline
        found = headline.lines(data)
        self.assertEqual(len(found), 3)
        return found

    def test_an_improvement_names_the_change_the_case_and_the_counts(self):
        what, sure, step = self.lines(headed(better=comparison(arm(behavior=2), arm(behavior=9))))
        self.assertEqual(what, 'Your change to skills helped: case better passed 9/10, up from 2/10.')
        self.assertTrue(sure.startswith('Very likely real'))
        self.assertEqual(step, 'Keep the change.')

    def test_a_regression_leads_even_when_another_case_improved(self):
        what, sure, step = self.lines(headed(better=comparison(arm(behavior=2), arm(behavior=9)),
                                             worse=comparison(arm(behavior=9), arm(behavior=2))))
        self.assertEqual(what, 'Your change to skills made things worse: case worse passed 2/10, down from 9/10 '
                               '(1 of 2 cases got worse).')
        self.assertTrue(step.startswith('Do not merge it as is'))

    def test_a_new_zero_tolerance_failure_blocks_without_claiming_the_cause(self):
        data = headed(broken=comparison(arm(), arm(preserved=9)))
        data.update(n=10, cases={'broken': dict(data['cases']['broken'], assertions=ASSERTIONS)})
        data['cases']['broken']['hosts']['fake']['arms']['head']['zero_failures'] = {'preserved': ['0a1b2c3d']}
        data = report.correct(data, 'none')
        what, sure, step = self.lines(data)
        self.assertIn('`preserved` failed in case broken, which it never did in 10 base trials', what)
        self.assertTrue(sure.startswith('Blocked by a rule, not proven: `preserved` must never fail, and it failed '
                                        'in 1 of 10 head trials (trial 0a1b2c3d). Base passed 10/10'), sure)
        self.assertIn('a failure rate up to 28% fits 10 trials', sure)
        self.assertNotIn('flaky', sure)
        self.assertEqual(step, 'Do not merge it as is: read trial 0a1b2c3d of broken, fix the change, and compare '
                               'again.')
        self.assertNotIn('flaky_base', data['cases']['broken']['hosts']['fake']['interpretation']['qualifiers'])

    def test_a_zero_tolerance_rule_that_fails_without_the_change_is_called_flaky(self):
        data = headed(broken=comparison(arm(), arm(preserved=9)))
        data['cases']['broken']['hosts']['other'] = comparison(arm(preserved=7), arm(preserved=7))
        data.update(n=10, cases={'broken': dict(data['cases']['broken'], assertions=ASSERTIONS)})
        data = report.correct(data, 'none')
        result = data['cases']['broken']['hosts']['fake']
        self.assertEqual(result['zero_tolerance']['base_failures_elsewhere'], [{'host': 'other', 'passes': 7, 'valid': 10}])
        self.assertIn('flaky_base', result['interpretation']['qualifiers'])
        _, sure, step = self.lines(data)
        self.assertIn('Without the change it also failed on other (passed 7/10). So the rule looks flaky', sure)
        self.assertTrue(step.startswith('Read the failing trials of broken first'), step)
        self.assertEqual(result['decision']['verdict'], 'regressed')  # The gate stays: only the claim changes.

    def test_earlier_base_failures_in_the_history_mark_the_rule_flaky(self):
        data = headed(broken=comparison(arm(), arm(preserved=9)))
        identity = {'version': 1, 'grader_sha256': 'g'}
        data.update(n=10, cases={'broken': dict(data['cases']['broken'], assertions=ASSERTIONS, identity=identity)})
        data = report.correct(data, 'none')
        rows = [{'case_id': 'broken', 'grader_sha256': 'g', 'verdict': None, 'run_dir': 'old', 'valid': 10,
                 'assertion_passes': {'preserved': 8}},
                {'case_id': 'broken', 'grader_sha256': 'g', 'verdict': 'regressed', 'run_dir': 'old', 'valid': 10,
                 'assertion_passes': {'preserved': 1}},  # A head arm judged another change: not counted.
                {'case_id': 'broken', 'grader_sha256': 'other', 'verdict': None, 'run_dir': 'older', 'valid': 10,
                 'assertion_passes': {'preserved': 0}}]  # Another grader measured something else.
        report.add_zero_history(data, rows, 'new')
        result = data['cases']['broken']['hosts']['fake']
        self.assertEqual(result['zero_tolerance']['history'], {'failures': 2, 'trials': 10, 'runs': 1})
        self.assertIn('flaky_base', result['interpretation']['qualifiers'])
        self.assertIn('Earlier base trials of this case failed it 2 of 10 times.', self.lines(data)[1])
        # A later correction keeps the stored history.
        again = report.correct(data, 'holm')['cases']['broken']['hosts']['fake']
        self.assertEqual(again['zero_tolerance']['history']['failures'], 2)
        self.assertIn('flaky_base', again['interpretation']['qualifiers'])

    def test_a_regrade_reads_only_history_written_before_the_run(self):
        data = headed(broken=comparison(arm(), arm(preserved=9)))
        identity = {'version': 1, 'grader_sha256': 'g'}
        data.update(n=10, created_at='20261201T120000Z',
                    cases={'broken': dict(data['cases']['broken'], assertions=ASSERTIONS, identity=identity)})
        data = report.correct(data, 'none')
        rows = [{'case_id': 'broken', 'grader_sha256': 'g', 'verdict': None, 'run_dir': 'old', 'valid': 10,
                 'date': '2026-11-30T12:00:00+00:00', 'assertion_passes': {'preserved': 9}},
                {'case_id': 'broken', 'grader_sha256': 'g', 'verdict': None, 'run_dir': 'later', 'valid': 10,
                 'date': '2026-12-05T12:00:00+00:00', 'assertion_passes': {'preserved': 2}}]  # Ran after it.
        report.add_zero_history(data, rows, 'new')
        result = data['cases']['broken']['hosts']['fake']
        self.assertEqual(result['zero_tolerance']['history'], {'failures': 1, 'trials': 10, 'runs': 1})

    def test_an_arm_names_the_trials_that_failed_a_zero_tolerance_assertion(self):
        from types import SimpleNamespace
        case = SimpleNamespace(assertions=ASSERTIONS, primary='behavior')
        records = [{'status': 'completed', 'pass': ok, 'wall_s': 1, 'trial_dir': f'/w/trials/t{i}',
                    'assertions': [{'id': 'behavior', 'passed': True}, {'id': 'preserved', 'passed': ok}]}
                   for i, ok in enumerate([True, False, True, False])]
        self.assertEqual(report.summarize_arm(case, records)['zero_failures'], {'preserved': ['t1', 't3']})
        # A trial with no result for the assertion counts as a failure, so it is named too.
        records[0]['assertions'] = [{'id': 'behavior', 'passed': True}]
        self.assertEqual(report.summarize_arm(case, records)['zero_failures'], {'preserved': ['t0', 't1', 't3']})

    def test_an_unsettled_drop_says_how_many_trials_settle_it(self):
        what, sure, step = self.lines(headed(unclear=comparison(arm(), arm(behavior=7))))
        self.assertTrue(what.startswith('Too early to tell whether your change to skills hurt'))
        self.assertIn('`--n 22`', step)

    def test_no_regression_says_what_the_run_could_miss_and_how_to_show_a_gain(self):
        what, sure, step = self.lines(headed(similar=comparison(arm(behavior=6), arm(behavior=8))))
        self.assertEqual(what, 'No sign that your change to skills hurt (8/10 after, 6/10 before).')
        self.assertIn('could go unseen', sure)
        self.assertTrue(step.startswith('Nothing got worse, but this run only catches large drops'), step)
        self.assertIn('To show it helps on similar, run about 82', step)

    def test_a_large_no_regression_run_is_called_safe(self):
        _, sure, step = self.lines(headed(steady=comparison(arm(valid=30, behavior=27), arm(valid=30, behavior=27))))
        self.assertIn('could go unseen', sure)
        self.assertEqual(step, 'Safe to keep: nothing got worse.')

    def test_a_regression_on_another_assertion_quotes_that_assertion(self):
        rates = {'behavior': 'rate', 'style': 'rate'}
        base, head = arm(behavior=8), arm(behavior=8)
        base['assertion_passes'], head['assertion_passes'] = {'behavior': 8, 'style': 10}, {'behavior': 8, 'style': 2}
        decision = stats.decide(rates, 'behavior', base, head, 10)
        result = {'arms': {'base': base, 'head': head}, 'decision': decision,
                  'interpretation': stats.interpret(rates, 'behavior', base, head, decision)}
        what, _, _ = self.lines(headed(x=result))
        self.assertEqual(what, 'Your change to skills made things worse: `style` passed 2/10 in case x, down from 10/10.')

    def test_a_zero_tolerance_failure_on_both_sides_is_not_called_a_drop(self):
        what, sure, step = self.lines(headed(both=comparison(arm(preserved=9), arm(preserved=9))))
        self.assertEqual(what, 'Cannot call your change to skills safe: `preserved` failed in case both with and '
                               'without it (9/10 passed with it, 9/10 without).')
        self.assertTrue(sure.startswith('Settled for now'))
        self.assertIn('more trials do not change this verdict', step)

    def test_a_run_too_small_to_detect_any_drop_is_not_called_safe(self):
        _, sure, step = self.lines(headed(blind=comparison(arm(behavior=5), arm(behavior=6))))
        self.assertIn('too small to rule out a drop', sure)
        self.assertTrue(step.startswith('Nothing got worse, but this run is too small to show a drop'), step)

    def test_an_improvement_within_the_noise_floor_asks_for_a_rerun(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)))
        data['cases']['better']['hosts']['fake']['noise_floor'] = {'within': True}
        _, sure, step = self.lines(data)
        self.assertIn('it may be chance', sure)
        self.assertEqual(step, 'Keep the change only if a rerun with more trials confirms it.')

    def test_a_case_inconclusive_on_several_hosts_is_named_once_per_host(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)))
        unclear = comparison(arm(), arm(behavior=7))
        data['cases']['unclear'] = {'primary': 'behavior', 'hosts': {'fake': unclear, 'other': unclear}}
        data['cases']['better']['hosts']['other'] = data['cases']['better']['hosts']['fake']
        _, _, step = self.lines(data)
        self.assertIn('rerun unclear on fake and unclear on other with more trials', step)

    def test_a_case_nobody_could_compare_reads_in_the_singular(self):
        what, _, _ = self.lines(headed(short=comparison(arm(valid=3, behavior=1), arm(valid=3, behavior=2))))
        self.assertEqual(what, 'No verdict: the case could not be compared.')

    def test_the_subject_names_instruction_files_mcp_and_models(self):
        same = {'name': 'main', 'tree': 'a'}
        files = headed({'base': same, 'head': dict(same, instructions='files:x')},
                       c=comparison(arm(behavior=2), arm(behavior=9)))
        self.assertTrue(self.lines(files)[0].startswith('Your change to instruction files helped'))
        both = headed({'base': same, 'head': {'name': 'WORKTREE', 'tree': 'b', 'mcp': 'm'}},
                      c=comparison(arm(behavior=2), arm(behavior=9)))
        self.assertTrue(self.lines(both)[0].startswith('Your change to skills and MCP servers helped'))
        model = headed({'base': same, 'head': same}, c=comparison(arm(behavior=2), arm(behavior=9)))
        model['arm_models'] = {'base': {'fake': 'large'}, 'head': {'fake': 'small'}}
        self.assertTrue(self.lines(model)[0].startswith('Switching from large to small helped'))

    def test_an_a_a_run_reads_as_a_noise_check(self):
        same = {'name': 'main', 'tree': 'a'}
        data = headed({'base': same, 'head': same}, x=comparison(arm(), arm()))
        what, sure, step = self.lines(data)
        self.assertEqual(what, 'Both sides ran the same setup, and the case agreed.')
        data['cases']['x']['hosts']['fake']['noise'] = {'noisy': True}
        self.assertIn('1 of 1 cases still disagreed: x', self.lines(data)[0])

    def test_a_drop_within_the_margin_is_named_and_the_small_run_qualified(self):
        base, head = arm(valid=5, behavior=3), arm(valid=5, behavior=1)
        decision = stats.decide(ASSERTIONS, 'behavior', base, head, 5)
        meaning = stats.interpret(ASSERTIONS, 'behavior', base, head, decision)
        self.assertEqual(decision['verdict'], 'non-inferior')  # 2 trials is the margin at n=5: a point rule.
        self.assertEqual(meaning['qualifiers'], ['underpowered'])
        data = headed(steady=comparison(arm(), arm()),
                      fell={'arms': {'base': base, 'head': head}, 'decision': decision, 'interpretation': meaning})
        data['cases']['fell']['assertions'] = ASSERTIONS
        what, _, step = self.lines(data)
        self.assertIn('Still, `behavior` fell from 3/5 to 1/5 in case fell: within the two-trial margin', what)
        self.assertTrue(step.startswith('Nothing got significantly worse'), step)
        from seatrial import report as report_
        self.assertIn('non-inferior, underpowered', report_.verdict_text(data['cases']['fell']['hosts']['fake']))

    def test_a_drop_at_the_margin_is_named_when_some_trials_were_invalid(self):
        # The margin is two of the 10 planned trials, so 9/9 to 8/10 sits on it even with an invalid trial.
        data = headed(x=comparison(arm(valid=9), arm(behavior=8)))
        data.update(n=10)
        data['cases']['x']['assertions'] = ASSERTIONS
        self.assertEqual(data['cases']['x']['hosts']['fake']['decision']['verdict'], 'non-inferior')
        self.assertIn('Still, `behavior` fell from 9/9 to 8/10 in case x', self.lines(data)[0])

    def test_a_run_that_needs_more_than_max_n_says_so_instead_of_a_command(self):
        from seatrial import headline
        data = headed(x=comparison(arm(), arm(behavior=8)))
        data.update(n=10, setups={'base': {'name': None, 'revision': 'main'}, 'head': {'name': None, 'revision': 'WORKTREE'}})
        found = headline.as_dict(data)
        self.assertIsNone(found['next_command'])
        self.assertIn('needs more than the 10 trials per side `[limits] max_n` allows', found['next'])

    def test_several_hosts_count_results_not_cases(self):
        data = headed(x=comparison(arm(behavior=9), arm(behavior=2)))
        data['cases']['x']['hosts']['other'] = comparison(arm(), arm())
        what, _, _ = self.lines(data)
        self.assertIn('(1 of 2 results got worse)', what)

    def test_a_none_base_reads_as_the_skills_not_a_change_to_them(self):
        data = headed({'base': {'name': 'NONE', 'tree': None}, 'head': {'name': 'WORKTREE', 'tree': 'b'}},
                      x=comparison(arm(behavior=2), arm(behavior=9)))
        data['setups'] = {'base': {'name': None, 'revision': 'NONE'}, 'head': {'name': None, 'revision': 'WORKTREE'}}
        self.assertTrue(self.lines(data)[0].startswith('Your skills helped'))

    def test_a_head_arm_that_never_loaded_its_skills_is_flagged(self):
        head = dict(arm(), skills_loaded={'loaded': 1, 'trials': 10})
        data = headed(x={'arms': {'base': arm(), 'head': head}})
        data.update(n=10, cases={'x': dict(data['cases']['x'], assertions=ASSERTIONS)},
                    setups={'base': {'name': None, 'revision': 'NONE'}, 'head': {'name': None, 'revision': 'WORKTREE'}})
        data = report.correct(data, 'none')
        result = data['cases']['x']['hosts']['fake']
        self.assertIn('setup_unused', result['interpretation']['qualifiers'])
        self.assertTrue(report.verdict_text(result).endswith(', setup unused'))
        _, sure, _ = self.lines(data)
        self.assertTrue(sure.startswith('The skills loaded in only 1 of 10 head trials (x), so this mostly measures'),
                        sure)
        # An arm that mounts no skills, or an older summary without the count, is never flagged.
        self.assertFalse(report.setup_unused(data, head, 'base'))
        self.assertFalse(report.setup_unused(data, arm(), 'head'))
        self.assertFalse(report.setup_unused(data, dict(arm(), skills_loaded=None), 'head'))  # No auto trial.

    def test_one_case_on_two_hosts_is_one_case_and_names_each_host(self):
        data = summary(solo={'arms': {'head': arm(valid=1, behavior=0)}})
        data['cases']['solo']['hosts']['other'] = {'arms': {'head': arm(valid=1, behavior=1)}}
        what, _, _ = self.lines(data)
        self.assertEqual(what, '1 case ran on 2 hosts: the main check passed 1 of 2 trials. Weakest: solo on fake (0/1).')

    def test_a_run_of_the_working_tree_points_to_a_compare_with_no_setup(self):
        from seatrial import headline
        data = summary(solo={'arms': {'run': arm(behavior=7)}})
        data.update(arms=['run'], n=10, setups={'run': {'name': None, 'role': 'run', 'revision': 'WORKTREE'}})
        found = headline.as_dict(data)
        self.assertEqual(found['next_command'],
                         'seatrial compare --base NONE --head WORKTREE --case solo --host fake --dry-run')
        self.assertIn('compare it with no setup', found['next'])

    def test_one_arm_gives_a_pass_rate_and_points_to_compare(self):
        what, sure, step = self.lines(summary(solo={'arms': {'head': arm(behavior=7)}},
                                              other={'arms': {'head': arm()}}))
        self.assertEqual(what, '2 cases ran: the main check passed 17 of 20 trials. Weakest: solo (7/10).')
        self.assertIn('not a before-and-after verdict', sure)
        self.assertIn('`seatrial check --dry-run`', step)

    def test_one_arm_names_the_other_checks_that_failed(self):
        data = summary(solo={'arms': {'head': arm(valid=7, behavior=6, preserved=5)}})
        data['cases']['solo']['assertions'] = ASSERTIONS
        what, _, step = self.lines(data)
        self.assertEqual(what, '1 case ran: the main check passed 6 of 7 trials, but 1 of those failed another '
                               'check: `preserved` (zero-tolerance).')
        self.assertTrue(step.startswith('Read the trials that failed `preserved` first'), step)
        clean = summary(solo={'arms': {'head': arm(valid=7, behavior=6)}})
        self.assertEqual(self.lines(clean)[0], '1 case ran: the main check passed 6 of 7 trials.')
        self.assertTrue(self.lines(clean)[2].startswith('To see whether'))

    def test_one_arm_names_only_checks_that_failed_where_the_main_check_passed(self):
        failing = arm(valid=7, behavior=6, preserved=6)  # preserved failed only in the trial that failed behavior
        failing.update(all_pass=6, hidden_failures={})
        data = summary(solo={'arms': {'head': failing}})
        data['cases']['solo']['assertions'] = ASSERTIONS
        self.assertEqual(self.lines(data)[0], '1 case ran: the main check passed 6 of 7 trials.')
        two = summary(a={'arms': {'head': {**arm(valid=7, behavior=6, preserved=5), 'hidden_failures': {'preserved': 1}}}},
                      b={'arms': {'head': arm()}})
        self.assertIn('failed another check: `preserved` in `a`.', self.lines(two)[0])

    def test_an_arm_counts_other_checks_that_failed_where_the_primary_passed(self):
        from types import SimpleNamespace
        case = SimpleNamespace(assertions=ASSERTIONS, primary='behavior')

        def record(behavior, preserved):
            return {'status': 'completed', 'pass': behavior and preserved, 'wall_s': 1,
                    'assertions': [{'id': 'behavior', 'passed': behavior}, {'id': 'preserved', 'passed': preserved}]}
        found = report.summarize_arm(case, [record(True, False), record(False, False), record(True, True)])
        self.assertEqual(found['hidden_failures'], {'preserved': 1})

    def test_a_one_arm_run_of_a_revision_offers_a_runnable_compare(self):
        from seatrial import headline
        data = summary(solo={'arms': {'run': arm(behavior=7)}})
        data.update(arms=['run'], n=10, setups={'run': {'name': None, 'role': 'run', 'revision': 'main'}})
        found = headline.as_dict(data)
        self.assertEqual(found['next_command'], 'seatrial compare --base main --case solo --host fake --dry-run')
        self.assertIn(f"`{found['next_command']}`", found['next'])

    def test_a_run_across_models_names_the_weakest_setup_and_pools_no_interval(self):
        data = summary(x={'arms': {'small': arm(behavior=2), 'large': arm()}})
        data['arms'] = ['small', 'large']
        data['setups'] = {'small': {'role': 'run'}, 'large': {'role': 'run'}}
        what, sure, _ = self.lines(data)
        self.assertIn('Weakest: x', what)
        self.assertIn('(2/10)', what)
        self.assertTrue(sure.startswith('2 setups ran side by side'), sure)

    def test_every_format_opens_with_the_headline(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)))
        first = 'Your change to skills helped: case better passed 9/10, up from 2/10.'
        self.assertTrue(report.comment(data).startswith(f'**{first}**\n\nVery likely real'))
        self.assertTrue(report.markdown(data).startswith(f'**{first}**'))
        self.assertNotIn(first, report.markdown(data, notes=False))
        self.assertTrue(report.terminal(data).splitlines()[0].endswith(first))


class BadgeTests(unittest.TestCase):
    """The shields.io endpoint badge: one word per outcome, the same order as the headline."""

    def badge(self, data):
        from seatrial import share
        found = share.badge(data)
        self.assertEqual((found['schemaVersion'], found['label'], found['labelColor']), (1, 'seatrial', '0C1B2E'))
        # Only keys shields.io reads; colors are hex without #, and the logo is the seatrial sonar mark.
        self.assertEqual(set(found), {'schemaVersion', 'label', 'message', 'color', 'labelColor', 'logoSvg'})
        self.assertTrue(found['logoSvg'].startswith('<svg') and 'metadata' not in found['logoSvg'])
        return found['message'], found['color']

    def test_each_verdict_has_its_message_and_color(self):
        self.assertEqual(self.badge(headed(x=comparison(arm(behavior=2), arm(behavior=9)))), ('improved', '4FD1FF'))
        self.assertEqual(self.badge(headed(x=comparison(arm(), arm(behavior=7)))), ('inconclusive', 'FFD166'))
        # 10/10 against 10/10 cannot rule out a 52-point drop, so the badge says the run was small.
        self.assertEqual(self.badge(headed(x=comparison(arm(), arm()))), ('no regression (small run)', '7CF5C8'))
        large = comparison(arm(valid=30, behavior=27), arm(valid=30, behavior=27))
        self.assertEqual(self.badge(headed(x=large)), ('no regression', '7CF5C8'))

    def test_a_large_run_with_a_small_difference_is_not_a_small_run(self):
        # 27/30 against 28/30 needs far more trials to size, but the run could catch a 31-point drop.
        large = comparison(arm(valid=30, behavior=27), arm(valid=30, behavior=28))
        self.assertNotIn('underpowered', large['interpretation']['qualifiers'])
        self.assertEqual(self.badge(headed(x=large)), ('no regression', '7CF5C8'))

    def test_a_regression_wins_over_an_improvement(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)),
                      worse=comparison(arm(behavior=9), arm(behavior=2)))
        self.assertEqual(self.badge(data), ('regressed', 'FF7A59'))

    def test_one_arm_shows_the_pass_rate(self):
        data = {'arms': ['head'], 'cases': {'x': {'primary': 'behavior', 'hosts': {'fake': {'arms': {'head': arm(behavior=7)}}}}}}
        self.assertEqual(self.badge(data), ('70% pass (7/10)', 'FFD166'))
        data['stopped_early'] = True
        self.assertEqual(self.badge(data)[0], '70% pass (7/10) (partial)')

    def test_an_aa_run_shows_whether_it_is_stable(self):
        data = headed({'base': {'name': 'main', 'tree': 'a'}, 'head': {'name': 'main', 'tree': 'a'}},
                      x=comparison(arm(), arm()))
        self.assertEqual(self.badge(data), ('A/A stable', '7CF5C8'))
        data['cases']['x']['hosts']['fake']['noise'] = {'noisy': True}
        self.assertEqual(self.badge(data), ('A/A noisy', 'FFD166'))

    def test_no_results_and_no_comparison_are_grey(self):
        self.assertEqual(self.badge(headed()), ('no results', '8BA3C1'))
        data = headed(x=comparison(arm(), arm()))
        data['cases']['x']['hosts']['fake']['decision'] = {'verdict': 'inconclusive', 'reason': 'too few valid trials'}
        self.assertEqual(self.badge(data), ('no verdict', '8BA3C1'))
        # An A/A run with no valid comparison measured no noise, so it is not stable.
        data['revisions'] = {'base': {'name': 'main', 'tree': 'a'}, 'head': {'name': 'main', 'tree': 'a'}}
        self.assertEqual(self.badge(data), ('no verdict', '8BA3C1'))
        # The page's verdict tally agrees: a decision with a reason is no verdict.
        from seatrial import share
        self.assertNotIn('<div class="sr-tally">', share.fragment(data))

    def test_the_pass_rate_color_follows_the_shown_rate(self):
        data = {'arms': ['head'], 'cases': {'x': {'primary': 'behavior', 'hosts': {'fake': {'arms': {
            'head': arm(valid=200, behavior=179)}}}}}}
        self.assertEqual(self.badge(data), ('90% pass (179/200)', '4FD1FF'))

    def test_render_prints_json(self):
        data = headed(x=comparison(arm(behavior=2), arm(behavior=9)))
        self.assertEqual(json.loads(report.render(data, 'badge'))['message'], 'improved')


class HtmlTests(unittest.TestCase):
    """The standalone page: the headline, the table, and the reading, with nothing loaded from elsewhere."""

    def page(self, data):
        return report.render(data, 'html')

    def test_the_page_opens_with_the_headline_and_shows_every_arm(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)))
        text = self.page(data)
        self.assertTrue(text.startswith('<!doctype html>'))
        self.assertIn('<p class="sr-result">Your change to skills helped: case better passed 9/10, up from 2/10.</p>',
                      text)
        self.assertIn('<p class="sr-next">Next: Keep the change.</p>', text)
        self.assertIn('<span class="sr-verdict" data-verdict="improved">improved</span>', text)
        self.assertIn('data-case="better" data-host="fake" data-arm="head" data-verdict="improved"', text)
        self.assertIn('<article class="seatrial-report" data-status="improved" data-badge="improved" '
                      'style="--sr-s:var(--sr-good)">', text)
        self.assertIn('<span class="sr-status">IMPROVED</span>', text)
        # Before and after bars: the Wilson band and a tick at the pass rate, on a 0-100% track.
        self.assertIn('<span class="sr-bar sr-base" title="2/10: 20%, 95% range 6–51%">', text)
        self.assertIn('<span class="sr-track" style="--lo:59.6%;--w:38.6%;--pt:90.0%">', text)
        self.assertIn('How to read this report', text)

    def test_the_sonar_places_each_case_by_its_effect_and_regressed_rows_start_open(self):
        data = headed(better=comparison(arm(behavior=2), arm(behavior=9)),
                      worse=comparison(arm(behavior=9), arm(behavior=2)),
                      same=comparison(arm(), arm(behavior=7)))
        text = self.page(data)
        self.assertEqual(text.count('<g class="sr-blip'), 3)
        # +70 pp sits at r = 60 + 0.9 * 70 = 123 straight up; -70 pp at r = 60 - 0.6 * 70 = 18.
        self.assertIn('<circle cx="160.0" cy="37.0" r="7"/>', text)
        self.assertIn('<g class="sr-blip sr-hollow"', text)  # The inconclusive case is not settled.
        self.assertEqual(text.count(' open>'), 1)
        self.assertIn('data-case="worse" data-host="fake" data-arm="head" data-verdict="regressed" '
                      'style="--sr-c:var(--sr-bad)" open>', text)

    def test_a_run_without_a_comparison_has_no_sonar(self):
        data = {'arms': ['head'], 'cases': {'x': {'primary': 'behavior', 'hosts': {'fake': {'arms': {'head': arm(behavior=7)}}}}}}
        text = self.page(data)
        self.assertNotIn('sr-sonar', text)
        self.assertIn('<section class="sr-hero sr-solo">', text)
        self.assertIn('<span class="sr-status">PASS RATE</span>', text)
        self.assertIn('<span class="sr-bar sr-rate"', text)

    def test_the_page_is_self_contained_and_leaves_out_local_paths(self):
        data = headed(x=comparison(arm(), arm()))
        data.update(root='/home/someone/secret-project', project='demo', created_at='20261203-120000')
        text = self.page(data)
        self.assertNotIn('<script', text)
        self.assertNotIn('<link', text)
        self.assertNotIn(' src=', text)
        self.assertNotIn('secret-project', text)
        self.assertIn('<title>seatrial: demo 20261203-120000</title>', text)

    def test_text_from_the_summary_is_escaped(self):
        data = headed(**{'<b>x</b>': comparison(arm(behavior=2), arm(behavior=9))})
        text = self.page(data)
        self.assertNotIn('<b>x</b>', text)
        self.assertIn('&lt;b&gt;x&lt;/b&gt;', text)

    def test_the_fragment_embeds_without_page_wrappers_or_global_styles(self):
        from seatrial import share
        text = share.fragment(headed(x=comparison(arm(), arm())))
        self.assertTrue(text.startswith('<style>'))
        self.assertNotIn('<html', text)
        self.assertNotIn('<body', text)
        style = text[len('<style>'):text.index('</style>')]
        # Every selector is scoped to the report, so it cannot restyle the page around it.
        rules = [r.split('{')[0].strip() for r in style.replace('}}', '}').split('}') if '{' in r]
        for selector in (s.strip() for rule in rules if not rule.startswith('@') for s in rule.split(',')):
            self.assertTrue(selector.startswith('.seatrial-report'), selector)

    def test_an_empty_run_still_renders(self):
        text = self.page(headed())
        self.assertIn('No results: no case ran.', text)
        self.assertNotIn('<table', text)
