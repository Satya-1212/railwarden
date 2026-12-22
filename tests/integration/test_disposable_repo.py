from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import anyio
import pytest
import yaml
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from railwarden.cli.main import main
from railwarden.config.loader import load_project_files
from railwarden.config.models import ValidationCommand
from railwarden.engine.controller import controller_tick
from railwarden.errors import ValidationError
from railwarden.git import branch_is_ancestor, current_branch, head, run_git
from railwarden.integration.manager import integrate_next
from railwarden.provisioning.worktrees import ensure_worktree
from railwarden.runtime.tasks import ensure_task, load_tasks
from railwarden.scheduler.classifier import package_branch, package_worktree
from railwarden.util.atomic import atomic_write_json
from tests.helpers import initialize_populated_project


@pytest.fixture()
def prepared_package(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    initialize_populated_project(git_repo)
    config = git_repo / ".railwarden"
    project_path = config / "project.yaml"
    project = yaml.safe_load(project_path.read_text(encoding="utf-8"))
    project["project"]["integration_branch"] = "main"
    project_path.write_text(yaml.safe_dump(project), encoding="utf-8")
    (config / "work_packages.yaml").write_text(
        yaml.safe_dump(
            {
                "work_packages": [
                    {
                        "id": "WP-1",
                        "name": "One",
                        "objective": "Edit app",
                        "owned_paths": ["app/"],
                        "context_refs": ["context/PROJECT_CONTEXT.md"],
                        "approval_required": True,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (config / "validation.yaml").write_text(
        yaml.safe_dump(
            {
                "commands": [
                    {
                        "name": "validate",
                        "command": {"argv": [sys.executable, "-c", "print('ok')"]},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    run_git(git_repo, "add", ".")
    run_git(git_repo, "commit", "-m", "Configure integration test")
    files = load_project_files(git_repo)
    package = files.packages["WP-1"]
    atomic_write_json(
        files.project.runtime_directory / "state" / "pending-plan.json",
        {"approved": True, "run_id": "test"},
    )
    ensure_task(
        files.project.runtime_directory,
        package_id=package.package_id,
        name=package.name,
        dependencies=package.dependencies,
    )
    workspace = package_worktree(files.project, package)
    ensure_worktree(
        repository=git_repo,
        integration_branch="main",
        workspace=workspace,
        branch=package_branch(package),
        action="execute",
    )
    (workspace / "app").mkdir()
    commit_app_file(workspace, "one.txt")
    commit_app_file(workspace, "two.txt")
    monkeypatch.chdir(git_repo)
    return workspace


def commit_app_file(workspace: Path, name: str) -> None:
    target = workspace / "app" / name
    target.write_text(f"{name}\n", encoding="utf-8")
    run_git(workspace, "add", "--", f"app/{name}")
    run_git(workspace, "commit", "-m", f"Add {name}")


async def reconcile_over_mcp(repo: Path, approved: bool) -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "railwarden.cli.main", "mcp", "serve"],
        cwd=repo,
    )
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        if not approved:
            approval = await session.call_tool(
                "railwarden.merge.approve", {"task_id": "task-WP-1"}
            )
            assert approval.isError
        response = await session.call_tool("railwarden.integration.reconcile", {})
        assert response.structuredContent is not None
        assert response.structuredContent["status"] == (
            "integrated" if approved else "idle"
        )


@pytest.mark.parametrize("entrypoint", ["cli", "controller", "mcp"])
def test_end_to_end_disposable_repo(
    git_repo: Path, prepared_package: Path, entrypoint: str
) -> None:
    files = load_project_files(git_repo)
    revision = head(prepared_package)
    before = head(git_repo)
    assert main(["review", "WP-1"]) == 0
    match entrypoint:
        case "cli":
            assert main(["integrate", "--execute"]) == 0
        case "controller":
            assert controller_tick(files, launch=False)["integrated"] is None
        case "mcp":
            anyio.run(reconcile_over_mcp, git_repo, False)
    assert head(git_repo) == before
    assert main(["approve-merge", "WP-1"]) == 0
    assert main(["integrate"]) == 0
    assert head(git_repo) == before
    assert load_tasks(files.project.runtime_directory)[0]["status"] == "merge_approved"

    match entrypoint:
        case "cli":
            assert main(["integrate", "--execute"]) == 0
        case "controller":
            result = controller_tick(files, launch=False)
            assert result["integrated"]["status"] == "merged_and_validated"
        case "mcp":
            anyio.run(reconcile_over_mcp, git_repo, True)

    assert branch_is_ancestor(git_repo, revision, "main")
    task = load_tasks(files.project.runtime_directory)[0]
    assert task["status"] == "merged"
    assert task["integration"]["actual_head"] == revision
    assert task["review"]["changed_files"] == ["app/one.txt", "app/two.txt"]


def test_updated_commit_requires_fresh_review_and_approval(
    git_repo: Path, prepared_package: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = head(git_repo)
    assert main(["review", "WP-1"]) == 0
    assert main(["approve-merge", "WP-1"]) == 0
    commit_app_file(prepared_package, "three.txt")

    assert main(["integrate", "--execute"]) == 2
    assert "needs current validation and review" in capsys.readouterr().err
    assert head(git_repo) == before
    assert main(["review", "WP-1"]) == 0
    assert main(["integrate", "--execute"]) == 0
    assert head(git_repo) == before
    assert main(["approve-merge", "WP-1"]) == 0
    assert main(["integrate", "--execute"]) == 0
    assert branch_is_ancestor(git_repo, head(prepared_package), "main")


def test_configured_integration_branch_receives_the_validated_merge(
    git_repo: Path, prepared_package: Path
) -> None:
    project_path = git_repo / ".railwarden" / "project.yaml"
    project = yaml.safe_load(project_path.read_text(encoding="utf-8"))
    project["project"]["integration_branch"] = "integration/release"
    project_path.write_text(yaml.safe_dump(project), encoding="utf-8")
    run_git(git_repo, "add", ".railwarden/project.yaml")
    run_git(git_repo, "commit", "-m", "Select integration branch")
    run_git(git_repo, "branch", "integration/release")
    before = head(git_repo)

    assert main(["review", "WP-1"]) == 0
    assert main(["approve-merge", "WP-1"]) == 0
    assert main(["integrate", "--execute"]) == 0

    assert current_branch(git_repo) == "main"
    assert head(git_repo) == before
    assert branch_is_ancestor(git_repo, head(prepared_package), "integration/release")


def test_failed_validation_rolls_back_and_preserves_untracked(
    git_repo: Path, prepared_package: Path
) -> None:
    assert main(["review", "WP-1"]) == 0
    assert main(["approve-merge", "WP-1"]) == 0
    files = load_project_files(git_repo)
    before = head(git_repo)
    (git_repo / "keep.tmp").write_text("keep", encoding="utf-8")
    command = ValidationCommand(
        "fail",
        Path(),
        (
            sys.executable,
            "-c",
            "from pathlib import Path; assert Path('app/one.txt').exists(); "
            "Path('new.tmp').write_text('x'); raise SystemExit(1)",
        ),
        generated_outputs=(Path("new.tmp"),),
    )

    with pytest.raises(
        ValidationError, match=r"rolled back.*Required integration validation failed"
    ):
        integrate_next(replace(files, validation=(command,)), execute=True)

    assert (git_repo / "keep.tmp").exists()
    assert not (git_repo / "new.tmp").exists()
    assert head(git_repo) == before
    assert not branch_is_ancestor(git_repo, head(prepared_package), "main")
    assert load_tasks(files.project.runtime_directory)[0]["status"] == "failed"
