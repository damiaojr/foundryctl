"""Tests for watchdog restart backoff, locking, notifications, escalation, and Antigravity (agy) agent lifecycle."""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any

import pytest

from foundryctl.agent import (
    _build_terminal_command,
    diagnose,
    get_agent_status,
    is_pid_alive,
    open_agent,
    start_agent,
    stop_agent,
)
from foundryctl.errors import AgentError, WatchdogError
from foundryctl.models import AppConfig, ServerStatus, TunnelStatus
from foundryctl.paths import FoundryPaths, file_lock
from foundryctl.secrets import set_secret
from foundryctl.watchdog import (
    load_watchdog_state,
    run_watchdog_loop,
    sanitize_notification_text,
    save_watchdog_state,
    send_notification,
    set_desired_state,
    start_watchdog,
    watchdog_tick,
)


def _fake_completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=["cmd"], returncode=returncode, stdout=stdout, stderr=stderr)


def test_agent_start_open_stop_and_diagnose(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    set_secret("FOUNDRY_PASSWORD", 'top_secret_"xyz"', isolated_xdg)

    spawned_cmds: list[list[str]] = []
    hypr_calls: list[list[str]] = []
    agy_diag_calls: list[tuple[list[str], dict[str, Any]]] = []
    windows: list[dict[str, Any]] = []

    def fake_which(name: str) -> str | None:
        return {
            "agy": "/usr/bin/agy",
            "omarchy-launch-tui": "/usr/share/omarchy/bin/omarchy-launch-tui",
            "hyprctl": "/usr/bin/hyprctl",
        }.get(name)

    monkeypatch.setattr("foundryctl.agent.shutil.which", fake_which)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0].endswith("hyprctl"):
            hypr_calls.append(cmd)
            if cmd[1] == "clients":
                return _fake_completed(stdout=json.dumps(windows))
            return _fake_completed(stdout="ok")
        if cmd[0].endswith("agy"):
            agy_diag_calls.append((cmd, kwargs))
            return _fake_completed(
                stdout=json.dumps({
                    "conversation_id": "conv-123",
                    "result": 'Port 30000 is busy; leaked top_secret_"xyz" should be scrubbed.',
                })
            )
        return _fake_completed()

    class FakePopen:
        pid = 424242

        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            spawned_cmds.append(cmd)

        def poll(self) -> int | None:
            # Simulate uwsm-app wrapper exiting 0 after compositor spawns real window
            windows.append(
                {
                    "address": "0xdeadbeef",
                    "title": "foundryctl-agent",
                    "class": "org.omarchy.foundryctl-agent",
                    "pid": 777888,
                }
            )
            return 0

    monkeypatch.setattr("foundryctl.agent.subprocess.run", fake_run)
    monkeypatch.setattr("foundryctl.agent.subprocess.Popen", FakePopen)
    monkeypatch.setattr(
        "foundryctl.agent.is_pid_alive",
        lambda pid, expected_cmdline_substrings=None: pid == 777888,
    )

    # 1. Start agent spawns terminal + agy -i, polls Hyprland, and stores compositor PID (777888), NOT dead wrapper PID!
    started = start_agent(
        cfg,
        isolated_xdg,
        model="gemini-2.5-pro",
        effort="medium",
        window_poll_timeout=0.5,
        sleep_fn=lambda _s: None,
    )
    assert started["action"] == "started"
    assert started["pid"] == 777888
    assert started["window_address"] == "0xdeadbeef"
    assert started["escalation_enabled"] is True
    assert spawned_cmds
    assert "--model=gemini-2.5-pro" in spawned_cmds[0]
    assert "--effort=medium" in spawned_cmds[0]

    # 2. Open agent focuses existing Hyprland window instead of spawning a second one
    opened = open_agent(cfg, isolated_xdg)
    assert opened["action"] == "focused"
    assert opened["window_address"] == "0xdeadbeef"
    assert len(spawned_cmds) == 1
    assert any("focuswindow" in call for call in hypr_calls)

    # 3. Diagnose runs agy -p --mode=plan in state_dir, caps logs, redacts JSON-escaped secrets BEFORE json.dumps
    giant_logs = "x" * 40000 + ' pw=top_secret_"xyz"'
    diag = diagnose(cfg, isolated_xdg, reason="Server crashed", context={"server_logs": giant_logs})
    assert diag["conversation_id"] == "conv-123"
    assert 'top_secret_"xyz"' not in diag["summary"]
    assert "[REDACTED]" in diag["summary"]
    assert isolated_xdg.last_diagnosis_file.exists()

    assert len(agy_diag_calls) == 1
    diag_cmd, diag_kwargs = agy_diag_calls[0]
    assert "--mode=plan" in diag_cmd
    assert diag_kwargs.get("cwd") == str(isolated_xdg.state_dir)
    prompt_arg = diag_cmd[diag_cmd.index("-p") + 1]
    assert 'top_secret_\\"xyz\\"' not in prompt_arg
    assert 'top_secret_"xyz"' not in prompt_arg
    assert len(prompt_arg.encode("utf-8")) < 20000

    ag_status = get_agent_status(cfg, isolated_xdg)
    assert ag_status.active is True
    assert ag_status.conversation_id == "conv-123"
    assert ag_status.last_diagnosis_at is not None

    # 4. Stop agent disables escalation and closes window
    monkeypatch.setattr("foundryctl.agent.os.killpg", lambda pid, sig: None)
    monkeypatch.setattr("foundryctl.agent.is_pid_alive", lambda pid, expected_cmdline_substrings=None: False)
    stopped = stop_agent(cfg, isolated_xdg)
    assert stopped["stopped"] is True
    assert stopped["escalation_enabled"] is False
    assert any("closewindow" in call for call in hypr_calls)


