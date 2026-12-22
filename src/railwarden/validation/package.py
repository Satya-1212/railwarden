from __future__ import annotations

import json
import re
import shlex
import time
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from typing import Any

from railwarden.config.models import ProjectConfig, ValidationCommand, WorkPackage
from railwarden.errors import ValidationError
from railwarden.git import current_branch, head, tracked_is_clean
from railwarden.runtime.tasks import TERMINAL_TASK_STATES, transition_task
from railwarden.scheduler.classifier import package_branch, package_worktree
from railwarden.util.atomic import atomic_write_json
from railwarden.validation.runner import run_validation_suite

_COMMAND_TOKEN = re.compile(r"^[a-z0-9_./:$%+=,@-]+$")


def _looks_like_command(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    argv = shlex.split(stripped)
    if not argv:
        return False
    first = argv[0]
    if first.startswith(("./", "../", "/")):
        return True
    return bool(_COMMAND_TOKEN.fullmatch(first))


def commands_for_package(package: WorkPackage) -> tuple[ValidationCommand, ...]:
    if package.validation_commands:
        return package.validation_commands
    commands: list[ValidationCommand] = []
    for index, command in enumerate(package.acceptance_tests):
        if not _looks_like_command(command):
            continue
        argv = tuple(shlex.split(command))
        if not argv:
            continue
        commands.append(
            ValidationCommand(
                name=f"{package.package_id}-acceptance-{index + 1}",
                cwd=Path(),
                argv=argv,
            )
        )
    return tuple(commands)


def package_policy(package: WorkPackage) -> str:
    encoded = json.dumps(asdict(package), sort_keys=True, default=str).encode()
    return sha256(encoded).hexdigest()


def package_revision(
    config: ProjectConfig, package: WorkPackage, task: dict[str, Any]
) -> tuple[Path, str]:
    if task.get("status") in TERMINAL_TASK_STATES | {
        "assigned",
        "running",
        "integrating",
    }:
        raise ValidationError(
            f"Cannot check {package.package_id} while {task['status']}"
        )
    workspace = Path(str(task.get("worktree", package_worktree(config, package))))
    branch = package_branch(package)
    if (
        branch == config.integration_branch
        or not workspace.is_dir()
        or current_branch(workspace) != branch
        or not tracked_is_clean(workspace)
    ):
        raise ValidationError(
            f"{package.package_id} needs a clean worktree on {branch}"
        )
    revision = head(workspace)
    if revision != head(config.repository_root, f"refs/heads/{branch}"):
        raise ValidationError(
            f"{package.package_id} worktree does not match its branch"
        )
    return workspace, revision


def run_package_validation(
    config: ProjectConfig, package: WorkPackage, workspace: Path, commit_hash: str
) -> dict[str, object]:
    if commit_hash != head(workspace):
        raise ValidationError(f"{package.package_id} changed before validation")
    commands = commands_for_package(package)
    status, results, removed = run_validation_suite(workspace, commands)
    if commit_hash != head(workspace):
        raise ValidationError(f"{package.package_id} changed during validation")
    payload: dict[str, object] = {
        "schema_version": "2.0.0",
        "package_id": package.package_id,
        "commit_hash": commit_hash,
        "package_policy": package_policy(package),
        "workspace": str(workspace),
        "status": status,
        "required": True,
        "commands": [result.to_dict() for result in results],
        "cleanup": removed,
        "created_at": time.time(),
    }
    evidence_path = (
        config.runtime_directory
        / "validation"
        / f"{package.package_id}-{commit_hash[:12]}-package.json"
    )
    atomic_write_json(evidence_path, payload)
    payload["evidence_path"] = str(evidence_path)
    return payload


def validate_task_package(
    config: ProjectConfig, package: WorkPackage, task: dict[str, Any]
) -> dict[str, object]:
    workspace, revision = package_revision(config, package, task)
    evidence = run_package_validation(config, package, workspace, revision)
    transition_task(
        config.runtime_directory,
        task,
        "validated" if evidence["status"] == "passed" else "blocked",
        {
            "commit_hash": revision,
            "package_validation": evidence,
            "review": None,
            "merge_approval": None,
        },
    )
    return evidence
