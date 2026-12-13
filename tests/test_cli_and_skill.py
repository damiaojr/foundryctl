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

    # Verify --state-only fast path works cleanly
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

    r_bk = runner.invoke(app, ["backup", "create", "--label", "pre-game", "--json"])
    assert r_bk.exit_code == 0, r_bk.output
    bk_id = json.loads(r_bk.output)["backup"]["id"]

    r_bk_list = runner.invoke(app, ["backup", "list", "--json"])
    assert r_bk_list.exit_code == 0
    assert json.loads(r_bk_list.output)["count"] == 1

    r_bk_res = runner.invoke(app, ["backup", "restore", bk_id, "--no-stop-server", "--json"])
    assert r_bk_res.exit_code == 0, r_bk_res.output
    assert json.loads(r_bk_res.output)["restored_id"] == bk_id

    # B2: restore without sidecar fails by default and succeeds with --allow-unverified
    (isolated_xdg.backups_dir / f"{bk_id}.json").unlink()
    r_bk_fail = runner.invoke(app, ["backup", "restore", bk_id, "--no-stop-server", "--json"])
    assert r_bk_fail.exit_code != 0
    assert json.loads(r_bk_fail.output)["code"] == "backup_error"

    r_bk_unver = runner.invoke(
        app, ["backup", "restore", f"{bk_id}.tar.gz", "--no-stop-server", "--allow-unverified", "--json"]
    )
    assert r_bk_unver.exit_code == 0, r_bk_unver.output
    assert json.loads(r_bk_unver.output)["restored_id"] == bk_id

    r_ver = runner.invoke(app, ["version", "--json"])
    assert r_ver.exit_code == 0
    assert json.loads(r_ver.output)["foundryctl"] == "0.1.0"


def test_cli_doctor_url_copy_logs_watchdog_agent_and_upgrade(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr("foundryctl.podman.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.status.get_podman_version", lambda: "podman version 5.3.0")
    monkeypatch.setattr("foundryctl.podman.inspect_container", lambda name: None)
    monkeypatch.setattr("foundryctl.podman.container_exists", lambda name: False)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # doctor --json
    r_doc = runner.invoke(app, ["doctor", "--json"])
    assert r_doc.exit_code == 0, r_doc.output
    doc_data = json.loads(r_doc.output)
    assert doc_data["ok"] is True
    assert any(c["name"] == "podman" and c["status"] == "ok" for c in doc_data["checks"])

    # M1: url --copy --json must pass stdout=DEVNULL, stderr=DEVNULL, start_new_session=True (never capture_output)
    wl_copy_calls: list[dict[str, Any]] = []
    monkeypatch.setattr("foundryctl.cli.shutil.which", lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None)
    monkeypatch.setattr(
        "foundryctl.cli.subprocess.run",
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
        "foundryctl.cli.pull_images",
        lambda cfg, include_tunnel=True: {"pulled": [cfg.server.image, cfg.tunnel.image]},
    )
    r_upg = runner.invoke(app, ["upgrade", "--json"])
    assert r_upg.exit_code == 0, r_upg.output
    upg_data = json.loads(r_upg.output)
    assert upg_data["ok"] is True
    assert upg_data["pre_upgrade_backup_id"] is not None
    assert len(upg_data["pulled"]) == 2
