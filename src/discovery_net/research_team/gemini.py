"""Run one headless Gemini CLI process per research pass."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

BINARY_ENVIRONMENT = "DISCOVERY_RESEARCH_TEAM_GEMINI"


class GeminiError(RuntimeError):
    """A user-facing Gemini CLI error."""


@dataclass(frozen=True)
class PassResult:
    response: str
    session_id: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    total_tokens: int


def find_binary() -> Path:
    configured = os.environ.get(BINARY_ENVIRONMENT)
    if configured:
        path = Path(configured).expanduser().resolve()
        if path.is_file() and os.access(path, os.X_OK):
            return path
        raise GeminiError(f"{BINARY_ENVIRONMENT} is not an executable file: {path}")
    found = shutil.which("gemini")
    if found:
        return Path(found)
    raise GeminiError(f"put gemini on PATH or set {BINARY_ENVIRONMENT} to its executable")


_ACTIVE: set[subprocess.Popen[str]] = set()


def _invoke(
    command: list[str], *, prompt: str, workspace: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one CLI pass and return its captured output.

    Output goes to files rather than pipes: a background job the agent leaves running
    would inherit a pipe and keep the pass open long after the CLI had exited. The CLI
    also gets its own session so process-group signals from the agent's shell never
    reach the controller worker, and ``terminate_active`` can stop it deliberately.
    """
    with tempfile.TemporaryDirectory(prefix="gemini-pass-") as directory:
        stdout_path = Path(directory) / "stdout"
        stderr_path = Path(directory) / "stderr"
        with stdout_path.open("w") as stdout, stderr_path.open("w") as stderr:
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=stdout,
                stderr=stderr,
                cwd=workspace,
                env=environment,
                text=True,
                start_new_session=True,
            )
            _ACTIVE.add(process)
            try:
                process.communicate(prompt)
            finally:
                _ACTIVE.discard(process)
        return subprocess.CompletedProcess(
            command,
            process.returncode,
            stdout_path.read_text(errors="replace"),
            stderr_path.read_text(errors="replace"),
        )


def terminate_active(grace_seconds: float = 10.0) -> int:
    """Stop every CLI pass this process started; returns how many were signalled."""
    processes = [process for process in _ACTIVE if process.poll() is None]
    for process in processes:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    for process in processes:
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
    return len(processes)


def parse_result(completed: subprocess.CompletedProcess[str]) -> PassResult:
    try:
        result = json.loads(completed.stdout)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        result = {}
    error = result.get("error")
    if completed.returncode or error:
        detail = error.get("message") if isinstance(error, dict) else None
        detail = detail or completed.stderr.strip() or completed.stdout.strip() or "no output"
        raise GeminiError(f"Gemini CLI exited {completed.returncode}: {str(detail)[-2000:]}")
    response, session_id = result.get("response"), result.get("session_id")
    if not isinstance(response, str) or not isinstance(session_id, str) or not session_id:
        raise GeminiError("Gemini CLI returned no response or session ID")

    try:
        models = result["stats"]["models"]
        tokens = [model["tokens"] for model in models.values()]
        return PassResult(
            response=response,
            session_id=session_id,
            input_tokens=sum(t["prompt"] for t in tokens),
            cached_input_tokens=sum(t["cached"] for t in tokens),
            output_tokens=sum(t["candidates"] + t.get("thoughts", 0) for t in tokens),
            total_tokens=sum(t["total"] for t in tokens),
        )
    except (KeyError, TypeError, AttributeError) as exc:
        raise GeminiError("Gemini CLI returned invalid token statistics") from exc


def run_pass(
    *,
    prompt: str,
    fresh_prompt: str,
    workspace: Path,
    model: str | None,
    permissions: str,
    web_search: str,
    session_id: str | None,
) -> PassResult:
    command = [str(find_binary()), "--output-format", "json"]
    environment = os.environ.copy()
    if model:
        command += ["--model", model]
    if permissions == "workspace-write":
        # Gemini gives the environment precedence over --sandbox.
        environment.pop("SANDBOX", None)
        if environment.get("GEMINI_SANDBOX", "").strip().lower() in {"false", "0"}:
            environment.pop("GEMINI_SANDBOX")
        command += ["--sandbox", "--approval-mode", "auto_edit"]
        tools = ["run_shell_command", "activate_skill"]
        if web_search == "live":
            tools += ["google_web_search", "web_fetch"]
        command += ["--allowed-tools", ",".join(tools)]
    elif permissions == "unrestricted":
        command += ["--approval-mode", "yolo"]
    else:
        raise GeminiError(f"unsupported permissions: {permissions}")
    with contextlib.ExitStack() as stack:
        if web_search == "disabled":
            # The workspace is visible at the same relative path inside Gemini's sandbox.
            policy = stack.enter_context(
                tempfile.NamedTemporaryFile(
                    mode="w",
                    prefix=".research-team-",
                    suffix=".toml",
                    dir=workspace,
                )
            )
            policy.write(
                '[[rule]]\ntoolName = ["google_web_search", "web_fetch"]\n'
                'decision = "deny"\npriority = 999\n'
            )
            policy.flush()
            command += ["--policy", Path(policy.name).name]
        elif web_search != "live":
            raise GeminiError(f"unsupported web-search mode: {web_search}")

        if session_id:
            completed = _invoke(
                [*command, "--resume", session_id],
                prompt=prompt,
                workspace=workspace,
                environment=environment,
            )
            # Retry only a failed session lookup, before Gemini has executed the mandate.
            lookup_errors = (
                f'Error resuming session: Invalid session identifier "{session_id}"',
                "Error resuming session: No previous sessions found for this project.",
            )
            if not completed.returncode or not any(
                msg in completed.stderr for msg in lookup_errors
            ):
                return parse_result(completed)
        return parse_result(
            _invoke(command, prompt=fresh_prompt, workspace=workspace, environment=environment)
        )


def doctor() -> str:
    binary = find_binary()
    version = subprocess.run([str(binary), "--version"], capture_output=True, text=True)
    if version.returncode:
        raise GeminiError("Gemini CLI could not start")
    # The CLI has no auth-status command. Verify the same headless authentication as a pass.
    with tempfile.TemporaryDirectory(prefix="gemini-doctor-") as directory:
        completed = _invoke(
            [str(binary), "--output-format", "json", "--approval-mode", "plan"],
            prompt="Reply with OK.",
            workspace=Path(directory),
            environment=os.environ.copy(),
        )
        parse_result(completed)
    return f"Gemini CLI {version.stdout.strip()} at {binary} authenticated"
