# Using seatrial from an agent

Drive seatrial through `--json` and exit codes. Prompts appear only when stdin
and stdout are a terminal; every value has a flag.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | The run stopped early (usage limit, sign-in, time, or cost cap) |
| 2 | Usage error: bad option, unknown case, or a cap exceeded |
| 3 | Configuration error, a failed `doctor` check, a case that fails `check-case`, or a locked case that changed (`preregister --verify`) |
| 4 | A `regressed` verdict with `--fail-on-regression`, or from `check` |
| 5 | `--changed REF` found no affected case, or `check` found no cases at all |
| 6 | `trend --fail-on-drift` found a corrected significant decline |

## JSON output

With `--json`, stdout holds one JSON document. The exception is `--format badge`
or `--format html` on `run`, `compare`, `check`, or `report`: stdout then holds the
badge JSON or the HTML page, without `run_dir` or `headline`, and `--json` makes only
errors and `--dry-run` plans JSON. During `run` and `compare`, stderr
holds one JSON line per finished trial:

```json
{"event": "trial", "finished": 3, "scheduled": 8, "case_id": "demo-001", "host": "claude", "arm": "head", "trial_index": 1, "status": "completed", "pass": true, "wall_s": 41.2, "cost_usd": 0.03}
```

`scheduled` counts the trials submitted so far. In a sequential run it grows with
each look, so `finished` equal to `scheduled` does not mean the run is complete.

An error prints `{"ok": false, "error": "...", "exit": 2}` on stdout, with
the exit code it names.

`check` that runs trials prints the same document as `compare`, plus `check`:
`{base_ref, base, changed, selected_because, compared, validated_only}`. `base`
is the merge-base commit the base arm ran, `changed` lists the setup changes it
found (instruction files, MCP file, models), and `compared` the cases it ran;
`validated_only` cases only passed `check-case`, because the setup did not change
for them. When no case needs trials, it prints `{ok: true, checked: false,
check, message}` and exits 0; with `--dry-run` it adds `dry_run: true` and
`count: 0`. A case that fails `check-case` stops it before any
trial with exit 3, and the document lists the `cases` results.

