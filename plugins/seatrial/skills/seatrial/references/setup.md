# Set up seatrial and grade the current setup

## Initialize

1. Run `seatrial init --yes --json`. It takes stock of the agent setup, writes
   `seatrial.toml` and an example case, and runs no trials.
2. If `seatrial.toml` already exists, `init` keeps it. Pass `--force` only when
   the user asks to replace it.
3. Tell the user what `inventory` found: `skills`, `instructions`, `mcp`, and
   `models` (the models trials run on). Relay `note` when it is not `null`; it
   names something the user must add or fix.
4. When the inventory misses the user's skills, rerun with `--skills PATH --force`.
   When it enabled a host the user does not use, rerun with `--host HOST --force`
   (repeat `--host` for each host to keep).
5. Read `baseline`, then go to [Baseline](#baseline).

`init` writes an example case (`*-smoke-001`). It shows that trials run; it does
not grade the setup, so never present its result as a grade.

## Baseline

The baseline compares arm `current` (the setup as committed) with arm
`no-setup` (no skills, instruction files, or MCP servers) on the project's own
cases. It answers "does my setup help at all?" and spends quota.

From `init --json`, read `baseline`:

- `ready` is `false`: relay `reason`. When the reason is that there are no
  cases of the project's own, offer to draft one from a past commit:
  [cases](cases.md).
- `ready` is `true`: tell the user `trials` (the most it runs), `models`, and
  `cost_usd`. When `cost_usd` is `null`, say the cost is unknown (Codex reports
  no cost). Ask whether to run it, and end your turn.

From `seatrial status --json` with `state` `no_baseline` or `stale_baseline`,
`next_command` is the baseline with `--dry-run`. Run it with `--json` added,
then report `count` and `per_model` and ask, as above. When `next_command` is
`seatrial init --arms --json`, the project has no baseline arms. Run it: it
adds them to `seatrial.toml` and makes no model calls. Then treat its
`baseline_command` as the dry run above. When `next_command` is `null`, relay
`next`: one of the two arms must be added by hand.

After the user agrees, run the same command without `--dry-run`, with `--json`,
plus `--max-cost-usd USD` when the user named a cost cap. Then read
[results](results.md).

## When something fails

Run `seatrial doctor --json`. On exit 3, report each check whose `level` is
`fail`, with its `detail`, and stop. Report `warn` checks with your answer.
