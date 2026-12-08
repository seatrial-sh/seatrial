# Continuous integration

seatrial needs no plugin for any CI platform. Every integration uses three
outputs that work anywhere:

| Output | Flag | Use |
|---|---|---|
| Comment Markdown on stdout | `--format comment` | Post as a pull request or merge request comment |
| Comment Markdown appended to a file | `--summary-file PATH` | Fill a job summary, or keep as an artifact |
| One JSON document on stdout | `--json` | Parse verdicts and readings in scripts |
| Badge JSON on stdout | `--format badge` | Show the latest result in a README through a shields.io endpoint badge |
| One HTML page on stdout | `--format html` | Share a run as a standalone page, or embed it in a site |

The exit code gates the job: `--fail-on-regression` exits 4 on any `regressed`
verdict. [Exit codes](agents.md#exit-codes) lists the rest.

## What the comment contains

`--format comment` prints Markdown in this order:

1. **The headline**: what happened in one bold sentence, such as "Your change
   to skills helped: case greet-001 passed 9/10, up from 2/10", how sure the run
   is, and **Next:** what to do. A regression always leads, even when another
   case improved.
2. One line per verdict count, such as `- **regressed**: 1`, with how many
   of them are `cheaper` or `costlier`.
3. **Noisy cases**, in an A/A run: cases whose identical arms still gave
   `improved` or `regressed`, with how far they drifted.
4. **Needs attention**: the `regressed` and `inconclusive` results, each with
   its effect, its reading and, when the run was too small, how many trials
   would decide it.
5. **Pooled by skill**: one line per skill, marked as reported and not gated.
6. Notes on the A/A label or noise floor, the correction, and sequential
   stops, when the run used them, then the total host-reported cost.
7. The full results table and the reading of every verdict, inside an HTML
   `<details>` block. Renderers without HTML support show the tags as text.

Progress and the run directory go to stderr, so stdout holds only the Markdown.
`--summary-file` appends the same Markdown with any `--format`, and with
`--json`. The run directory stays out of the Markdown because it is a local path.

## Any platform

```sh
seatrial compare --base origin/main --skill my-skill --n 10 --max-cost-usd 5 \
  --format comment --summary-file seatrial.md --fail-on-regression
```

Or let seatrial pick the cases and trial counts from what the branch changed:

```sh
seatrial check --max-cost-usd 5 --format comment --summary-file seatrial.md
```

`check` compares the merge base with the checkout, so clone with full history
(`fetch-depth: 0` on GitHub). On GitHub Actions it reads the pull request base
from `GITHUB_BASE_REF`; elsewhere pass `--base origin/main`. It exits 4 on a
regression without a flag, and 0 when the branch changed nothing that a case
covers.

Then post `seatrial.md` with your platform's comment command or API, or keep it
as a job artifact. Run the post step even when seatrial exits 4, so the comment
explains the failure, and skip it when the file is empty: seatrial then failed
before it printed a report. A run that stopped early says so on the comment's
first line. Above about 50,000 characters, the comment replaces the full table
with a pointer to `seatrial report`.

To gate on more than regressions, read the JSON. This command fails the job when
any comparison was too small to decide:

```sh
seatrial report latest --json | jq -e '[.summary.cases[].hosts[].interpretation | select(. != null and .underpowered)] | length == 0'
```

[Using seatrial from an agent](agents.md#json-output) lists the `interpretation`
fields.

## Badge and shareable page

`--format badge` and `--format html` work on `run`, `compare`, `check`, and
`report`. Both read only the stored summary, so `seatrial report RUN_DIR`
renders them from any saved run, including runs made before these formats
existed. Neither changes a verdict or an exit code. With `--json` as well, the
badge or page still prints: `--json` then makes errors and `--dry-run` plans
JSON, nothing else.

### README badge

`--format badge` prints a [shields.io endpoint](https://shields.io/badges/endpoint-badge)
document, with the seatrial sonar mark as its logo:

```json
{"schemaVersion": 1, "label": "seatrial", "message": "no regression", "color": "7CF5C8",
 "labelColor": "0C1B2E", "logoSvg": "<svg ...>"}
```

The message follows the headline, so the badge and the report never disagree.
The first row that matches wins. The colors are the report's own, on a navy
label:

| The run | Message | Color |
|---|---|---|
| No case ran | `no results` | slate `8BA3C1` |
| One arm, or several arms without a base | `85% pass (17/20)`: primary passes over valid trials, all cases pooled | cyan `4FD1FF` at 90% and up, mint `7CF5C8` at 75%, amber `FFD166` at 50%, orange `FFA36B` at 25%, coral `FF7A59` below |
| Both arms ran the same setup (A/A), and a case was noisy | `A/A noisy` | amber `FFD166` |
| A/A, and every case agreed | `A/A stable` | mint `7CF5C8` |
| Any case `regressed` | `regressed` | coral `FF7A59` |
| Any case `improved` | `improved` | cyan `4FD1FF` |
| Any case `inconclusive` | `inconclusive` | amber `FFD166` |
| Every compared case `non-inferior` | `no regression`, or `no regression (small run)` when a case carries the `underpowered` qualifier | mint `7CF5C8` |
| No case could be compared | `no verdict` | slate `8BA3C1` |

A run that stopped early adds `(partial)`. A pass-rate badge is a rate, not a
verdict: it pools every case, so read the report for the weakest one.

shields.io fetches the JSON itself, so publish it at a public URL: commit it to
a public repository, a gist, or GitHub Pages. For example, in a nightly job on
the default branch, a one-arm run gives a pass-rate badge:

```sh
seatrial run --n 10 --max-cost-usd 5 || true
seatrial report latest --format badge > .seatrial/badge.json
```

After a `compare` or `check`, the same command gives that comparison's verdict.
When `check` finds nothing to compare, `--format badge` still prints a valid
`no results` badge, and `--format html` a page saying so, with the reason on
stderr, so a file you redirect to never holds plain text.

Then add the badge to the README, with the raw URL of that file:

```markdown
![seatrial](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/OWNER/REPO/main/.seatrial/badge.json)
```

Override the label with shields.io's own query parameter, such as
`&label=agent%20setup`.

### Shareable HTML page

`--format html` prints one self-contained page: inline CSS, no scripts, no
fonts or images to load, and no local paths. It works offline, as a CI
artifact, or on any static host.

```sh
seatrial report latest --format html > seatrial-report.html
```

The page holds, in order:

1. The headline, under a label and a top border in the outcome's color, with
   the next step and one count per verdict. Beside it, a sonar chart places
   each compared case by its primary effect: farther out is better, inside the
   dashed core is worse, and a hollow blip is not settled. Each blip's number
   matches its result row.
2. The run: arms, what changed, hosts, models, trials per side, and cost.
3. The results, one row per case and host. Each row draws the primary pass
   rate before and after as a tick on a 0-100% track, with its 95% Wilson
   interval as a band around it, so overlapping intervals are visible at a
   glance. Then the effect with its Newcombe interval, and the verdict:
   filled for `improved` and `regressed`, outlined otherwise. Click a row to
   open every assertion with its p-value, the other numbers (valid trials, all
   pass, pass^k, cost, turns, wall time), and the reading of the verdict.
   `regressed` rows start open.
4. Pooled skill verdicts and run notes (invalid trials, model changes, noise
   floor, correction, sequential stops), when the run has them.
5. A short guide to reading each part, linking to
   [Statistics](statistics.md#how-to-read-a-result), and the badge.

Rows open and close with the HTML `<details>` element, so the page needs no
script. It is dark by default and follows the reader's light setting. On a
phone it drops the sonar, stacks each row into a card, and lists `regressed`
cases first.

To embed the report in another site, take the `<style>` block and the
`<article class="seatrial-report">` element that follows it: every CSS rule is
scoped to `.seatrial-report`, so it neither leaks into nor inherits from the
host page's classes. To restyle it, override the `--sr-` custom properties on
`.seatrial-report`, such as `--sr-bg`, `--sr-accent`, `--sr-good`, `--sr-bad`,
or the fonts `--sr-display` and `--sr-mono`. Set `data-theme="light"` or
`data-theme="dark"` on the article to fix the theme. The article carries
`data-status` (the badge's outcome, such as `regressed` or `pass-rate`) and
`data-badge` (its message); each result row carries `data-case`, `data-host`,
`data-arm`, and `data-verdict`, so a host page can filter or highlight rows
with CSS alone.

## Host CLIs in CI

Each native trial runs a host CLI, so the CI image needs that CLI installed and
signed in, and every trial spends that account's quota. Set `--n`,
`--max-runs`, `--max-minutes`, and `--max-cost-usd` in the job.
[Hosts](hosts.md) describes each adapter.

## Sign in with an API key

CI has no browser, so sign in with an API key stored as a CI secret, not with a
subscription login. Expose the key to the seatrial step as an environment
variable. seatrial passes each adapter's own variables to its trials and drops
the rest of the environment:

| Host | Secret as | Adapter passes | Extra step |
|---|---|---|---|
| `claude` | `ANTHROPIC_API_KEY` | `ANTHROPIC_*`, `CLAUDE_CODE_*`, `AWS_*`, and cloud provider variables | None. Each trial gets a private `CLAUDE_CONFIG_DIR` |
| `codex` | `OPENAI_API_KEY` | `OPENAI_*`, `AZURE_OPENAI_*` | Write a login file once, before seatrial runs (below) |

Codex CLI reads its login from `CODEX_HOME`, and seatrial copies that login into
each trial. Create it from the key:

```sh
export CODEX_HOME="$RUNNER_TEMP/codex-home"   # any private folder
mkdir -p "$CODEX_HOME" && chmod 700 "$CODEX_HOME"
printenv OPENAI_API_KEY | codex login -c 'cli_auth_credentials_store="file"' --with-api-key
```

Keep `CODEX_HOME` set for the seatrial step. A proxy or gateway that needs other
variables, such as `MY_PROXY_TOKEN`, works once you name them in
[`run.pass_env`](configuration.md). seatrial writes no environment to the run
directory, but the agent in a trial sees the key and can print it into its
trace. The run directory is as sensitive as the key: anyone who can download
the job's artifacts can read it. Keep `set -x` and `env` out of the
job, or the log shows the key.

Run `seatrial doctor` in the job to check that each host CLI is on `PATH`.
`doctor` does not test the key; the first trial does, and a rejected key stops
the run with exit 1.

## Two lanes

Split the cost between a fast check on every pull request and a full check on a
schedule. Both use `--model HOST=MODEL`, so neither lane changes
`seatrial.toml`:

| Lane | Trigger | Model | Trials | Selection |
|---|---|---|---|---|
| Pull request | Each push to a pull request | A small, cheap model, such as `--model claude=claude-haiku-5-5` | `--n 10` with `--sequential`: a clear case stops after 5 trials per revision. `--sequential` needs an `--n` above 5 to take more than one look | `--changed origin/<target>`: only the cases the change affects |
| Nightly | A schedule on the default branch | The model people use, such as `--model claude=claude-opus-5-5` | The configured `run.n`, or 10 to claim an effect | Every case, compared with the last release tag or a fixed baseline revision |

A cheap model can miss a regression that the full model shows, and the reverse.
Treat the pull request lane as a smoke check and the nightly lane as the
evidence. Use `--correction holm` when many cases run, so one lucky case does
not fail the gate; the reusable workflow below uses it by default.
[Statistics](statistics.md) explains the corrections and how many trials
decide a verdict.

A run whose two revisions mount identical skills, such as a push to the default
branch compared with itself, is labelled `a/a`: its differences measure noise,
and its report lists noisy cases first. Pass such a run to later comparisons
with `--noise-floor RUN_DIR`; see [the noise floor](statistics.md#noise-floor-aa-runs).

## Model-upgrade gate

When a new model or CLI version ships, compare it with the current one on the
same skills before you switch. Both arms mount the same revision, so every
verdict judges the head model against the base model:

```sh
seatrial compare --base HEAD --head HEAD \
  --base-model claude=claude-sonnet-5-5 --head-model claude=claude-haiku-5-5 \
  --n 10 --correction holm --fail-on-regression --format comment
```

`non-inferior` or `improved` on every case means the candidate is at least as
good at the measured behavior; `regressed` exits 4 and names the cases. The
comment opens by saying the arms differ only in model. Trials where the host
reports another model than the one asked for are marked `wrong_model` and left
out, so a silent fallback cannot pass the gate. To test a new CLI version, run
the same command in two jobs, one per CLI version, or keep both models fixed and
read `cli_version` in the trend.

With the reusable workflow, set `base-ref: HEAD`, `changed: false`, and pass the
models through `extra-args`:

```yaml
    with:
      base-ref: HEAD
      changed: false
      hosts: claude
      extra-args: --base-model claude=claude-sonnet-5-5 --head-model claude=claude-haiku-5-5
      n: 10
```

To see how several models do without a verdict, such as before choosing a
candidate, use `seatrial run --model claude=claude-sonnet-5-5,claude-haiku-5-5`.

## GitHub Actions

The fastest start is `seatrial ci`. It writes `.github/workflows/seatrial.yml`
for the hosts in `[cases] hosts` and runs no trials:

```sh
seatrial ci                       # write the workflow
seatrial ci --dry-run             # print it; write nothing
seatrial ci --host claude --max-cost-usd 3
```

The job runs on each pull request from the same repository (forks get no
secrets). It installs the seatrial version that wrote it and each host's CLI,
signs each host in from a repository secret (`ANTHROPIC_API_KEY` for `claude`,
`OPENAI_API_KEY` for `codex`), runs `seatrial check` with a cost cap (default
$5), and posts the report as a comment. The command prints which secrets to add.
When `seatrial.toml` sits below the repository root, the job runs in its folder.
An existing file that differs is kept unless you pass `--force`. With `--json`,
the output holds the path, the secrets, and the workflow text.

The workflow is plain steps you can edit. For more, such as keeping the run
directory as an artifact or trend history, use one of the two below.

Two ways run seatrial on GitHub: the **action**, one step you add to your own
job, and the **reusable workflow**, a whole job that also posts the comment,
uploads the run directory, and keeps trend history. Both run the same code: the
reusable workflow calls the action.

### Action

The action `seatrial-sh/seatrial`, listed on the GitHub Marketplace, installs
seatrial in a private virtual environment, runs `seatrial compare`, appends the
comment Markdown to the job summary, and fails the step on a regression.
Installing the host CLIs and signing them in stay your own steps before it, so
the action works with any host:

```yaml
name: Skills

on: pull_request

permissions:
  contents: read
  pull-requests: write

jobs:
  evaluate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with:
          fetch-depth: 0  # --changed and --base read the history
          persist-credentials: false

      - name: Install the host CLI
        run: npm install -g @anthropic-ai/claude-code

      - name: Evaluate
        id: seatrial
        uses: seatrial-sh/seatrial@v0
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
        with:
          hosts: claude
          models: claude=claude-haiku-5-5
          n: 10
          max-cost-usd: "2"

      # A fork's read-only token cannot comment; the job summary still has the report.
      - name: Comment on the pull request
        continue-on-error: true
        if: always() && env.SEATRIAL_COMMENT != ''
        env:
          GH_TOKEN: ${{ github.token }}
          COMMENT: ${{ env.SEATRIAL_COMMENT }}
          PR_NUMBER: ${{ github.event.pull_request.number }}
        run: |
          [ -s "$COMMENT" ] || exit 0
          gh pr comment "$PR_NUMBER" --body-file "$COMMENT"
```

`@v0` follows the newest 0.x release, and installs the seatrial version of that
release from PyPI. For a fixed version, pin a full release tag, `@vX.Y.Z`, or a
commit SHA. The action ships from seatrial 0.6.0 on, so `v0` and the release
tags that carry it start with that release.

For Codex CLI, sign in from `OPENAI_API_KEY` before the action, as
[Sign in with an API key](#sign-in-with-an-api-key) shows, and keep
`CODEX_HOME` in the job's environment. For Amazon Bedrock and other providers,
set their variables in the action step's `env`.

| Input | Default | Meaning |
|---|---|---|
| `seatrial-version` | the action's release | Version from PyPI; `latest` installs the newest |
| `seatrial-package` | none | pip requirement installed instead, such as `.` or a Git URL |
| `python-version` | `3.12` | Python for seatrial; empty uses the runner's `python3`. The action leaves your job's Python unchanged |
| `working-directory` | `.` | Folder with `seatrial.toml` |
| `base-ref` | `origin/<target>` | Revision passed to `--base` and `--changed` |
| `changed` | `true` | Add `--changed <base-ref>` |
| `select` | none | More selectors, such as `--skill my-skill` |
| `hosts` | each case's hosts | Space-separated hosts, each passed as `--host` |
| `models` | `[hosts.models]` | Space-separated `HOST=MODEL` pairs, each passed as `--model` |
| `n` | `run.n` | Trials per case, host, and revision; `0` keeps the configured value |
| `sequential` | `true` | Add `--sequential` |
| `correction` | `holm` | `--correction`: `none`, `holm`, or `bh` |
| `max-cost-usd` | no cap | `--max-cost-usd`, as a string |
| `max-minutes` | `limits.max_minutes` | `--max-minutes`; `0` keeps the configured limit |
| `extra-args` | none | More `compare` options, such as `--effort low` |
| `dry-run` | `false` | Write the trial plan to the job summary; make no native calls |
| `fail-on-regression` | `true` | Fail the step on exit 4; errors fail it either way |

| Output | Meaning |
|---|---|
| `exit-code` | seatrial's exit code: 0 passed, 4 regressed, 5 no affected case, 1 stopped early or could not start |
| `run-dir` | The run directory, with `summary.json` and the trials; empty when no run started |
| `comment-file` | The comment Markdown, for a step that posts it; empty on a dry run |
| `verdicts` | Verdict counts as JSON, such as `{"improved": 1, "non-inferior": 3, "regressed": 0, "inconclusive": 0}` |
| `improved`, `non-inferior`, `regressed`, `inconclusive` | Each count on its own, for `if:` conditions |

The action also exports `SEATRIAL_STATE`, `SEATRIAL_COMMENT`,
`SEATRIAL_EXIT_CODE`, and `SEATRIAL_RUN_DIR` to later steps and puts `seatrial`
on `PATH`, so a later step can run `seatrial trend` or `seatrial report`, even
after the action failed the step. To keep the run directory, upload
`SEATRIAL_STATE` with `actions/upload-artifact` and `if: always()`.

### Reusable workflow

The seatrial repository ships `.github/workflows/seatrial.yml`. It runs your
setup script, signs in to Codex CLI from `OPENAI_API_KEY`, runs the action
above with `--changed`, posts the comment, uploads the run
directory, and sets the job result from seatrial's exit code:

| Exit | Job | Comment |
|---|---|---|
| 0 | Passes | Posted |
| 5, no affected case | Passes | None; the job summary says why |
| 4, a regression | Fails | Posted |
| 1, stopped early at `max-cost-usd`, `max-minutes`, a usage limit, or a sign-in failure | Fails | Posted; its first line says the results are partial |
| 1, could not start, such as on a missing host CLI | Fails | None; read the Evaluate step's log |
| 2 or 3, a usage or configuration error | Fails | None; read the Evaluate step's log |

Pin the workflow to a release tag or commit SHA, and set `seatrial-version` to
the same release, so the CLI accepts the options the workflow passes. From
0.6.0 on, the workflow runs the action at the tag `v` plus `seatrial-version`,
so pinning the version pins the action too. Without a version, it runs the
action at `v0`:

<!-- x-release-please-start-version -->

```yaml
name: Skills

on:
  pull_request:
  schedule:
    - cron: "0 3 * * *"

jobs:
  pull-request:
    if: github.event_name == 'pull_request'
    uses: seatrial-sh/seatrial/.github/workflows/seatrial.yml@v0.7.1
    permissions:
      contents: read
      pull-requests: write
    with:
      seatrial-version: 0.7.1
      setup: npm install -g @anthropic-ai/claude-code
      hosts: claude
      models: claude=claude-haiku-5-5
      n: 10
      max-cost-usd: "2"
    secrets:
      ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}

  nightly:
    if: github.event_name == 'schedule'
    uses: seatrial-sh/seatrial/.github/workflows/seatrial.yml@v0.7.1
    permissions:
      contents: read
    with:
      seatrial-version: 0.7.1
      setup: npm install -g @anthropic-ai/claude-code
      hosts: claude
      models: claude=claude-opus-5-5
      base-ref: origin/stable
      changed: false
      sequential: false
      n: 10
      max-cost-usd: "40"
      retention-days: 30
      history: true
    secrets:
      ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

<!-- x-release-please-end -->

The nightly job compares the default branch with `origin/stable`, a branch
that holds your last released skills in this example; a release tag works too.
Without `base-ref`, the workflow uses `origin/` plus the pull request's target
branch, or the default branch on other events. On the default
branch itself, such as on a schedule, that compares the branch with itself, so
set `base-ref`.

The nightly lane runs every case 10 times per revision. With more than five
cases on one host, that exceeds the default `limits.max_runs` of 100, and one
trial at a time can outlast `limits.max_minutes` and `timeout-minutes`. Raise
`[limits]` and `run.jobs` in `seatrial.toml` and `timeout-minutes` to fit.

| Input | Default | Meaning |
|---|---|---|
| `action-ref` | `v<seatrial-version>` from 0.6.0 on, else `v0`, or `main` before `v0` exists | Ref of the action that runs the evaluation |
| `action-repository` | `seatrial-sh/seatrial` | Repository that `action-ref` names, such as a fork's own for its CI |
| `seatrial-version` | latest | Version from PyPI; match the workflow's tag |
| `seatrial-package` | none | pip requirement installed instead, such as a Git URL; a relative path resolves against the checkout |
| `python-version` | `3.12` | Python for seatrial |
| `runs-on` | `ubuntu-latest` | Runner label |
| `working-directory` | `.` | Folder with `seatrial.toml` |
| `setup` | none | Shell script that installs the host CLIs |
| `base-ref` | `origin/<target>` | Revision passed to `--base` and `--changed` |
| `changed` | `true` | Add `--changed <base-ref>` |
| `select` | none | More selectors, such as `--skill my-skill` |
| `hosts` | each case's hosts | Space-separated hosts, each passed as `--host` |
| `models` | `[hosts.models]` | Space-separated `HOST=MODEL` pairs, each passed as `--model`; name only selected hosts, or set `hosts`, because a pair for an unselected host is a usage error |
| `n` | `run.n` | Trials per case, host, and revision; `0` keeps the configured value |
| `sequential` | `true` | Add `--sequential` |
| `correction` | `holm` | `--correction`: `none`, `holm`, or `bh` |
| `max-cost-usd` | no cap | `--max-cost-usd`, as a string |
| `max-minutes` | `limits.max_minutes` | `--max-minutes`; `0` keeps the configured limit |
| `extra-args` | none | More `compare` options, such as `--effort low` |
| `dry-run` | `false` | Write the trial plan to the job summary; make no native calls |
| `comment` | `true` | Post the comment on the pull request |
| `retention-days` | `14` | Days to keep the run directory artifact; `0` uses the repository setting |
| `artifact-name` | `seatrial-run-<run id>-<attempt>` | Run directory artifact name; set a distinct one for each call in one workflow run |
| `history` | `false` | Keep the trend history in the Actions cache and add `seatrial trend` to the job summary |
| `history-key` | `seatrial-history` | Cache key prefix for the history; give each lane, and each call in one workflow run, its own |
| `history-last` | `10` | Runs per case, host, and arm in the per-run tables (`trend.md`); the job summary shows the last 5 of them per series; `0` keeps all |
| `env` | none | Non-secret `NAME=VALUE` lines for the host CLIs, one per line |
| `timeout-minutes` | `120` | Job timeout |

Every secret is optional; pass the ones your hosts sign in with.

| Secret | Used by |
|---|---|
| `ANTHROPIC_API_KEY` | The `claude` host, with an Anthropic API key |
| `CLAUDE_CODE_OAUTH_TOKEN` | The `claude` host, with a Claude Code OAuth token in place of an API key |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | The `claude` host through Amazon Bedrock |
| `OPENAI_API_KEY` | The `codex` host; the workflow runs `codex login` with it |
| `AZURE_OPENAI_API_KEY` | The `codex` host through Azure OpenAI |

A provider also needs settings that are not secret. Put them in `env`; the
workflow rejects lines that are not `NAME=VALUE`. For Claude through Bedrock:

```yaml
    with:
      env: |
        CLAUDE_CODE_USE_BEDROCK=1
        AWS_REGION=us-east-1
    secrets:
      AWS_ACCESS_KEY_ID: ${{ secrets.AWS_ACCESS_KEY_ID }}
      AWS_SECRET_ACCESS_KEY: ${{ secrets.AWS_SECRET_ACCESS_KEY }}
```

Only `ANTHROPIC_API_KEY` gives each Claude trial a private `CLAUDE_CONFIG_DIR`.
With the other sign-ins, trials share the runner's Claude configuration, which
is empty on a fresh hosted runner. Vertex AI needs a credentials file that the
workflow does not create; use your own steps for it.

The workflow sets `SEATRIAL_STATE` to a temporary folder and uploads it as the
artifact `seatrial-run-<run id>-<attempt>`, or `artifact-name`. Two calls in
one workflow run, such as one job for each host, need distinct `artifact-name`
values, or the second upload fails. `actions/upload-artifact` skips
hidden paths, so copied logins never reach the artifact. A `run.state_dir` in
`seatrial.toml` overrides `SEATRIAL_STATE`; remove it, or the artifact is
empty. The job output `exit-code` holds seatrial's exit code. Each run posts a
new comment.

The job takes the caller's token permissions. Grant `pull-requests: write` for
the comment. On a fork's pull request, the token stays read-only and secrets are
absent, so the comment step fails without failing the job and native trials
cannot sign in. Run the reusable workflow only for branches in your repository,
or set `dry-run: true` for forks.

### Trend history

Each runner starts empty, so the history that `seatrial trend` reads needs a
place between runs. With `history: true`, the workflow restores
`history.jsonl` from the Actions cache before the run, appends the run's rows,
adds the trend summary to the job summary, and saves the file under a new cache
key. The run directory artifact holds a copy too.

The trend summary prints one row per case, host, and arm with its drift test,
puts series with significant drift under "Needs attention", and collapses the
rest. The per-run tables go to `trend.md` in the run directory, so the artifact
keeps them while a lane with hundreds of cases stays within the job summary
limit. Above about 50,000 characters, the collapsed block becomes a pointer to
`seatrial trend --json` and the artifact. Drift is report-only here; to fail a
scheduled job on a decline, add a step that runs `seatrial trend
--fail-on-drift` (exit 6) after the evaluation; it gates only the series that
ran in the newest run. See [drift across
runs](statistics.md#drift-across-runs).

Turn it on for the nightly lane, which runs every case on the same baseline and
model each night. Leave it off for the pull request lane: its rows come from
branches under review and from a cheaper model, so they would break the series.
Two lanes that both keep history need distinct `history-key` values, and so
do two calls in one workflow run, such as one job for each host: calls that
share a key save to the same cache entry, and only the first save keeps its
rows.

`trend` keeps only rows whose project root matches the checkout's absolute
path. Keep the lane on one kind of runner: a runner whose workspace path
differs, such as a self-hosted or container runner after `ubuntu-latest`,
starts a new series, and the earlier rows stay in the file but are hidden.

GitHub evicts a cache entry unused for 7 days, and a pull request branch reads
the default branch's entries but cannot write them. A nightly lane keeps its
entry in use. To keep the history longer, copy `history.jsonl` from the artifact
to storage you control.

On another platform, keep `history.jsonl` from the state directory
(`SEATRIAL_STATE`, or `run.state_dir`) in that platform's cache, and restore it
there before the next run.

### Your own steps

```yaml
permissions:
  contents: read
  pull-requests: write

steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0
  - name: Evaluate
    run: >
      seatrial compare --base origin/${{ github.base_ref }} --skill my-skill --n 10
      --max-cost-usd 5 --format comment --summary-file "$GITHUB_STEP_SUMMARY"
      --fail-on-regression > seatrial.md
  - name: Comment
    if: always() && github.event_name == 'pull_request'
    run: |
      [ -s seatrial.md ] || exit 0
      gh pr comment ${{ github.event.pull_request.number }} --body-file seatrial.md
    env:
      GH_TOKEN: ${{ github.token }}
```

`GITHUB_STEP_SUMMARY` names the job summary file, so the same Markdown also
appears on the run page. Pull requests from forks get a read-only token, so the
Comment step fails there; the job summary still works. An empty `seatrial.md`
means seatrial failed before it printed: read the Evaluate step's log.

## GitLab CI

```yaml
seatrial:
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  script:
    - git fetch origin "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME"
    - status=0
    - seatrial compare --base "origin/$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" --skill my-skill --n 10
      --max-cost-usd 5 --format comment --fail-on-regression > seatrial.md || status=$?
    - glab mr note "$CI_MERGE_REQUEST_IID" --message "$(cat seatrial.md)"
    - exit $status
  artifacts:
    when: always
    paths: [seatrial.md]
```

`glab` needs a token with API scope in `GITLAB_TOKEN`.

## Azure Pipelines

```yaml
steps:
  - checkout: self
    fetchDepth: 0
  - script: >
      seatrial compare --base origin/main --skill my-skill --n 10
      --max-cost-usd 5 --format comment --summary-file $(Agent.TempDirectory)/seatrial.md
      --fail-on-regression
    displayName: Evaluate
  - script: echo "##vso[task.uploadsummary]$(Agent.TempDirectory)/seatrial.md"
    displayName: Attach summary
    condition: always()
```

The `task.uploadsummary` command adds the Markdown to the run's summary tab.
Replace `origin/main` with the pull request's target branch.
