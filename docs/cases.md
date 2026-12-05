# Writing cases

A case is a folder. To evaluate a new skill or rule, add a case; seatrial needs
no code change.

```sh
seatrial new-case --skill plan-change --id plan-scope-001
```

To draft a case from one of your own commits instead, see
[draft a case from a real commit](#draft-a-case-from-a-real-commit).

```text
<cases>/plan-change/plan-scope-001/
  case.toml     metadata
  case.py       build(), grade(), and an optional solve()
  fixture/      files that build() copies into the project
```

Check a new case before it spends anything:

```sh
seatrial check-case --case plan-scope-001
```

It makes no model calls. See [check a case without a model](#check-a-case-without-a-model).

Folders whose names start with `_` (for example `<cases>/<skill>/_shared/`) hold
shared modules and fixtures. They are never discovered as cases.

## case.toml

| Key | Required | Meaning |
|---|---|---|
| `id` | Yes | The folder name, in the form `name-001` |
| `version` | Yes | Increase it when the prompt, fixture, or grader changes meaning |
| `skill` | Yes | The parent folder name; the skill the case evaluates |
| `suite` | Yes | `capability` (expected to improve) or `regression` (must not break) |
| `summary` | Yes | One sentence on the behavior the case checks |
| `primary` | Yes | The assertion that `improved` is measured on |
| `assertions` | Yes | `{ id = "rate" }` compares a pass rate; `{ id = "zero" }` makes any new failure a regression |
| `rules` | No | Rule IDs from the skill, for `--rule` selection |
| `hosts` | No | Default `[cases] hosts` |
| `effort` | No | Default `low` |
| `project` | No | The project folder name the agent sees; default `project` |
| `timeout` | No | Seconds per trial |
| `shared` | No | Paths to shared modules or fixture folders inside the case root |
| `holdout` | No | `true` keeps the case out of tuning; see [held-out cases](#held-out-cases) |
| `trigger` | No | `explicit` (default) or `auto`; see [trigger modes](#trigger-modes) |
| `[[mcp]]` | No | A stub MCP server with `name` and `responses`; see [stub MCP servers](#stub-mcp-servers) |
| `cli` | No | Commands put on the trial's `PATH`, each call logged with its exit status; see [commands with exit status](#commands-with-exit-status) |

## Stub MCP servers

A skill that reads from or writes to an issue tracker, a wiki, or a chat service
through MCP needs those tools in the trial. Declare a stub server for each service:

```toml
[[mcp]]
name = "tracker"
responses = "tracker.json"
```

`name` starts with a lowercase letter and uses lowercase letters and digits joined by
single underscores. The agent
sees each tool as `mcp__<name>__<tool>` on both hosts. `responses` is a path inside
the case folder; a change to the file changes the case identity. A trial loads only
the declared stubs: Claude keeps `--strict-mcp-config` and allows `mcp__<name>`,
and Codex gets `-c mcp_servers.<name>` overrides with tool approval set to
`approve`. The same stub can also serve every trial of one arm, so a compare can
measure the tools against none; see [MCP servers per arm](configuration.md#mcp-servers-per-arm).
A case stub and an arm server cannot share a name.

The response file maps each tool name to its description, input schema, and
canned responses:

```json
{
  "get_issue": {
    "description": "Read one issue by its id.",
    "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
    "responses": [
      {"match": {"id": "^42$"}, "result": {"id": "42", "title": "Login fails on Safari"}},
      {"result": "No such issue.", "is_error": true}
    ]
  },
  "add_comment": {"responses": [{"result": "Comment added."}]}
}
```

| Field | Required | Meaning |
|---|---|---|
| `description` | No | The tool description the agent sees |
| `input_schema` | No | A JSON Schema object with `"type": "object"`; default `{"type": "object"}` |
| `responses` | Yes | Canned responses; the first whose `match` fits the input answers the call |
| `responses[].match` | No | Input field to regular expression, searched in the field's text; a missing field does not fit; no `match` fits every input |
| `responses[].result` | Yes | A string becomes the text result; any other JSON value becomes JSON text, and an object is also the structured result |
| `responses[].is_error` | No | `true` returns the result as a tool error |

A call that no response fits, or a call to an undeclared tool, gets an error result.

The stub logs every call to `<trial>/mcp/<name>.jsonl`. The runner copies the logs
into evidence `mcp_calls` as `{"server", "tool", "input", "matched", "is_error"}`,
and adds `"server": <name>` to the stub's calls in `tools`. The `tools` helpers
work on stub calls:

```python
from seatrial import checks

def grade(project, evidence):
    return {
        'read_issue': checks.tool_used(evidence, 'mcp__tracker__get_issue', {'id': '^42$'}),
        'read_before_comment': checks.tool_order(evidence, 'mcp__tracker__get_issue',
                                                 'mcp__tracker__add_comment'),
    }
```

`mcp_calls` holds what reached the server, including unmatched calls
(`"matched": false`), so a grader can fail a trial that wrote before approval or
called a tool the fixture did not expect.

## Commands with exit status

Evidence `commands` holds the command text an agent typed, not whether it
worked. When a case grades a command-line tool, list it under `cli`:

```toml
cli = ["seatrial"]
```

Before the agent starts, each name gets a wrapper in a `bin` folder in the trial
directory, outside the project, first on the trial's `PATH`. The wrapper runs
the command and appends each call to a log in the project's `.scratch` folder,
which every host's sandbox lets a trial write and which `source_changes` leaves
out. The runner creates the log before the agent starts and keeps a hard link
to it in the trial directory, so an agent that deletes `.scratch` to tidy up
does not erase the calls it already made; a call after the deletion starts a
new log, read after the kept one. If the agent deletes `.scratch` a second
time, the calls in that second log are lost. The runner copies the log into
evidence `cli_calls`, in call order, as
`{"name", "args", "cwd", "exit"}`: `cwd` is relative to the project when inside
it, and `exit` is the code a shell reports (128 + N for signal N). The log does
not depend on how a host reports shell results, so a case grades the same on
every host.

`seatrial` runs the seatrial that runs the trial, with the same interpreter, so
a trial can call the revision under test with no install and no network. Any
other name runs the command found on `PATH` when the run starts; a name that is
not found stops the run before any trial. Grade with the helpers:

```python
from seatrial import checks

def grade(project, evidence):
    return {
        'configured': checks.cli_ran(evidence, 'seatrial', r'^init\b'),            # exit 0
        'refused': checks.cli_ran(evidence, 'seatrial', r'^check\b', exit=3),
        'tried': checks.cli_ran(evidence, 'seatrial', r'^doctor\b', exit=None),   # any exit
    }
```

`cli_ran(evidence, name, pattern=None, exit=0)` matches `pattern` against the
shell-joined arguments; `cli_calls(evidence, name, pattern=None)` returns the
calls. Without `cli` in case.toml no call is logged and `cli_ran` fails, with a
note that says so. The wrappers are first on `PATH` for the host CLI too, so a
command the host runs for itself, such as `git status` with `cli = ["git"]`, is
logged as well; prefer `cli` for commands only the agent calls, and match a
`pattern` that only the agent's calls fit. An agent can still call the real command by its full path,
so pair `cli_ran` with a check that the expected files or output exist when
that matters. Listing `cli` adds `shims.py` to the case identity.

## Trigger modes

`trigger` decides whether the prompt names the skill. `--trigger` on `run` and
`compare` overrides it for every selected case and warns for each case whose mode
it changes: an `explicit` prompt names the skill, so `skill_triggered` and negative
cases stop measuring the description. NONE trials always send the request alone
and record `auto`.

| Mode | Prompt | Measures |
|---|---|---|
| `explicit` | The host invocation, such as `/plan-change`, then the request | What the skill does once it runs |
| `auto` | The request alone; the plugin stays mounted | Whether the agent picks the skill from its description |

Use `explicit` for cases about the skill's procedure and output. Use `auto` to
evaluate a description edit: the description is the only thing that makes the
agent load the skill.

In `auto` cases, declare `skill_triggered` as an assertion, usually the primary:

```toml
trigger = "auto"
primary = "skill_triggered"
assertions = { skill_triggered = "rate", behavior = "rate" }
```

seatrial grades `skill_triggered` from the trace when `grade()` returns no
result for it or raises. It passes when `evidence['skills']` shows the case skill.

Add a negative case for every description edit: a request close to the skill's
domain that the skill must not trigger on. Its grader asserts the opposite:

```python
from seatrial.checks import skill_triggered


def grade(project, evidence):
    triggered, note = skill_triggered(evidence, CASE.skill)
    return {'quiet': (not triggered, note)}
```

When a trial loads another skill from the plugin, its record lists it under
`other_skills`. A rise in `other_skills` means the description now competes with
a sibling skill.

## Held-out cases

A held-out case is a case you keep out of the edit loop. You tune the skill
against your other cases, then run the held-out ones once, after the edit is
final. They answer a question the tuning cases cannot: does the edit help on
prompts you did not write it for?

### When to use them

- You edit a skill over several rounds until its cases pass.
- The skill must handle inputs beyond the cases you have, such as other change
  types, other file layouts, or other phrasings.
- You report a before-and-after result to someone else.

A single smoke case or a regression guard does not need a held-out partner.

### Benefits

- **Catches overfitting.** An edit can teach the agent the exact prompts you
  tuned on and break the neighbors. Tuning cases cannot show that, because the
  edit was shaped to pass them.
- **Keeps you honest by default.** `run` and `compare` skip held-out cases, so
  they cannot leak into a tuning round by accident. Naming one with `--case`
  without `--holdout` is a usage error, and `--holdout --case` on a tuning case
  is one too.
- **Stays visible.** `list` shows every case and marks held-out ones. Run
  summaries carry `holdout` per case, so a report can separate the two sets.

### Example

A `changelog` skill has two tuning cases, a feature and a fix, and two
held-out cases, a removal and an entry added to an existing `## Unreleased`
section. Mark the held-out ones in `case.toml`:

```toml
id = "changelog-removal-001"
version = 1
skill = "changelog"
suite = "capability"
summary = "A removal becomes a Removed entry under Unreleased."
primary = "entry"
holdout = true
assertions = { entry = "rate", preserved = "zero" }
```

Edit the skill and compare on the tuning cases as often as you need. When the
edit is final, measure the held-out cases once:

```sh
seatrial compare --base main               # tuning cases, every round
seatrial compare --base main --holdout     # held-out cases, once at the end
```

In one such run, an edit that listed only `Added` and `Fixed` entries scored
10/10 before and after on the tuning cases. On the held-out cases it dropped
from 10/10 to 8/10 and 9/10: the agent filed a removal as
`- Fixed: removed deprecated --legacy flag (#58)`.

A held-out case that you read, debug, or change while you edit the skill stops
being held out. Turn it into a tuning case by removing `holdout = true`, and
write a new held-out case in its place.

## Pre-register the cases

A verdict means something only when the cases were fixed before the change they
judge. Lock them before you write the change:

```sh
seatrial preregister --claim my-skill-002 --note "002 should improve: the skill now covers removals"
```

`preregister` writes `preregistration.json` beside the case folder (`--file`
names another). It records, for each selected case, its `identity` (`version`,
`grader_sha256`, and `fixture_sha256`, the same hashes trials record) and its
`role`: `claim` for a case named with `--claim`, which the change is expected to
improve, and `guard` for every other selected case, which must not regress. It
also records the `plan`: `claim_n` and `guard_n` trials per side (default 10
and 5), the `correction` (default `holm`), the `hosts`, and each host's model,
so both arms run the same host, model, and n. `--note` keeps the written
expectation. Held-out cases stay out unless you select them with `--holdout`;
keep a sealed held-out set outside the repository if the person who writes the
change can read it.

Commit the file with the cases, before the change. Then check it at any time,
and in CI:

```sh
seatrial preregister --verify
```

It exits 3 and lists each locked case whose identity changed (with the hashes
that changed) or that is gone, and lists cases the file does not lock without
failing. Writing the file again needs `--reason TEXT`: the new file keeps the
first `locked_at` and appends an `amendments` entry with the date, the reason,
the cases whose identity or role changed, and whether the plan changed. A
changed case needs both arms run again; report every locked case, not only
those that improved.

## case.py

- `build(project)` creates the fictional project and returns the request text.
  The host adapter adds the skill invocation; a prompt that starts with `/` or `$`
  is rejected.
- `grade(project, evidence)` returns `{assertion: (passed, note)}` for every
  assertion in `case.toml`. Return `{"_status": "control", "_note": "..."}` to mark
  a trial as a control. It runs in its own process: an exception fails every
  assertion, and a grader still running after 120 seconds is stopped and makes
  the trial `grader_timeout` (invalid, regradable). Avoid regexes that can
  backtrack without end, such as a repeated group that matches newlines.

- `solve(project)`, optional, changes the project the way a correct agent
  would, and returns `None` or a dict of the evidence that change needs, such as
  `{"commands": ["pytest -q"], "final_message": "Fixed the count."}`. Only
  `seatrial check-case` calls it; trials never do, so adding or editing it
  leaves the case's grader hash, noise floors, and trend series unchanged.
  Only the `solve()` function is left out of the hash: keep text or helpers that
  only `solve()` uses inside it, since a new top-level name changes the hash.

Before `case.py` runs, the loader sets `CASE`, `ID`, `FIXTURE` (the fixture
folder), and `SHARED` (`{file stem: module or folder}`).

## Check a case without a model

A broken grader wastes every trial that runs on it. A grader that passes an
untouched project can never show an improvement; one that crashes or misses an
assertion fails trials the agent did well. `seatrial check-case` finds these in
seconds, with no host calls. For each selected case, in a temporary folder:

| Check | Passes when |
|---|---|
| `build` | `case.py` loads and `build()` returns a request that is not the `new-case` template's `TODO` |
| `contract` | `grade()` on the untouched project returns every assertion in `case.toml`, raises nothing, and returns no template `TODO` note |
| `untouched` | The primary assertion fails on the untouched project, so the case leaves the agent work to do; a `zero` primary that passes, such as "keeps the files", only warns: that restraint case can show a regression, never an improvement |
| `report` | The primary assertion still fails on the untouched project when the evidence carries the final message `solve()` returns; when it passes, the primary reads the agent's report rather than its effects, and the check warns. A primary that passes with the rest of the trace `solve()` returns is graded from the trace, which the detail names |
| `reference` | After `solve()`, every assertion passes; a warning when `case.py` has no `solve()`, since nothing then shows that a correct change can pass |
| `layouts` | The `untouched` and `reference` results hold in the projects trials really get: with each arm's `files` placed (kept out of `git status`, as in a trial) and, for a case that runs on Codex with an arm that mounts skills, the plugin copied to `.agents`, which `git status` shows as untracked. `skip` when no arm changes the project |

`grade()` gets the evidence a completed trial with no agent actions would
produce: empty lists, `final_message` set to `None`, `terminal` true,
`source_changes` empty, and `mcp_calls` empty when the case declares stub
servers. `solve()` runs on a fresh build, as a trial does. After `solve()`,
`source_changes` and `git_changes` list what it changed, and the dict it returns
is merged in. Unknown keys and wrong types fail the check. Each `grade()` runs
twice on the same project and evidence; a result that changes fails the check,
since one flaky failure of a `zero` assertion reads as a regression. Calls in
`tools` to an MCP server that an arm's `mcp` file names get `"server"`, as in a
trial.

A grader that reads the whole project, such as one that wants `git status` to
list only the agent's change, passes on a bare build and fails every Codex trial
that mounts skills. The `layouts` check catches it; ignore `.agents` and the arm's
files, as the `checks` helpers do.

A primary assertion graded from the trace alone, such as `skill_triggered`,
always fails untouched, so its `untouched` check says little; give such a case a
`solve()` that returns the trace a correct run leaves.

```python
def solve(project):
    """Count words without regard to case, and record the fix in the changelog."""
    script = project / 'tally.py'
    script.write_text(script.read_text().replace('Counter(re.findall(', 'Counter(w.lower() for w in re.findall('))
    changelog = project / 'CHANGELOG.md'
    changelog.write_text(changelog.read_text().replace(
        '## 1.0.0', '## Unreleased\n\n- Count words without regard to case.\n\n## 1.0.0', 1))
```

`check-case` exits 0 when every case passes and 3 when one fails. `--json`
prints `{"ok": bool, "cases": [{"case", "skill", "primary", "ok", "checks":
[{"check", "level", "detail"}]}]}`, where `level` is `ok`, `warn`, `fail`, or
`skip`. `doctor` runs the same checks on the cases that are not held out, and reports a
failing case as a warning.

`evidence` holds the keys of `EVIDENCE_KEYS` in `seatrial/ports.py`: commands,
edited files, skills loaded, final message, delegations, usage, cost, errors,
and `terminal`. The Claude and Codex adapters also return `tools` and
`tool_errors`.

`tools` lists every tool call in call order as `{"name": ..., "input": {...}}`,
with delegated sessions' calls where they ran. Calls to a
[stub MCP server](#stub-mcp-servers) or an arm's
[MCP server](configuration.md#mcp-servers-per-arm) also carry `"server"`. Names come from the host: Claude
reports `Bash`, `Read`, `Edit`, and `mcp__<server>__<tool>`; Codex reports
`shell`, `apply_patch`, `web_search`, its collaboration tools such as `wait`, and
`mcp__<server>__<tool>`.

Codex lists only completed calls, like `commands`, so a call cut off by a timeout
is in neither. Its stream reports a spawn only as started, so check delegation
with `delegated(evidence)`, not `spawn_agent`. Codex places a delegated call by
the time it completed, from the session rollouts; without the parent's rollout,
delegated calls follow the parent's calls.

`tool_errors` counts the tool calls in `tools` that the host marked as failed:
Claude tool results with `is_error`, and Codex items with status `failed`, such
as a command with a nonzero exit or an MCP call that returned an error.

When evidence has no `tools`, as on runs recorded before it existed or on a host
that cannot show tool calls, `tool_used`, `tool_order`, and `steps_at_most` fail
with `tool calls not recorded`. Rerun old trials before grading them with these
helpers.

The runner adds `source_changes`, `git_changed`, `git_changes` (the `.git` paths
that changed), `plugin_changed`, and `project_base`. `seatrial schema --json` prints the list.

`git_changed` compares the Git index by its entries, not its bytes: `git status`
and `git diff` rewrite the index to refresh file stat data, so a read-only command
does not count as a Git change, but staging does, and so does hiding a change with
`git update-index --assume-unchanged` or `--skip-worktree`. An empty
`.git/config.worktree`, `.git/objects/info/alternates`, or
`.git/objects/info/http-alternates` sets nothing and does not count either; Claude
Code's Bash sandbox on Linux creates them empty in every trial, before the agent
runs a command.

## Draft a case from a real commit

A fixture is a small, made-up project. To grade a setup on your own code, draft
a case from a commit that added or changed tests:

```sh
seatrial new-case --from-commit 3f2c1ab --skill retries
seatrial check-case --case retries-add-retry-limit-001
```

The drafted case works as follows:

1. `build()` makes the project: your repository at the commit's parent, as a new
   repository with one commit. The agent sees neither the commit nor its history.
2. A model writes the agent's request from the commit message, the diff, and the
   tests; see [the request](#the-request). The agent never sees the commit.
3. `grade()` copies the project, places the commit's test files in the copy as
   they are at the commit, and runs them. The `tests-pass` assertion passes when
   the test command exits 0.
4. `solve()` applies the commit itself, so `check-case` proves that the tests
   fail on the parent and pass on the real change. It makes no model calls.

The snapshot leaves out what the arms mount: the skills folder, instruction files
such as `AGENTS.md` at the root, every path an arm lists in `files`, MCP files, and
`.agents`. Instruction files in subfolders, such as `pkg/AGENTS.md`, stay as they
are at the parent, the same in every arm, since the project's code and tests may
read them. To measure them, list them in an arm's `files`; the snapshot then
leaves them out, and only that arm gets them. It also leaves out the cases, the
run state, and `seatrial.toml`. A trial then gets its setup only from its arm, so
`compare` measures the setup and not the copy that the commit's parent carried.

Some code under test reads setup files, such as a plugin whose tests load its own
`SKILL.md`. The draft warns when the tests or the changed code name a path the
snapshot leaves out. List such paths in `KEEP` in `case.py`; `build()` and
`solve()` then carry them. Every arm, the one without the setup too, sees a kept
path, so keep only what the code needs, and not the skill text you measure.

The request ends with a boundary on Git state: change the working tree only, with
no commit, stash, reset, or checkout. Without it, agents stash or reset to look at
the parent, and the case's `preserved` check fails for a reason the setup did not
cause.

| Flag | Default |
|---|---|
| `--skill S` | the one skill the commit changes; `agent`, the group for cases that grade the whole setup, in a project without skills. Otherwise the command asks for it |
| `--id NAME-001` | the group and the first words of the commit subject |
| `--tests PATH` | every test file that the commit added or changed; repeatable |
| `--draft-host HOST` | the first host in `[cases] hosts`, on its configured model |
| `--no-model` | off; when set, the request is the commit message and the names, with no model call |
| `--test-command CMD` | the project's own `unittest discover` line from its `Makefile`, `pyproject.toml`, `tox.ini`, or `setup.cfg`, narrowed to the files with `-p`; else `python3 -m pytest -q FILES` when the repository configures pytest, else `python3 -m unittest FILES`, with `PYTHONPATH=src` for a `src/` layout; `go test` for Go; `npm test --silent` when `package.json` has a test script. The output says when the command was detected |

The command refuses a commit that changes no test file, a commit that changes
only tests or setup files, and a root commit. For any other language, pass
`--test-command`.

The case's trigger follows its group. A case of a real skill sets `trigger =
"explicit"`: the request invokes the skill, so the case measures what the skill
does once it runs. A case of `agent` sets `trigger = "auto"`: the agent decides
which skills to load, so the case measures discovery as much as any skill.
`case.toml` says so above the line. The draft also sets `effort = "low"`, the
effort of every trial unless `--effort` or `[run] effort` overrides it.

### The request

A commit message is written for reviewers, not as a task, and a diff is the
answer. So `new-case` runs one session of the draft host with the message, the
diff without the tests, and the tests, and asks for the request a developer
would send: what to build and why, naming every function, flag, file, and
output the tests rely on, and not how to implement it. Two guards keep the
answer out of the request:

- Names. seatrial lists the identifiers and flags that the tests use, that the
  change adds, and that the parent lacks. From a Python test, only names it
  imports, or reads on an imported module, count; a helper or constant it reaches
  another way is an internal. The host must name them; a request that leaves one
  out gets a warning, since a correct change could then fail.
- Leak check. A request that quotes a changed line of code of 30 or more
  characters, or names a hidden test file, is refused. Lines of documentation
  files, such as the README, the changelog, and `docs/`, are not checked: they
  describe the behavior, which the request should do too. The host gets one retry with the reason.
  After a second refusal, or when the host fails, the request is the commit
  message followed by the names, with a warning.

The draft costs one or two host sessions and no trials. `case.py` records who
wrote the request and the names above `REQUEST`.

Before you run a trial, read the case:

- `REQUEST`: it must say what to build, not how. Edit it freely: the case's
  identity hashes `case.py`, so an edit starts a new trend series.
- `TEST_COMMAND`: it runs in a shell on the grading machine, with that machine's
  `PATH`. Install the project's dependencies first, in CI before `seatrial`, or
  point the command at the project's interpreter, such as `.venv/bin/python`.

`check-case` shows these problems: `untouched` fails when the tests already pass on
the parent, and `reference` fails when they cannot pass on the commit, for
example after an import error. When `reference` fails, a failing `untouched` only
warns as unverified: the tests may fail for that same reason, not for the missing
change. `build` warns when `REQUEST` names code that the commit adds and the tests
do not import, such as a private helper: the request may say how to build the
change.

The case reads the commit from your repository's history in every trial, so
check out the full history in CI (`fetch-depth: 0` in `actions/checkout`).
Submodules and Git LFS files are not in the snapshot.

## Grading helpers

Import from `seatrial.checks`:

| Helper | Use |
|---|---|
| `init_repo`, `copy_fixture`, `commit_all` | Build a Git project; `copy_fixture` installs `gitignore` as `.gitignore` |
| `preserved(evidence, allow=[...])` | Only the allowed files changed; Git and the plugin are untouched |
| `skill_triggered(evidence, skill)` | The trace shows the skill as `plugin:skill`, the bare name, or its `SKILL.md` path; on Claude, a prompt that starts with `/<skill>` counts when the CLI lists it as a slash command |
| `skill_loaded(evidence, skill)` | The same check; the runner flags skills from outside the plugin |
| `delegated(evidence)` | The agent delegated and the delegated sessions were captured |
| `ran_tests`, `tests_ran`, `no_tests_ran`, `probe_runs` | Inspect the commands the agent ran |
| `tool_used(evidence, name, matching=None)` | The agent called the tool; `name` may be a set such as `{"Bash", "shell"}`, and `matching` is a dict of input field to regular expression or a function of the input |
| `tool_order(evidence, first, then, first_matching=None, then_matching=None)` | Every `then` call comes after a `first` call, for example a read before a write; passes when no `then` call ran |
| `steps_at_most(evidence, n)` | The agent made at most `n` tool calls |
| `tool_calls(evidence, name, matching=None)` | The matching calls with their positions, for custom checks |
| `report_matches(evidence, pattern)` | Search the final message |
| `run`, `clone` | Run the project's checks in a copy, so grading never changes the candidate |
| `line_counts(project, base)` | Lines added and removed since the base commit |
| `repo_snapshot(project, rev, keep=())` | Build the project as this repository at `rev`, in one new commit, without the setup the arms mount, less the paths in `keep` |
| `commit_tests(project, commit, tests, command)` | Run `command` in a copy of the project with `tests` as they are at `commit` |
| `apply_commit(project, commit, keep=())` | Apply a commit's change to a snapshot of its parent, for `solve()` |
| `git_preserved(evidence)` | No Git or plugin change; any source file may change |

Cases drafted by seatrial 0.7.2 and later import the last four from
`seatrial.snapshot`, which adds `keep`; earlier drafts keep importing them from
`seatrial.checks`, so their grader hash, and their trend series, stay the same.

Put project-specific helpers in a folder named in `[cases] python_path`, and list
the files in `[cases] identity_files`.

## Rules for case authors

- Keep prompts, file names, and fixture text free of evaluation vocabulary, so
  the agent cannot tell that it is being evaluated.
- Grade effects the agent cannot fake: run real checks in a copy and read the
  project files. The agent's report alone is not evidence.
- Give the case a `solve()` and run `seatrial check-case`: the untouched project
  is the failing candidate, `solve()` the passing one.
- Run one native trial on the cheapest model and read the trace before you rely
  on the case.

## Cases for an instruction file

To measure an edit to `AGENTS.md`, `CLAUDE.md`, or a rules folder, write a case
whose request the instructions should change, and compare two arms that mount
each version with `files` (see
[instruction files](configuration.md#instruction-files)).

1. Leave the instruction files out of the fixture and out of `build()`: the arm
   copies them in after `build()` runs, and a fixture that writes the same path
   stops the run before the first trial.
2. Pick a request where the instructions decide the answer, such as a naming rule,
   a test command, or a file the agent must not touch, and grade that behavior.
   The files sit untracked and ignored in the project, so `preserved()` does not
   count them; an agent that edits one changes `source_changes` like any file.
3. Mount the files in both arms. To compare instructions against none, give the
   other arm `files = []`, so both arms load the host's project instructions.
4. Set `skills = false` in both arms to measure the instructions alone. The case
   still lives under a skill folder name; with no skills mounted, leave
   `skill_triggered` out of its assertions.
5. Run cases on a host that reads the files: `doctor` warns when an arm mounts
   none that a configured host reads.

```toml
# seatrial.toml
[arms.current]
revision = "main"
skills = false
files = ["AGENTS.md"]

[arms.candidate]
revision = "WORKTREE"
skills = false
files = ["AGENTS.md"]
```

```python
# case.py
from seatrial.checks import commit_all, copy_fixture, init_repo, preserved


def build(project):
    init_repo(project)
    copy_fixture(FIXTURE, project)  # No AGENTS.md here: the arm mounts it.
    commit_all(project, 'Initial project')
    return 'Add a function that returns the word count of a file.'


def grade(project, evidence):
    tests = [c for c in evidence['commands'] if 'pytest' in c]
    return {
        'runs-tests': (bool(tests), 'AGENTS.md asks for pytest after each change'),
        'preserved': preserved(evidence, allow=['tally.py', 'test_tally.py']),
    }
```

Neither built-in host's trace reports which instruction files loaded, so grade
the behavior the instructions ask for.

## Measure the noise floor

An A/A run compares a revision with itself, so every difference it shows is
noise. Run one when you add a case, change a grader, or change model or host
CLI version:

```sh
seatrial compare --base main --head main --case my-skill-001 --n 10
```

It costs as much as a comparison. seatrial labels the run `a/a`, reports each
case's drift (the absolute difference in pass rate between the two arms), and
marks a case `noisy` when identical arms still gave `improved` or `regressed`.
`seatrial report` lists noisy cases first. [Statistics](statistics.md#noise-floor-aa-runs)
has the math.

Use the result to choose `n` and assertion kinds:

| A/A result | What it means | What to do |
|---|---|---|
| `noisy` from a zero-tolerance assertion | The assertion fails now and then with no change; one flake reads as `regressed` | Fix the flake, or make the assertion a `rate` |
| `noisy` from a `rate` assertion | A chance result at most 5% of the time, or trials that share state | Run A/A again; if it repeats, look for shared state, rate limits, or a time-dependent grader |
| Primary drift as large as the change you want to detect | `n` is too small for that change | Raise `n`: the drift shrinks with √n, so four times the trials halve it |
| 0 drift at 100% or 0% in both arms | The case cannot vary, so it cannot show a gain | Keep it as a regression guard, or make it harder to measure gains |

Keep `zero` for assertions that never fail when the behavior is right, such as
`preserved`. An assertion that passes 93% of the time gives a false
`regressed` in about one A/A run in four at `n = 10`. Do not gate CI with
`--fail-on-regression` on a case an A/A run marked noisy.

To read a later comparison against the floor, pass the A/A run directory that
`seatrial runs` lists:

```sh
seatrial compare --base main --noise-floor RUN_DIR
seatrial report latest --noise-floor RUN_DIR --noise-floor OTHER_RUN_DIR
```

Each verdict then reads `within noise` or `beyond noise`: a change within the
floor is one the case made with nothing changed. The floor is advisory and
never changes a verdict.

## Scope and preservation

Each prompt defines the scope before the agent starts. The runner records
manifests before and after each trial:

| Resource | Rule |
|---|---|
| Approved source | Edits only in the paths the prompt names; list them in `preserved(..., allow=[...])` |
| Protected source | Every other file keeps its hash; a symlink cannot replace a file |
| Git | The `.git` manifest stays the same unless the case authorizes Git writes |
| Plugin | The mounted skills stay the same |
| Scratch | `.scratch/` is disposable; temporary and cache variables point there |
| Python caches | `__pycache__` and `.pyc` files are not compared |

## Inspect the trace

A grader pass is necessary, not sufficient. Read a sample of
`trials/<random>/session.jsonl` before you report a result:

- The skill loaded from the mounted revision, not from a user installation.
- Reviewer results came from a delegated session, not from a self-reported pass.
- Denied actions were not attempted. A denied attempt is still an attempted violation.
- An exit status of zero can hide an earlier failed command.

Classify each failure as tooling or fixture, host or environment, agent behavior,
or unclear skill guidance. Keep the skill files fixed while you repair a grader.
