# Changelog

All notable changes are documented here following Keep a Changelog principles. This project is pre-1.0; no historical release notes are fabricated.

## [Unreleased]

## [v0.4.4]

### Fixed

- Start Hermes with the standard CLI session source accepted by the gateway.
- Start tmux pane commands directly so shell setup does not appear in the panes.

## [v0.4.3]

### Fixed

- Prepare the integration branch before creating setup files so a branch update
  cannot remove the new configuration.

### Changed

- Show a planner model menu and a multi-select list for coding workers in guided
  setup.

## [v0.4.2]

### Fixed

- Bind the Hermes MCP server to the project so tool calls work when Hermes
  starts the server from another directory.

## [v0.4.1]

### Fixed

- Run demo validation with RailWarden's Python interpreter so the demo works in
  a pipx install without a separate `python` command on PATH.

## [v0.4.0]

### Added

- Guided `warden setup` selects a planner and coding workers, connects Hermes,
  and starts tmux from a dedicated integration branch.
- Claude Code and Codex can plan work using their CLI sign-ins. Claude Code can
  also run coding packages. Antigravity remains available.
- Approval in guided projects commits the project context and frozen contracts
  before workers start.

### Fixed

- Feed Codex coding prompts through stdin and preserve the structured result
  written by the worker.

## [v0.3.11]

### Fixed

- Declare the MCP 1.x dependency so fresh installs start the CLI, and use the same
  version for the wheel and CLI.
- Enforce the same commit-bound validation, review, and approval checks for CLI,
  controller, and MCP integration.
- Reap exited managed POSIX process-group leaders before probing group liveness,
  preventing false termination failures and unnecessary waits in Linux CI.

### Added

- Deterministic credential-free demo and acceptance report.
- CI, package wheel smoke checks, contracts, contributor and release documentation.

## [v0.1.0]

Initial tagged release.
