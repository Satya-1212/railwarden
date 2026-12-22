from __future__ import annotations

import importlib
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal, TextIO

from railwarden.config.models import ProjectConfig, ProjectFiles, WorkPackage
from railwarden.errors import GitError, ValidationError
from railwarden.git import (
    branch_is_ancestor,
    changed_files_between,
    current_branch,
    head,
    output,
    run_git,
    tracked_is_clean,
    untracked_files,
)
from railwarden.planning.pipeline import plan_is_approved
from railwarden.runtime.tasks import load_tasks, transition_task
from railwarden.runtime.workflow import advance_workflow
from railwarden.scheduler.classifier import package_branch, package_worktree
from railwarden.scheduler.dag import validate_dag
from railwarden.util.atomic import atomic_write_json
from railwarden.validation.package import package_policy
from railwarden.validation.paths import validate_changed_paths
from railwarden.validation.review import package_changes, requires_human_merge_approval
from railwarden.validation.runner import cleanup_new_untracked, run_validation_suite

REVIEWED_STATES = {"review_passed", "merge_approved", "integration_ready"}


def _acquire_lock(lock_file: TextIO) -> None:
    if os.name == "nt":
        msvcrt: Any = importlib.import_module("msvcrt")
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError from exc
        return
    fcntl: Any = importlib.import_module("fcntl")
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def _integration_lock(config: ProjectConfig) -> Iterator[None]:
    lock_dir = config.runtime_directory / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / "integration.lock").open("a+", encoding="utf-8") as lock_file:
        try:
            _acquire_lock(lock_file)
        except BlockingIOError as exc:
            raise GitError("Another integration manager is already running") from exc
        yield


def _checked_review(
    config: ProjectConfig,
    package: WorkPackage,
    task: dict[str, Any],
    revision: str,
    integration_head: str,
) -> dict[str, Any]:
    base, changed = package_changes(config, revision, integration_head)
    if not changed:
        raise ValidationError(f"{package.package_id} has no changes to integrate")
    validate_changed_paths(
        changed_files=changed,
        owned_paths=package.owned_paths,
        forbidden_paths=package.forbidden_paths,
    )
    review = task.get("review")
    validation = task.get("package_validation")
    policy = package_policy(package)
    if not (
        isinstance(review, dict)
        and review.get("status") == "passed"
        and review.get("package_id") == package.package_id
        and review.get("task_id") == task["id"]
        and review.get("commit_hash") == task.get("commit_hash") == revision
        and review.get("branch") == package_branch(package)
        and review.get("base_commit") == base
        and review.get("changed_files") == changed
        and review.get("integration_branch") == config.integration_branch
        and review.get("package_policy") == policy
        and isinstance(review.get("created_at"), int | float)
        and isinstance(validation, dict)
        and validation.get("status") == "passed"
        and validation.get("package_id") == package.package_id
        and validation.get("commit_hash") == revision
        and validation.get("package_policy") == policy
        and isinstance(validation.get("evidence_path"), str)
        and review.get("validation_evidence") == validation.get("evidence_path")
    ):
        raise ValidationError(
            f"{package.package_id} needs current validation and review. "
            f"Run warden review {task['id']}."
        )
    return review


def approve_merge(
    files: ProjectFiles, identifier: str, *, source: Literal["cli", "mcp"]
) -> dict[str, Any]:
    config = files.project
    with _integration_lock(config):
        for task in load_tasks(config.runtime_directory):
            if identifier in {task.get("id"), task.get("package_id")}:
                break
        else:
            raise ValidationError(f"Unknown task or package: {identifier}")
        package = files.packages.get(str(task["package_id"]))
        if package is None:
            raise ValidationError(f"Package is not loaded for task: {identifier}")
        if task["status"] not in REVIEWED_STATES | {"merge_ready"}:
            raise ValidationError(
                f"{package.package_id} must pass review before approval"
            )
        if requires_human_merge_approval(package) and source != "cli":
            raise ValidationError(
                f"{package.package_id} requires operator approval. "
                f"Run warden approve-merge {task['id']}."
            )
        repo = config.repository_root
        revision = head(repo, f"refs/heads/{package_branch(package)}")
        review = _checked_review(
            config,
            package,
            task,
            revision,
            head(repo, f"refs/heads/{config.integration_branch}"),
        )
        approved_at = time.time()
        return transition_task(
            config.runtime_directory,
            task,
            "merge_approved",
            {
                "merge_approved_by": "human" if source == "cli" else "mcp",
                "merge_approved_at": approved_at,
                "merge_approval": {
                    "source": source,
                    "commit_hash": revision,
                    "package_policy": review["package_policy"],
                    "reviewed_at": review["created_at"],
                },
            },
        )


