from __future__ import annotations

import time
from typing import Any

from railwarden.config.models import ProjectConfig, WorkPackage
from railwarden.errors import ValidationError
from railwarden.git import changed_files_between, output
from railwarden.runtime.tasks import transition_task
from railwarden.scheduler.classifier import package_branch
from railwarden.util.atomic import atomic_write_json
from railwarden.validation.package import (
    package_policy,
    package_revision,
    run_package_validation,
)
from railwarden.validation.paths import validate_changed_paths


def requires_human_merge_approval(package: WorkPackage) -> bool:
    return (
        package.approval_required
        or package.risk_level.lower() in {"high", "critical"}
        or package.merge_policy == "manual"
    )


def package_changes(
    config: ProjectConfig, revision: str, integration_head: str
) -> tuple[str, list[str]]:
    repository = config.repository_root
    base = output(repository, "merge-base", integration_head, revision)
    return base, changed_files_between(repository, base, revision)


def review_task_package(
    config: ProjectConfig,
    package: WorkPackage,
    task: dict[str, Any],
    *,
    reviewer_provider: str | None = None,
    expected_revision: str | None = None,
) -> dict[str, object]:
    workspace, revision = package_revision(config, package, task)
    if expected_revision is not None and revision != expected_revision:
        raise ValidationError(f"{package.package_id} changed before review")
    policy = package_policy(package)
    base, changed_files = package_changes(
        config, revision, f"refs/heads/{config.integration_branch}"
    )
    worker_provider = str(task.get("provider", ""))
    reviewer = (
        reviewer_provider or package.reviewer_profile or "railwarden-local-reviewer"
    )
    findings: list[str] = []
    if reviewer == worker_provider and package.review_required:
        findings.append("Reviewer provider must differ from worker provider.")
    if not changed_files:
        findings.append("Package has no changes to review.")
    try:
        validate_changed_paths(
            changed_files=changed_files,
            owned_paths=package.owned_paths,
            forbidden_paths=package.forbidden_paths,
        )
    except ValidationError as exc:
        findings.append(str(exc))
    validation_evidence = task.get("package_validation")
    if not findings:
        if not (
            isinstance(validation_evidence, dict)
            and validation_evidence.get("package_id") == package.package_id
            and validation_evidence.get("commit_hash") == revision
            and validation_evidence.get("package_policy") == policy
            and validation_evidence.get("status") == "passed"
        ):
            validation_evidence = run_package_validation(
                config, package, workspace, revision
            )
        if validation_evidence.get("status") != "passed":
            findings.append("Package validation has not passed.")
    status = "failed" if findings else "passed"
    payload: dict[str, object] = {
        "schema_version": "2.0.0",
        "package_id": package.package_id,
        "task_id": task.get("id"),
        "commit_hash": revision,
        "base_commit": base,
        "changed_files": changed_files,
        "branch": package_branch(package),
        "integration_branch": config.integration_branch,
        "package_policy": policy,
        "worker_provider": worker_provider,
        "reviewer_provider": reviewer,
        "status": status,
        "findings": findings,
        "validation_evidence": validation_evidence.get("evidence_path")
        if isinstance(validation_evidence, dict)
        else None,
        "human_merge_approval_required": requires_human_merge_approval(package),
        "created_at": time.time(),
    }
    evidence_path = (
        config.runtime_directory
        / "reviews"
        / f"{package.package_id}-{revision[:12]}-review.json"
    )
    atomic_write_json(evidence_path, payload)
    payload["evidence_path"] = str(evidence_path)
    passed_status = (
        "merge_ready" if requires_human_merge_approval(package) else "review_passed"
    )
    transition_task(
        config.runtime_directory,
        task,
        passed_status if status == "passed" else "blocked",
        {
            "commit_hash": revision,
            "package_validation": validation_evidence,
            "review": payload,
            "merge_approval": None,
            "merge_approval_required": requires_human_merge_approval(package),
        },
    )
    return payload