The final document of `run`, `compare`, and `regrade` has `run_dir`,
`stopped_early`, `headline`, `regressed` and `underpowered` (lists of `"<case> <host>"`), and
`summary`. `headline` is `{result, certainty, next, next_command}`: three plain
sentences that say what happened, how sure the run is, and what to do next, read
from the verdicts below without changing them, and `next_command`, the exact
seatrial command that carries out `next`. `next_command` repeats the run (the
same `check`, `compare`, or `run`, with the same arms, cases, hosts, and the
flags that shape a trial), narrowed to the open cases and raised to the trials
they need when `next` asks for more trials; a sequential `compare` reruns for
more trials at a fixed n, as `next` says. `check` has no case selector, so its
rerun repeats every case it compared, not only the open ones. After a noisy A/A
run, `next_command` is the `check-case` to run once the graders or fixtures are
tightened. It is `null` when the next step is not a seatrial command (keep the
change) or needs more trials than `[limits] max_n` allows; then report `next`
and ask before raising the limit. Run it only after doing what `next` says
first, such as fixing a regression or tightening a grader. `report --json` has
the headline too. `summary.invocation` records
how the run was started (`command`, and `base_ref` and `hosts` for `check`,
else `flags` and `sequential`); runs from before it existed rebuild the command
from `summary.arms` and `summary.setups`. `summary` is
the full result, whose `revisions` maps each arm to the revision it ran.
`summary.arms` lists the arm keys, base first in a compare, and
`summary.setups.<arm>` holds each arm's resolved setup: `name` (`null` for a
bare revision), `role` (`base`, `head`, or `run`), `revision`, and `skills`,
`files`, `model` (`{host: model}`), and `mcp` when the arm sets them. `summary.models` is the run-wide model per
host; `summary.arm_models.<arm>` is the model each arm ran per host, present only
when an arm set its own model or a run listed several. An arm with MCP servers also has `summary.revisions.<arm>.mcp`,
the hash of its MCP configuration and server files. `revisions.<arm>.instructions` hashes the
instruction files an arm with `files` mounted, and `revisions.<arm>.skills` is
`false` for an arm that mounts no skills. An arm named
in `seatrial.toml` is keyed by its name in records, `revisions`, `skill_trees`,
`cases.<id>.hosts.<host>.arms`, and the trend; a bare revision keeps its role as
its key. Fields that compare the two arms, such as `efficiency` and
`interpretation.primary`, still say `base` and `head`.
`--dry-run --json` adds `arms` and `setups` in the same shapes, `model` on each
trial, `per_model` (`{"<host>:<model>": trials}`), and `cost_estimate_usd`. It is
the median recorded cost of one trial of each model on this machine, times the
most trials the plan can run. It is `null` when a model has no recorded cost or
its host reports none. `cost_estimate.unknown` lists those models, and
`cost_estimate.per_model` has each model's part. Give the user the estimate, or
say it is unknown, before a native run. A plan above `max_runs` exits 2 with
smaller plans and their trial counts. Offer the one that fits, not a raised
limit. `check` runs 5 trials per side, a guard against regressions. Pass
`--n 10` to claim an improvement.
A `run` with `--model HOST=A,B` keys one arm per model by the model name; each
runs only on its host (`summary.arm_hosts`) and has no `decision`.
Each trial record has `model` (requested) and, when the host reports one,
`reported_model`; status `wrong_model` means they differ, and the trial is
invalid like any other status outside `completed`. `changes` in the
trend marks `setup` only in a named arm's series; an unnamed arm's revision is
in `revision`. It marks `mcp` when an arm's MCP configuration or server files change,
and `files_sha256` when the mounted instruction files change.
`seatrial schema --json` prints the case, evidence, status, verdict,
interpretation, and exit-code contract.

Each comparison in `summary.cases.<id>.hosts.<host>` has `decision` (the verdict
and Fisher p-values) and `interpretation`, which reads it for people and tools:

