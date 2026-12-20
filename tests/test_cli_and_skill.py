"""End-to-end Typer CliRunner tests verifying --json schemas, exit codes, and skill install."""

from __future__ import annotations

import json
import os
import stat
from typing import Any

import pytest
from typer.testing import CliRunner

from foundryctl.cli import app
from foundryctl.models import StatusPayload
from foundryctl.paths import FoundryPaths

runner = CliRunner()


def test_cli_init_config_secrets_and_status_schema(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stub podman as absent/stopped so status runs cleanly without touching host podman
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # 1. init --json
    r_init = runner.invoke(app, ["init", "--json"])
    assert r_init.exit_code == 0, r_init.output
    init_data = json.loads(r_init.output)
    assert init_data["ok"] is True
    assert isolated_xdg.config_file.exists()

    # 2. config set / get / show / validate
    r_set = runner.invoke(app, ["config", "set", "server.port", "30123", "--json"])
    assert r_set.exit_code == 0, r_set.output
    assert json.loads(r_set.output)["value"] == 30123

    r_get = runner.invoke(app, ["--json", "config", "get", "server.port"])
    assert r_get.exit_code == 0
    assert json.loads(r_get.output) == {"key": "server.port", "value": 30123}

    r_val = runner.invoke(app, ["config", "validate", "--json"])
    assert r_val.exit_code == 0
    assert json.loads(r_val.output)["valid"] is True

    # 3. secrets set via --from-env & --stdin (never reveals value!)
    monkeypatch.setenv("FOUNDRY_USERNAME", "hero_dm")
    r_sec1 = runner.invoke(app, ["secrets", "set", "FOUNDRY_USERNAME", "--from-env", "--json"])
    assert r_sec1.exit_code == 0, r_sec1.output
    assert "hero_dm" not in r_sec1.output

    r_sec2 = runner.invoke(app, ["secrets", "set", "FOUNDRY_PASSWORD", "--stdin", "--json"], input="super_secret_pw\n")
    assert r_sec2.exit_code == 0, r_sec2.output
    assert "super_secret_pw" not in r_sec2.output
    assert stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode) == 0o600

    r_sec_st = runner.invoke(app, ["secrets", "status", "--json"])
    assert r_sec_st.exit_code == 0
    sec_payload = json.loads(r_sec_st.output)
    assert sec_payload["configured"] is True
    assert sec_payload["auth_mode"] == "credentials"
    assert "super_secret_pw" not in r_sec_st.output

    # 4. status --json MUST exit 0 even when server is stopped, and match canonical schema!
    r_status = runner.invoke(app, ["status", "--json"])
    assert r_status.exit_code == 0, r_status.output
    raw_status = json.loads(r_status.output)
    parsed = StatusPayload.model_validate(raw_status)
    assert parsed.schema_version == 1
    assert parsed.overall == "stopped"
    assert parsed.server.port == 30123
    assert parsed.credentials_configured is True

    # Verify exact top-level keys match plugin contract
    assert set(raw_status.keys()) == {
        "schema_version",
        "updated_at",
        "overall",
        "server",
        "tunnel",
        "watchdog",
        "agent",
        "backups",
        "credentials_configured",
    }

    # Verify --state-only fast path works cleanly and state.json is 0600
    assert stat.S_IMODE(os.stat(isolated_xdg.state_file).st_mode) == 0o600
    r_cached = runner.invoke(app, ["status", "--state-only", "--json"])
    assert r_cached.exit_code == 0
    assert json.loads(r_cached.output)["server"]["port"] == 30123


def test_cli_error_emits_structured_json_and_nonzero_exit(isolated_xdg: FoundryPaths) -> None:
    r_err = runner.invoke(app, ["config", "set", "server.port", "notanint", "--json"])
    assert r_err.exit_code != 0
    err_data = json.loads(r_err.output)
    assert err_data["ok"] is False
    assert err_data["code"] == "config_error"
    assert "error" in err_data


def test_cli_skill_install_path_and_print(isolated_xdg: FoundryPaths) -> None:
    r_path = runner.invoke(app, ["skill", "path", "--json"])
    assert r_path.exit_code == 0
    path_data = json.loads(r_path.output)
    assert path_data["installed"] is False
    assert path_data["path"].endswith(".gemini/config/skills/foundryctl/SKILL.md")

    r_install = runner.invoke(app, ["skill", "install", "--json"])
    assert r_install.exit_code == 0, r_install.output
    inst = json.loads(r_install.output)
    assert inst["installed"] is True
    assert isolated_xdg.skill_install_file.exists()
    content = isolated_xdg.skill_install_file.read_text(encoding="utf-8")
    assert "name: foundryctl" in content

    r_print = runner.invoke(app, ["skill", "print", "--json"])
    assert r_print.exit_code == 0
    assert "foundryctl status --json" in json.loads(r_print.output)["content"]


