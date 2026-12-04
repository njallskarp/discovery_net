from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from discovery_net.research_team import controller, gemini

FAKE_GEMINI = r"""#!/usr/bin/env python3
import json, os, subprocess, sys, time, tomllib, uuid
from pathlib import Path

argv = sys.argv[1:]
if argv == ["--version"]:
    print("0.56.0")
    sys.exit(0)
prompt = sys.stdin.read()
policy = None
if "--policy" in argv:
    policy = tomllib.loads(Path(argv[argv.index("--policy") + 1]).read_text())
with open(os.environ["FAKE_GEMINI_LOG"], "a") as handle:
    handle.write(json.dumps({
        "argv": argv, "prompt": prompt, "cwd": os.getcwd(), "policy": policy,
        "own_session": os.getsid(0) != os.getsid(os.getppid()),
        "sandbox_env": os.environ.get("GEMINI_SANDBOX"),
    }) + "\n")
if os.environ.get("FAKE_GEMINI_ERROR"):
    print(json.dumps({"error": {"message": "quota exhausted"}}))
    sys.exit(1)
if os.environ.get("FAKE_GEMINI_LINGER"):
    subprocess.Popen(["sleep", os.environ["FAKE_GEMINI_LINGER"]])
if os.environ.get("FAKE_GEMINI_HANG"):
    time.sleep(float(os.environ["FAKE_GEMINI_HANG"]))
session = argv[argv.index("--resume") + 1] if "--resume" in argv else str(uuid.uuid4())
if "--resume" in argv and os.environ.get("FAKE_GEMINI_LOST"):
    print(f'Error resuming session: Invalid session identifier "{session}".', file=sys.stderr)
    sys.exit(42)
print(json.dumps({
    "session_id": session, "response": "pass complete: " + prompt.splitlines()[0],
    "stats": {"models": {
        "pro": {"tokens": {"prompt": 100, "candidates": 21, "thoughts": 7,
                           "cached": 40, "total": 128}},
        "flash": {"tokens": {"prompt": 10, "candidates": 2, "cached": 0, "total": 12}},
    }},
}, indent=2))
"""


def _install_fake_gemini(tmp_path: Path, monkeypatch: Any) -> Path:
    script = tmp_path / "gemini"
    script.write_text(FAKE_GEMINI)
    script.chmod(0o755)
    log = tmp_path / "gemini.log"
    monkeypatch.setenv(gemini.BINARY_ENVIRONMENT, str(script))
    monkeypatch.setenv("FAKE_GEMINI_LOG", str(log))
    return log


