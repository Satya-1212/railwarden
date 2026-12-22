from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from railwarden.cli import ui
from railwarden.config.models import ProjectConfig
from railwarden.errors import ConfigurationError
from railwarden.git import branch_exists, branch_is_ancestor, current_branch, run_git
from railwarden.hermes.profile import hermes_executable
from railwarden.planning.providers import (
    PLANNER_EXECUTABLES,
    PLANNERS,
    PlannerSelection,
    cli_sign_in,
    default_planner_model,
    planner_status,
    selected_planner,
)
from railwarden.providers.adapters import default_adapters
from railwarden.providers.codex import codex_models
from railwarden.runtime.context import CONTEXT_FILES


@dataclass(frozen=True)
class SetupChoices:
    planner: str
    model: str
    workers: tuple[str, ...]


def switch_to_integration_branch(root: Path, branch: str) -> None:
    if current_branch(root) == branch:
        return
    starting_head = run_git(root, "rev-parse", "--verify", "HEAD", check=False)
    if starting_head.returncode != 0:
        # Initialization creates the first commit in an empty repository.
        return
    if not branch_exists(root, branch):
        run_git(root, "switch", "-c", branch)
        return
    revision = starting_head.stdout.strip()
    can_fast_forward = branch_is_ancestor(root, branch, revision)
    run_git(root, "switch", branch)
    if can_fast_forward:
        run_git(root, "merge", "--ff-only", revision)


def choose_planner_model(provider: str, suggested: str) -> str:
    choices = {"default": f"Use the recommended {PLANNERS[provider]} model"}
    if provider == "codex":
        choices.update(dict.fromkeys(codex_models(), ""))
    elif provider == "claude":
        choices.update(
            {"sonnet": "Claude Sonnet", "opus": "Claude Opus", "haiku": "Claude Haiku"}
        )
    elif provider == "antigravity":
        choices.update(
            {
                default_planner_model(provider): "",
                "gemini-3.5-flash-low": "Gemini 3.5 Flash Low",
            }
        )
    elif provider == "anthropic":
        choices[default_planner_model(provider)] = ""
    if suggested not in choices:
        choices[suggested] = "Current model"
    choices["custom"] = "Enter a model ID"
    selected = ui.prompt_choice(suggested, "Planner model", choices)
    if selected == "custom":
        return ui.prompt_text("", "Model ID") or suggested
    return default_planner_model(provider) if selected == "default" else selected


def choose_setup(
    config: ProjectConfig | None,
    *,
    planner: str | None,
    model: str | None,
    workers: list[str] | None,
    interactive: bool,
) -> SetupChoices:
    adapters = default_adapters()
    installed = {
        name for name, adapter in adapters.items() if shutil.which(adapter.executable)
    }
    available_planners = [
        name
        for name, executable in PLANNER_EXECUTABLES.items()
        if shutil.which(executable)
    ]
    if os.environ.get("ANTHROPIC_API_KEY"):
        available_planners.append("anthropic")
    suggested_planner = (
        config.planner_provider
        if config and config.planner_provider in available_planners
        else next(iter(available_planners), "codex")
    )
    if interactive and planner is None:
        planner = ui.prompt_choice(
            suggested_planner,
            "Which tool should plan the work?",
            {
                name: label
                if name in available_planners
                else f"{label} (API key required)"
                if name == "anthropic"
                else f"{label} (install required)"
                for name, label in PLANNERS.items()
            },
        )
    planner = planner or (config.planner_provider if config else suggested_planner)
    if planner not in PLANNERS:
        raise ConfigurationError(f"Choose a planner from {', '.join(PLANNERS)}.")
    suggested_model = (
        config.planner_model
        if config and planner == config.planner_provider
        else default_planner_model(planner)
    )
    if interactive and model is None:
        model = choose_planner_model(planner, suggested_model)
    suggested_workers = tuple(
        name for name in (config.worker_providers if config else ()) if name in adapters
    ) or (next((name for name in adapters if name in installed), "codex"),)
    if interactive and workers is None:
        labels = {**PLANNERS, "composer": "Composer"}
        workers = ui.prompt_multiple(
            suggested_workers,
            "Which tools should write code?",
            {
                name: labels[name]
                if name in installed
                else f"{labels[name]} (install required)"
                for name in adapters
            },
        )
    chosen_workers = tuple(
        dict.fromkeys(
            name.strip().lower()
            for name in (
                workers
                if workers is not None
                else config.worker_providers
                if config
                else suggested_workers
            )
            if name.strip()
        )
    )
    if not chosen_workers or not set(chosen_workers) <= adapters.keys():
        raise ConfigurationError(
            f"Choose at least one worker from {', '.join(adapters)}."
        )
    return SetupChoices(planner, model or suggested_model, chosen_workers)


def launch_blockers(config: ProjectConfig) -> list[str]:
    blockers: list[str] = []
    if hermes_executable() is None:
        blockers.append(
            "Install Hermes Agent and run hermes model to connect your account."
        )
    if shutil.which("tmux") is None:
        blockers.append("Install tmux with your package manager.")
    planner = selected_planner(config)
    status = planner_status(planner)
    if not status.detected or status.authenticated is False:
        blockers.append(
            status.remaining_limitation
            or f"Run {cli_sign_in(planner.executable)} to sign in."
        )
    adapters = default_adapters()
    for worker in config.worker_providers:
        adapter = adapters.get(worker)
        if adapter is None:
            blockers.append(
                f"Choose a supported worker in warden setup. {worker!r} is unknown."
            )
            continue
        if shutil.which(adapter.executable) is None:
            message = f"Install {adapter.executable} for the {worker} worker or choose another worker in warden setup."
            if worker != planner.provider:
                blockers.append(message)
        elif worker in {"codex", "claude"} and worker != planner.provider:
            worker_status = planner_status(PlannerSelection(worker, adapter.model))
            if (
                worker_status.authenticated is False
                and worker_status.remaining_limitation
            ):
                blockers.append(worker_status.remaining_limitation)
    return blockers


def setup_paths(root: Path, config_path: Path) -> list[str]:
    config_dir = config_path.parent
    paths = [
        root / ".gitignore",
        config_path,
        config_dir / "work_packages.yaml",
        config_dir / "validation.yaml",
        config_dir / "state-schema-version",
        *(root / "context" / name for name in CONTEXT_FILES),
    ]
    return [str(path.relative_to(root)) for path in paths if path.is_file()]


def unrelated_tracked_changes(root: Path, setup_files: list[str]) -> set[str]:
    tracked_changes = {
        path
        for args in ((), ("--cached",))
        for path in run_git(
            root, "diff", *args, "--name-only", "-z", "--"
        ).stdout.split("\0")
        if path
    }
    return tracked_changes - set(setup_files)