def test_cli_backup_worlds_and_version(isolated_xdg: FoundryPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    wdir = isolated_xdg.data_dir / "Data" / "worlds" / "phandelver"
    wdir.mkdir(parents=True)
    (wdir / "world.json").write_text(json.dumps({"id": "phandelver", "title": "Lost Mine"}), encoding="utf-8")

    r_wlist = runner.invoke(app, ["worlds", "list", "--json"])
    assert r_wlist.exit_code == 0
    assert json.loads(r_wlist.output)["count"] == 1

    r_wdef = runner.invoke(app, ["worlds", "set-default", "phandelver", "--json"])
    assert r_wdef.exit_code == 0
    assert json.loads(r_wdef.output)["world"] == "phandelver"

    r_bk = runner.invoke(
        app,
        ["backup", "create", "--label", "pre-game", "--pin", "--compression", "zstd", "--quiesce", "--json"],
    )
    assert r_bk.exit_code == 0, r_bk.output
    bk_payload = json.loads(r_bk.output)
    bk_id = bk_payload["backup"]["id"]
    assert bk_payload["backup"]["pinned"] is True
    assert bk_payload["backup"]["compression"] == "zstd"
    assert bk_payload["backup"]["filename"].endswith(".tar.zst")
    assert "warnings" in bk_payload

    r_bk_list = runner.invoke(app, ["backup", "list", "--json"])
    assert r_bk_list.exit_code == 0
    assert json.loads(r_bk_list.output)["count"] == 1

    # Phase 3: backup restore requires --yes in non-TTY
    r_bk_confirm = runner.invoke(app, ["backup", "restore", bk_id, "--no-stop-server", "--json"])
    assert r_bk_confirm.exit_code != 0
    assert json.loads(r_bk_confirm.output)["code"] == "confirmation_required"

    r_bk_res = runner.invoke(app, ["backup", "restore", bk_id, "--no-stop-server", "--yes", "--json"])
    assert r_bk_res.exit_code == 0, r_bk_res.output
    assert json.loads(r_bk_res.output)["restored_id"] == bk_id

    # B2: restore without sidecar fails by default and succeeds with --allow-unverified
    (isolated_xdg.backups_dir / f"{bk_id}.json").unlink()
    r_bk_fail = runner.invoke(app, ["backup", "restore", bk_id, "--no-stop-server", "--yes", "--json"])
    assert r_bk_fail.exit_code != 0
    assert json.loads(r_bk_fail.output)["code"] == "backup_error"

    r_bk_unver = runner.invoke(
        app, ["backup", "restore", f"{bk_id}.tar.zst", "--no-stop-server", "--allow-unverified", "--yes", "--json"]
    )
    assert r_bk_unver.exit_code == 0, r_bk_unver.output
    assert json.loads(r_bk_unver.output)["restored_id"] == bk_id

    r_ver = runner.invoke(app, ["version", "--json"])
    assert r_ver.exit_code == 0
    assert json.loads(r_ver.output)["foundryctl"] == "0.2.0"


def test_cli_doctor_url_copy_logs_watchdog_agent_and_upgrade(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr("foundryctl.podman.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.check_podman_unshare", lambda: (True, "Rootless Podman user namespace OK."))
    monkeypatch.setattr("foundryctl.podman.inspect_container", lambda name: None)
    monkeypatch.setattr("foundryctl.podman.container_exists", lambda name: False)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # doctor --json
    r_doc = runner.invoke(app, ["doctor", "--json"])
    assert r_doc.exit_code == 0, r_doc.output
    doc_data = json.loads(r_doc.output)
    assert doc_data["ok"] is True
    assert any(c["name"] == "podman" and c["status"] == "ok" for c in doc_data["checks"])
    assert any(c["name"] == "podman_unshare" and c["status"] == "ok" for c in doc_data["checks"])
    assert any(c["name"] == "disk_space" for c in doc_data["checks"])
    assert any(c["name"] == "tunnel_mode" and c["status"] == "ok" for c in doc_data["checks"])

    # M1: url --copy --json must pass stdout=DEVNULL, stderr=DEVNULL, start_new_session=True (never capture_output)
    wl_copy_calls: list[dict[str, Any]] = []
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.setattr("foundryctl.cli.common.shutil.which", lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None)
    monkeypatch.setattr(
        "foundryctl.cli.common.subprocess.run",
        lambda cmd, **kw: (wl_copy_calls.append({"cmd": cmd, **kw}), type("P", (), {"returncode": 0})())[1],
    )
    r_url = runner.invoke(app, ["url", "--copy", "--json"])
    assert r_url.exit_code == 0, r_url.output
    url_data = json.loads(r_url.output)
    assert url_data["copied"] is True
    assert url_data["url"] == "http://127.0.0.1:30000"
    assert len(wl_copy_calls) == 1
    assert wl_copy_calls[0]["input"] == b"http://127.0.0.1:30000"
    assert wl_copy_calls[0]["stdout"] == subprocess.DEVNULL
    assert wl_copy_calls[0]["stderr"] == subprocess.DEVNULL
    assert wl_copy_calls[0]["start_new_session"] is True
    assert "capture_output" not in wl_copy_calls[0]

    # logs --service server --json
    r_logs = runner.invoke(app, ["logs", "--service", "server", "--tail", "25", "--json"])
    assert r_logs.exit_code == 0
    assert json.loads(r_logs.output)["service"] == "server"

    # watchdog status --json & agent status --json
    r_wd = runner.invoke(app, ["watchdog", "status", "--json"])
    assert r_wd.exit_code == 0
    assert json.loads(r_wd.output)["running"] is False

    r_ag = runner.invoke(app, ["agent", "status", "--json"])
    assert r_ag.exit_code == 0
    assert json.loads(r_ag.output)["active"] is False

    # upgrade --json (mock pull_images)
    monkeypatch.setattr(
        "foundryctl.cli.server.pull_images",
        lambda cfg, include_tunnel=True: {"pulled": [cfg.server.image, cfg.tunnel.image]},
    )
    r_upg = runner.invoke(app, ["upgrade", "--json"])
    assert r_upg.exit_code == 0, r_upg.output
    upg_data = json.loads(r_upg.output)
    assert upg_data["ok"] is True
    assert upg_data["pre_upgrade_backup_id"] is not None
    assert len(upg_data["pulled"]) == 2


def test_cli_worlds_create_and_package_update(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import zipfile

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # Seed dnd5e system v6.1.2
    sys_dir = isolated_xdg.data_dir / "Data" / "systems" / "dnd5e"
    sys_dir.mkdir(parents=True)
    (sys_dir / "system.json").write_text(
        json.dumps(
            {
                "id": "dnd5e",
                "title": "D&D 5e",
                "version": "6.1.2",
                "manifest": "https://example.org/dnd5e/system.json",
            }
        ),
        encoding="utf-8",
    )

    # 1. worlds create --title ... --set-default --json
    r_create = runner.invoke(
        app,
        [
            "worlds",
            "create",
            "waterdeep-heist",
            "--title",
            "Waterdeep Dragon Heist",
            "--system",
            "dnd5e",
            "--description",
            "Urban caper",
            "--core-version",
            "14.350",
            "--set-default",
            "--json",
        ],
    )
    assert r_create.exit_code == 0, r_create.output
    created = json.loads(r_create.output)
    assert created["ok"] is True
    assert created["default_set"] is True
    assert created["world"]["id"] == "waterdeep-heist"

    # Duplicate world create fails with structured JSON
    r_dup = runner.invoke(
        app,
        ["worlds", "create", "waterdeep-heist", "--title", "Dup", "--json"],
    )
    assert r_dup.exit_code != 0
    assert json.loads(r_dup.output)["code"] == "data_error"

    # 2. systems update --check and apply via CLI
    new_manifest = {
        "id": "dnd5e",
        "title": "D&D 5e",
        "version": "6.1.3",
        "manifest": "https://example.org/dnd5e/system.json",
        "download": "https://example.org/dnd5e/v6.1.3.zip",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("system.json", json.dumps(new_manifest))
    url_map = {
        "https://example.org/dnd5e/system.json": json.dumps(new_manifest).encode(),
        "https://example.org/dnd5e/v6.1.3.zip": buf.getvalue(),
    }

    class FakeResp:
        def __init__(self, payload: bytes, url: str) -> None:
            self._buf = io.BytesIO(payload)
            self._url = url

        def geturl(self) -> str:
            return self._url

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    monkeypatch.setattr(
        "foundryctl.foundry_data._open_url",
        lambda req, timeout=30: FakeResp(url_map[req.full_url], req.full_url),
    )

    r_chk = runner.invoke(app, ["systems", "update", "--all", "--check", "--json"])
    assert r_chk.exit_code == 0, r_chk.output
    chk_data = json.loads(r_chk.output)
    assert chk_data["check_only"] is True
    assert chk_data["available_count"] == 1
    assert chk_data["results"][0]["status"] == "update_available"

    r_upd = runner.invoke(app, ["systems", "update", "dnd5e", "--json"])
    assert r_upd.exit_code == 0, r_upd.output
    upd_data = json.loads(r_upd.output)
    assert upd_data["ok"] is True
    assert upd_data["updated_count"] == 1
    assert upd_data["backup_id"] is not None
    assert upd_data["results"][0]["status"] == "updated"

    # modules update with neither id nor --all returns clean error JSON
    r_bad = runner.invoke(app, ["modules", "update", "--json"])
    assert r_bad.exit_code != 0
    assert json.loads(r_bad.output)["code"] == "data_error"

    # MAJOR 1: modules update --all with partial failure exits non-zero (DataError.exit_code=6) with structured JSON payload
    bad_mod_dir = isolated_xdg.data_dir / "Data" / "modules" / "broken-mod"
    bad_mod_dir.mkdir(parents=True)
    (bad_mod_dir / "module.json").write_text(
        json.dumps({"id": "broken-mod", "version": "1.0.0", "manifest": "http://insecure.example.org/module.json"}),
        encoding="utf-8",
    )
    r_partial = runner.invoke(app, ["modules", "update", "--all", "--check", "--json"])
    assert r_partial.exit_code == 6
    partial_data = json.loads(r_partial.output)
    assert partial_data["ok"] is False
    assert partial_data["error_count"] == 1
    assert partial_data["results"][0]["status"] == "error"


def test_cli_start_restart_allow_unprotected_and_lock_released_before_wait(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.models import ServerStatus, TunnelStatus
    from foundryctl.paths import file_lock

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    calls: list[tuple[str, bool, bool]] = []
    lock_free_during_wait: list[bool] = []

    def fake_start(cfg: Any, paths: Any, *, wait: bool = True, allow_unprotected: bool = False) -> Any:
        calls.append(("start", wait, allow_unprotected))
        return ServerStatus(state="starting"), TunnelStatus(state="starting")

    def fake_restart(cfg: Any, paths: Any, *, wait: bool = True, allow_unprotected: bool = False) -> Any:
        calls.append(("restart", wait, allow_unprotected))
        return ServerStatus(state="starting"), TunnelStatus(state="starting")

    def fake_wait(cfg: Any, paths: Any) -> Any:
        try:
            with file_lock(isolated_xdg.stack_lock_file, blocking=False, reentrant=False):
                lock_free_during_wait.append(True)
        except BlockingIOError:
            lock_free_during_wait.append(False)
        return ServerStatus(state="running", healthy=True), TunnelStatus(state="connected")

    monkeypatch.setattr("foundryctl.cli.server.start_stack", fake_start)
    monkeypatch.setattr("foundryctl.cli.server.restart_stack", fake_restart)
    monkeypatch.setattr("foundryctl.cli.server.wait_for_stack_ready", fake_wait)

    r_start = runner.invoke(app, ["start", "--allow-unprotected", "--json"])
    assert r_start.exit_code == 0, r_start.output
    r_restart = runner.invoke(app, ["restart", "--allow-unprotected", "--json"])
    assert r_restart.exit_code == 0, r_restart.output

    assert calls == [("start", False, True), ("restart", False, True)]
    assert lock_free_during_wait == [True, True]

    # Phase 2: foundryctl tunnel restart --json (and probes health=True on refresh_status)
    tun_restart_calls: list[bool] = []
    probe_health_flags: list[bool] = []
    orig_refresh = __import__("foundryctl.cli.server", fromlist=["refresh_status"]).refresh_status

    def fake_restart_tunnel(cfg: Any, paths: Any, secrets: Any = None, wait: bool = True) -> TunnelStatus:
        tun_restart_calls.append(wait)
        return TunnelStatus(
            enabled=True,
            mode="quick",
            state="connected",
            public_url="https://fresh-griffin-7.trycloudflare.com",
        )

    def spy_refresh(cfg: Any, paths: Any, *, probe_health: bool = True, write_state: bool = True) -> Any:
        probe_health_flags.append(probe_health)
        return orig_refresh(cfg, paths, probe_health=probe_health, write_state=write_state)

    monkeypatch.setattr("foundryctl.cli.server.restart_tunnel", fake_restart_tunnel)
    monkeypatch.setattr("foundryctl.cli.server.refresh_status", spy_refresh)
    r_tun = runner.invoke(app, ["tunnel", "restart", "--json"])
    assert r_tun.exit_code == 0, r_tun.output
    tun_data = json.loads(r_tun.output)
    assert tun_data["ok"] is True
    assert tun_data["tunnel"]["state"] == "connected"
    assert tun_data["tunnel"]["public_url"] == "https://fresh-griffin-7.trycloudflare.com"
    assert tun_restart_calls == [True]
    assert probe_health_flags == [True]
