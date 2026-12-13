"""Tests for backups creation, SHA-256 verification, retention pruning, and malicious tar rejection."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from foundryctl.backups import create_backup, list_backups, restore_backup
from foundryctl.errors import BackupError
from foundryctl.models import AppConfig
from foundryctl.paths import FoundryPaths


def _seed_foundry_data(paths: FoundryPaths, world_title: str = "Barovia") -> None:
    world_dir = paths.data_dir / "Data" / "worlds" / "barovia"
    world_dir.mkdir(parents=True, exist_ok=True)
    (world_dir / "world.json").write_text(json.dumps({"id": "barovia", "title": world_title}), encoding="utf-8")
    cfg_dir = paths.data_dir / "Config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "options.json").write_text(json.dumps({"world": "barovia", "version": "12.331"}), encoding="utf-8")
    # Also create excluded container_cache file that must NOT be backed up
    cache_in_data = paths.data_dir / "container_cache"
    cache_in_data.mkdir(parents=True, exist_ok=True)
    (cache_in_data / "FoundryVTT-huge.zip").write_bytes(b"excluded")


def test_backup_create_list_prune_and_restore(isolated_xdg: FoundryPaths) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Original Barovia")
    cfg = AppConfig()
    cfg.backup.retain = 2

    meta1, pruned1 = create_backup(cfg, isolated_xdg, label="session-1")
    assert pruned1 == []
    assert meta1.foundry_version == "12.331"
    assert (isolated_xdg.backups_dir / meta1.filename).exists()

    # Verify excluded container_cache was omitted from archive
    with tarfile.open(isolated_xdg.backups_dir / meta1.filename, "r:gz") as tar:
        names = tar.getnames()
        assert not any("container_cache" in n for n in names)
        assert any("world.json" in n for n in names)

    # Create two more backups so retention=2 prunes the oldest
    meta2, _ = create_backup(cfg, isolated_xdg, label="session-2")
    meta3, pruned3 = create_backup(cfg, isolated_xdg, label="session-3")
    assert len(pruned3) == 1
    remaining = list_backups(isolated_xdg)
    assert len(remaining) == 2
    assert {m.id for m in remaining} == {meta2.id, meta3.id}

    # Mutate world data, then restore meta2 and verify pre-restore safety backup + data restoration
    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "barovia" / "world.json"
    world_json.write_text(json.dumps({"id": "barovia", "title": "Corrupted"}), encoding="utf-8")

    res = restore_backup(meta2.id, cfg, isolated_xdg, no_pre_backup=False)
    assert res["restored_id"] == meta2.id
    assert res["pre_restore_backup_id"] is not None
    restored_title = json.loads(world_json.read_text(encoding="utf-8"))["title"]
    assert restored_title == "Original Barovia"


def test_restore_rejects_sha256_mismatch(isolated_xdg: FoundryPaths) -> None:
    _seed_foundry_data(isolated_xdg)
    meta, _ = create_backup(AppConfig(), isolated_xdg, label="tamper-test")
    # Tamper with archive bytes
    archive = isolated_xdg.backups_dir / meta.filename
    archive.write_bytes(archive.read_bytes() + b"tampered")

    with pytest.raises(BackupError, match="SHA-256 mismatch"):
        restore_backup(meta.id, AppConfig(), isolated_xdg, no_pre_backup=True)


def _write_malicious_backup(paths: FoundryPaths, backup_id: str, members: list[tuple[tarfile.TarInfo, bytes | None]]) -> None:
    archive = paths.backups_dir / f"{backup_id}.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for info, payload in members:
            if payload is not None:
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
            else:
                tar.addfile(info)
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    meta = {
        "id": backup_id,
        "created_at": "2026-12-13T21:00:00Z",
        "label": "evil",
        "filename": f"{backup_id}.tar.gz",
        "size_bytes": archive.stat().st_size,
        "sha256": sha,
        "foundry_version": None,
    }
    (paths.backups_dir / f"{backup_id}.json").write_text(json.dumps(meta), encoding="utf-8")


def test_restore_rejects_tar_traversal_and_symlink_escapes(isolated_xdg: FoundryPaths) -> None:
    # 1. Path traversal `../escape.txt`
    ti_trav = tarfile.TarInfo(name="../escape.txt")
    _write_malicious_backup(isolated_xdg, "evil-traversal", [(ti_trav, b"pwned")])
    with pytest.raises(BackupError, match="traversal"):
        restore_backup("evil-traversal", AppConfig(), isolated_xdg, no_pre_backup=True)
    assert not (isolated_xdg.data_dir.parent / "escape.txt").exists()

    # 2. Absolute path `/tmp/evil.txt`
    ti_abs = tarfile.TarInfo(name="/tmp/evil.txt")
    _write_malicious_backup(isolated_xdg, "evil-abs", [(ti_abs, b"pwned")])
    with pytest.raises(BackupError, match="absolute path"):
        restore_backup("evil-abs", AppConfig(), isolated_xdg, no_pre_backup=True)

    # 3. Symlink (even relative / chained symlink tar-slip!) rejected
    ti_sym = tarfile.TarInfo(name="Data/escape-link")
    ti_sym.type = tarfile.SYMTYPE
    ti_sym.linkname = "../../../../etc/passwd"
    _write_malicious_backup(isolated_xdg, "evil-symlink", [(ti_sym, None)])
    with pytest.raises(BackupError, match="Symlink"):
        restore_backup("evil-symlink", AppConfig(), isolated_xdg, no_pre_backup=True)

    # 3b. Chained symlink tar-slip: in-tree symlink + file through symlink
    ti_chain_link = tarfile.TarInfo(name="Data/sub")
    ti_chain_link.type = tarfile.SYMTYPE
    ti_chain_link.linkname = "."
    ti_chain_file = tarfile.TarInfo(name="Data/sub/pwn.txt")
    _write_malicious_backup(isolated_xdg, "evil-chained-symlink", [(ti_chain_link, None), (ti_chain_file, b"x")])
    with pytest.raises(BackupError, match="Symlink"):
        restore_backup("evil-chained-symlink", AppConfig(), isolated_xdg, no_pre_backup=True)

    # 4. Hardlink rejected
    ti_lnk = tarfile.TarInfo(name="Data/hardlink")
    ti_lnk.type = tarfile.LNKTYPE
    ti_lnk.linkname = "../outside.txt"
    _write_malicious_backup(isolated_xdg, "evil-hardlink", [(ti_lnk, None)])
    with pytest.raises(BackupError, match="Hardlink"):
        restore_backup("evil-hardlink", AppConfig(), isolated_xdg, no_pre_backup=True)


def test_backup_metadata_traversal_sidecar_enforcement_and_normalized_id(isolated_xdg: FoundryPaths) -> None:
    _seed_foundry_data(isolated_xdg)
    meta, _ = create_backup(AppConfig(), isolated_xdg, label="legit")

    # B2: passing `<id>.tar.gz` returns normalized `<id>` as restored_id
    res_ext = restore_backup(f"{meta.id}.tar.gz", AppConfig(), isolated_xdg, no_pre_backup=True)
    assert res_ext["restored_id"] == meta.id
    assert res_ext["verified"] is True

    # B2: metadata filename path traversal is rejected by restore_backup and excluded by list_backups
    outside = isolated_xdg.data_root / "outside.tar.gz"
    outside.write_bytes((isolated_xdg.backups_dir / meta.filename).read_bytes())
    evil_meta = {
        "id": "evil-meta",
        "created_at": "2026-12-13T21:00:00Z",
        "label": "evil",
        "filename": "../outside.tar.gz",
        "size_bytes": outside.stat().st_size,
        "sha256": hashlib.sha256(outside.read_bytes()).hexdigest(),
        "foundry_version": None,
    }
    (isolated_xdg.backups_dir / "evil-meta.json").write_text(json.dumps(evil_meta), encoding="utf-8")
    assert all(b.id != "evil-meta" for b in list_backups(isolated_xdg))
    with pytest.raises(BackupError, match="Unsafe backup filename"):
        restore_backup("evil-meta", AppConfig(), isolated_xdg, no_pre_backup=True)

    # B2: missing .json sidecar is rejected unless allow_unverified=True
    (isolated_xdg.backups_dir / f"{meta.id}.json").unlink()
    with pytest.raises(BackupError, match="missing its .json"):
        restore_backup(meta.id, AppConfig(), isolated_xdg, no_pre_backup=True)

    res_unverified = restore_backup(
        f"{meta.id}.tar.gz",
        AppConfig(),
        isolated_xdg,
        no_pre_backup=True,
        allow_unverified=True,
    )
    assert res_unverified["restored_id"] == meta.id
    assert res_unverified["verified"] is False
