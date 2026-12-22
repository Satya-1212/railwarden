from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from railwarden.config.models import ProjectConfig
from railwarden.errors import ConfigurationError, ProviderError, RailWardenError
from railwarden.git import output
from railwarden.planning.antigravity import (
    DEFAULT_PLANNER_MODEL,
    AntigravityClaudePlanner,
    AntigravityPlannerStatus,
    resolve_antigravity_model,
)
from railwarden.providers.codex import codex_models
from railwarden.runtime.context import CONTEXT_FILES
from railwarden.runtime.launch_setups import load_setup_env
from railwarden.runtime.secrets import redacted
from railwarden.runtime.session import (
    ModelProfile,
    load_session_profile,
    session_profile_path,
)
from railwarden.runtime.typed_agents import pydanticai_model

PLANNERS = {
    "codex": "Codex",
    "claude": "Claude Code",
    "antigravity": "Antigravity",
    "anthropic": "Claude API",
}
PLANNER_EXECUTABLES = {"codex": "codex", "claude": "claude", "antigravity": "agy"}


@dataclass(frozen=True)
class PlannerSelection:
    provider: str
    model: str
    reasoning: str | None = None
    auth_ref: str | None = None
    setup_name: str | None = None

    @property
    def executable(self) -> str | None:
        return PLANNER_EXECUTABLES.get(self.provider)

    def api_key(self) -> str | None:
        name = (self.auth_ref or "env:ANTHROPIC_API_KEY").removeprefix("env:")
        saved = load_setup_env(self.setup_name) if self.setup_name else {}
        return saved.get(name) or os.environ.get(name)


def default_planner_model(provider: str) -> str:
    return {"antigravity": DEFAULT_PLANNER_MODEL, "anthropic": "claude-sonnet-5-5"}.get(
        provider, "default"
    )


def selected_planner(config: ProjectConfig) -> PlannerSelection:
    # A launch profile can override the project's suggested provider and model.
    provider, model = config.planner_provider, config.planner_model
    reasoning = auth_ref = setup_name = None
    if session_profile_path(config).exists():
        profile = load_session_profile(config)
        if profile.planner_override:
            picked = profile.architect.model_profile
            provider, model, reasoning = (
                picked.provider,
                picked.model,
                picked.reasoning_effort,
            )
            auth_ref, setup_name = picked.auth_ref, profile.architect.setup_name
    if provider not in PLANNERS:
        choices = ", ".join(PLANNERS)
        raise ConfigurationError(
            f"Unknown planning provider {provider!r}. Choose {choices} in warden setup."
        )
    if provider == "anthropic" and model == "default":
        model = default_planner_model(provider)
    return PlannerSelection(provider, model, reasoning, auth_ref, setup_name)


def cli_sign_in(executable: str | None) -> str:
    return {
        "codex": "codex login",
        "claude": "claude auth login",
        "agy": "agy login",
        "grok": "grok",
        None: "warden setup to configure an Anthropic API key",
    }[executable]


