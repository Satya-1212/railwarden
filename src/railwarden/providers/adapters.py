from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from railwarden.processes.supervisor import ManagedCommand
from railwarden.providers.codex import codex_models
from railwarden.providers.health import classify_failure


@dataclass(frozen=True)
class ProviderAdapter:
    name: str
    executable: str
    model: str
    reasoning_effort: str | None = None

    def health_check(self) -> dict[str, object]:
        path = shutil.which(self.executable)
        if path is None:
            return {
                "name": self.name,
                "status": "unavailable",
                "reason": f"{self.executable} not found",
            }
        try:
            help_result = subprocess.run(
                [path, "--help"],
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
        except subprocess.TimeoutExpired:
            return {
                "name": self.name,
                "status": "degraded",
                "executable": path,
                "model": self.model,
                "reason": f"{self.executable} --help timed out",
            }
        except OSError as exc:
            return {
                "name": self.name,
                "status": "unavailable",
                "executable": path,
                "model": self.model,
                "reason": f"{self.executable} could not be executed: {exc}",
            }
        return {
            "name": self.name,
            "status": "healthy" if help_result.returncode == 0 else "degraded",
            "executable": path,
            "model": self.model,
            "help_returncode": help_result.returncode,
        }

    def prepare(self, workspace: Path) -> None:
        if not workspace.is_dir():
            raise RuntimeError(f"Workspace does not exist: {workspace}")

    def launch_command(
        self, workspace: Path, prompt_path: Path, result_path: Path
    ) -> ManagedCommand:
        if self.name == "codex":
            command = [
                self.executable,
                "exec",
                "--sandbox",
                "danger-full-access",
                "--cd",
                str(workspace),
            ]
            model = (
                next(iter(codex_models()), "default")
                if self.model == "default"
                else self.model
            )
            if model != "default":
                command.extend(("--model", model))
            if self.reasoning_effort is not None:
                command.extend(
                    (
                        "--config",
                        f'model_reasoning_effort="{self.reasoning_effort}"',
                    )
                )
            command.append("-")
            return ManagedCommand(
                argv=tuple(command),
                cwd=workspace,
                stdin_path=prompt_path,
                log_path=result_path.parent.parent
                / "logs"
                / f"{result_path.stem}-codex.log",
            )
        if self.name == "claude":
            command = [
                self.executable,
                "--print",
                "--output-format",
                "text",
                "--permission-mode",
                "acceptEdits",
                "--strict-mcp-config",
                "--allowedTools",
                "Bash(git status *)",
                "Bash(git diff *)",
                "Bash(git add *)",
                "Bash(git commit *)",
                "Bash(git rev-parse *)",
            ]
            if self.model != "default":
                command.extend(("--model", self.model))
            return ManagedCommand(
                argv=tuple(command),
                cwd=workspace,
                stdin_path=prompt_path,
                log_path=result_path.parent.parent
                / "logs"
                / f"{result_path.stem}-claude.log",
            )
        if self.name == "antigravity":
            return ManagedCommand(
                argv=(
                    self.executable,
                    "--model",
                    self.model,
                    "--add-dir",
                    str(workspace),
                    "--print",
                ),
                cwd=workspace,
                stdin_path=prompt_path,
                log_path=result_path.parent.parent
                / "logs"
                / f"{result_path.stem}-antigravity.log",
            )
        if self.name == "composer":
            return ManagedCommand(
                argv=(
                    self.executable,
                    "--cwd",
                    str(workspace),
                    "--model",
                    self.model,
                    "--output-format",
                    "json",
                    "--prompt-file",
                    str(prompt_path),
                ),
                cwd=workspace,
                log_path=result_path.parent.parent
                / "logs"
                / f"{result_path.stem}-composer.log",
            )
        raise RuntimeError(f"Unsupported provider: {self.name}")

    def classify_failure(self, text: str) -> tuple[str, bool, bool, str | None]:
        return classify_failure(text)


def default_adapters() -> dict[str, ProviderAdapter]:
    return {
        "codex": ProviderAdapter("codex", "codex", "gpt-5.5", "high"),
        "claude": ProviderAdapter("claude", "claude", "default"),
        "antigravity": ProviderAdapter("antigravity", "agy", "Gemini 3.1 Pro (High)"),
        "composer": ProviderAdapter("composer", "grok", "grok-composer-2.5-fast"),
    }
