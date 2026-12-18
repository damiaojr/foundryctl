"""Phase 3 tests: compatibility gating, upgrade check/rollback, guards, session, UX polish, enriched agent."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import zipfile
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from foundryctl.backups import create_backup, list_backups
from foundryctl.cli import app, main
from foundryctl.cli.common import format_bytes
from foundryctl.config import load_config, save_config
from foundryctl.foundry_data import (
    check_manifest_compatibility,
    extract_manifest_compatibility,
    extract_manifest_relationships,
    update_packages,
)
from foundryctl.models import (
    AppConfig,
    DoctorCheck,
    DoctorReport,
    ServerStatus,
    SystemInfo,
    TunnelStatus,
    WatchdogStatus,
)
from foundryctl.paths import FoundryPaths
from foundryctl.secrets import get_secrets_status, set_secret
from foundryctl.skill import read_bundled_skill

runner = CliRunner()


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_cli_package_exports_app_and_main() -> None:
    assert app is not None
    assert callable(main)


def test_manifest_compatibility_and_update_gating(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Pure unit tests for compatibility & relationships extraction and comparison
    m_v13 = {
        "id": "mod-a",
        "compatibility": {"minimum": "13", "verified": "13.342", "maximum": "13"},
        "relationships": {
            "systems": [{"id": "dnd5e", "compatibility": {"minimum": "4.0.0", "maximum": "4"}}],
            "requires": [{"id": "lib-wrapper", "type": "module"}],
        },
    }
    assert extract_manifest_compatibility(m_v13) == {"minimum": "13", "verified": "13.342", "maximum": "13"}
    rels = extract_manifest_relationships(m_v13)
    assert rels["systems"][0]["id"] == "dnd5e"
    assert rels["requires"][0]["id"] == "lib-wrapper"

    # Core version checks (major/minor & maximum precision)
    assert check_manifest_compatibility(m_v13, core_version="13.342", installed_systems={"dnd5e": "4.2.1"}) == (
        True,
        None,
    )
    ok_low, reason_low = check_manifest_compatibility(m_v13, core_version="12.331")
    assert ok_low is False and ">= 13" in (reason_low or "")

    ok_high, reason_high = check_manifest_compatibility(m_v13, core_version="14.350")
    assert ok_high is False and "<= 13" in (reason_high or "")

    m_minor = {"compatibility": {"minimum": "13.340", "maximum": "13.345"}}
    assert check_manifest_compatibility(m_minor, core_version="13.342") == (True, None)
    assert check_manifest_compatibility(m_minor, core_version="13.330")[0] is False
    assert check_manifest_compatibility(m_minor, core_version="13.350")[0] is False

    # System relationship checks
    ok_nosys, reason_nosys = check_manifest_compatibility(m_v13, core_version="13.342", installed_systems={"pf2e": "6.0"})
    assert ok_nosys is False and "dnd5e" in (reason_nosys or "")

    ok_sysver, reason_sysver = check_manifest_compatibility(
        m_v13, core_version="13.342", installed_systems={"dnd5e": "3.3.1"}
    )
    assert ok_sysver is False and "dnd5e >= 4.0.0" in (reason_sysver or "")

    # 2. update_packages gating: skips incompatible unless force=True, emits server_running warning
    mods_root = isolated_xdg.data_dir / "Data" / "modules"
    for mod_id, ver, url in (
        ("compat-mod", "1.0.0", "https://example.org/compat/module.json"),
        ("future-mod", "1.0.0", "https://example.org/future/module.json"),
    ):
        d = mods_root / mod_id
        d.mkdir(parents=True)
        (d / "module.json").write_text(
            json.dumps({"id": mod_id, "title": mod_id, "version": ver, "manifest": url}),
            encoding="utf-8",
        )

    sys_dir = isolated_xdg.data_dir / "Data" / "systems" / "dnd5e"
    sys_dir.mkdir(parents=True)
    (sys_dir / "system.json").write_text(
        json.dumps({"id": "dnd5e", "title": "D&D 5e", "version": "4.2.0"}),
        encoding="utf-8",
    )

    compat_remote = {
        "id": "compat-mod",
        "title": "Compat Mod",
        "version": "1.1.0",
        "compatibility": {"minimum": "13", "verified": "13.342"},
        "download": "https://example.org/compat/1.1.0.zip",
    }
    future_remote = {
        "id": "future-mod",
        "title": "Future Mod",
        "version": "2.0.0",
        "compatibility": {"minimum": "14", "verified": "14.350"},
        "download": "https://example.org/future/2.0.0.zip",
    }
    url_map = {
        "https://example.org/compat/module.json": json.dumps(compat_remote).encode(),
        "https://example.org/compat/1.1.0.zip": _make_zip_bytes(
            {"compat-mod/module.json": json.dumps(compat_remote).encode()}
        ),
        "https://example.org/future/module.json": json.dumps(future_remote).encode(),
        "https://example.org/future/2.0.0.zip": _make_zip_bytes(
            {"future-mod/module.json": json.dumps(future_remote).encode()}
        ),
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

    # Direct update_packages check with core_version=13.342 and server_running=True
    res_chk = update_packages(
        "module",
        update_all=True,
        check_only=True,
        core_version="13.342",
        installed_systems=[SystemInfo(id="dnd5e", title="D&D 5e", version="4.2.0", path=str(sys_dir))],
        server_running=True,
        paths=isolated_xdg,
    )
    assert res_chk["ok"] is True
    assert res_chk["incompatible_count"] == 1
    assert any("currently running" in w for w in res_chk["warnings"])
    by_id = {r["id"]: r for r in res_chk["results"]}
    assert by_id["compat-mod"]["status"] == "update_available"
    assert by_id["compat-mod"]["compatibility"]["minimum"] == "13"
    assert by_id["future-mod"]["status"] == "incompatible"
    assert ">= 14" in (by_id["future-mod"]["error"] or "")

    # CLI modules update --all passes live core_version & server_running
    monkeypatch.setattr(
        "foundryctl.cli.packages.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(
            state="running", healthy=True, foundry_version="13.342", active_users=0
        ),
    )
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    r_cli = runner.invoke(app, ["modules", "update", "--all", "--no-backup", "--json"])
    assert r_cli.exit_code == 0, r_cli.output
    cli_data = json.loads(r_cli.output)
    cli_by_id = {r["id"]: r for r in cli_data["results"]}
    assert cli_by_id["compat-mod"]["status"] == "updated"
    assert cli_by_id["future-mod"]["status"] == "incompatible"
    assert cli_data["updated_count"] == 1
    assert any("currently running" in w for w in cli_data["warnings"])
    # future-mod stays at 1.0.0 on disk
    assert json.loads((mods_root / "future-mod" / "module.json").read_text(encoding="utf-8"))["version"] == "1.0.0"

    # --force overrides compatibility gating
    r_force = runner.invoke(app, ["modules", "update", "future-mod", "--force", "--no-backup", "--json"])
    assert r_force.exit_code == 0, r_force.output
    force_data = json.loads(r_force.output)
    assert force_data["updated_count"] == 1
    assert any("Forcing update" in w for w in force_data["warnings"])
    assert json.loads((mods_root / "future-mod" / "module.json").read_text(encoding="utf-8"))["version"] == "2.0.0"

    # Destructive confirm guardrail on modules remove & systems remove
    r_rm_fail = runner.invoke(app, ["modules", "remove", "future-mod", "--json"])
    assert r_rm_fail.exit_code != 0
    assert json.loads(r_rm_fail.output)["code"] == "confirmation_required"

    r_rm_ok = runner.invoke(app, ["modules", "remove", "future-mod", "--yes", "--json"])
    assert r_rm_ok.exit_code == 0
    assert json.loads(r_rm_ok.output)["removed"] is True

    r_sys_fail = runner.invoke(app, ["systems", "remove", "dnd5e", "--json"])
    assert r_sys_fail.exit_code != 0
    assert json.loads(r_sys_fail.output)["code"] == "confirmation_required"

    r_sys_ok = runner.invoke(app, ["systems", "remove", "dnd5e", "-y", "--json"])
    assert r_sys_ok.exit_code == 0


def test_upgrade_check_rollback_and_running_cold_backup(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    old_srv_digest = "docker.io/felddy/foundryvtt@sha256:" + ("a" * 64)
    old_tun_digest = "docker.io/cloudflare/cloudflared@sha256:" + ("b" * 64)
    new_srv_sha = "sha256:" + ("c" * 64)

    # 1. upgrade --check compares digests without pulling
    pull_called: list[bool] = []
    monkeypatch.setattr(
        "foundryctl.cli.server.pull_images",
        lambda cfg, include_tunnel=True: (pull_called.append(True), {"pulled": [cfg.server.image]})[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.check_image_updates",
        lambda cfg, include_tunnel=True: {
            "images": {
                "server": {
                    "image": cfg.server.image,
                    "local_digest": old_srv_digest,
                    "local_sha256": "sha256:" + ("a" * 64),
                    "remote_digest": new_srv_sha,
                    "update_available": True,
                }
            },
            "update_available": True,
        },
    )
    r_chk = runner.invoke(app, ["upgrade", "--check", "--json"])
    assert r_chk.exit_code == 0, r_chk.output
    chk_data = json.loads(r_chk.output)
    assert chk_data["check_only"] is True
    assert chk_data["update_available"] is True
    assert pull_called == []

    # 2. Seed a backup with image_digests and test --rollback
    (isolated_xdg.data_dir / "Data").mkdir(parents=True, exist_ok=True)
    (isolated_xdg.data_dir / "Data" / "test.txt").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(
        "foundryctl.backups.get_image_digests",
        lambda cfg: {"server": old_srv_digest, "tunnel": old_tun_digest},
    )
    meta, _ = create_backup(AppConfig(), isolated_xdg, label="pre-upgrade", prune=False)

    r_rb = runner.invoke(app, ["upgrade", "--rollback", meta.id, "--json"])
    assert r_rb.exit_code == 0, r_rb.output
    rb_data = json.loads(r_rb.output)
    assert rb_data["ok"] is True
    assert rb_data["updated_images"]["server"] == old_srv_digest
    assert rb_data["updated_images"]["tunnel"] == old_tun_digest
    assert any(f"foundryctl backup restore {meta.id}" in step for step in rb_data["instructions"])
    reloaded = load_config(isolated_xdg)
    assert reloaded.server.image == old_srv_digest
    assert reloaded.tunnel.image == old_tun_digest

    # 3. Running upgrade stops server BEFORE pre-upgrade backup (cold quiesce=False) & restarts after pull
    cfg = AppConfig(server={"image": "docker.io/felddy/foundryvtt:14"})
    save_config(cfg, isolated_xdg)

    events: list[str] = []
    monkeypatch.setattr(
        "foundryctl.cli.server.get_server_status",
        lambda c, probe_health=True: ServerStatus(
            state="running", healthy=True, foundry_version="13.342", active_users=0
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.common.get_server_status",
        lambda c, probe_health=True: ServerStatus(
            state="running", healthy=True, foundry_version="13.342", active_users=0
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.stop_stack",
        lambda c, p: (events.append("stop"), {"stopped": True})[1],
    )
    orig_create_backup = create_backup

    def spy_backup(*args: Any, **kwargs: Any) -> Any:
        events.append(f"backup:quiesce={kwargs.get('quiesce')}")
        return orig_create_backup(*args, **kwargs)

    monkeypatch.setattr("foundryctl.cli.server.create_backup", spy_backup)
    monkeypatch.setattr(
        "foundryctl.cli.server.pull_images",
        lambda c, include_tunnel=True: (events.append("pull"), {"pulled": [c.server.image]})[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.start_stack",
        lambda c, p, **kw: (events.append("start"), (ServerStatus(state="running"), TunnelStatus()))[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.wait_for_stack_ready",
        lambda c, p: (events.append("wait"), (ServerStatus(state="running", healthy=True), TunnelStatus()))[1],
    )

    # Major jump 13 -> 14 without --yes must fail cleanly in non-TTY
    r_jump_fail = runner.invoke(app, ["upgrade", "--json"])
    assert r_jump_fail.exit_code != 0
    assert json.loads(r_jump_fail.output)["code"] == "major_upgrade_confirmation_required"

    # With --yes, executes stop -> cold backup (quiesce=False) -> pull -> start -> wait
    r_upg = runner.invoke(app, ["upgrade", "--yes", "--json"])
    assert r_upg.exit_code == 0, r_upg.output
    upg_data = json.loads(r_upg.output)
    assert upg_data["ok"] is True
    assert upg_data["restarted"] is True
    assert any("Major FoundryVTT version jump" in w for w in upg_data["warnings"])
    assert events == ["stop", "backup:quiesce=False", "pull", "start", "wait"]


def test_active_users_guard_on_stop_restart_and_tty(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    users_box = {"count": 3}
    monkeypatch.setattr(
        "foundryctl.cli.common.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(
            state="running", healthy=True, active_users=users_box["count"]
        ),
    )
    stopped_calls: list[bool] = []
    restarted_calls: list[bool] = []
    monkeypatch.setattr("foundryctl.cli.server.stop_stack", lambda cfg, p: (stopped_calls.append(True), {})[1])
    monkeypatch.setattr(
        "foundryctl.cli.server.restart_stack",
        lambda cfg, p, **kw: (restarted_calls.append(True), (ServerStatus(), TunnelStatus()))[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.wait_for_stack_ready",
        lambda cfg, p: (ServerStatus(state="running", healthy=True), TunnelStatus()),
    )

    # 1. Non-TTY with 3 active users -> fails cleanly with active_users_connected
    r_stop_block = runner.invoke(app, ["stop", "--json"])
    assert r_stop_block.exit_code != 0
    assert json.loads(r_stop_block.output)["code"] == "active_users_connected"
    assert stopped_calls == []

    r_rst_block = runner.invoke(app, ["restart", "--json"])
    assert r_rst_block.exit_code != 0
    assert json.loads(r_rst_block.output)["code"] == "active_users_connected"
    assert restarted_calls == []

    # 2. With --yes -> succeeds
    r_stop_yes = runner.invoke(app, ["stop", "--yes", "--json"])
    assert r_stop_yes.exit_code == 0, r_stop_yes.output
    assert len(stopped_calls) == 1

    r_rst_yes = runner.invoke(app, ["restart", "-y", "--json"])
    assert r_rst_yes.exit_code == 0, r_rst_yes.output
    assert len(restarted_calls) == 1

    # 3. With active_users=0 -> proceeds immediately without --yes
    users_box["count"] = 0
    r_stop_zero = runner.invoke(app, ["stop", "--json"])
    assert r_stop_zero.exit_code == 0, r_stop_zero.output
    assert len(stopped_calls) == 2

    # 4. Interactive TTY confirmation prompt cancels on 'n' and proceeds on 'y'
    users_box["count"] = 2
    monkeypatch.setattr("foundryctl.cli.common.is_interactive_tty", lambda: True)
    r_tty_no = runner.invoke(app, ["stop"], input="n\n")
    assert r_tty_no.exit_code != 0
    assert len(stopped_calls) == 2

    r_tty_yes = runner.invoke(app, ["stop"], input="y\n")
    assert r_tty_yes.exit_code == 0, r_tty_yes.output
    assert len(stopped_calls) == 3


def test_session_start_and_end_workflows(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # Seed a world so --world works
    wdir = isolated_xdg.data_dir / "Data" / "worlds" / "strahd"
    wdir.mkdir(parents=True)
    (wdir / "world.json").write_text(json.dumps({"id": "strahd", "title": "Curse of Strahd"}), encoding="utf-8")

    # 1. Doctor preflight failure aborts session start
    monkeypatch.setattr(
        "foundryctl.cli.session.run_doctor",
        lambda cfg, paths: DoctorReport(
            ok=False,
            checked_at="2026-01-01T00:00:00Z",
            checks=[DoctorCheck(name="podman", status="error", message="podman missing")],
        ),
    )
    r_fail = runner.invoke(app, ["session", "start", "--json"])
    assert r_fail.exit_code != 0
    assert json.loads(r_fail.output)["code"] == "preflight_failed"

    # 2. Happy path session start with --world, --saga, clipboard, watchdog
    monkeypatch.setattr(
        "foundryctl.cli.session.run_doctor",
        lambda cfg, paths: DoctorReport(
            ok=True,
            checked_at="2026-01-01T00:00:00Z",
            checks=[DoctorCheck(name="podman", status="ok", message="ok")],
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.start_stack",
        lambda cfg, paths, **kw: (ServerStatus(state="running", healthy=True), TunnelStatus()),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.wait_for_stack_ready",
        lambda cfg, paths: (ServerStatus(state="running", healthy=True), TunnelStatus(state="connected")),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.start_watchdog",
        lambda cfg, paths: WatchdogStatus(running=True, pid=999, managed_by="pid"),
    )
    from foundryctl.models import StatusPayload

    monkeypatch.setattr(
        "foundryctl.cli.session.refresh_status",
        lambda cfg, paths, probe_health=True: StatusPayload(
            updated_at="2026-01-01T00:00:00Z",
            overall="running",
            server=ServerStatus(state="running", healthy=True, active_world="strahd"),
            tunnel=TunnelStatus(enabled=True, mode="quick", state="connected", public_url="https://barovia.trycloudflare.com"),
        ),
    )
    clip_calls: list[str] = []
    monkeypatch.setattr(
        "foundryctl.cli.session.copy_to_clipboard",
        lambda text, best_effort=True: (clip_calls.append(text), (True, None))[1],
    )
    saga_popen_cmds: list[list[str]] = []

    class FakeSagaProc:
        pid = 54321

        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            saga_popen_cmds.append(cmd)

    monkeypatch.setattr("foundryctl.cli.session.shutil.which", lambda name: "/usr/bin/saga" if name == "saga" else None)
    monkeypatch.setattr("foundryctl.cli.session.subprocess.Popen", FakeSagaProc)

    r_start = runner.invoke(app, ["session", "start", "--world", "strahd", "--saga", "strahd-camp", "--json"])
    assert r_start.exit_code == 0, r_start.output
    s_data = json.loads(r_start.output)
    assert s_data["ok"] is True
    assert s_data["world"] == "strahd"
    assert s_data["backup_id"] is not None and "pre-session" in s_data["backup_id"]
    assert s_data["invite_url"] == "https://barovia.trycloudflare.com"
    assert s_data["copied"] is True
    assert s_data["watchdog_started"] is True
    assert s_data["saga_launched"] is True
    assert s_data["saga_pid"] == 54321
    assert clip_calls == ["https://barovia.trycloudflare.com"]
    assert saga_popen_cmds == [["/usr/bin/saga", "open", "strahd-camp"]]

    # Missing saga warns gently instead of failing
    monkeypatch.setattr("foundryctl.cli.session.shutil.which", lambda name: None)
    r_nosaga = runner.invoke(
        app, ["session", "start", "--skip-backup", "--no-watchdog", "--no-copy", "--saga", "missing-camp", "--json"]
    )
    assert r_nosaga.exit_code == 0, r_nosaga.output
    ns_data = json.loads(r_nosaga.output)
    assert ns_data["saga_launched"] is False
    assert any("saga" in w.lower() for w in ns_data["warnings"])

    # 3. session end guards active_users, stops watchdog + stack, enriches label from `saga show <id> --json`
    users_state = {"users": 4}
    monkeypatch.setattr(
        "foundryctl.cli.common.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(state="running", healthy=True, active_users=users_state["users"]),
    )
    monkeypatch.setattr("foundryctl.cli.session.stop_watchdog", lambda cfg, paths: {"stopped": True})
    monkeypatch.setattr("foundryctl.cli.session.stop_stack", lambda cfg, paths: {"stopped": True})

    r_end_block = runner.invoke(app, ["session", "end", "--json"])
    assert r_end_block.exit_code != 0
    assert json.loads(r_end_block.output)["code"] == "active_users_connected"

    users_state["users"] = 0
    monkeypatch.setattr("foundryctl.cli.session.shutil.which", lambda name: "/usr/bin/saga" if name == "saga" else None)
    monkeypatch.setattr(
        "foundryctl.cli.session.subprocess.run",
        lambda cmd, **kw: subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"id": "strahd-camp", "activeSession": {"title": "Dinner at Ravenloft"}}),
            stderr="",
        ),
    )

    r_end = runner.invoke(app, ["session", "end", "--saga", "strahd-camp", "--json"])
    assert r_end.exit_code == 0, r_end.output
    end_data = json.loads(r_end.output)
    assert end_data["ok"] is True
    assert end_data["stopped"] is True
    assert end_data["watchdog_stopped"] is True
    assert end_data["backup_label"] == "post-session-dinner-at-ravenloft"
    assert "post-session-dinner-at-ravenloft" in end_data["backup_id"]


def test_format_bytes_empty_states_logs_follow_and_desktop_install(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. format_bytes
    assert format_bytes(0) == "0 B"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1536) == "1.5 KiB"
    assert format_bytes(2 * 1024 * 1024) == "2.0 MiB"
    assert format_bytes(3 * 1024 * 1024 * 1024) == "3.0 GiB"

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)

    # 2. Empty-state hints in human mode
    assert "foundryctl backup create" in runner.invoke(app, ["backup", "list"]).output
    assert "foundryctl worlds create" in runner.invoke(app, ["worlds", "list"]).output
    assert "foundryctl modules install" in runner.invoke(app, ["modules", "list"]).output
    assert "foundryctl systems install" in runner.invoke(app, ["systems", "list"]).output

    # Human backup create & list show IEC sizes while JSON keeps raw size_bytes
    (isolated_xdg.data_dir / "Data").mkdir(parents=True, exist_ok=True)
    (isolated_xdg.data_dir / "Data" / "big.bin").write_bytes(os.urandom(4096))
    r_bk = runner.invoke(app, ["backup", "create", "--label", "sized"])
    assert r_bk.exit_code == 0, r_bk.output
    assert "KiB" in r_bk.output or " B" in r_bk.output

    r_list_human = runner.invoke(app, ["backup", "list"])
    assert r_list_human.exit_code == 0
    assert "KiB" in r_list_human.output or " B" in r_list_human.output

    r_list_json = runner.invoke(app, ["backup", "list", "--json"])
    assert isinstance(json.loads(r_list_json.output)["backups"][0]["size_bytes"], int)

    # 3. logs --follow streams redacted lines and rejects --follow --json
    set_secret("FOUNDRY_PASSWORD", "super_secret_pw", isolated_xdg)
    r_bad_follow = runner.invoke(app, ["logs", "-f", "--json"])
    assert r_bad_follow.exit_code != 0
    assert json.loads(r_bad_follow.output)["code"] == "invalid_argument"

    class FakeLogPopen:
        def __init__(self, cmd: list[str], **_kw: Any) -> None:
            self.cmd = cmd
            self.stdout = io.StringIO("booting foundry\npassword=super_secret_pw\nready\n")
            self._rc: int | None = None

        def poll(self) -> int | None:
            return self._rc

        def wait(self, timeout: float | None = None) -> int:
            self._rc = 0
            return 0

        def terminate(self) -> None:
            self._rc = 0

        def kill(self) -> None:
            self._rc = -9

    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: "/usr/bin/podman" if name == "podman" else None)
    monkeypatch.setattr("foundryctl.podman.container_exists", lambda name: True)
    monkeypatch.setattr("foundryctl.podman.subprocess.Popen", FakeLogPopen)

    r_follow = runner.invoke(app, ["logs", "--service", "server", "-f", "--tail", "10"])
    assert r_follow.exit_code == 0, r_follow.output
    assert "booting foundry" in r_follow.output
    assert "[REDACTED]" in r_follow.output
    assert "super_secret_pw" not in r_follow.output

    # 4. init --install-desktop writes .desktop with resolved absolute executable + copies SVG
    monkeypatch.setattr(
        "foundryctl.skill.shutil.which",
        lambda name: "/opt/bin/foundryctl" if name == "foundryctl" else None,
    )
    r_init = runner.invoke(app, ["init", "--install-desktop", "--json"])
    assert r_init.exit_code == 0, r_init.output
    init_data = json.loads(r_init.output)
    assert init_data["desktop"]["installed"] is True
    assert isolated_xdg.desktop_entry_file.exists()
    assert isolated_xdg.desktop_icon_file.exists()

    desktop_text = isolated_xdg.desktop_entry_file.read_text(encoding="utf-8")
    assert "Exec=/opt/bin/foundryctl agent open --notify-on-error" in desktop_text
    assert "Actions=start;stop;open-local;status;" in desktop_text
    assert "Exec=/opt/bin/foundryctl start" in desktop_text
    assert "Exec=/opt/bin/foundryctl stop" in desktop_text
    assert "Exec=xdg-open http://127.0.0.1:30000" in desktop_text
    assert "Exec=/opt/bin/foundryctl status --notify" in desktop_text
    assert "Categories=Game;" in desktop_text
    assert "Categories=Game;Utility;" not in desktop_text
    assert "<svg" in isolated_xdg.desktop_icon_file.read_text(encoding="utf-8")


def test_interactive_setup_wizard(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "foundryctl.skill.shutil.which",
        lambda name: "/usr/local/bin/foundryctl" if name == "foundryctl" else None,
    )

    # Non-TTY and --json are rejected cleanly with ConfigError (exit 2)
    r_nontty = runner.invoke(app, ["setup"])
    assert r_nontty.exit_code == 2
    assert "interactive terminal" in r_nontty.output

    r_json_rej = runner.invoke(app, ["setup", "--json"])
    assert r_json_rej.exit_code == 2
    assert json.loads(r_json_rej.output)["code"] == "config_error"

    # Interactive TTY wizard saves secrets (0600), config, skill, and desktop entry
    monkeypatch.setattr("foundryctl.cli.setup.is_interactive_tty", lambda: True)
    # Prompts: username, password, admin_key, tunnel_mode, hostname, token, install_skill, install_desktop
    wizard_input = "dm_user\ndm_pass\nmy_admin_key\nnamed\nvtt.example.com\ncf_tok_123\ny\ny\n"
    r_setup = runner.invoke(app, ["setup"], input=wizard_input)
    assert r_setup.exit_code == 0, r_setup.output
    assert "Setup saved" in r_setup.output
    assert stat.S_IMODE(os.stat(isolated_xdg.secrets_file).st_mode) == 0o600
    sec = get_secrets_status(isolated_xdg)
    assert sec["configured"] is True
    assert sec["keys"]["FOUNDRY_USERNAME"] is True
    assert sec["keys"]["FOUNDRY_PASSWORD"] is True
    assert sec["keys"]["FOUNDRY_ADMIN_KEY"] is True
    assert sec["keys"]["CLOUDFLARE_TUNNEL_TOKEN"] is True
    cfg = load_config(isolated_xdg)
    assert cfg.tunnel.mode == "named"
    assert cfg.tunnel.hostname == "vtt.example.com"
    assert isolated_xdg.skill_install_file.exists()
    assert isolated_xdg.desktop_entry_file.exists()
    assert isolated_xdg.desktop_icon_file.exists()


def test_agent_enriched_diagnose_open_notify_and_skill_content(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    set_secret("FOUNDRY_ADMIN_KEY", "secret_admin_token_xyz", isolated_xdg)

    # Seed world (with secret embedded to confirm redaction), system, module, and 4 backups (expect last 3)
    wdir = isolated_xdg.data_dir / "Data" / "worlds" / "barovia"
    wdir.mkdir(parents=True)
    (wdir / "world.json").write_text(
        json.dumps({"id": "barovia", "title": "Barovia secret_admin_token_xyz", "system": "dnd5e"}),
        encoding="utf-8",
    )
    sdir = isolated_xdg.data_dir / "Data" / "systems" / "dnd5e"
    sdir.mkdir(parents=True)
    (sdir / "system.json").write_text(json.dumps({"id": "dnd5e", "title": "D&D 5e", "version": "4.2.1"}), encoding="utf-8")
    mdir = isolated_xdg.data_dir / "Data" / "modules" / "dice-so-nice"
    mdir.mkdir(parents=True)
    (mdir / "module.json").write_text(
        json.dumps({"id": "dice-so-nice", "title": "Dice", "version": "5.1.0"}),
        encoding="utf-8",
    )
    for i in range(4):
        create_backup(AppConfig(), isolated_xdg, label=f"bk-{i}", pin=(i == 3), prune=False)
    assert len(list_backups(isolated_xdg)) == 4

    captured_prompts: list[str] = []

    def fake_agy_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        captured_prompts.append(kw.get("input", ""))
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps({"summary": "Checked inventory and logs.", "conversation_id": "c-99"}),
            stderr="",
        )

    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: "/usr/bin/agy" if name == "agy" else None)
    monkeypatch.setattr("foundryctl.agent.subprocess.run", fake_agy_run)

    r_diag = runner.invoke(app, ["agent", "diagnose", "--reason", "check inv", "--json"])
    assert r_diag.exit_code == 0, r_diag.output
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "<untrusted_logs>" in prompt and "</untrusted_logs>" in prompt
    assert '"barovia"' in prompt
    assert '"dnd5e"' in prompt
    assert '"dice-so-nice"' in prompt
    assert "secret_admin_token_xyz" not in prompt
    assert "[REDACTED]" in prompt
    # Exactly 3 recent backups included in inventory
    assert prompt.count('"pinned"') == 3

    # agent open --notify-on-error sends notification on failure (omarchy-notification-send & notify-send fallback)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)
    notify_cmds: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.cli.common.shutil.which",
        lambda name: "/usr/bin/notify-send" if name == "notify-send" else None,
    )
    monkeypatch.setattr(
        "foundryctl.cli.common.subprocess.run",
        lambda cmd, **kw: (notify_cmds.append(cmd), subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr=""))[1],
    )
    r_open_fail = runner.invoke(app, ["agent", "open", "--notify-on-error", "--json"])
    assert r_open_fail.exit_code != 0
    assert json.loads(r_open_fail.output)["code"] == "agent_error"
    assert len(notify_cmds) == 1
    assert notify_cmds[0][0] == "/usr/bin/notify-send"
    assert "FoundryVTT Operator Error" in notify_cmds[0]

    # SKILL.md includes Phase 3 playbooks
    skill_md = read_bundled_skill()
    assert "foundryctl session start" in skill_md
    assert "foundryctl session end" in skill_md
    assert "--rollback" in skill_md
    assert "Named Cloudflare Tunnel" in skill_md


def test_phase3_review_fixes(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.backups import _sanitize_label
    from foundryctl.cli.common import copy_to_clipboard
    from foundryctl.cli.server import _build_pinned_image_ref
    from foundryctl.errors import BackupError, FoundryError, PodmanError
    from foundryctl.models import StatusPayload
    from foundryctl.podman import check_image_updates
    from foundryctl.skill import escape_xdg_exec_arg
    from foundryctl.watchdog import load_watchdog_state

    # 1. XDG Desktop Entry Exec= escaping
    assert escape_xdg_exec_arg("/opt/bin/foundryctl") == "/opt/bin/foundryctl"
    assert escape_xdg_exec_arg("/opt/100%/foundryctl") == "/opt/100%%/foundryctl"
    assert escape_xdg_exec_arg("/home/dm/my app/foundryctl") == '"/home/dm/my app/foundryctl"'
    assert (
        escape_xdg_exec_arg('/tmp/a$b"c`d\\e%f/foundryctl')
        == '"/tmp/a\\\\$b\\\\"c\\\\`d\\\\\\\\e%%f/foundryctl"'
    )
    for bad in ("/bad\npath", "/bad\rpath", "/bad\x00path"):
        with pytest.raises(FoundryError):
            escape_xdg_exec_arg(bad)

    # 2. _sanitize_label strips trailing hyphen after 40-char truncation
    long_lbl = ("a" * 39) + " bbbbb"
    sanitized = _sanitize_label(long_lbl)
    assert sanitized is not None
    assert len(sanitized) <= 40
    assert not sanitized.endswith("-")

    # 3. Unicode digits/superscripts never crash check_manifest_compatibility
    assert check_manifest_compatibility(
        {"compatibility": {"minimum": "13²", "maximum": "١٤"}},
        core_version="13.342",
    ) == (True, None)

    # 4. --saga rejects leading '-', whitespace, control chars, traversal
    for bad_saga in ("--help", "-x", "bad space", "bad\nctrl", "../escape"):
        r_bad_s = runner.invoke(app, ["session", "start", "--saga", bad_saga, "--json"])
        assert r_bad_s.exit_code != 0
        assert json.loads(r_bad_s.output)["code"] == "invalid_argument"
        r_bad_e = runner.invoke(app, ["session", "end", "--saga", bad_saga, "--json"])
        assert r_bad_e.exit_code != 0
        assert json.loads(r_bad_e.output)["code"] == "invalid_argument"

    # 5. session start reverts desired_state and aborts cleanly when server fails health check
    monkeypatch.setattr("foundryctl.podman.shutil.which", lambda name: None)
    monkeypatch.setattr("foundryctl.agent.shutil.which", lambda name: None)
    monkeypatch.setattr(
        "foundryctl.cli.session.run_doctor",
        lambda cfg, paths: DoctorReport(
            ok=True,
            checked_at="2026-01-01T00:00:00Z",
            checks=[DoctorCheck(name="podman", status="ok", message="ok")],
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.start_stack",
        lambda cfg, paths, **kw: (ServerStatus(state="starting"), TunnelStatus()),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.wait_for_stack_ready",
        lambda cfg, paths: (ServerStatus(state="error", healthy=False, error="crash"), TunnelStatus()),
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.refresh_status",
        lambda cfg, paths, probe_health=True: StatusPayload(
            updated_at="2026-01-01T00:00:00Z",
            overall="error",
            server=ServerStatus(state="error", healthy=False, error="crash"),
            tunnel=TunnelStatus(state="stopped"),
        ),
    )
    wd_called: list[bool] = []
    clip_called: list[bool] = []
    monkeypatch.setattr(
        "foundryctl.cli.session.start_watchdog",
        lambda cfg, paths: (wd_called.append(True), WatchdogStatus(running=True))[1],
    )
    monkeypatch.setattr(
        "foundryctl.cli.session.copy_to_clipboard",
        lambda text, best_effort=True: (clip_called.append(True), (True, None))[1],
    )
    r_sess_fail = runner.invoke(app, ["session", "start", "--skip-backup", "--json"])
    assert r_sess_fail.exit_code != 0
    assert json.loads(r_sess_fail.output)["code"] == "session_start_failed"
    assert wd_called == []
    assert clip_called == []
    assert load_watchdog_state(isolated_xdg).desired_state == "stopped"

    # 6. _build_pinned_image_ref normalizes uppercase hex and wraps invalid refs as BackupError
    upper_ref = "docker.io/felddy/foundryvtt@SHA256:" + ("A" * 64)
    assert _build_pinned_image_ref("docker.io/felddy/foundryvtt:release", upper_ref) == (
        "docker.io/felddy/foundryvtt@sha256:" + ("a" * 64)
    )
    with pytest.raises(BackupError):
        _build_pinned_image_ref("docker.io/felddy/foundryvtt:release", "bad repo@sha256:nothex")

    # 7. upgrade_cmd does not double-call start_stack if restart start_stack fails
    start_attempts: list[int] = []
    monkeypatch.setattr(
        "foundryctl.cli.server.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(state="running", healthy=True, active_users=0),
    )
    monkeypatch.setattr(
        "foundryctl.cli.common.get_server_status",
        lambda cfg, probe_health=True: ServerStatus(state="running", healthy=True, active_users=0),
    )
    monkeypatch.setattr("foundryctl.cli.server.stop_stack", lambda cfg, p: {"stopped": True})
    monkeypatch.setattr("foundryctl.cli.server.pull_images", lambda cfg, include_tunnel=True: {"pulled": [cfg.server.image]})

    def failing_start(*_a: Any, **_kw: Any) -> Any:
        start_attempts.append(1)
        raise PodmanError("boom on restart")

    monkeypatch.setattr("foundryctl.cli.server.start_stack", failing_start)
    r_upg_err = runner.invoke(app, ["upgrade", "--no-backup", "--yes", "--json"])
    assert r_upg_err.exit_code == 3
    assert len(start_attempts) == 1

    # 8. copy_to_clipboard respects WAYLAND_DISPLAY / DISPLAY gating
    clip_runs: list[list[str]] = []
    monkeypatch.setattr(
        "foundryctl.cli.common.shutil.which",
        lambda name: f"/usr/bin/{name}" if name in {"wl-copy", "xclip"} else None,
    )
    monkeypatch.setattr(
        "foundryctl.cli.common.subprocess.run",
        lambda cmd, **kw: (clip_runs.append(cmd), subprocess.CompletedProcess(args=cmd, returncode=0))[1],
    )
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    ok_x11, _ = copy_to_clipboard("https://vtt.example.com", best_effort=True)
    assert ok_x11 is True
    assert clip_runs[-1][0] == "/usr/bin/xclip"

    monkeypatch.delenv("DISPLAY", raising=False)
    ok_none, warn_none = copy_to_clipboard("https://vtt.example.com", best_effort=True)
    assert ok_none is False
    assert warn_none and "WAYLAND_DISPLAY" in warn_none

    # 9. status --notify sends concise desktop notification
    notifs: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "foundryctl.cli.server.refresh_status",
        lambda cfg, paths, probe_health=True, write_state=True: StatusPayload(
            updated_at="2026-01-01T00:00:00Z",
            overall="running",
            server=ServerStatus(state="running", healthy=True, active_world="strahd", active_users=2),
            tunnel=TunnelStatus(enabled=True, mode="quick", state="connected", public_url="https://barovia.trycloudflare.com"),
        ),
    )
    monkeypatch.setattr(
        "foundryctl.cli.server.send_desktop_notification",
        lambda head, desc, urgency="normal": (notifs.append((head, desc, urgency)), True)[1],
    )
    r_notif = runner.invoke(app, ["status", "--notify", "--json"])
    assert r_notif.exit_code == 0, r_notif.output
    assert len(notifs) == 1
    assert notifs[0][0] == "FoundryVTT: RUNNING"
    assert "strahd" in notifs[0][1] and "2" in notifs[0][1] and "https://barovia.trycloudflare.com" in notifs[0][1]

    # 10. check_image_updates maps host arch (aarch64 -> arm64) and matches ANY local RepoDigest
    arm_sha = "sha256:" + ("d" * 64)
    amd_sha = "sha256:" + ("e" * 64)
    idx_sha = "sha256:" + ("f" * 64)
    monkeypatch.setattr("foundryctl.podman.platform.machine", lambda: "aarch64")
    monkeypatch.setattr(
        "foundryctl.podman.shutil.which",
        lambda name: "/usr/bin/podman" if name == "podman" else None,
    )

    def fake_run_podman(args: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if args[:2] == ["image", "inspect"]:
            # Local image has two RepoDigests; second matches remote arm64 manifest digest
            payload = [{"RepoDigests": [f"docker.io/felddy/foundryvtt@{idx_sha}", f"docker.io/felddy/foundryvtt@{arm_sha}"]}]
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=json.dumps(payload), stderr="")
        if args[:2] == ["manifest", "inspect"]:
            manifest_list = {
                "manifests": [
                    {"digest": amd_sha, "platform": {"os": "linux", "architecture": "amd64"}},
                    {"digest": arm_sha, "platform": {"os": "linux", "architecture": "arm64"}},
                ]
            }
            return subprocess.CompletedProcess(args=args, returncode=0, stdout=json.dumps(manifest_list), stderr="")
        return subprocess.CompletedProcess(args=args, returncode=1, stdout="", stderr="")

    monkeypatch.setattr("foundryctl.podman._run_podman", fake_run_podman)
    chk = check_image_updates(AppConfig(tunnel={"mode": "none"}), include_tunnel=False)
    assert chk["images"]["server"]["remote_digest"] == arm_sha
    assert chk["images"]["server"]["update_available"] is False
    assert chk["update_available"] is False
