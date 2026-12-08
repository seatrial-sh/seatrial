# Hosts

A host adapter wraps one agent CLI, not one model.

| Host | CLI | Default model | Skill invocation |
|---|---|---|---|
| `claude` | Claude Code (`claude -p`) | `claude-haiku-5-5` | `/<namespace>:<skill>` |
| `codex` | Codex CLI (`codex exec`) | `gpt-6-luna` | `$<skill>` |

`seatrial hosts` lists every registered adapter with its model, efforts, and CLI
version. Set models in `[hosts] models` or with `--model HOST=MODEL`.

## Add a host

Adapters register from three sources, in order. A later source cannot replace a
name that an earlier source registered.

1. Built-in modules in `seatrial/hosts/`.
2. Modules named in `[hosts] modules` of `seatrial.toml`.
3. Installed distributions with a `seatrial.hosts` entry point:

   ```toml
   [project.entry-points."seatrial.hosts"]
   gemini = "my_package.gemini:ADAPTER"
   ```

The module defines `ADAPTER`, an instance of a `HostAdapter` subclass from
`seatrial.ports`, with `name` and `default_model` set. The runner calls, per
trial:

| Method | Returns |
|---|---|
| `version()` | The CLI version, or `None` when the CLI is unavailable |
| `invocation(skill)` | The prompt prefix that invokes the skill; not called for a `NONE` trial |
| `prepare(trial)` | Isolates the host and installs `trial.plugin`; returns the installed path, or `None` when `trial.plugin` is `None` |
| `command(trial)` | The argument list to launch |
| `environment(trial, base)` | Optional; the process environment |
| `collect(trial)` | An evidence dict with every key of `EVIDENCE_KEYS`; add `tools` only when the trace shows tool calls, because an empty list means the agent made none; add `tool_errors`, the count of tool results the host marks as errors, only when the trace marks them; add `model`, the session model the trace reports (Claude Code's `init` event), only when the trace names one |
| `model_matches(requested, reported)` | Optional; whether a reported model is the requested one. The default accepts equal names, a reported name that adds only a date or a context window to the requested one (`claude-haiku-5-5-20261101`, `claude-haiku-5-5@20261101`, `claude-opus-5-5[1m]`), a Bedrock ID of it, and a dash-free alias inside the reported name (`haiku`); `claude-haiku-5` does not match `claude-haiku-5-5`. A completed trial whose reported model does not match gets status `wrong_model` |
| `release(trial, lock)` | Optional; removes private state such as a copied login |
| `classify(process, evidence, stderr)` | Optional; maps host errors to statuses such as `usage_limit` |
| `reports_cost` | `True` when `collect` sets `cost_usd`. `--max-cost-usd 0` then starts none of the host's trials; a host that reports no cost runs under any cap. Default: `False` |
| `instruction_files` | A tuple of glob patterns, relative to the project, for the instruction files the CLI reads, such as `('AGENTS.md',)`; a pattern without `/` matches the file name in any folder. `doctor` warns when an arm's `files` match none of them. Default: none |
| `project_model(root)` | Optional; the model the project's own settings choose for this CLI, such as `model` in `.claude/settings.json` or `.codex/config.toml`, or `None`. `init` reports it and writes it as a commented `[hosts.models]` line; trials keep the configured model. Default: `None` |
| `doctor_checks()` | Optional; rows for `seatrial doctor`, built with `doctor_check(check, level, detail)`, that say which user-level files on this machine can or cannot load into trials; `user_files(folder, pattern)` lists them. Called once per configured host, not per trial |

## Isolation

- Use no user configuration, user-level skills, MCP servers, or network for tool
  commands. Load skills only from `trial.plugin`. A `NONE` trial has
  `trial.plugin = None`: load no plugin. Set `supports_no_plugin = True` once
  `prepare` and `command` handle that; otherwise `NONE` is rejected for the host.
  The runner reports every skill a `NONE` trial loads as foreign and marks the
  trial `contaminated`, except reads of the trial project's own `SKILL.md` files.
- Load only the case's stub MCP servers (`trial.mcp`) and the arm's servers
  (`trial.servers`, from [`mcp` under an arm](configuration.md#mcp-servers-per-arm)).
  `ports.mcp_servers(trial)` returns `{name: (command, args, forward)}` for all of
  them; allow their tools without approval prompts. `forward` names the variables an
  arm server reads: a host that starts servers with a filtered environment must pass
  them through, as Codex does with `env_vars`. Set `supports_mcp = True` once
  `prepare` and `command` load them; otherwise a case with `[[mcp]]`, or an arm with
  `mcp`, is rejected for the host. The runner reads the servers' call logs after
  `collect`. Name MCP tools `mcp__<server>__<tool>` in `tools`, as the built-in
  adapters do.
- Build the environment from `HostAdapter.environment`. It passes only `PASS_ENV`
  (`PATH`, `HOME`, locale, proxy, and certificate variables), the adapter's
  `pass_env` patterns, and `[run] pass_env`, and gives Git only repository config and
  a fixed identity. Name the CLI's own variables, such as `OPENAI_*`, in `pass_env`.
- Override `foreign_skills(trial, evidence)` to return skills that did not come from
  the plugin, and `unknown_skills(trial, evidence)` to return skills whose source the
  trace cannot establish. The runner records them, and every command that names the
  project path, on the trial as `foreign_skills`, `unknown_skills`, and `outside_access`.
  Override `project_skills(trial, evidence)` to return the `SKILL.md` reads of the
  trial project's own files, such as a fixture's `skills/` folder or
  `git show REV:skills/x/SKILL.md`. Every arm has the same project, so those reads are
  part of the task: they are neither foreign nor a reason to mark a `NONE` trial
  `contaminated`. The plugin's install folder (`.agents` for Codex) never counts.
  Override `missing_skills(trial, evidence)` to return reads of files that did not
  exist, such as a guessed path in the trial's private HOME or a search pattern that
  ends in `SKILL.md`: nothing loaded, so they count neither. Codex checks absolute
  paths when it collects the trial, before the private HOME is removed.
- Claude Code: trials run with no setting sources, so skills in the user's config
  (`~/.claude/skills`) cannot load, with an API key or a subscription login. Skills
  bundled with the Claude CLI stay visible, and so may managed (enterprise) skills,
  because managed settings apply whatever the setting sources are; `foreign_skills` in
  the records shows whether a trial used one. `doctor` notes when user-level skills
  exist and that they cannot load, and warns when managed skills exist. With
  `ANTHROPIC_API_KEY` set, each trial also gets its own `CLAUDE_CONFIG_DIR`; a
  subscription login lives in the user's config, so those trials keep it. An explicit
  prompt expands the skill without a Skill call, so the adapter records the invoked
  skill in `skills` when the init event lists it in `slash_commands`.
- Instruction files: `trial.instructions` lists the files an arm mounted into the
  project, relative to it, or is `None` when the arm sets no `files`. A list, even an
  empty one, means "load the project's instruction files". Keep the user's own
  instruction files out, as user-level skills are kept out, and report in
  `doctor_checks()` the ones that exist and whether they can load.
- Claude Code instruction files: with no setting sources, Claude Code loads no
  `CLAUDE.md`. A trial whose arm sets `files` runs with the `project` setting source,
  so the project's `CLAUDE.md`, `AGENTS.md`, `.claude/CLAUDE.md`, and `.claude/rules` load, and so
  does a `.claude/settings.json` the fixture holds. Claude Code also reads the
  `CLAUDE.md` and `AGENTS.md` files of every folder above the working directory; the adapter lists
  them in `claudeMdExcludes`. User memory (`~/.claude/CLAUDE.md`) stays out, because
  the user source never loads. Managed memory applies whatever the sources are:
  `doctor` warns when it exists, because it reaches both arms.
- Claude Code attribution: with no setting sources, Claude Code uses its defaults,
  so a commit message or pull request text the agent writes gets Claude Code's
  attribution footer, with an emoji. The user's own `includeCoAuthoredBy` setting
  does not apply. A case that grades that text should accept the footer, or strip
  it before it compares; a fixture's `.claude/settings.json` applies only in an arm
  with `files`, so it does not turn the footer off in every arm.
- Codex CLI: its sandbox cannot deny reads, so a trial can read the evaluated
  project. Codex reads `AGENTS.md` from the project, so mounted files load as they
  would in a checkout; the private `CODEX_HOME` keeps the user's `AGENTS.md` out.
  Mounted files under `.agents/` sit next to the installed plugin. Trials run outside it and receive no `PWD`; `outside_access` records any
  command that names its path.
- Give a host sandbox write access to the project, `.git` included, so that cases
  can grade attempted Git writes.
- Remove any copied login in `release`.

## Contract samples

Record a trace from a real run, remove personal paths, and save it as
`seatrial/hosts/samples/<name>/<sample>.jsonl` with a `<sample>.expected.json`
listing evidence values and the expected status. Optional keys: `foreign_skills`,
`unknown_skills`, `trial_project`, `trial_plugin` (`null` replays a `NONE`
trial), `trial_mcp_log` (stub call log entries, which the replay copies into
`mcp_calls`), and `trial_servers` (names of the arm's MCP servers). `tests/test_host_contract.py` replays every sample.
