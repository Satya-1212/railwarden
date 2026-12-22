from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from railwarden.cli import ui
from railwarden.cli.main import main
from railwarden.config.init import initialize_project
from railwarden.config.loader import load_project_files
from railwarden.engine.controller import controller_tick
from railwarden.git import current_branch, head, run_git
from railwarden.mcp.server import tools
from railwarden.runtime.context import CONTEXT_FILES
from railwarden.runtime.session import load_session_profile
from railwarden.runtime.tasks import load_tasks
from railwarden.scheduler.classifier import package_worktree

PLANNER_SCRIPT = """\
import json
from pathlib import Path
import re
import subprocess
import sys

args = sys.argv[1:]
if args == ['--help']:
    sys.exit(0)
if args == ['debug', 'models']:
    print(json.dumps({'models': [{'slug': 'test-model', 'visibility': 'list'}]}))
    sys.exit(0)
prompt = sys.stdin.read()
if 'danger-full-access' in args:
    assert args[-1] == '-'
    result = Path(re.search(r'^Expected result JSON path: (.+)$', prompt, re.M).group(1))
    Path('hello.py').write_text('print("Hello, RailWarden!")' + chr(10))
    subprocess.run(['git', 'add', 'hello.py'], check=True)
    subprocess.run(['git', 'commit', '-m', 'Add greeting'], check=True)
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    result.write_text(json.dumps({
        'schema_version': '1.0.0', 'task_id': 'task-WP-1', 'worker': 'codex',
        'model': 'test-model', 'status': 'completed', 'summary': 'Added greeting',
        'commit_hash': revision, 'changed_files': ['hello.py']
    }))
    sys.exit(0)
assert 'Create a greeting' in prompt
assert args[args.index('--model') + 1] == 'test-model'
plan = json.dumps({
    'plan_markdown': 'Add a greeting.',
    'work_packages': [{
        'id': 'WP-1', 'name': 'Greeting', 'objective': 'Add hello.py',
        'owned_paths': ['hello.py'], 'context_refs': ['context/PROJECT_CONTEXT.md'],
        'approval_required': True
    }]
})
if Path(sys.argv[0]).name == 'codex':
    assert args[0] == 'exec' and 'read-only' in args
    Path(args[args.index('--output-last-message') + 1]).write_text(plan)
else:
    assert '--print' in args and 'plan' in args
    print(plan)
"""