| Field | Value |
|---|---|
| `verdict` | Same as `decision.verdict`, after any correction |
| `evidence` | `zero_tolerance`, `strong` (p < 0.01), `significant` (p < 0.05), `not_significant`, or `insufficient_trials`; under a correction, p is the adjusted p-value. A sequential run compares p with its per-look threshold instead of 0.05 |
| `primary.base`, `primary.head` | `passes`, `valid`, `rate`, `ci` (95% Wilson `[low, high]`), `margin` (half the interval) |
| `primary.difference`, `primary.p_value` | Head rate minus base rate; Fisher p on the primary assertion |
| `primary.intervals_overlap` | `true` when the base and head intervals overlap |
| `deciding_assertion`, `deciding_p_value` | The assertion the reading rests on and its gate p-value: adjusted under a correction, else Fisher. For `inconclusive`, the assertion with the largest drop. With `zero_tolerance` evidence, the failing zero-tolerance assertion, and the p-value is `null` |
| `underpowered` | `true` when the difference is not significant and the run had fewer trials than `trials_needed` |
| `qualifiers` | Limits on what the verdict claims, never changing it: `underpowered` (a `non-inferior` that could have missed a large drop), `setup_unused` (the head arm's skills loaded in under half its trials), and `flaky_base` (a zero-tolerance regression whose assertion also failed without the change). See [Statistics](statistics.md#next-step-trials-needed) |
| `trials_needed` | Trials per revision to detect the observed change with 80% power, on the primary assertion or, for `inconclusive`, on `deciding_assertion`; `null` when there is no change, or with `zero_tolerance` evidence on an `inconclusive` result |
| `detectable_change` | The smallest change, as a fraction, that the run's trial count could detect in at least one direction, on the same assertion as `trials_needed`; `null` when no change up to 100 points could be detected |
| `alpha` | The per-test threshold behind `trials_needed`: `multiple_comparisons.alpha` (0.05, or the per-look threshold of a sequential run), divided by `family_size` under a correction |
| `explanation`, `recommendation` | The same reading as text; the `markdown` and `comment` formats print these |

Every arm summary also has `primary_ci` and `assertion_ci` (`{assertion: [low, high]}`),
`skills_loaded` (`{loaded, trials}` over valid trials with trigger `auto`, or `null` without any),
`zero_failures` (`{assertion: [trial folder]}` for failed zero-tolerance assertions, at most 5 each),
and `<metric>_values` and `<metric>_median` for `cost_usd`, `num_turns`,
`tool_errors`, and `wall_s` over valid trials. A comparison adds `efficiency`:
per metric, `base_median`, `head_median`, `shift` (`higher`, `lower`, or `none`:
where head values rank), and the Mann-Whitney `p_value`; `shift` and `p_value`
are `null` when an arm has no values. `decision.cost` is `cheaper`, `costlier`, or `null`
and never changes `decision.verdict`. `decision.effect` maps each assertion to
`{estimate, ci, level, metric}`: head minus base pass rate with its 95% Newcombe
interval, as fractions; `decision.effect_primary` repeats the primary entry. A
decision with a `reason` has no effect.
[Statistics](statistics.md) explains the method.

A zero-tolerance regression adds `zero_tolerance` to its result: `assertion`,
`head_failed_trials`, `head_failures`, `head_valid`, `base_passes`, `base_valid`,
`base_failures_elsewhere` (`[{host, passes, valid}]`, the base arm on the run's other
hosts), and `history` (`{failures, trials, runs}` from earlier base trials of the case
with the same grader, or `null`).

`summary.skills` maps each skill to one pooled verdict across its cases and
hosts on each case's primary assertion: `verdict` (`improved`, `regressed`, or
`inconclusive`), the exact stratified `p_value`, `odds_ratio` (`estimate`,
`ci`; `estimate` is `null` when unbounded), `cmh`, `strata`, `cases`,
`excluded` (with `reason` `no_variation` or `insufficient_trials`),
`directions`, and `case_verdicts`. Under a correction it adds
`adjusted_p_value`, and `verdict_uncorrected` when the correction changed the
pooled verdict; `family_size` counts the pooled tests. The pooled verdict never
changes the `regressed` list or the exit code. Quote it beside the case
verdicts, never in place of them, and report `directions` when it shows cases
moving both ways.

For a pull request comment, use `--format comment` on `run`, `compare`, or
`report`. Without `--json`, stdout holds only the Markdown; progress and the run
directory go to stderr. `--summary-file PATH` appends the same Markdown to PATH
with any format, with or without `--json`. [Continuous integration](ci.md) has
platform recipes.

`--format badge` prints shields.io endpoint JSON (`schemaVersion`, `label`,
`message`, `color`, `labelColor`, `logoSvg`) and `--format html` a self-contained HTML page. Both read
only the stored summary and never change a verdict; render them from any run
with `seatrial report RUN_DIR`. The badge message follows the headline's first
matching rule, so a `regressed` case always shows as `regressed`.

`summary.multiple_comparisons` names the correction (`method`), the number of
Fisher tests it covered (`family_size`), and `alpha`. The family leaves out
tests whose pass counts cannot reach p < `alpha`. A decision with a `reason`,
such as too few valid trials, has no p-values. A new zero-tolerance failure
stays `regressed` under every method and keeps its p-values in the family.
Other decisions keep raw `p_values`; with a method other than `none` they add
`adjusted_p_values`, and `verdict_uncorrected` when the correction changed the
verdict. A tool should read these fields only when they are present. The `regressed`
list and exit code 4 use the corrected verdicts.

