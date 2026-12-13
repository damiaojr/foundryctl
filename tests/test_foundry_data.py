"""Tests for FoundryVTT worlds, modules, systems, LevelDB safety, and zip-slip protection."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from foundryctl.errors import DataError
from foundryctl.foundry_data import (
    _SafeHTTPSRedirectHandler,
    install_package,
    list_modules,
    list_systems,
    list_worlds,
    remove_package,
    set_default_world,
    set_module_enabled,
    validate_and_extract_zip,
)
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
