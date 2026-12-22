# Planning

Planning belongs to Hermes and the architect agent, but the approved plan must
be written back into RailWarden-owned contracts before execution.

## Responsibilities

Hermes:

- receives the user's goal
- asks RailWarden for repository/config/runtime context
- calls an architect agent
- synthesizes the architecture and work-package proposal
- explains the plan to the user
- asks for approval
- freezes approved work through RailWarden tools

Architect agent:

- inspects the repository
- proposes architecture and implementation strategy
- identifies risks and invariants
- decomposes work into packages
- recommends dependencies and parallelism
- drafts context files when needed

RailWarden:

- persists the approved package contracts
- validates the dependency DAG
- freezes ownership and prompts
- creates task state
- launches/supervises workers after approval

## Plan Shape

A useful plan should include:

- goal summary
- architecture summary
- product invariants
- security notes
- testing strategy
- work-package list
- dependency graph
- context references
- provider/parallelism recommendations
- merge and validation gates

## Approval Gate

RailWarden should not dispatch workers until the plan is approved and frozen. The
approval boundary prevents workers from implementing moving targets and gives
RailWarden a deterministic contract to enforce.

## Choosing a planner

Use `warden setup` to select Claude Code, Codex, or Antigravity with its CLI
sign-in. You can also choose Claude API and use an Anthropic API key. Choose
a model ID or keep the provider default where offered.
The same selection is used by the CLI and the Hermes MCP planning tools.

An existing project's `planning.provider` and `planning.model` are still
supported. A planner explicitly chosen in the launch wizard overrides those
settings for the saved session. Running setup again resets that override.

In guided projects, approving a plan commits its frozen contract and context
before dispatch on the integration branch.
