<!-- markdownlint-disable-next-line MD041 -->
<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/hero-dark.svg">
  <img alt="seatrial: prove your coding agent setup helps — test AGENTS.md, skills, MCP tools, and models on real CLIs, graded by Python code and gated in CI." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/hero-light.svg" width="100%">
</picture>
</p>

<p align="center">
  <a href="https://github.com/seatrial-sh/seatrial/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/seatrial-sh/seatrial/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://pypi.org/project/seatrial/"><img alt="PyPI" src="https://img.shields.io/pypi/v/seatrial?color=4FD1FF&labelColor=0C1B2E"></a>
  <a href="#quick-start"><img alt="Claude Code and Codex" src="https://img.shields.io/badge/CLIs-Claude%20Code%20%C2%B7%20Codex-4FD1FF?labelColor=0C1B2E"></a>
  <img alt="Python 3.11+, zero dependencies" src="https://img.shields.io/badge/dependencies-none-7CF5C8?labelColor=0C1B2E">
  <a href="https://github.com/seatrial-sh/seatrial/blob/main/LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-8BA3C1?labelColor=0C1B2E"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-you-get">What you get</a> ·
  <a href="#ci-gates-and-pr-comments">CI &amp; PRs</a> ·
  <a href="#use-cases">Use cases</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#real-results">Real results</a> ·
  <a href="#faq">FAQ</a> ·
  <a href="#documentation">Docs</a>
</p>

---

You run CI on every line of code, yet the files steering your coding agents —
`AGENTS.md`, `CLAUDE.md`, skills, MCP tool descriptions, and model picks —
still ship on gut feel. One lucky run makes a change look helpful; a silent
regression surfaces weeks later as *"the agent feels worse."*

**seatrial is CI and A/B testing for your coding agent's setup.** Ask your agent
*"did this change help?"* It runs the same tasks repeatedly on your before and
after setups using the real Claude Code and Codex CLIs, grades every run with
Python code (not another LLM judge), and gives you a statistical verdict you
can gate merges on. **No Docker, no LLM-judge fees, no cloud account.**

## Quick start
<!-- markdownlint-disable-next-line MD034 -->
https://github.com/user-attachments/assets/7b77fcbc-e42c-4daf-b1dc-bad7b334885a