def _candidate(
    files: ProjectFiles,
    package: WorkPackage,
    task: dict[str, Any],
    integration_head: str,
) -> dict[str, Any] | None:
    config = files.project
    repository = config.repository_root
    branch = package_branch(package)
    revision = head(repository, f"refs/heads/{branch}")
    if branch_is_ancestor(repository, revision, integration_head):
        return None
    for dependency in package.dependencies:
        ref = f"refs/heads/{package_branch(files.packages[dependency])}"
        if (
            not branch_is_ancestor(repository, ref, integration_head)
            or head(repository, ref) == integration_head
        ):
            raise ValidationError(
                f"{package.package_id} is waiting for {dependency} to merge"
            )
    worktree = Path(str(task.get("worktree", package_worktree(config, package))))
    if worktree.is_dir() and not tracked_is_clean(worktree):
        raise ValidationError(f"{package.package_id} has a dirty worktree")
    review = _checked_review(config, package, task, revision, integration_head)
    operator_required = requires_human_merge_approval(package)
    if operator_required or task["status"] == "merge_approved":
        approval = task.get("merge_approval")
        if not (
            task["status"] == "merge_approved"
            and isinstance(approval, dict)
            and approval.get("commit_hash") == revision
            and approval.get("package_policy") == review["package_policy"]
            and approval.get("reviewed_at") == review["created_at"]
            and approval.get("source") in {"cli", "mcp"}
            and (not operator_required or approval["source"] == "cli")
        ):
            raise ValidationError(
                f"{package.package_id} needs current merge approval. "
                f"Run warden approve-merge {task['id']}."
            )
    return {
        "package_id": package.package_id,
        "name": package.name,
        "branch": branch,
        "head": revision,
        "task_id": task["id"],
    }


def _queue(files: ProjectFiles) -> tuple[list[dict[str, Any]], list[str]]:
    config = files.project
    if not plan_is_approved(config):
        return [], []
    tasks = [
        task
        for task in load_tasks(config.runtime_directory)
        if task.get("status") in REVIEWED_STATES
    ]
    if not tasks:
        return [], []
    validate_dag(files.packages)
    integration_head = head(
        config.repository_root, f"refs/heads/{config.integration_branch}"
    )
    candidates: list[dict[str, Any]] = []
    blocked: list[str] = []
    for task in sorted(tasks, key=lambda item: str(item.get("package_id"))):
        package = files.packages.get(str(task.get("package_id")))
        if package is None:
            continue
        try:
            candidate = _candidate(files, package, task, integration_head)
        except (GitError, ValidationError) as exc:
            blocked.append(str(exc))
            continue
        if candidate is not None:
            candidates.append(candidate)
    return candidates, blocked


def integration_candidates(files: ProjectFiles) -> list[dict[str, Any]]:
    return _queue(files)[0]


