"""Tests for FoundryVTT worlds, modules, systems, LevelDB safety, and zip-slip protection."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from foundryctl.backups import list_backups
from foundryctl.errors import DataError
from foundryctl.foundry_data import (
    _PinnedHTTPSConnection,
    _RejectHTTPHandler,
    _SafeHTTPSRedirectHandler,
    _download_bytes,
    _download_to_file,
    _validate_safe_hostname,
    create_world,
    install_package,
    list_modules,
    list_systems,
    list_worlds,
    remove_package,
    set_default_world,
    set_module_enabled,
    update_packages,
    validate_and_extract_zip,
)
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_worlds_list_and_set_default(isolated_xdg: FoundryPaths) -> None:
    w1 = isolated_xdg.data_dir / "Data" / "worlds" / "icewind"
    w1.mkdir(parents=True)
    (w1 / "world.json").write_text(
        json.dumps({"id": "icewind", "title": "Icewind Dale", "system": "dnd5e", "compatibility": {"verified": "12"}}),
        encoding="utf-8",
    )

    worlds = list_worlds(isolated_xdg)
    assert len(worlds) == 1
    assert worlds[0].id == "icewind"
    assert worlds[0].is_default is False

    res = set_default_world("icewind", isolated_xdg)
    assert res["world"] == "icewind"
    worlds_after = list_worlds(isolated_xdg)
    assert worlds_after[0].is_default is True

    with pytest.raises(DataError, match="not found"):
        set_default_world("nonexistent", isolated_xdg)


def test_module_and_system_install_remove_and_toggle(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_manifest = {
        "id": "dice-so-nice",
        "title": "Dice So Nice!",
        "version": "5.1.0",
        "download": "https://example.org/dice-so-nice.zip",
    }
    mod_zip = _make_zip_bytes({
        "dice-so-nice/module.json": json.dumps(mod_manifest).encode(),
        "dice-so-nice/scripts/main.js": b"console.log('roll');",
    })
    sys_manifest = {
        "id": "dnd5e",
        "title": "Dungeons & Dragons 5e",
        "version": "4.0.0",
        "download": "https://example.org/dnd5e.zip",
    }
    sys_zip = _make_zip_bytes({
        "system.json": json.dumps(sys_manifest).encode(),
        "dnd5e.mjs": b"export {};",
    })

    url_map = {
        "https://example.org/module.json": json.dumps(mod_manifest).encode(),
        "https://example.org/dice-so-nice.zip": mod_zip,
        "https://example.org/system.json": json.dumps(sys_manifest).encode(),
        "https://example.org/dnd5e.zip": sys_zip,
    }

    class FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    monkeypatch.setattr(
        "foundryctl.foundry_data._open_url",
        lambda req, timeout=30: FakeResp(url_map[req.full_url]),
    )

    installed_mod = install_package("https://example.org/module.json", "module", isolated_xdg)
    assert installed_mod["id"] == "dice-so-nice"
    assert (isolated_xdg.data_dir / "Data" / "modules" / "dice-so-nice" / "scripts" / "main.js").exists()

    installed_sys = install_package("https://example.org/system.json", "system", isolated_xdg)
    assert installed_sys["id"] == "dnd5e"
    assert len(list_systems(isolated_xdg)) == 1

    # Seed a v11+ LevelDB world and a clean world
    w_ldb = isolated_xdg.data_dir / "Data" / "worlds" / "v12world"
    (w_ldb / "data" / "settings").mkdir(parents=True)
    (w_ldb / "world.json").write_text(json.dumps({"id": "v12world", "title": "V12"}), encoding="utf-8")
    (w_ldb / "data" / "settings" / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")

    # Must NOT corrupt LevelDB; returns clear guidance
    res_ldb = set_module_enabled("dice-so-nice", True, world_id="v12world", paths=isolated_xdg)
    assert res_ldb["applied"] is False
    assert res_ldb["storage"] == "leveldb"
    assert res_ldb["requires_foundry_ui"] is True

    # Clean world uses safe override file
    w_clean = isolated_xdg.data_dir / "Data" / "worlds" / "cleanworld"
    w_clean.mkdir(parents=True)
    (w_clean / "world.json").write_text(json.dumps({"id": "cleanworld", "title": "Clean"}), encoding="utf-8")
    res_clean = set_module_enabled("dice-so-nice", True, world_id="cleanworld", paths=isolated_xdg)
    assert res_clean["applied"] is True
    mods = list_modules(world_id="cleanworld", paths=isolated_xdg)
    assert mods[0].enabled is True

    # Remove cleanly
    remove_package("dice-so-nice", "module", isolated_xdg)
    assert list_modules(paths=isolated_xdg) == []
    remove_package("dnd5e", "system", isolated_xdg)
    assert list_systems(isolated_xdg) == []


def test_install_rejects_non_https_and_zip_slip(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(DataError, match="https://"):
        install_package("http://insecure.example.org/module.json", "module", isolated_xdg)

    bad_manifest = {
        "id": "evil-mod",
        "title": "Evil",
        "version": "1.0",
        "download": "https://example.org/evil.zip",
    }
    evil_zip = _make_zip_bytes({"../../escaped.txt": b"boom"})
    url_map = {
        "https://example.org/evil-module.json": json.dumps(bad_manifest).encode(),
        "https://example.org/evil.zip": evil_zip,
    }

    class FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._buf = io.BytesIO(payload)

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    monkeypatch.setattr(
        "foundryctl.foundry_data._open_url",
        lambda req, timeout=30: FakeResp(url_map[req.full_url]),
    )

    with pytest.raises(DataError, match="zip-slip"):
        install_package("https://example.org/evil-module.json", "module", isolated_xdg)
    assert not (isolated_xdg.data_dir / "Data" / "escaped.txt").exists()


def test_redirect_downgrade_ssrf_world_id_validation_and_streamed_zip_bomb(
    isolated_xdg: FoundryPaths,
    tmp_path: Path,
) -> None:
    import urllib.request

    handler = _SafeHTTPSRedirectHandler()
    orig_req = urllib.request.Request("https://example.org/module.json")

    # M6: reject HTTPS -> HTTP downgrade redirect
    with pytest.raises(DataError, match="https://"):
        handler.redirect_request(orig_req, None, 302, "Found", {}, "http://example.org/module.json")

    # M6: reject SSRF redirects to loopback, private, link-local, or localhost
    for bad_url in (
        "https://127.0.0.1/secret",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/internal",
        "https://localhost/admin",
    ):
        with pytest.raises(DataError, match="disallowed"):
            handler.redirect_request(orig_req, None, 302, "Found", {}, bad_url)

    # M6: list_modules validates world_id against traversal
    with pytest.raises(DataError, match="Invalid world ID"):
        list_modules(world_id="../escape", paths=isolated_xdg)

    # M6: streamed zip extraction enforces actual decompressed byte limit even when header lies
    big_payload = b"A" * 100_000
    zip_path = tmp_path / "bomb.zip"
    zip_path.write_bytes(_make_zip_bytes({"payload.bin": big_payload}))

    # 1. Header check catches declared oversized archive
    with pytest.raises(DataError, match="exceeds"):
        validate_and_extract_zip(zip_path, tmp_path / "out", manifest_filename="module.json", max_uncompressed_bytes=4096)

    # 2. Simulate spoofed header (info.file_size=100 while decompressed stream emits 10 KiB)
    small_zip = tmp_path / "spoofed.zip"
    small_zip.write_bytes(_make_zip_bytes({"payload.bin": b"A" * 100}))
    orig_open = zipfile.ZipFile.open

    def spoofed_open(self: zipfile.ZipFile, name: Any, mode: str = "r", *_a: Any, **_kw: Any) -> Any:
        return io.BytesIO(b"A" * 10_000)

    zipfile.ZipFile.open = spoofed_open  # type: ignore[method-assign]
    try:
        with pytest.raises(DataError, match="actual decompressed size exceeds"):
            validate_and_extract_zip(
                small_zip,
                tmp_path / "out_spoofed",
                manifest_filename="module.json",
                max_uncompressed_bytes=4096,
            )
    finally:
        zipfile.ZipFile.open = orig_open  # type: ignore[method-assign]


def test_create_world_happy_path_options_and_rejections(isolated_xdg: FoundryPaths) -> None:
    # Install a dnd5e system manifest so create_world reads its version
    sys_dir = isolated_xdg.data_dir / "Data" / "systems" / "dnd5e"
    sys_dir.mkdir(parents=True)
    (sys_dir / "system.json").write_text(
        json.dumps({"id": "dnd5e", "title": "D&D 5e", "version": "4.2.1"}),
        encoding="utf-8",
    )

    # Seed running Foundry version in state.json to verify auto-detection
    isolated_xdg.state_file.write_text(
        json.dumps({"server": {"foundry_version": "13.342"}}),
        encoding="utf-8",
    )

    # Happy path with --set-default
    res = create_world(
        "curse-of-strahd",
        title="Curse of Strahd",
        system="dnd5e",
        description="Gothic horror in Barovia",
        set_default=True,
        paths=isolated_xdg,
    )
    assert res["ok"] is True
    assert res["default_set"] is True
    assert res["world"]["id"] == "curse-of-strahd"
    assert res["world"]["is_default"] is True

    world_dir = isolated_xdg.data_dir / "Data" / "worlds" / "curse-of-strahd"
    assert world_dir.is_dir()
    # Must NOT create fake LevelDB directories
    assert not (world_dir / "data").exists()

    manifest = json.loads((world_dir / "world.json").read_text(encoding="utf-8"))
    assert manifest == {
        "id": "curse-of-strahd",
        "title": "Curse of Strahd",
        "description": "Gothic horror in Barovia",
        "system": "dnd5e",
        "systemVersion": "4.2.1",
        "coreVersion": "13.342",
        "compatibility": {"minimum": "13", "verified": "13.342"},
        "version": "1.0.0",
    }

    # Duplicate world rejected
    with pytest.raises(DataError, match="already exists"):
        create_world("curse-of-strahd", title="Duplicate", system="dnd5e", paths=isolated_xdg)

    # Missing system rejected by default
    with pytest.raises(DataError, match="not installed"):
        create_world("pathfinder-game", title="PF2e", system="pf2e", paths=isolated_xdg)

    # --allow-missing-system + explicit core_version
    isolated_xdg.state_file.unlink()
    res_missing = create_world(
        "pf2e_campaign",
        title="Abomination Vaults",
        system="pf2e",
        allow_missing_system=True,
        paths=isolated_xdg,
    )
    assert res_missing["ok"] is True
    assert res_missing["default_set"] is False
    pf_manifest = json.loads(
        (isolated_xdg.data_dir / "Data" / "worlds" / "pf2e_campaign" / "world.json").read_text(encoding="utf-8")
    )
    assert pf_manifest["systemVersion"] == ""
    assert pf_manifest["coreVersion"] == "14"
    assert pf_manifest["compatibility"] == {"minimum": "14", "verified": "14"}

    # Unsafe / invalid world IDs, invalid --core-version, and empty title rejected
    for bad_id in ("../escape", "bad/slash", "-leading-dash", "UpperCase", "has.dot"):
        with pytest.raises(DataError, match="Invalid world ID"):
            create_world(bad_id, title="Bad", system="dnd5e", paths=isolated_xdg)
    with pytest.raises(DataError, match="non-empty"):
        create_world("valid-slug", title="   ", system="dnd5e", paths=isolated_xdg)
    with pytest.raises(DataError, match="Invalid --core-version"):
        create_world("bad-core", title="Bad Core", system="dnd5e", core_version="v14-alpha", paths=isolated_xdg)

    # Corrupt Config/options.json with set_default=True fails cleanly WITHOUT leaving stray world_dir
    opt_file = isolated_xdg.data_dir / "Config" / "options.json"
    opt_file.parent.mkdir(parents=True, exist_ok=True)
    opt_file.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(DataError, match="Failed to read"):
        create_world("aborted-world", title="Aborted", system="dnd5e", set_default=True, paths=isolated_xdg)
    assert not (isolated_xdg.data_dir / "Data" / "worlds" / "aborted-world").exists()

    # Dot-directories are ignored by list_worlds, list_modules, list_systems
    opt_file.write_text("{}", encoding="utf-8")
    for subdir, manifest_name in (("worlds", "world.json"), ("modules", "module.json"), ("systems", "system.json")):
        dot_dir = isolated_xdg.data_dir / "Data" / subdir / ".staging-hidden"
        dot_dir.mkdir(parents=True, exist_ok=True)
        (dot_dir / manifest_name).write_text(json.dumps({"id": "hidden", "title": "Hidden"}), encoding="utf-8")
    assert all(w.id != "hidden" for w in list_worlds(isolated_xdg))
    assert all(m.id != "hidden" for m in list_modules(paths=isolated_xdg))
    assert all(s.id != "hidden" for s in list_systems(isolated_xdg))


def test_update_packages_check_apply_backup_all_and_security(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed 3 modules:
    # 1. dice-so-nice (v5.0.0 -> remote v5.1.0, update available)
    # 2. tidy-ui (v1.2.0 -> remote v1.2.0, up to date)
    # 3. local-custom (v0.1.0, no manifest URL -> skipped under --all, DataError when targeted alone)
    # 4. hijacked-mod (v1.0.0 -> remote manifest returns wrong id "evil-other")
    mods_root = isolated_xdg.data_dir / "Data" / "modules"
    for mod_id, data in (
        (
            "dice-so-nice",
            {
                "id": "dice-so-nice",
                "title": "Dice So Nice",
                "version": "5.0.0",
                "manifest": "https://example.org/dice/module.json",
            },
        ),
        (
            "tidy-ui",
            {
                "id": "tidy-ui",
                "title": "Tidy UI",
                "version": "1.2.0",
                "manifest": "https://example.org/tidy/module.json",
            },
        ),
        (
            "local-custom",
            {"id": "local-custom", "title": "Local Custom", "version": "0.1.0"},
        ),
        (
            "hijacked-mod",
            {
                "id": "hijacked-mod",
                "title": "Hijacked",
                "version": "1.0.0",
                "manifest": "https://example.org/hijack/module.json",
            },
        ),
    ):
        d = mods_root / mod_id
        d.mkdir(parents=True)
        (d / "module.json").write_text(json.dumps(data), encoding="utf-8")

    # Seed 1 system: dnd5e v6.1.2 -> v6.1.3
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

    dice_new_manifest = {
        "id": "dice-so-nice",
        "title": "Dice So Nice",
        "version": "5.1.0",
        "manifest": "https://example.org/dice/module.json",
        "download": "https://example.org/dice/v5.1.0.zip",
    }
    tidy_same_manifest = {
        "id": "tidy-ui",
        "title": "Tidy UI",
        "version": "1.2.0",
        "manifest": "https://example.org/tidy/module.json",
        "download": "https://example.org/tidy/v1.2.0.zip",
    }
    hijack_manifest = {
        "id": "evil-other",
        "title": "Hijacked!",
        "version": "9.9.9",
        "download": "https://example.org/hijack/evil.zip",
    }
    dnd_new_manifest = {
        "id": "dnd5e",
        "title": "D&D 5e",
        "version": "6.1.3",
        "manifest": "https://example.org/dnd5e/system.json",
        "download": "https://example.org/dnd5e/v6.1.3.zip",
    }

    url_map = {
        "https://example.org/dice/module.json": json.dumps(dice_new_manifest).encode(),
        "https://example.org/dice/v5.1.0.zip": _make_zip_bytes(
            {"dice-so-nice/module.json": json.dumps(dice_new_manifest).encode(), "dice-so-nice/main.js": b"//5.1.0"}
        ),
        "https://example.org/tidy/module.json": json.dumps(tidy_same_manifest).encode(),
        "https://example.org/tidy/v1.2.0.zip": _make_zip_bytes(
            {"tidy-ui/module.json": json.dumps(tidy_same_manifest).encode()}
        ),
        "https://example.org/hijack/module.json": json.dumps(hijack_manifest).encode(),
        "https://example.org/dnd5e/system.json": json.dumps(dnd_new_manifest).encode(),
        "https://example.org/dnd5e/v6.1.3.zip": _make_zip_bytes(
            {"system.json": json.dumps(dnd_new_manifest).encode(), "dnd5e.mjs": b"//6.1.3"}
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

    cfg = AppConfig()

    # Argument validation: neither or both rejected
    with pytest.raises(DataError, match="Specify a package ID or pass --all"):
        update_packages("module", paths=isolated_xdg)
    with pytest.raises(DataError, match="not both"):
        update_packages("module", package_id="dice-so-nice", update_all=True, paths=isolated_xdg)

    # Single-package missing manifest URL raises DataError
    with pytest.raises(DataError, match="no manifest URL"):
        update_packages("module", package_id="local-custom", paths=isolated_xdg)

    # Single-package mismatched remote manifest ID raises DataError and never installs evil-other
    with pytest.raises(DataError, match="does not match installed ID"):
        update_packages("module", package_id="hijacked-mod", paths=isolated_xdg)
    assert not (mods_root / "evil-other").exists()

    # --all --check (dry-run): reports ok=False + error_count=1 due to hijacked-mod, without touching disk or creating backups
    chk = update_packages("module", update_all=True, check_only=True, cfg=cfg, paths=isolated_xdg)
    assert chk["ok"] is False
    assert chk["error_count"] == 1
    assert chk["check_only"] is True
    assert chk["backup_id"] is None
    assert chk["available_count"] == 1
    assert chk["updated_count"] == 0
    by_id = {r["id"]: r for r in chk["results"]}
    assert by_id["dice-so-nice"]["status"] == "update_available"
    assert by_id["tidy-ui"]["status"] == "up_to_date"
    assert by_id["local-custom"]["status"] == "skipped"
    assert by_id["local-custom"]["error"] == "no_manifest_url"
    assert by_id["hijacked-mod"]["status"] == "error"
    assert list_backups(isolated_xdg) == []
    # Disk untouched
    assert json.loads((mods_root / "dice-so-nice" / "module.json").read_text(encoding="utf-8"))["version"] == "5.0.0"

    # Apply --all updates: creates automatic pre-update backup, updates dice-so-nice to 5.1.0, reports ok=False + error_count=1
    upd = update_packages("module", update_all=True, check_only=False, cfg=cfg, paths=isolated_xdg)
    assert upd["ok"] is False
    assert upd["error_count"] == 1
    assert upd["backup_id"] is not None
    assert "pre-update" in upd["backup_id"]
    assert upd["updated_count"] == 1
    assert upd["available_count"] == 1
    assert len(list_backups(isolated_xdg)) == 1
    assert json.loads((mods_root / "dice-so-nice" / "module.json").read_text(encoding="utf-8"))["version"] == "5.1.0"
    assert not (mods_root / "evil-other").exists()

    # MAJOR 2: Prevent silent downgrade (installed 5.2.0 vs remote 5.1.0 -> stays up_to_date unless --force)
    (mods_root / "dice-so-nice" / "module.json").write_text(
        json.dumps(
            {
                "id": "dice-so-nice",
                "title": "Dice So Nice",
                "version": "5.2.0",
                "manifest": "https://example.org/dice/module.json",
            }
        ),
        encoding="utf-8",
    )
    downgrade_chk = update_packages("module", package_id="dice-so-nice", cfg=cfg, paths=isolated_xdg)
    assert downgrade_chk["ok"] is True
    assert downgrade_chk["error_count"] == 0
    assert downgrade_chk["available_count"] == 0
    assert downgrade_chk["updated_count"] == 0
    assert downgrade_chk["results"][0]["status"] == "up_to_date"
    assert json.loads((mods_root / "dice-so-nice" / "module.json").read_text(encoding="utf-8"))["version"] == "5.2.0"

    # With --force, downgrade/reinstall is allowed
    forced_dg = update_packages("module", package_id="dice-so-nice", force=True, no_backup=True, cfg=cfg, paths=isolated_xdg)
    assert forced_dg["ok"] is True
    assert forced_dg["updated_count"] == 1
    assert json.loads((mods_root / "dice-so-nice" / "module.json").read_text(encoding="utf-8"))["version"] == "5.1.0"

    # Running update again on tidy-ui without --force -> up_to_date, no new backup
    noop = update_packages("module", package_id="tidy-ui", cfg=cfg, paths=isolated_xdg)
    assert noop["ok"] is True
    assert noop["error_count"] == 0
    assert noop["updated_count"] == 0
    assert noop["backup_id"] is None
    assert noop["results"][0]["status"] == "up_to_date"

    # --force with --no-backup reinstalls tidy-ui without creating a backup
    forced = update_packages("module", package_id="tidy-ui", force=True, no_backup=True, cfg=cfg, paths=isolated_xdg)
    assert forced["ok"] is True
    assert forced["updated_count"] == 1
    assert forced["backup_id"] is None
    assert forced["results"][0]["status"] == "updated"

    # Systems update with --no-backup
    sys_upd = update_packages("system", package_id="dnd5e", no_backup=True, cfg=cfg, paths=isolated_xdg)
    assert sys_upd["ok"] is True
    assert sys_upd["error_count"] == 0
    assert sys_upd["kind"] == "system"
    assert sys_upd["updated_count"] == 1
    assert sys_upd["available_count"] == 1
    assert sys_upd["backup_id"] is None
    assert json.loads((sys_dir / "system.json").read_text(encoding="utf-8"))["version"] == "6.1.3"

    # Existing installed package preserved intact on corrupt zip, timeout, or mismatched extracted manifest ID
    url_map["https://example.org/dice/v5.1.0.zip"] = b"not-a-valid-zip"
    with pytest.raises(DataError, match="not a valid zip"):
        update_packages("module", package_id="dice-so-nice", force=True, no_backup=True, paths=isolated_xdg)
    assert (mods_root / "dice-so-nice" / "main.js").read_bytes() == b"//5.1.0"

    # Extracted zip containing a module.json with wrong ID must be rejected BEFORE swapping into final_dir
    url_map["https://example.org/dice/v5.1.0.zip"] = _make_zip_bytes(
        {"dice-so-nice/module.json": json.dumps({"id": "wrong-inner-id", "version": "5.1.0"}).encode()}
    )
    with pytest.raises(DataError, match="Extracted module archive manifest ID"):
        update_packages("module", package_id="dice-so-nice", force=True, no_backup=True, paths=isolated_xdg)
    assert (mods_root / "dice-so-nice" / "main.js").read_bytes() == b"//5.1.0"

    # Network TimeoutError is cleanly wrapped as DataError and preserves existing package
    def timeout_open(req: Any, timeout: int = 30) -> Any:
        if req.full_url.endswith(".zip"):
            raise TimeoutError("timed out mid-download")
        return FakeResp(url_map[req.full_url], req.full_url)

    monkeypatch.setattr("foundryctl.foundry_data._open_url", timeout_open)
    with pytest.raises(DataError, match="Failed downloading"):
        update_packages("module", package_id="dice-so-nice", force=True, no_backup=True, paths=isolated_xdg)
    assert (mods_root / "dice-so-nice" / "main.js").read_bytes() == b"//5.1.0"

    # Insecure http:// manifest URL is still rejected on update
    bad_mod = mods_root / "insecure-mod"
    bad_mod.mkdir(parents=True)
    (bad_mod / "module.json").write_text(
        json.dumps({"id": "insecure-mod", "version": "1.0.0", "manifest": "http://example.org/mod.json"}),
        encoding="utf-8",
    )
    with pytest.raises(DataError, match="https://"):
        update_packages("module", package_id="insecure-mod", paths=isolated_xdg)


def test_dns_ssrf_resolution_and_streaming_download_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    # 1. DNS rebinding SSRF protection: reject any hostname resolving to non-global/private/tunnelled IPs
    for bad_ip in (
        "127.0.0.1",
        "10.0.0.5",
        "100.64.0.1",
        "192.168.1.10",
        "192.0.2.1",
        "169.254.169.254",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "2002:7f00:0001::1",
        "2001:0000:4136:e378:8000:63bf:f5ff:fffe",
    ):
        family = socket.AF_INET6 if ":" in bad_ip else socket.AF_INET
        sockaddr = (bad_ip, 0, 0, 0) if ":" in bad_ip else (bad_ip, 0)
        monkeypatch.setattr(
            "foundryctl.foundry_data.socket.getaddrinfo",
            lambda _h, _p, type=0, _f=family, _sa=sockaddr: [(_f, socket.SOCK_STREAM, 6, "", _sa)],
        )
        with pytest.raises(DataError, match="disallowed non-public IP"):
            _validate_safe_hostname("rebind.attacker.example")

    # 1b. _PinnedHTTPSConnection connects to pinned IP while preserving TLS SNI server_hostname
    connect_calls: list[tuple[str, int]] = []
    wrap_calls: list[str] = []

    class FakeContext:
        def wrap_socket(self, sock: Any, server_hostname: str | None = None) -> Any:
            wrap_calls.append(str(server_hostname))
            return sock

    monkeypatch.setattr(
        "foundryctl.foundry_data.socket.create_connection",
        lambda addr, timeout=None, source_address=None: (connect_calls.append(addr), object())[1],
    )
    conn = _PinnedHTTPSConnection("example.org", 443, pinned_ip="93.184.216.34", context=FakeContext())  # type: ignore[arg-type]
    conn.connect()
    assert connect_calls == [("93.184.216.34", 443)]
    assert wrap_calls == ["example.org"]

    # 1c. _RejectHTTPHandler explicitly rejects plaintext http://
    import urllib.request

    with pytest.raises(DataError, match="Plaintext http://"):
        _RejectHTTPHandler().http_open(urllib.request.Request("http://example.org/file"))

    # Unresolvable host fails cleanly with DataError
    def fail_dns(*_args: Any, **_kwargs: Any) -> Any:
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr("foundryctl.foundry_data.socket.getaddrinfo", fail_dns)
    with pytest.raises(DataError, match="could not be resolved"):
        _validate_safe_hostname("does-not-exist.invalid")

    # Public IP passes cleanly
    monkeypatch.setattr(
        "foundryctl.foundry_data.socket.getaddrinfo",
        lambda _h, _p, type=0: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    _validate_safe_hostname("public.example.org")

    # 2. Streaming download enforces max_bytes mid-stream and deletes partial file on overflow
    class ChunkedResp:
        def __init__(self, payload: bytes, url: str) -> None:
            self._buf = io.BytesIO(payload)
            self._url = url

        def geturl(self) -> str:
            return self._url

        def __enter__(self) -> "ChunkedResp":
            return self

        def __exit__(self, *args: Any) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            return self._buf.read(n)

    monkeypatch.setattr(
        "foundryctl.foundry_data._open_url",
        lambda req, timeout=30: ChunkedResp(b"X" * 2048, req.full_url),
    )

    dest = tmp_path / "streamed.zip"
    written = _download_to_file("https://public.example.org/ok.zip", dest, max_bytes=4096, label="test archive")
    assert written == 2048
    assert dest.read_bytes() == b"X" * 2048

    dest_over = tmp_path / "overflow.zip"
    with pytest.raises(DataError, match="exceeds maximum allowed size"):
        _download_to_file("https://public.example.org/big.zip", dest_over, max_bytes=512, label="test archive")
    assert not dest_over.exists()

    # _download_bytes also enforces max_bytes via SpooledTemporaryFile
    assert _download_bytes("https://public.example.org/ok.json", max_bytes=4096, label="manifest") == b"X" * 2048
    with pytest.raises(DataError, match="exceeds maximum allowed size"):
        _download_bytes("https://public.example.org/big.json", max_bytes=512, label="manifest")