**1. Install the plugin** (or [skills CLI](https://skills.sh) / [uv](https://docs.astral.sh/uv/)):

In Claude Code (or `/plugin install seatrial --marketplace seatrial-sh/seatrial` inside a session):

```sh
claude plugin marketplace add seatrial-sh/seatrial
claude plugin install seatrial@seatrial
```

In Codex:

```sh
codex plugin marketplace add seatrial-sh/seatrial
codex plugin add seatrial@seatrial
```

Any agent that reads skills, plus keeping the CLI on `PATH`:

```sh
npx skills add seatrial-sh/seatrial
uv tool install seatrial   # optional: the skill uses uvx seatrial automatically
```

Requires Python 3.11+, Git, and at least one signed-in CLI (`claude` or
`codex`) on macOS, Linux, or WSL. Other ways to install the CLI:
[Install](https://github.com/seatrial-sh/seatrial/blob/main/docs/install.md).

**2. Open your coding agent in your repository and ask:**

```text
Set up seatrial in this repo, draft test cases from 3 recent commits,
and tell me whether our current agent setup actually helps.
```

Your agent scans your existing setup, turns past commits into code-graded tests,
shows the trial plan and baseline cost estimate (using a 1-trial pilot on new
repos), and **waits for your approval** before spending anything.

**3. After any edit to a skill, `AGENTS.md`, an MCP server, or a model:**

```text
Did my change help?
```

<details>
<summary>Or drive the CLI yourself in four commands</summary>

```sh
seatrial init                          # scan your setup and write seatrial.toml
seatrial new-case --from-commit HEAD~3 # draft a code-graded case from a past commit
seatrial check-case                    # prove every grader works (0 model calls)
seatrial check                         # compare your branch against main
```

Run `seatrial status` at any point to see where the project stands and what
command comes next.

</details>

## What you get

### Verdicts you can merge on — plus cost impact

<p align="center">
  <img alt="Terminal output of seatrial check: a progress bar, a headline card with the verdict in three plain sentences, a results table with before and after pass counts, effects with 95% intervals, median cost shifts, and verdict chips, then one block per case with before and after bars." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/terminal.svg" width="880">
</p>

Every run opens with three plain sentences — **what happened, how sure it is,
and what to do next** — followed by a results table and one block per case
with its before and after pass rates. seatrial also
flags statistically significant **cost shifts** (`improved, costlier` or
`no regression, cheaper`) so you catch runaway token bills before they hit
production.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/compare-dark.svg">
  <img alt="Comparison flow: Before on main passes 4 of 10 trials, After on your branch passes 10 of 10, verdict improved with Fisher p = 0.011. Four verdicts: regressed, improved, no regression, inconclusive." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/compare-light.svg">
</picture>

| Verdict | What it means | Action |
|---|---|---|
| `improved` | Main check passed significantly more often, and no guardrail broke | Keep the change |
| `no regression` | No check dropped by more than two trials (`non-inferior` in CLI/JSON); `(small run)` when the run was too small to rule out a large drop | Safe to keep; not proven better. With `(small run)`, run more trials before you rely on it |
| `regressed` | A must-pass guardrail broke, or a check got significantly worse | Block merge / revert |
| `inconclusive` | Too close to call, or too few valid trials | Run the trial count the report suggests |

### Shareable Sonar report and README badge

Export any run as a single self-contained HTML report — zero JavaScript, zero
network calls, mobile-ready, dark and light theme aware — or a live
[shields.io](https://shields.io/badges/endpoint-badge) README badge:

```sh
seatrial report latest --format html > seatrial-report.html
seatrial report latest --format badge > .seatrial/badge.json
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/report-dark.png">
  <img alt="Self-contained Sonar HTML report showing the verdict headline, sonar effect chart, setup metadata, 95% confidence band bars, expanded per-assertion breakdown, and pooled skill summary." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/report-light.png">
</picture>

<p>
  <img alt="seatrial: improved" src="https://img.shields.io/badge/seatrial-improved-4FD1FF?labelColor=0C1B2E">
  <img alt="seatrial: no regression" src="https://img.shields.io/badge/seatrial-no%20regression-7CF5C8?labelColor=0C1B2E">
  <img alt="seatrial: inconclusive" src="https://img.shields.io/badge/seatrial-inconclusive-FFD166?labelColor=0C1B2E">
  <img alt="seatrial: regressed" src="https://img.shields.io/badge/seatrial-regressed-FF7A59?labelColor=0C1B2E">
</p>

See [badge and shareable page](https://github.com/seatrial-sh/seatrial/blob/main/docs/ci.md#badge-and-shareable-page)
for publishing instructions.

### CI gates and PR comments

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/pr-comment-dark.svg">
  <img alt="GitHub pull request comment generated by seatrial check showing headline verdict, cost, per-case table, and pooled skill result." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/pr-comment-light.svg">
</picture>

`seatrial check` runs the same way on your laptop and in CI: it detects which
setup files changed on the pull request, validates graders, runs only the
affected tests (5 trials per side, a guard against regressions), posts the PR comment,
and exits `4` on any regression. Ask your agent to set it up, or run
`seatrial ci` to write this workflow for your hosts and list the secrets to add:

```yaml
name: Agent setup
on: [pull_request]
permissions: { contents: read, pull-requests: write }
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v6
        with: { fetch-depth: 0 }
      - run: pipx install seatrial && npm install -g @anthropic-ai/claude-code
      - env: { ANTHROPIC_API_KEY: "${{ secrets.ANTHROPIC_API_KEY }}" }
        run: seatrial check --max-cost-usd 5 --format comment --summary-file seatrial.md
      - if: always() && hashFiles('seatrial.md') != ''
        env: { GH_TOKEN: "${{ github.token }}", PR: "${{ github.event.pull_request.number }}" }
        run: gh pr comment "$PR" --body-file seatrial.md
```

Use the ready-made `seatrial-sh/seatrial` GitHub Action or recipes for GitLab
CI and Azure Pipelines in
[continuous integration](https://github.com/seatrial-sh/seatrial/blob/main/docs/ci.md).
Pair it with a nightly `seatrial trend` job to **catch model and CLI drift
overnight** when upstream providers change behavior behind the scenes.

## Use cases

| What you are changing | Question seatrial answers | Runnable example |
|---|---|---|
| **`AGENTS.md` / `CLAUDE.md`** | Does our repo's instruction file actually beat no setup, or did a new rule help? | [`examples/instructions`](https://github.com/seatrial-sh/seatrial/tree/main/examples/instructions) |
| **Agent skills** | Does editing this skill improve reliability without breaking unrelated workflows? | [`examples/skill`](https://github.com/seatrial-sh/seatrial/tree/main/examples/skill) |
| **MCP tool descriptions** | Do updated tool docs make the agent pick the right tool on our built-in zero-API stub server? | [`examples/mcp`](https://github.com/seatrial-sh/seatrial/tree/main/examples/mcp) |
| **Model upgrades & cost cuts** | Does a newer or cheaper model hold up on our own tasks and obey our rules? | [`examples/model-upgrade`](https://github.com/seatrial-sh/seatrial/tree/main/examples/model-upgrade) |

Try any example in a fresh folder in seconds:

```sh
seatrial init --example mcp
```

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/journey-dark.svg">
  <img alt="Four-step workflow: 1. Scan setup with seatrial init, 2. Draft and verify tests from commits, 3. Compare before vs. after on Claude and Codex, 4. Gate PRs and share badge or HTML report." src="https://raw.githubusercontent.com/seatrial-sh/seatrial/main/docs/images/journey-light.svg">
</picture>

<!-- markdownlint-disable-next-line MD034 -->
https://github.com/user-attachments/assets/bfaf8a6a-9a8e-4127-80e4-231941c54753

- **Tests from your real commits — verified before spending $0.01.**
  `seatrial new-case --from-commit REV` rebuilds your repository at the parent
  commit, drafts the agent's prompt from the commit (or reuses the commit
  message with `--no-model`), and uses the tests that commit added as the
  grader. `seatrial check-case` runs with zero model calls to prove the
  untouched code fails and the real fix passes before any paid run starts.
- **Deterministic code grading, zero judge noise.**
  Each test inspects files, Git state, executed commands, MCP tool calls,
  loaded skills, and the final message in Python. Re-grading saved runs after
  tightening an assertion (`seatrial regrade`) is instant and free.
- **Built for AI non-determinism, not guesswork.**
  Agents are noisy: 3 lucky runs mean nothing. seatrial interleaves before and
  after trials in fresh isolated workspaces, filters flaky tests with A/A
  baselines, stops clear cases early at 5 trials, tells you exactly how many
  trials are needed when a run is too close to call, and outputs clean JSON
  (`summary.json`, `--json`) for agents and scripts.

<details>
<summary>Under the hood: statistical guarantees for 3 to 30 trials</summary>

| Question | Method |
|---|---|
| Is the difference real? | Fisher's exact test per check, case, and agent — exact at small sample sizes where normal approximations fail |
| How precise is each pass rate? | Wilson score 95% intervals, well-behaved at 0/10 and 10/10 |
| How big is the change? | Newcombe 95% intervals on the difference in pass rates |
| Testing many cases at once? | Holm (CI gates) or Benjamini-Hochberg (screening) correction to prevent false positives |
| Stop early when clear? | Sequential looks at 5 and 10 trials with alpha spending keeping false positives at 5% |
| Many small gains across cases? | Exact stratified test per skill, pooling evidence without masking individual regressions |
| How noisy is a test? | A/A runs compare a setup against itself and tag future deltas as within or beyond noise |
| Did a model or CLI update drift? | Trend history across runs with drift tests and setup/model/CLI change markers |
| How many trials would settle it? | Sample-size power estimate attached to every undecided result |

See [statistics](https://github.com/seatrial-sh/seatrial/blob/main/docs/statistics.md)
for formulas, assumptions, and reading rules.

</details>

## Real results

We dogfood seatrial on its own agent skill. For the v0.7 skill rewrite, we
locked the evaluation cases in a separate session before editing the skill, and
kept an unseen held-out suite outside the repository until the end.

**Final run (new skill vs. previous skill, Codex cheapest model, 10 trials/side, Holm-corrected):**

| Metric | Result | Detail |
|---|---|---|
| Target failing workflow (`unsure-001`) | **4/10 → 10/10** | `improved` (Fisher p = 0.011) |
| Pooled across 6 locked workflows | **27/40 (68%) → 39/40 (98%)** | `improved` (exact p = 0.0004) |
| Guardrails + unseen held-out suite | **0 regressions** | 5/5 guards & 6/6 held-out `no regression` |
| Token cost on Claude Haiku | **Cheaper per trial** | Significantly lower cost on 7 of 11 cases |

<details>
<summary>Full 6-case breakdown and held-out scope</summary>

| Case | Before | After | Verdict |
|---|---|---|---|
| `unsure-001` | 4/10 | 10/10 | `improved` (p = 0.011) |
| `start-001` | 5/10 | 9/10 | `no regression` (flagged noisy in A/A run) |
| `ci-001` | 9/10 | 10/10 | `no regression` |
| `verdict-001` | 9/10 | 10/10 | `no regression` |
| `from-commit-001` | 10/10 | 10/10 | `no regression` |
| `notice-001` | 10/10 | 10/10 | `no regression` |

On the 6 sealed held-out cases run once at the end, pass rates moved from
17/30 to 21/30 (p = 0.37): proven no regressions on unseen tasks, though not
enough held-out trials to prove a general gain there. Every raw run and summary
is linked in [pull request #92](https://github.com/seatrial-sh/seatrial/pull/92).

</details>

## FAQ

**Do I need Docker, an API platform, or a SaaS account?**
No. seatrial is pure Python 3.11+ standard library plus Git. Every trial runs in
a fresh local Git workspace using the Claude Code or Codex CLI you already have
installed.

**What does a check cost?**
Trials default to each CLI's cheapest model unless you pick another.
`seatrial check --dry-run` shows the trial plan before running, and
`seatrial init` estimates baseline cost from past runs or runs a 1-trial pilot
per setup first. `--max-cost-usd` hard-caps spend, and `check` runs 5 trials
per side unless you pass `--n 10` to claim an improvement.

**Where does my code go?**
Nowhere new. seatrial makes zero network calls of its own and has no server or
telemetry; only the agent CLI you already run talks to your configured model
provider.

**Why code grading instead of an LLM judge?**
LLM judges add latency, API bills, and another layer of nondeterminism that can
be talked into passing weak work. Python code checks are fast, repeatable, and
let you regrade historical trials locally for free.

**My CLI or eval tool already runs prompts. Why seatrial?**
seatrial is purpose-built for **before-vs-after setup changes** (skills,
`AGENTS.md`, MCP descriptions, models) across real agent CLIs, with code
grading, cost-shift detection, noise-floor calibration, and PR gates out of the
box. See [how seatrial compares](https://github.com/seatrial-sh/seatrial/blob/main/docs/comparison.md).

**Are my cases realistic?**
Cases drafted from your own commits run on your own codebase and are graded by
your own test suite. `seatrial check-case` proves each grader fails the
untouched project and passes the real fix before any paid trial runs.

## Documentation

- [Install](https://github.com/seatrial-sh/seatrial/blob/main/docs/install.md): uv, pipx, or pip, checking the install, and upgrades.
- [Command reference](https://github.com/seatrial-sh/seatrial/blob/main/docs/cli.md): every command, options and limits, arms, case selection, run files, and trend.
- [Configuration](https://github.com/seatrial-sh/seatrial/blob/main/docs/configuration.md): `seatrial.toml` keys and defaults.
- [Writing cases](https://github.com/seatrial-sh/seatrial/blob/main/docs/cases.md): `case.toml`, `case.py`, evidence, grading helpers, and cases from commits.
- [Statistics](https://github.com/seatrial-sh/seatrial/blob/main/docs/statistics.md): the method, the math, and how to read results.
- [Continuous integration](https://github.com/seatrial-sh/seatrial/blob/main/docs/ci.md): comments, gates, badge, HTML page, the action, and a reusable workflow.
- [Using seatrial from an agent](https://github.com/seatrial-sh/seatrial/blob/main/docs/agents.md): JSON output, exit codes, and a safe procedure.
- [Hosts](https://github.com/seatrial-sh/seatrial/blob/main/docs/hosts.md): built-in adapters, isolation, and how to add one.
- [Comparison](https://github.com/seatrial-sh/seatrial/blob/main/docs/comparison.md): how seatrial compares with `agent-eval-loop`, `claude plugin eval`, `promptfoo`, and `Inspect`.

## License

MIT. See [LICENSE](LICENSE). If seatrial helps your team ship agent setups with
confidence, a star helps others find it.