def _calls(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_controller_runs_gemini_and_recovers_a_lost_session(
    tmp_path: Path, monkeypatch: Any
) -> None:
    log = _install_fake_gemini(tmp_path, monkeypatch)
    monkeypatch.setenv("DISCOVERY_RESEARCH_TEAM_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("GEMINI_SANDBOX", "false")
    controller.ensure_state()
    name = "researcher-1"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    prompt = controller.prompt_path(name)
    prompt.write_text(
        f"role: researcher\nmode: oneshot\nrestart-seconds: 0\nworkspace: {workspace}\n"
        "permissions: workspace-write\nweb-search: disabled\nnetwork-access: true\n"
        "github-repository: https://github.com/example/math-research\ncontract-confirmed: true\n"
        "max-passes: 0\nmax-total-tokens: 410\nmodel: gemini-pro\n\nStanding mandate.\n"
    )
    work = controller.state_path("work", name)
    (work / "reports").mkdir(parents=True)
    (work / "session-id").write_text("previous-provider-session")
    notes = controller.state_path("followups", name)
    notes.mkdir(parents=True)

    asyncio.run(controller.run_one_pass(name))
    session = (work / "gemini-session-id").read_text().strip()
    asyncio.run(controller.run_one_pass(name))
    (notes / "followup.1.md").write_text("Check the new case.")
    monkeypatch.setenv("FAKE_GEMINI_LOST", "1")
    config = asyncio.run(controller.run_one_pass(name))

    first, second, missing, fresh = _calls(log)
    assert first["cwd"] == str(workspace.resolve())
    assert first["argv"][:4] == ["--output-format", "json", "--model", "gemini-pro"]
    assert "--sandbox" in first["argv"] and first["sandbox_env"] is None
    assert first["argv"][first["argv"].index("--approval-mode") + 1] == "auto_edit"
    assert first["policy"]["rule"][0]["decision"] == "deny"
    assert first["policy"]["rule"][0]["toolName"] == ["google_web_search", "web_fetch"]
    assert "--resume" not in first["argv"] and first["prompt"] == prompt.read_text()
    assert second["argv"][-2:] == missing["argv"][-2:] == ["--resume", session]
    assert second["prompt"].startswith("Continue the autonomous campaign")
    assert "--resume" not in fresh["argv"] and fresh["prompt"].startswith(prompt.read_text())
    assert "Check the new case." in fresh["prompt"]
    assert (work / "gemini-session-id").read_text().strip() != session
    assert not list(notes.iterdir())
    assert controller.status_records()[0]["runner"] == "gemini"
    assert controller.usage_totals(name) == {
        "passes": 3,
        "input_tokens": 330,
        "cached_input_tokens": 120,
        "output_tokens": 90,
        "total_tokens": 420,
    }
    assert controller.limit_reason(name, config) == "max-total-tokens reached (420/410)"


def test_unrestricted_pass_and_auth_failure(tmp_path: Path, monkeypatch: Any) -> None:
    log = _install_fake_gemini(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_GEMINI_ERROR", "1")
    with pytest.raises(gemini.GeminiError, match="quota exhausted"):
        gemini.run_pass(
            prompt="Continue.",
            fresh_prompt="Mandate.",
            workspace=tmp_path,
            model=None,
            permissions="unrestricted",
            web_search="live",
            session_id="abc",
        )
    (call,) = _calls(log)
    assert call["argv"] == ["--output-format", "json", "--approval-mode", "yolo", "--resume", "abc"]
    assert call["prompt"] == "Continue."


def test_doctor_uses_configured_gemini(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    _install_fake_gemini(tmp_path, monkeypatch)
    monkeypatch.setenv("DISCOVERY_RESEARCH_TEAM_ROOT", str(tmp_path / "state"))
    assert controller.main(["doctor", "--runner", "gemini"]) == 0
    assert "Gemini CLI 0.56.0" in capsys.readouterr().out
    monkeypatch.setenv(gemini.BINARY_ENVIRONMENT, str(tmp_path / "missing"))
    assert controller.main(["doctor"]) == 1
    assert "not an executable file" in capsys.readouterr().err


@pytest.mark.parametrize("output", ["{}", "not JSON", '{"session_id":"s","response":"ok"}'])
def test_malformed_result_is_not_a_completed_pass(output: str) -> None:
    with pytest.raises(gemini.GeminiError):
        gemini.parse_result(subprocess.CompletedProcess(["gemini"], 0, stdout=output, stderr=""))


def test_invoke_returns_when_cli_exits_despite_lingering_background_child(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import time

    _install_fake_gemini(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_GEMINI_LINGER", "8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    started = time.monotonic()
    result = gemini.run_pass(
        prompt="ignored",
        fresh_prompt="FULL MANDATE",
        workspace=workspace,
        model=None,
        permissions="workspace-write",
        web_search="live",
        session_id=None,
    )
    assert time.monotonic() - started < 4, "a lingering child held the pass open"
    assert result.response == "pass complete: FULL MANDATE"


def test_cli_runs_in_its_own_session_and_terminate_active_stops_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import threading
    import time

    log = _install_fake_gemini(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    common: dict[str, Any] = {
        "prompt": "ignored",
        "fresh_prompt": "FULL MANDATE",
        "workspace": workspace,
        "model": None,
        "permissions": "workspace-write",
        "web_search": "live",
        "session_id": None,
    }
    gemini.run_pass(**common)
    assert _calls(log)[-1]["own_session"] is True

    monkeypatch.setenv("FAKE_GEMINI_HANG", "30")
    errors: list[BaseException] = []

    def run() -> None:
        try:
            gemini.run_pass(**common)
        except BaseException as exc:  # the test inspects the error
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while not gemini._ACTIVE and time.monotonic() < deadline:
        time.sleep(0.05)
    assert gemini._ACTIVE, "the CLI pass did not start"
    started = time.monotonic()
    assert gemini.terminate_active(grace_seconds=2) == 1
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert time.monotonic() - started < 8
    assert errors and "exited" in str(errors[0])
