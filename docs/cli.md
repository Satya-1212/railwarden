# CLI

RailWarden's CLI manages project setup, runtime state, task execution, validation,
review, and observability.

List commands:

```bash
warden --help
```

## First Run

Run `warden setup` from a clean Git repository. Choose the planner, coding
workers, and Hermes model in the wizard. The wizard saves those choices on the
integration branch and opens tmux. When a prerequisite is missing, it shows
the installation or sign-in step to complete before `warden start`.

For scripts, `warden setup --yes` scaffolds configuration. Choose tools with
`--planner`, `--planner-model`, and repeatable `--worker`.

```bash
warden setup --yes --planner claude --worker codex
warden doctor
```

`warden doctor` reports the selected planner, provider checks, Hermes, MCP,
and Git ignore rules. Use `warden setup --no-launch` for guided configuration
without opening tmux.

## Runtime Launch

```bash
warden launch --preset guided
```

The local launch path creates or attaches to a deterministic tmux session,
writes runtime profile state under `.railwarden-runtime/`, starts Hermes with an
RailWarden-aware runtime profile, and prepares worker panes. Worker processes are
visible and recoverable from logs/events.

Useful launch variants:

```bash
warden launch --preset default-dev-shop
warden launch --preset local-only
warden launch --profile my-session
warden launch --no-attach
```

Common runtime commands:

```bash
warden snapshot
warden status
warden dashboard
warden observability
warden events --cursor 0 --limit 50
warden logs
warden attach
warden stop
warden restart
warden controller --once
```

## Planning And Approval

```bash
warden run "implement the requested goal"
warden approve plan
warden approve-contracts
warden replan "reason for replan"
```

The approval gate exists so Hermes can present a plan, the human can approve
it, and then RailWarden can freeze work-package contracts, ownership, prompts, and the
DAG before workers begin.

## Task And Agent Control

```bash
warden inspect <task-id>
warden retry <task-id>
warden reject <task-id>
warden handoff <task-id> <provider>
warden validate <task-id>
warden review <task-id>
warden approve-merge <task-id>
warden integrate
warden integrate --execute
```

The CLI, controller, and MCP use the same integration gate. It requires an
approved plan when configured, merged dependencies, and passing package validation
and review for the current commit and work-package contract. High-risk, critical,
and manually gated packages require an operator to run `warden approve-merge`.
Run `warden review` again after changing the branch or contract, then renew any
required approval. This also refreshes evidence from older RailWarden versions.

`warden integrate` previews the next eligible package. `warden integrate --execute`
merges the checked commit into the configured integration branch and runs project
validation. When the command started on a different branch, RailWarden restores
that checkout after validation and leaves the merge on the integration branch.

Agent and quota controls:

```bash
warden agent list
warden agent pause <agent-id>
warden agent resume <agent-id>
warden agent swap <agent-id> --to <model-ref>
warden quota status
warden checkpoint create <task-id>
```

Context, result, failure, and decision helpers:

```bash
warden context status
warden context write ARCHITECTURE.md --content-file /tmp/architecture.md
warden result normalize <task-id>
warden failure inspect <task-id>
warden decision record '{"observed_event":{},"diagnosis":"...","allowed_actions":["retry_same_provider"],"chosen_action":"retry_same_provider","rationale":"..."}'
```

## Events

`warden events` reads the append-only runtime event log:

```bash
warden events --cursor 0 --limit 100
```

Hermes should use events as signals. RailWarden emits facts and allowed actions;
Hermes chooses the action and calls back into RailWarden.

## MCP

RailWarden exposes tools for Hermes or any MCP client:

```bash
warden mcp serve
```

Pass `--repo /path/to/repo` when the MCP client starts RailWarden outside the
project directory. Guided setup sets this automatically for Hermes.

Representative tools include:

- `railwarden.goal.submit`
- `railwarden.plan.show`
- `railwarden.plan.approve`
- `railwarden.contracts.freeze`
- `railwarden.task.list`
- `railwarden.task.inspect`
- `railwarden.task.route`
- `railwarden.task.retry`
- `railwarden.agent.swap`
- `railwarden.validation.run`
- `railwarden.review.run`
- `railwarden.merge.approve`
- `railwarden.integration.status`

## Hermes Compatibility Commands

The repository still includes Hermes Kanban companion commands:

```bash
warden hermes status
warden hermes supervisor --once
warden hermes bootstrap --dry-run
warden hermes bootstrap
warden hermes import --dry-run
warden hermes import --apply
warden hermes console
```

Use `warden hermes supervisor` as the reactive loop over RailWarden events. Use
`bootstrap` and `import` for a Hermes-facing board/projection. Do not treat the
Kanban board as the canonical database for task status, validation, merge
readiness, or commit truth.

## Updating RailWarden

For editable installs:

```bash
warden update
```

When the running install cannot infer its source checkout:

```bash
warden update --source /path/to/railwarden
```