def test_setup_menus_recreate_config_after_integration_fast_forward(
    git_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    initialize_project(git_repo, yes=True)
    run_git(git_repo, "commit", "-m", "Set up old RailWarden configuration")
    run_git(git_repo, "branch", "-f", "integration/railwarden")
    run_git(git_repo, "rm", "-r", ".railwarden")
    run_git(git_repo, "commit", "-m", "Remove old RailWarden configuration")
    before = head(git_repo)

    monkeypatch.chdir(git_repo)
    monkeypatch.setenv("RAILWARDEN_HOME", str(tmp_path / "setup-home"))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(
        "railwarden.cli.setup.codex_models", lambda: ("model-a", "model-b")
    )
    monkeypatch.setattr("railwarden.cli.main.codex_models", lambda: ())

    def choose(default: str, label: str, choices: dict[str, str]) -> str:
        if label == "Which tool should plan the work?":
            return "codex"
        if label == "Planner model":
            assert {"model-a", "model-b", "default", "custom"} <= choices.keys()
            return "model-b"
        return default

    def choose_workers(
        _defaults: tuple[str, ...], label: str, choices: dict[str, str]
    ) -> list[str]:
        assert label == "Which tools should write code?"
        assert {"codex", "claude", "antigravity", "composer"} == choices.keys()
        return ["claude", "codex"]

    monkeypatch.setattr(ui, "prompt_choice", choose)
    monkeypatch.setattr(ui, "prompt_multiple", choose_workers)
    monkeypatch.setattr(ui, "prompt_bool", lambda default, *_args: default)

    assert main(["setup", "--no-launch"]) == 0
    config = load_project_files(git_repo).project
    assert current_branch(git_repo) == config.integration_branch
    assert head(git_repo, "main") == head(git_repo, "HEAD^") == before
    assert run_git(git_repo, "status", "--porcelain").stdout == ""
    assert config.planner_provider == "codex"
    assert config.planner_model == "model-b"
    assert config.worker_providers == ("claude", "codex")


@pytest.mark.skipif(os.name == "nt", reason="Uses POSIX CLI stand-ins")
@pytest.mark.parametrize(
    ("planner", "entrypoint"), [("claude", "cli"), ("codex", "mcp")]
)
def test_guided_setup_plans_and_commits_before_dispatch(
    git_repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    planner: str,
    entrypoint: str,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for executable_name in {planner, "codex"}:
        executable = bin_dir / executable_name
        executable.write_text(f"#!{sys.executable}\n{PLANNER_SCRIPT}", encoding="utf-8")
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("RAILWARDEN_HOME", str(tmp_path / "setup-home"))
    monkeypatch.chdir(git_repo)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(ui, "prompt_choice", lambda default, *_args, **_kwargs: default)
    monkeypatch.setattr(ui, "prompt_bool", lambda default, *_args, **_kwargs: default)
    before = head(git_repo, "main")
    assert (
        main(
            [
                "setup",
                "--no-launch",
                "--planner",
                planner,
                "--planner-model",
                "test-model",
                "--worker",
                "codex",
            ]
        )
        == 0
    )

    files = load_project_files(git_repo)
    config = files.project
    assert config.planner_provider == planner
    assert config.worker_providers == ("codex",)
    assert load_session_profile(config).architect.executor_adapter == planner
    assert current_branch(git_repo) == config.integration_branch
    assert head(git_repo, "main") == before

    for context_name in CONTEXT_FILES:
        (git_repo / "context" / context_name).write_text(
            "# Greeting app\n\nA small CLI with tests.\n", encoding="utf-8"
        )
    if entrypoint == "cli":
        assert main(["run", "Create a greeting"]) == 0
    else:
        registry = tools(git_repo)
        job = registry["railwarden.goal.submit"].handler({"goal": "Create a greeting"})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status = registry["railwarden.plan.status"].handler(
                {"run_id": job["run_id"]}
            )
            if status["status"] != "planning":
                break
            time.sleep(0.05)
        assert status["status"] == "ready", status

    (git_repo / "local-notes.txt").write_text("Unrelated work\n", encoding="utf-8")
    run_git(git_repo, "add", "local-notes.txt")
    assert main(["approve", "plan"]) == 0
    assert (
        run_git(git_repo, "diff", "--cached", "--name-only").stdout.strip()
        == "local-notes.txt"
    )
    assert (
        run_git(git_repo, "show", "HEAD:.railwarden/work_packages.yaml").stdout.find(
            "WP-1"
        )
        >= 0
    )
    assert main(["controller", "--once", "--no-launch", "--no-integrate"]) == 0
    files = load_project_files(git_repo)
    worktree = package_worktree(config, files.packages["WP-1"])
    assert (
        worktree / ".railwarden" / "plan.md"
    ).read_text().strip() == "Add a greeting."
    run_git(git_repo, "restore", "--staged", "local-notes.txt")
    assert controller_tick(files, integrate=False)["launched"][0]["provider"] == "codex"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        controller_tick(files, launch=False, integrate=False)
        if load_tasks(config.runtime_directory)[0]["status"] == "merge_ready":
            break
        time.sleep(0.05)
    assert load_tasks(config.runtime_directory)[0]["status"] == "merge_ready"
    assert main(["approve-merge", "WP-1"]) == 0
    assert main(["integrate", "--execute"]) == 0
    assert load_tasks(config.runtime_directory)[0]["status"] == "merged"
    assert (git_repo / "hello.py").is_file()