A `compare --sequential` run adds a top-level `sequential` object and, in each
decision, a `sequential` record with every look's `p_values` and `outcome`,
`stopped_at`, `stop_reason`, and `trials_saved`. `stopped_at` is null when a
budget or deadline ended the run first. `superseded` is true when a regrade or
a later correction gave a verdict the stop reason contradicts. `trials_saved`
counts trials the stop rule skipped; `trials_skipped` counts trials a budget,
deadline, or stopping error skipped. `seatrial schema --json` lists every key
under `summary_fields`. `--dry-run` counts the trials at most; the run usually
takes fewer.

`summary.label` is `a/a` when both arms mounted identical files and MCP servers on
the same models, `a/b` when the arms differ in skills, MCP servers, or model, and `null` for a run. An A/A run adds
`summary.aa` (`comparisons`, `noisy` as a list of `"<case> <host>"`, and
`max_difference`) and, per comparison, `noise`: `difference` (absolute primary
pass-rate difference), `max_difference` and `max_assertion` (the largest over
all assertions), `verdict`, and `noisy` (true for `improved` or `regressed`).
With `--noise-floor`, the summary keeps the reference under `noise_reference`
and each comparison it covers gets `noise_floor`: `difference` (the largest A/A
drift), `noisy`, `runs`, `observed` (this run's absolute primary difference),
and `within` (`observed` at or below `difference`); it is `{stale: true}` alone
when the case's grader changed since the A/A runs. The noise floor never
changes `decision.verdict`, the `regressed` list, or exit code 4. An A/A run
keeps them too: with `--fail-on-regression`, a noisy `regressed` case exits 4.
`summary.skills` is computed for an A/A run as for any comparison; `noise` and
`noise_floor` cover case comparisons only.

## Trend history

`seatrial trend --json` prints a list of rows, oldest first within each series
of case, host, and arm. Each row summarizes one arm of one finished run: the
identity fields (`setup`, `skill_tree`, `grader_sha256`, `fixture_sha256`, `model`, `cli_version`,
`revision`), `seatrial_version` (the seatrial that graded it; `null` before 0.7.2), `arm` and `arm_name`, the counts (`trials`, `valid`, `primary_passes`, `primary_ci`,
`all_pass`), `cost_usd_median`, `verdict`, `label` (`a/a` for a noise-floor
run, whose verdict measures noise, not a change), and `run_dir`. `changes` lists each
identity field that differs from the previous row of the series as
`{field, label, from, to}`; the first row has none. `seatrial schema --json`
lists every field under `history_fields`. Rows from other project roots never
appear. Filters (`--case`, `--skill`, `--host`, `--arm`, `--since`, `--last`)
do not reset `changes`: a row's marker still compares it with the run before it.

The latest row of each series carries `drift`, the test of that run against a
baseline pooled from earlier runs; earlier rows have `drift: null`. Read
`significant` and `direction` (`decline`, `rise`, `none`), quote
`adjusted_p_value` and `effect`, and pass on `reading`. `boundary` is not null
when the latest run is the first after a change; name that change as the first
suspect. `noise_floor.within: true` means an A/A run drifted as far with no
change: report the result as unconfirmed. `current: false` means the series did not run in the newest run, such as a retired case.
`reason: "no_baseline"` means the
series has one run. Drift never changes a verdict; with `--fail-on-drift`, a
significant decline exits 6, but only when `current` is true: the series ran in the newest run. `--window N` sets the baseline size,
`--correction` the method across series (default `holm`), and `--noise-floor
RUN_DIR` adds A/A runs. `seatrial schema --json` lists the fields under
`drift_fields`.

## Choose the arms

An arm is one setup of the agent: skills at a revision, instruction files, MCP
servers, and a model per host. Compare two arms that differ only in the change
the task names:

| The task changes | Base arm | Head arm |
|---|---|---|
| A skill | `--base main` | `--head WORKTREE` (the default) |
| Whether a skill helps at all | `--base NONE` | the revision with the skill |
| Instruction files, such as `AGENTS.md` | an arm with `revision = "main"` and `files = [...]` | an arm with `revision = "WORKTREE"` and the same `files` |
| Instruction files against none | the same arm with `files = []` | the arm with `files = [...]` |
| An MCP server's tools or descriptions | an arm with `mcp = "PATH"` at `main` | the same arm at `WORKTREE`, or with another `mcp` file |
| An MCP server against none | `mcp = false` | `mcp = "PATH"` |
| The model | `--base-model HOST=A` | `--head-model HOST=B`, both on one revision |

Set `skills = false` on both arms to measure instruction files or MCP servers
without the skills. Arms that differ in more than one of these give a verdict on
the combination, not on either change. [Configuration](configuration.md#arms)
has the keys.

## Where to start

`seatrial status --json` says where the project is and what to run next, with no
model calls and no case code. Run it first in every task. It prints `{ok, state,
next, next_command}` plus what it read: `config`, `cases` (the project's own
cases, without held-out cases and the smoke case `init` writes), `baseline`
(the newest run that graded arm `current`: `run_dir`, `date`, `commit`,
`stopped_early`, or `null`), and `change` (`base_ref`, `base`, `changed`
phrases, and the `cases` the change reaches, or `error` when there is no base
branch). The first state that holds wins:

| `state` | Meaning | `next_command` |
|---|---|---|
| `no_config` | No `seatrial.toml` here or above | `seatrial init --json` |
| `no_cases` | No case besides the smoke case | `seatrial new-case --from-commit HEAD --no-model --json`, with `--skill NAME` when the project has one skill |
| `no_baseline` | Arms `current` and `no-setup` exist, and no run graded them | the baseline compare with `--dry-run` |
| `change_to_check` | The branch changed the agent setup against its base | `seatrial check --base REF --dry-run --json` |
| `no_baseline` | No baseline arms, and no run graded a setup against `NONE` | `seatrial init --arms --json`: adds the two arms to `seatrial.toml` and gives the baseline compare in `baseline_command`; no model calls. `null` when only one arm exists, and `next` says which to add |
| `stale_baseline` | The setup, or the seatrial version (`baseline_changes` says which), changed since the newest baseline run | the baseline compare with `--dry-run`, or `seatrial init --arms --json` without the arms; `null` when only one arm exists, and `next` says which to add |
| `up_to_date` | Nothing to run | `null` |

A `next_command` that spends quota is always a dry run: show its plan and
cost, ask, then run it without `--dry-run`. A project without the baseline arms
skips the two baseline states. Exit 3 with `ok: false` means `seatrial.toml`
or the cases cannot be read; `error` says which, and `next_command` is then
`seatrial doctor --json`.

## Pre-registration

`seatrial preregister --claim ID --json` locks the selected cases before the
change they judge is written, in `preregistration.json` beside the case folder
(`--file` sets another path). It prints `{ok: true, file}` plus the document:
`schema`, `locked_at`, `note`, `plan` (`claim_n`, `guard_n`, `correction`,
`hosts`, `models`), `cases` (each id's `role`, `claim` or `guard`, `skill`, and
`identity` hashes), and `amendments`. Writing over a locked file needs
`--reason`; each amendment records `date`, `reason`, the `cases` whose role or
identity changed, `plan_changed`, and `before`, what it replaced. A rewrite
without `--note` keeps the earlier note.

`seatrial preregister --verify --json` prints `{file, locked_at, ok, changed,
missing, unlocked}`. `changed` lists `{case, role, fields}` for each locked case
whose identity changed, `missing` the locked cases that are gone, and
`unlocked` the current cases the file does not lock (not a failure). Exit 3
with `ok: false` here means a locked case changed or is gone, not a
configuration error: report each case and its fields, and do not run `doctor`.
A file that cannot be read also exits 3, with `{ok: false, error}`.

## Procedure

1. Run `seatrial doctor --json`. On exit 3, report each check whose `level` is
   `fail` and stop.
   To check a branch in one step, run `seatrial check --dry-run --json`, confirm
   `count` fits the budget, then `seatrial check --json`. It selects, validates,
   and compares on its own; skip to step 6 to read the result. Use the steps
   below when the task names cases, arms, or trial counts.
2. Select cases with `seatrial list --json` and the selectors the task names.
   Cases with `"holdout": true` run only with `--holdout`; run them once, after
   the skill edit is final, and report them apart from the tuning cases.
   A case whose `error` is not null cannot load its `case.py`; report the error
   and leave the case out.
   To select the cases a change affects, add `--changed REF`, for example
   `--changed origin/main`; each case then has `selected_because`. Exit 5
   means no case is affected: report that and run nothing.
   When `seatrial.toml` defines arms (`doctor --json` lists them in its `arms`
   check), pass their names to `--base` and `--head`; an unknown name exits 2
   and lists the known arms.
   To measure whether a skill helps at all, compare with `--base NONE`. Text
   reports label that arm `none`; JSON keeps `base` and sets
   `summary.revisions.base.name` to `"NONE"`. To measure whether the agent picks
   a skill on its own, add `--trigger auto`. To measure run-to-run noise,
   compare a revision with itself (`--base main --head main`) and report the
   `noisy` cases apart from the verdicts. To compare two models on the same
   skills, run `compare --base main --head main --base-model HOST=A
   --head-model HOST=B` (or two arms with a `model` table): each verdict then
   judges model B against model A. Report `wrong_model` trials as invalid.
3. Run `seatrial check-case --json` on the selected cases. On exit 3, report
   each case whose `ok` is false with its failing `checks`, and leave those cases
   out of any run: their verdicts would not mean anything.
4. Print the plan with `--dry-run --json`. Confirm that `count` fits the task's
   budget before any native call. A selected case that cannot load stops the
   plan with exit 2 and names the case.
5. Run with an explicit budget: `--n`, `--max-runs`, `--max-minutes`, and
   `--max-cost-usd`. Native calls spend the user's quota; run them only within
   the user's authorization. A host that reports no cost counts as spending
   nothing, so `--max-cost-usd 0` runs it, and starts no trial on a host that
   reports cost, such as Claude: keep the cap the user asked for.
   When the cap stops a run, `summary.stopped_by` is `max_cost_usd`.
6. Read `summary.cases.<id>.hosts.<host>` for each case. Quote verdicts with
   their pass counts and intervals from `interpretation`, and report invalid
   statuses separately from failures. When `underpowered` is true, report the
   result as undecided and pass on `recommendation`; more trials need the user's
   authorization.
   Then read `summary.skills` for the pooled verdict of each skill, and report
   it as a separate, ungated result.
   When the run used `--noise-floor`, report each change as `within` or beyond
   the floor, and report `{stale: true}` floors as not applying. In an A/A run,
   report the noisy cases, and a pooled verdict other than `inconclusive` as
   drift across the skill.
7. Read a sample of traces under `run_dir/trials/` before you claim a behavior.
8. To explain a change over time, read `seatrial trend --json --case ID` and
   name the identity field in `changes` that moved with the pass rate. Quote
   the latest row's `drift.reading` for whether the move exceeds chance; drift
   tests one arm across runs, while only `compare` tests a change between arms.

## Non-interactive setup

```sh
seatrial init --yes --skills plugins/my-plugin --host claude --json
seatrial new-case --skill my-skill --id my-skill-001 --summary "Asks before deleting files." --json
seatrial check-case --case my-skill-001 --json
```

To grade a setup on the repository's own code, draft a case from a commit that
added tests, then check it:

```sh
seatrial new-case --from-commit REV --skill SKILL --json
seatrial check-case --case CASE_ID --json
```

Pass `--skill` with the skill the case measures. Leave it out only when the
commit changes one skill (the draft takes it) or the project has no skills (the
draft uses `agent`); otherwise the command exits 2 and lists the skills. Use
`--skill agent` for a case about the whole setup: its trigger is `auto`, so it
measures discovery as much as any skill.

It runs one or two sessions of the first configured host to write the request;
pass `--draft-host HOST` to choose it, or `--no-model` to use the commit message.
The JSON gives `case`, `commit`, `parent`, `tests`, `command`,
`command_detected` (true when seatrial chose the command; check it, or pass
`--test-command`), `trigger`, `request`, `request_by` (`host/model`, or null when
the commit message was used), `names` (what the tests rely on),
`keep_candidates` (setup paths the tests seem to read; add one to `KEEP` in
`case.py` only when `reference` fails without it), and `warnings`. Report each
warning. Before a trial,
check that `REQUEST` in `case.py` names every entry of `names` and does not
describe the implementation. On exit 2, the commit has no test files, changes
only tests, or needs `--test-command`.

`init` refuses to replace an existing `seatrial.toml` without `--force`.

`init --json` never runs trials. Read the JSON to learn what it wrote:

- `inventory`: the agent setup it found. `skills`, `instructions` (files a
  registered host reads, at the root and in subfolders, such as `pkg/AGENTS.md`), `docs` (files the instruction files point to with a
  Markdown link or an `@path` import), `mcp`, `models` (what trials run), and
  `project_models` (what the project's own host settings choose, or `null`).
- `arms` is `["no-setup", "current"]`. `current` mounts the inventory from
  `HEAD` (`WORKTREE` outside a Git checkout); `no-setup` mounts nothing.
  `files` and `mcp` repeat what `current` mounts.
- `setup` names what `current` holds: `skills`, `instructions`, `mcp`, or
  `none` (both arms are the same; add a setup file and run `init --force`).
- `baseline`: the compare that grades the setup. When `ready` is true, it lists
  `cases`, `hosts`, `models`, `looks`, `trials` (the most the sequential compare
  runs), and `cost_usd` (an estimate from past runs, or `null` when no past run
  on the model reported a cost; Codex reports none). `command` runs exactly
  that plan, starting with a pilot (`--pilot`): one trial per arm and host,
  whose cost and projected total print on stderr. Without a terminal the pilot
  goes on, unless you add `--max-cost-usd` and the projection is above it; then
  the run stops after the pilot, exits 0, and adds no trend rows. Ask the user
  before you run it, and say the trial count and cost.
  When `ready` is false, relay `reason`: no case of the project's own yet (the
  example case does not count), equal arms, a host CLI missing, no host that
  reads the mounted instruction files, or a check the compare would fail before
  its first trial, such as more trials than `[limits] max_runs` or an MCP
  variable that is not set. `command`, when set, is the compare to run once
  fixed; when `cases` is empty, add `--case ID` for each case of the project's
  own, or the example case runs too.

`note` is a string, or `null`, that says what the user must still add or fix,
such as a host that reads none of `files`, instruction files that `HEAD` does
not have yet (commit them before the baseline), uncommitted changes the baseline
leaves out, files that `current` leaves out (a case fixture holds them, Git
ignores them, or seatrial cannot attach the MCP file), or an MCP server that
reads a variable `[run] pass_env` does not list. Relay it. If the user has skills that
`init` did not find, run `init --skills PATH --force`. The example case is
`<skill>-smoke-001`, or `agent-smoke-001` in the group `agent` when the project
has no skills; it passes when the agent answers and changes no file.
`init --baseline` grades the baseline in the same command and cannot take `--json`;
it exits 3 when the baseline cannot run yet, after writing `seatrial.toml`.

To start from an example project instead, run `seatrial init --example NAME --json`
in an empty folder. `NAME` is `instructions`, `mcp`, `model-upgrade`, or `skill`;
each is a folder under [examples](../examples) with a README that gives the
compare command. It refuses to replace any file without `--force`, and takes no
detection options such as `--skills`. The JSON lists `arms` and `written`.