def integrate_next(files: ProjectFiles, *, execute: bool) -> dict[str, Any] | None:
    config = files.project
    with _integration_lock(config):
        candidates, blocked = _queue(files)
        if not candidates:
            if blocked:
                raise ValidationError(blocked[0])
            return None

        candidate = candidates[0]
        repo = config.repository_root
        original_branch = current_branch(repo)
        original_head = head(repo)
        if not tracked_is_clean(repo):
            raise GitError("Integration repository has tracked changes before merge")
        before_head = head(repo, f"refs/heads/{config.integration_branch}")
        # Recheck using the same snapshots that will be passed to Git below.
        task = next(
            (
                item
                for item in load_tasks(config.runtime_directory)
                if item.get("id") == candidate["task_id"]
            ),
            None,
        )
        package = files.packages[candidate["package_id"]]
        if (
            task is None
            or task["status"] not in REVIEWED_STATES
            or _candidate(files, package, task, before_head) != candidate
        ):
            raise ValidationError(
                f"{package.package_id} changed while preparing integration"
            )
        payload = {
            "status": "planned",
            "package_id": package.package_id,
            "branch": candidate["branch"],
            "before_head": before_head,
            "scheduled_head": candidate["head"],
            "actual_head": candidate["head"],
            "integration_branch": config.integration_branch,
            "original_branch": original_branch,
        }
        if not execute:
            return payload

        transition_task(config.runtime_directory, task, "integrating")
        advance_workflow(config.runtime_directory, "DEPENDENCY_SAFE_MERGE")
        switched = original_branch != config.integration_branch
        try:
            if switched:
                run_git(repo, "switch", config.integration_branch)
            if (
                current_branch(repo) != config.integration_branch
                or head(repo) != before_head
            ):
                raise GitError("Integration branch changed while preparing the merge")
            _merge_and_validate(files, package, payload)
        except (GitError, ValidationError) as exc:
            transition_task(
                config.runtime_directory, task, "failed", {"reason": str(exc)}
            )
            raise
        else:
            transition_task(
                config.runtime_directory, task, "merged", {"integration": payload}
            )
            advance_workflow(config.runtime_directory, "INTEGRATION_VALIDATION")
        finally:
            if (
                switched
                and current_branch(repo) == config.integration_branch
                and tracked_is_clean(repo)
            ):
                if original_branch:
                    run_git(repo, "switch", original_branch)
                else:
                    run_git(repo, "switch", "--detach", original_head)
        return payload


def _merge_and_validate(
    files: ProjectFiles, package: WorkPackage, payload: dict[str, Any]
) -> None:
    config = files.project
    repository = config.repository_root
    package_id = payload["package_id"]
    before_head = payload["before_head"]
    before_untracked = untracked_files(repository)
    merge = run_git(
        repository, "merge", "--no-ff", "--no-edit", payload["actual_head"], check=False
    )
    if merge.returncode != 0:
        run_git(repository, "merge", "--abort", check=False)
        raise GitError(f"Merge failed for {package_id}: {merge.stderr}")
    after_head = head(repository)
    parents = output(repository, "show", "-s", "--format=%P", after_head).split()
    if parents != [before_head, payload["actual_head"]]:
        raise GitError(
            f"Merge parents for {package_id} do not match the checked revisions. "
            f"Inspect {config.integration_branch} before retrying."
        )
    try:
        changed = changed_files_between(repository, before_head, after_head)
        validate_changed_paths(
            changed_files=changed,
            owned_paths=package.owned_paths,
            forbidden_paths=package.forbidden_paths,
        )
        status, results, removed = run_validation_suite(repository, files.validation)
        if status != "passed":
            raise ValidationError("Required integration validation failed")
        if (
            current_branch(repository) != config.integration_branch
            or head(repository) != after_head
        ):
            raise ValidationError("Integration branch changed during validation")
        payload.update(
            {
                "status": "merged_and_validated",
                "after_head": after_head,
                "validation": [result.to_dict() for result in results],
                "cleanup": removed,
            }
        )
        evidence_path = (
            config.runtime_directory
            / "validation"
            / f"{package_id}-{after_head[:12]}.json"
        )
        atomic_write_json(evidence_path, payload)
    except (GitError, OSError, ValidationError) as exc:
        if (
            current_branch(repository) != config.integration_branch
            or head(repository) != after_head
        ):
            raise ValidationError(
                f"Integration failed for {package_id}; inspect {config.integration_branch} before retrying: {exc}"
            ) from exc
        run_git(repository, "reset", "--hard", before_head)
        removed = cleanup_new_untracked(repository, before_untracked, ())
        raise ValidationError(
            f"Integration failed for {package_id}; rolled back to {before_head}; cleanup={removed}: {exc}"
        ) from exc