def test_agent_xdg_fallback_wrapper_error_model_validation_and_pid_cmdline_check(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()

    # M5: xdg-terminal-exec fallback includes --app-id=org.omarchy.<title>
    monkeypatch.setattr(
        "foundryctl.agent.shutil.which",
        lambda name: "/usr/bin/xdg-terminal-exec" if name == "xdg-terminal-exec" else ("/usr/bin/agy" if name == "agy" else None),
    )
    cmd = _build_terminal_command("foundryctl-agent", ["/usr/bin/agy", "-i", "hi"])
    assert "--app-id=org.omarchy.foundryctl-agent" in cmd
    assert "--title=foundryctl-agent" in cmd

    # M9: leading '-' in --model is rejected
    with pytest.raises(AgentError, match="Invalid --model"):
        start_agent(cfg, isolated_xdg, model="--dangerously-skip-permissions")

    # M5: wrapper non-zero exit raises AgentError
    class FailingPopen:
        pid = 99999

        def __init__(self, cmd: list[str], **_kwargs: Any) -> None:
            pass

        def poll(self) -> int | None:
            return 127

    monkeypatch.setattr("foundryctl.agent.subprocess.Popen", FailingPopen)
    with pytest.raises(AgentError, match="exit code 127"):
        start_agent(cfg, isolated_xdg, window_poll_timeout=0.1, sleep_fn=lambda _s: None)

    # M5: is_pid_alive verifies /proc/<pid>/cmdline to avoid killing recycled unrelated PIDs
    my_pid = os.getpid()
    assert is_pid_alive(my_pid) is True
    assert is_pid_alive(my_pid, expected_cmdline_substrings=("definitely_not_this_process_xyz",)) is False


def test_watchdog_backoff_abort_on_desired_state_change_and_escalation(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()
    cfg.watchdog.max_restarts = 2
    cfg.watchdog.backoff_base_seconds = 1
    cfg.agent.escalation_enabled = False

    set_desired_state("running", isolated_xdg)

    sleeps: list[float] = []
    restarts: list[int] = []
    notifications: list[tuple[str, str]] = []
    diagnoses: list[str] = []

    crashed_server = ServerStatus(state="error", healthy=False, error="exit code 137")
    stopped_tunnel = TunnelStatus(enabled=True, mode="quick", state="stopped")

    monkeypatch.setattr("foundryctl.watchdog.get_server_status", lambda c, probe_health=True: crashed_server)
    monkeypatch.setattr("foundryctl.watchdog.get_tunnel_status", lambda c, secrets=None: stopped_tunnel)
    monkeypatch.setattr("foundryctl.status.get_server_status", lambda c, probe_health=True: crashed_server)
    monkeypatch.setattr("foundryctl.status.get_tunnel_status", lambda c, secrets=None: stopped_tunnel)
    monkeypatch.setattr("foundryctl.watchdog.restart_stack", lambda c, p, wait=True: (restarts.append(1), (crashed_server, stopped_tunnel))[1])
    monkeypatch.setattr(
        "foundryctl.watchdog.send_notification",
        lambda headline, desc, urgency="normal", open_agent=False: (notifications.append((headline, desc)), True)[1],
    )
    monkeypatch.setattr(
        "foundryctl.watchdog.agent_diagnose",
        lambda c, p, reason=None, context=None: (diagnoses.append(reason or ""), {"summary": "OOM kill"})[1],
    )
    monkeypatch.setattr("foundryctl.watchdog.get_container_logs", lambda name, tail=60, secrets=None: "oom")

    # B3: Simulate concurrent `foundryctl stop` occurring DURING backoff sleep slice -> must abort restart & preserve stopped!
    def stop_mid_backoff(step: float) -> None:
        sleeps.append(step)
        set_desired_state("stopped", isolated_xdg)

    t_abort = watchdog_tick(cfg, isolated_xdg, sleep_fn=stop_mid_backoff)
    assert t_abort["action"] == "aborted"
    assert restarts == []
    assert load_watchdog_state(isolated_xdg).desired_state == "stopped"

    # Re-enable desired_state="running" and test full exponential backoff -> exhaustion -> escalation
    sleeps.clear()
    set_desired_state("running", isolated_xdg)

    t1 = watchdog_tick(cfg, isolated_xdg, sleep_fn=sleeps.append)
    assert t1["action"] == "restarted"
    assert sum(sleeps) == pytest.approx(1.0)
    assert len(restarts) == 1

    sleeps.clear()
    t2 = watchdog_tick(cfg, isolated_xdg, sleep_fn=sleeps.append)
    assert t2["action"] == "restarted"
    assert sum(sleeps) == pytest.approx(2.0)
    assert len(restarts) == 2

    # Tick 3 -> max_restarts exhausted; escalation disabled -> notifies DM, does NOT call agy!
    t3 = watchdog_tick(cfg, isolated_xdg, sleep_fn=sleeps.append)
    assert t3["action"] == "exhausted"
    assert len(notifications) == 1
    assert diagnoses == []

    # Enable escalation and reset escalation flag
    cfg.agent.escalation_enabled = True
    wstate = load_watchdog_state(isolated_xdg)
    wstate.metadata["escalated"] = False
    save_watchdog_state(wstate, isolated_xdg)

    t4 = watchdog_tick(cfg, isolated_xdg, sleep_fn=sleeps.append)
    assert t4["action"] == "escalated"
    assert len(diagnoses) == 1
    assert len(notifications) == 3
    assert isolated_xdg.state_file.exists()


def test_watchdog_single_instance_lock_systemd_env_and_notification_sanitization(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = AppConfig()

    # M7: single-instance watchdog.lock prevents second run_watchdog_loop
    with file_lock(isolated_xdg.watchdog_instance_lock_file, blocking=False, reentrant=False):
        with pytest.raises(WatchdogError, match="already running"):
            run_watchdog_loop(cfg, isolated_xdg, max_iterations=1)

    # M7: systemd-run receives --setenv for XDG_* and PATH, and raises WatchdogError if unit doesn't report running
    sd_cmds: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.watchdog.shutil.which",
        lambda name: "/usr/bin/systemd-run" if name == "systemd-run" else None,
    )
    monkeypatch.setattr(
        "foundryctl.watchdog.subprocess.run",
        lambda cmd, **_kw: (sd_cmds.append(cmd), _fake_completed(returncode=0))[1],
    )
    monkeypatch.setattr("foundryctl.watchdog.time.sleep", lambda _s: None)
    with pytest.raises(WatchdogError, match="did not report running"):
        start_watchdog(cfg, isolated_xdg, prefer_systemd=True)

    assert len(sd_cmds) == 1
    assert any(arg.startswith("--setenv=XDG_CONFIG_HOME=") for arg in sd_cmds[0])
    assert any(arg.startswith("--setenv=XDG_STATE_HOME=") for arg in sd_cmds[0])
    assert any(arg.startswith("--setenv=PATH=") for arg in sd_cmds[0])

    # M7: detached subprocess immediate exit raises WatchdogError
    monkeypatch.setattr("foundryctl.watchdog.shutil.which", lambda name: None)

    class DeadPopen:
        pid = 55555

        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            pass

        def poll(self) -> int | None:
            return 1

    monkeypatch.setattr("foundryctl.watchdog.subprocess.Popen", DeadPopen)
    with pytest.raises(WatchdogError, match="exited immediately"):
        start_watchdog(cfg, isolated_xdg, prefer_systemd=False)

    # M8: notification markup neutralization
    raw = '<b>Alert</b> <a href="https://evil">click</a> <img src=x> & \x07\nbell'
    sanitized = sanitize_notification_text(raw)
    assert "<b>" not in sanitized
    assert "<a " not in sanitized
    assert "<img " not in sanitized
    assert "&lt;b&gt;Alert&lt;/b&gt;" in sanitized
    assert "&amp;" in sanitized
    assert "\x07" not in sanitized
    assert "\n" not in sanitized

    notif_cmds: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.watchdog.shutil.which",
        lambda name: "/usr/share/omarchy/bin/omarchy-notification-send" if name == "omarchy-notification-send" else None,
    )
    monkeypatch.setattr(
        "foundryctl.watchdog.subprocess.run",
        lambda cmd, **_kw: (notif_cmds.append(cmd), _fake_completed(returncode=0))[1],
    )
    assert send_notification("<b>Title</b>", '<a href="x">body</a> & <img src=1>') is True
    assert "&lt;b&gt;Title&lt;/b&gt;" in notif_cmds[0]
    assert '&lt;a href="x"&gt;body&lt;/a&gt; &amp; &lt;img src=1&gt;' in notif_cmds[0]