def planner_status(selection: PlannerSelection) -> AntigravityPlannerStatus:
    if selection.provider == "antigravity":
        return AntigravityClaudePlanner(selection.model).doctor()

    executable = selection.executable
    if executable is None:
        authenticated = bool(selection.api_key())
        return AntigravityPlannerStatus(
            True,
            authenticated,
            selection.model,
            None,
            None
            if authenticated
            else "Set ANTHROPIC_API_KEY or save a Claude API setup.",
            (),
        )
    binary = shutil.which(executable)
    if binary is None:
        return AntigravityPlannerStatus(
            False,
            None,
            selection.model,
            None,
            f"Install {PLANNERS[selection.provider]} and run {cli_sign_in(selection.executable)}.",
            (),
        )
    auth_command = (
        ["login", "status"] if selection.provider == "codex" else ["auth", "status"]
    )
    try:
        auth = subprocess.run(
            [binary, *auth_command], capture_output=True, timeout=5, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return AntigravityPlannerStatus(
            True,
            None,
            selection.model,
            None,
            "Sign-in check timed out or could not run.",
            (),
        )
    signed_in = auth.returncode == 0
    return AntigravityPlannerStatus(
        True,
        signed_in,
        selection.model,
        None,
        None if signed_in else f"Run {cli_sign_in(selection.executable)} to sign in.",
        (),
    )


def run_planner(
    selection: PlannerSelection, repository: Path, prompt: str, *, timeout: float
) -> tuple[str, str]:
    tool = PLANNERS[selection.provider]
    executable = selection.executable
    if executable is None:
        return _run_api_planner(selection, repository, prompt, timeout=timeout), ""
    binary = shutil.which(executable)
    if binary is None:
        raise ProviderError(
            f"Install {tool} or choose another planner in warden setup."
        )
    model = selection.model
    if selection.provider == "codex" and model == "default":
        model = next(iter(codex_models()), model)
    model_args = ["--model", model] if model != "default" else []
    with TemporaryDirectory(prefix="railwarden-planner-") as directory:
        output_path = Path(directory) / "plan.txt"
        stdin: str | None = prompt
        if selection.provider == "codex":
            argv = [
                binary,
                "exec",
                "--sandbox",
                "read-only",
                "--output-last-message",
                str(output_path),
                *model_args,
            ]
            if selection.reasoning:
                argv += ["--config", f'model_reasoning_effort="{selection.reasoning}"']
            argv.append("-")
        elif selection.provider == "claude":
            argv = [
                binary,
                "--print",
                "--output-format",
                "text",
                "--permission-mode",
                "plan",
                "--tools",
                "Read,Glob,Grep",
                "--strict-mcp-config",
                *model_args,
            ]
        else:
            model = resolve_antigravity_model(selection.model)
            argv = AntigravityClaudePlanner(model).command(
                repository=repository, prompt=prompt
            )
            stdin = None
        try:
            result = subprocess.run(
                argv,
                cwd=repository,
                input=stdin,
                text=True,
                capture_output=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderError(
                f"{tool} planning timed out after {timeout:g}s."
            ) from exc
        except OSError as exc:
            raise ProviderError(f"Could not start {tool}: {exc}") from exc
        stderr = redacted(result.stderr.strip())[-2000:]
        if result.returncode:
            raise ProviderError(_planner_error(selection, result.returncode, stderr))
        text = (
            output_path.read_text(encoding="utf-8")
            if output_path.exists()
            else result.stdout
        )
        if not text.strip():
            raise RailWardenError(f"{tool} returned an empty plan.")
        return text, stderr


def _planner_error(selection: PlannerSelection, returncode: int, stderr: str) -> str:
    label = PLANNERS[selection.provider]
    detail = next(
        (
            line.removeprefix("ERROR: ").strip()
            for line in reversed(stderr.splitlines())
            if line.startswith("ERROR: ")
        ),
        stderr.splitlines()[-1] if stderr else "",
    )
    try:
        payload = json.loads(detail)
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        detail = error["message"]
    code = error.get("code") if isinstance(error, dict) else None
    if code == "model_not_found":
        hint = "Choose another planner model in warden setup."
    elif (
        "auth" in stderr.lower()
        or "sign in" in stderr.lower()
        or "login" in stderr.lower()
    ):
        hint = f"Run {cli_sign_in(selection.executable)} to check sign-in."
    else:
        hint = "Run warden doctor to check the selected planner."
    return (
        f"{label} planning failed (exit {returncode}). {detail[:400]} {hint}".replace(
            "  ", " "
        )
    )


def _run_api_planner(
    selection: PlannerSelection, repository: Path, prompt: str, *, timeout: float
) -> str:
    from pydantic_ai import Agent

    key = selection.api_key()
    if not key:
        raise ProviderError("Set ANTHROPIC_API_KEY or save a Claude API setup.")
    profile = ModelProfile("anthropic", selection.model, "api")
    agent = Agent(pydanticai_model(profile, api_key=key))
    tracked_files = output(repository, "ls-files").splitlines()[:200]
    context = []
    for name in CONTEXT_FILES:
        path = (repository / "context" / name).resolve()
        if path.is_relative_to(repository.resolve()) and path.is_file():
            with path.open(encoding="utf-8") as handle:
                context.append(handle.read(3000))
    model_input = "\n\n".join(
        [
            prompt,
            "Repository files:\n" + "\n".join(tracked_files),
            *context,
        ]
    )

    async def plan() -> str:
        result = await asyncio.wait_for(
            agent.run(redacted(model_input)), timeout=timeout
        )
        return result.output

    try:
        return asyncio.run(plan())
    except TimeoutError as exc:
        raise ProviderError(
            f"Claude API planning timed out after {timeout:g}s."
        ) from exc
    except Exception as exc:
        detail = redacted(str(exc).replace(key, "[REDACTED]"))[-400:]
        raise ProviderError(
            f"Claude API planning failed. Check the API key and model ID. {detail}"
        ) from exc
