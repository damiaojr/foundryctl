"""Tests for backups creation, SHA-256 verification, retention pruning, and malicious tar rejection."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path
from typing import Any

import pytest

from foundryctl.backups import create_backup, list_backups, prune_backups, restore_backup, validate_tar_members
from foundryctl.errors import BackupError
from foundryctl.models import AppConfig, BackupRecord, ServerStatus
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


def test_backup_zstd_pinning_protected_labels_symlinks_and_image_digests(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Zstd Barovia")
    # Seed a symlink inside Data that must be skipped with a warning (not archived)
    sym_path = isolated_xdg.data_dir / "Data" / "dangling-link"
    sym_path.symlink_to("/etc/passwd")

    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda cfg, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr(
        "foundryctl.backups.get_image_digests",
        lambda cfg: {"server": "docker.io/felddy/foundryvtt@sha256:" + "a" * 64},
    )

    cfg = AppConfig()
    cfg.backup.retain = 1
    cfg.backup.protected_labels = ["milestone"]

    # 1. Create zstd pinned backup
    warnings_out: list[str] = []
    meta_zst, _ = create_backup(
        cfg,
        isolated_xdg,
        label="session-zst",
        pin=True,
        compression="zstd",
        warnings=warnings_out,
    )
    assert meta_zst.filename.endswith(".tar.zst")
    assert meta_zst.compression == "zstd"
    assert meta_zst.pinned is True
    assert meta_zst.image_digests["server"].endswith("a" * 64)
    assert any("Skipped 1 symlink" in w for w in warnings_out)
    assert stat.S_IMODE(os.stat(isolated_xdg.backups_dir / meta_zst.filename).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(isolated_xdg.backups_dir / f"{meta_zst.id}.json").st_mode) == 0o600

    # Verify symlink is NOT inside the zstd archive
    with tarfile.open(isolated_xdg.backups_dir / meta_zst.filename, "r:zst") as tar:
        assert not any(m.issym() for m in tar.getmembers())

    # 2. Protected label and pinned backups survive pruning even with retain=1
    meta_prot, _ = create_backup(cfg, isolated_xdg, label="milestone")
    meta_reg1, _ = create_backup(cfg, isolated_xdg, label="regular-1")
    meta_reg2, pruned = create_backup(cfg, isolated_xdg, label="regular-2")
    assert pruned == [meta_reg1.id]
    remaining_ids = {b.id for b in list_backups(isolated_xdg)}
    assert remaining_ids == {meta_zst.id, meta_prot.id, meta_reg2.id}

    # 3. Restore .tar.zst atomically removes stale files while preserving container_cache and Logs
    stale_ldb = isolated_xdg.data_dir / "Data" / "worlds" / "barovia" / "stale.ldb"
    stale_ldb.write_bytes(b"corrupt-leveldb-file")
    logs_dir = isolated_xdg.data_dir / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "foundry.log").write_text("keep-me\n", encoding="utf-8")

    res = restore_backup(meta_zst.id, cfg, isolated_xdg, no_pre_backup=True)
    assert res["restored_id"] == meta_zst.id
    assert not stale_ldb.exists()
    assert (isolated_xdg.data_dir / "container_cache" / "FoundryVTT-huge.zip").read_bytes() == b"excluded"
    assert (logs_dir / "foundry.log").read_text(encoding="utf-8") == "keep-me\n"


def test_backup_quiesce_hot_warning_disk_preflight_tar_bomb_and_atomic_rollback(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Safe World")
    cfg = AppConfig()

    # 1. Hot backup while running without quiesce produces warning
    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda c, probe_health=False: ServerStatus(state="running"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda c: {})
    hot_meta, _ = create_backup(cfg, isolated_xdg, label="hot", prune=False, quiesce=False)
    assert any("hot backup" in w.lower() for w in hot_meta.warnings)

    # 2. Quiesce stops -> snapshots -> restarts cleanly
    lifecycle: list[str] = []
    monkeypatch.setattr("foundryctl.backups.stop_stack", lambda c, p: lifecycle.append("stop"))
    monkeypatch.setattr(
        "foundryctl.backups.start_stack",
        lambda c, p, wait=False, allow_unprotected=False: lifecycle.append("start"),
    )
    q_meta, _ = create_backup(cfg, isolated_xdg, label="quiesced", prune=False, quiesce=True)
    assert lifecycle == ["stop", "start"]
    assert not any("hot backup" in w.lower() for w in q_meta.warnings)

    # 3. Free-space preflight failure aborts cleanly before creating archive
    monkeypatch.setattr(
        "foundryctl.backups.shutil.disk_usage",
        lambda _path: type("Usage", (), {"total": 1000, "used": 999, "free": 1024})(),
    )
    with pytest.raises(BackupError, match="Insufficient free disk space"):
        create_backup(cfg, isolated_xdg, label="no-space", prune=False)

    # 4. Tar-bomb byte cap & member count cap enforced even under allow_unverified=True
    bomb_archive = isolated_xdg.backups_dir / "tarbomb.tar.gz"
    with tarfile.open(bomb_archive, "w:gz") as tar:
        ti = tarfile.TarInfo(name="Data/big.bin")
        payload = b"0" * 4096
        ti.size = len(payload)
        tar.addfile(ti, io.BytesIO(payload))

    with tarfile.open(bomb_archive, "r:gz") as tar:
        with pytest.raises(BackupError, match="cumulative uncompressed size"):
            validate_tar_members(tar, isolated_xdg.data_dir, max_uncompressed_bytes=1024)
        with pytest.raises(BackupError, match="member count"):
            validate_tar_members(tar, isolated_xdg.data_dir, max_member_count=0)

    monkeypatch.setattr("foundryctl.backups.MAX_TAR_UNCOMPRESSED_BYTES", 1024)
    # Restore uses default arg evaluated at def time, so test validate_tar_members hook via monkeypatch
    monkeypatch.setattr(
        "foundryctl.backups.validate_tar_members",
        lambda tar, target_dir: validate_tar_members(tar, target_dir, max_uncompressed_bytes=1024),
    )
    with pytest.raises(BackupError, match="cumulative uncompressed size"):
        restore_backup("tarbomb", cfg, isolated_xdg, no_pre_backup=True, allow_unverified=True)

    # 5. Atomic swap rollback restores original Config/Data if os.replace fails mid-swap
    monkeypatch.undo()
    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "barovia" / "world.json"
    world_json.write_text(json.dumps({"id": "barovia", "title": "Pre-Swap Intact"}), encoding="utf-8")

    real_replace = os.replace
    replace_calls = {"count": 0}

    def failing_swap(src: Any, dst: Any) -> None:
        replace_calls["count"] += 1
        # First two moves shift Config and Data into rollback_dir; fail on moving staged Data into data_dir
        if str(dst).endswith("/Data") and ".restore-stage-" in str(src):
            raise OSError("simulated mid-swap disk failure")
        real_replace(src, dst)

    monkeypatch.setattr("foundryctl.backups.os.replace", failing_swap)
    with pytest.raises(BackupError, match="Failed atomically swapping"):
        restore_backup(q_meta.id, cfg, isolated_xdg, no_pre_backup=True)

    # Original Data and Config were rolled back cleanly!
    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Pre-Swap Intact"
    assert (isolated_xdg.data_dir / "Config" / "options.json").exists()
    # Temp stage/rollback dirs cleaned up
    assert list(isolated_xdg.data_dir.parent.glob(".restore-stage-*")) == []
    assert list(isolated_xdg.data_dir.parent.glob(".restore-rollback-*")) == []

    # 6. Backwards-compatible loading of legacy JSON sidecar without new fields
    legacy = BackupRecord.model_validate(
        {
            "id": "20261213T210000Z",
            "created_at": "2026-12-13T21:00:00Z",
            "label": "legacy",
            "filename": "20261213T210000Z.tar.gz",
            "size_bytes": 123,
            "sha256": "0" * 64,
            "foundry_version": "12.331",
        }
    )
    assert legacy.pinned is False
    assert legacy.compression == "gzip"
    assert legacy.image_digests == {}


def test_backup_review_fixes_empty_archive_full_swap_rollback_preserve_compression_and_quiesce_watchdog(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from foundryctl.watchdog import load_watchdog_state, set_desired_state

    _seed_foundry_data(isolated_xdg, world_title="Review World")
    cfg = AppConfig()

    # 1. Empty archive (no restorable top-level entries) is rejected before touching data_dir
    empty_arch = isolated_xdg.backups_dir / "empty-backup.tar.gz"
    with tarfile.open(empty_arch, "w:gz"):
        pass
    with pytest.raises(BackupError, match="no restorable top-level entries"):
        restore_backup("empty-backup", cfg, isolated_xdg, no_pre_backup=True, allow_unverified=True)
    assert (isolated_xdg.data_dir / "Config" / "options.json").exists()

    # 2. Restore moves ALL existing non-excluded top-level entries (not only names in staging_dir)
    meta, _ = create_backup(cfg, isolated_xdg, label="baseline", prune=False)
    extra_dir = isolated_xdg.data_dir / "ExtraJunk"
    extra_dir.mkdir(parents=True)
    (extra_dir / "stale.txt").write_text("remove-on-restore", encoding="utf-8")
    restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)
    assert not extra_dir.exists()
    assert (isolated_xdg.data_dir / "container_cache" / "FoundryVTT-huge.zip").exists()

    # 3. Partial rollback failure preserves rollback_dir, restores other entries, and includes path in BackupError
    real_replace = os.replace

    def fail_swap_and_one_rollback(src: Any, dst: Any) -> None:
        if str(dst).endswith("/Data") and ".restore-stage-" in str(src):
            raise OSError("disk full during swap")
        if str(dst).endswith("/Data") and ".restore-rollback-" in str(src):
            raise OSError("rollback failure on Data")
        real_replace(src, dst)

    monkeypatch.setattr("foundryctl.backups.os.replace", fail_swap_and_one_rollback)
    with pytest.raises(BackupError, match="Original data preserved at") as exc_info:
        restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)
    rollback_dirs = list(isolated_xdg.data_dir.parent.glob(".restore-rollback-*"))
    assert len(rollback_dirs) == 1
    assert str(rollback_dirs[0]) in str(exc_info.value)
    # Config WAS still restored even though Data rollback errored!
    assert (isolated_xdg.data_dir / "Config" / "options.json").exists()
    # Restore Data manually for subsequent checks
    real_replace(rollback_dirs[0] / "Data", isolated_xdg.data_dir / "Data")
    import shutil as _shutil

    _shutil.rmtree(rollback_dirs[0], ignore_errors=True)
    monkeypatch.undo()

    # 4. tarfile.CompressionError is cleanly wrapped as BackupError
    def raise_compression_err(*_a: Any, **_kw: Any) -> Any:
        raise tarfile.CompressionError("zstd backend unavailable")

    monkeypatch.setattr("foundryctl.backups.tarfile.open", raise_compression_err)
    with pytest.raises(BackupError, match="Compression error creating zstd backup archive"):
        create_backup(cfg, isolated_xdg, label="bad-zstd", compression="zstd", prune=False)
    monkeypatch.undo()

    # 5. --quiesce pauses watchdog desired_state during stop/snapshot, restores it, and does NOT mask primary BackupError
    set_desired_state("running", isolated_xdg)
    observed_desired_during_stop: list[str] = []
    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda c, probe_health=False: ServerStatus(state="running"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda c: {})
    monkeypatch.setattr(
        "foundryctl.backups.stop_stack",
        lambda c, p: observed_desired_during_stop.append(load_watchdog_state(p).desired_state),
    )

    def fail_restart(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("podman restart blew up")

    monkeypatch.setattr("foundryctl.backups.start_stack", fail_restart)
    monkeypatch.setattr("foundryctl.backups.tarfile.open", raise_compression_err)

    # Primary BackupError must propagate unmasked even when post-quiesce restart also raises!
    with pytest.raises(BackupError, match="Compression error"):
        create_backup(cfg, isolated_xdg, label="quiesce-fail", quiesce=True, prune=False)
    assert observed_desired_during_stop == ["stopped"]
    assert load_watchdog_state(isolated_xdg).desired_state == "running"


def test_backup_world_only_create_preflight_and_selective_atomic_restore(
    isolated_xdg: FoundryPaths,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_foundry_data(isolated_xdg, world_title="Original Barovia")

    # Seed heavy static directories that --world-only MUST skip and preserve across restore
    mod_dir = isolated_xdg.data_dir / "Data" / "modules" / "dice-so-nice"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / "module.json").write_text(json.dumps({"id": "dice-so-nice"}), encoding="utf-8")

    sys_dir = isolated_xdg.data_dir / "Data" / "systems" / "dnd5e"
    sys_dir.mkdir(parents=True, exist_ok=True)
    (sys_dir / "system.json").write_text(json.dumps({"id": "dnd5e"}), encoding="utf-8")

    ddb_dir = isolated_xdg.data_dir / "Data" / "ddb-images"
    ddb_dir.mkdir(parents=True, exist_ok=True)
    (ddb_dir / "dragon.bin").write_bytes(b"X" * (2 * 1024 * 1024))  # 2 MiB heavy asset

    assets_dir = isolated_xdg.data_dir / "Data" / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "map.webp").write_bytes(b"map-bytes")

    logs_dir = isolated_xdg.data_dir / "Logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "foundry.log").write_text("log-line\n", encoding="utf-8")

    cfg = AppConfig()
    monkeypatch.setattr("foundryctl.backups.get_server_status", lambda c, probe_health=False: ServerStatus(state="stopped"))
    monkeypatch.setattr("foundryctl.backups.get_image_digests", lambda c: {})

    # 1. Free-space preflight sizes ONLY Config + Data/worlds when world_only=True:
    # Give enough space for world-only (~1 KiB + 128 MiB margin), NOT enough for full (2 MiB + 128 MiB)
    tight_free = 128 * 1024 * 1024 + 512 * 1024
    monkeypatch.setattr(
        "foundryctl.backups.shutil.disk_usage",
        lambda _path: type("Usage", (), {"total": tight_free * 2, "used": tight_free, "free": tight_free})(),
    )
    with pytest.raises(BackupError, match="Insufficient free disk space"):
        create_backup(cfg, isolated_xdg, label="full-too-big", prune=False, world_only=False)

    meta, _ = create_backup(cfg, isolated_xdg, label="fast-world", prune=False, world_only=True)
    assert meta.scope == "world-only"
    assert meta.backend == "tar"

    # Verify archive contains ONLY Config/ and Data/worlds/
    with tarfile.open(isolated_xdg.backups_dir / meta.filename, "r:gz") as tar:
        names = tar.getnames()
        assert any(n == "Config/options.json" for n in names)
        assert any(n == "Data/worlds/barovia/world.json" for n in names)
        assert not any("modules" in n for n in names)
        assert not any("systems" in n for n in names)
        assert not any("ddb-images" in n for n in names)
        assert not any("assets" in n for n in names)
        assert not any("container_cache" in n for n in names)
        assert not any("Logs" in n for n in names)

    # 2. Mutate worlds & Config AND add new files in modules & ddb-images
    world_json = isolated_xdg.data_dir / "Data" / "worlds" / "barovia" / "world.json"
    world_json.write_text(json.dumps({"id": "barovia", "title": "Mutated Barovia"}), encoding="utf-8")
    stale_world = isolated_xdg.data_dir / "Data" / "worlds" / "ephemeral-world"
    stale_world.mkdir(parents=True, exist_ok=True)
    (stale_world / "world.json").write_text("{}", encoding="utf-8")
    options_json = isolated_xdg.data_dir / "Config" / "options.json"
    options_json.write_text(json.dumps({"world": "ephemeral-world", "version": "99.0"}), encoding="utf-8")

    (mod_dir / "added-after-backup.txt").write_text("keep-module-addition", encoding="utf-8")
    (ddb_dir / "added-dragon.bin").write_bytes(b"keep-ddb-addition")

    # Restore world-only backup: Config & Data/worlds swap atomically; static dirs survive untouched!
    monkeypatch.undo()
    res = restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=False)
    assert res["restored_id"] == meta.id
    assert res["scope"] == "world-only"
    assert res["pre_restore_backup_id"] is not None

    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Original Barovia"
    assert json.loads(options_json.read_text(encoding="utf-8"))["world"] == "barovia"
    assert not stale_world.exists()

    # Static directories & excluded directories survived completely untouched!
    assert (mod_dir / "module.json").exists()
    assert (mod_dir / "added-after-backup.txt").read_text(encoding="utf-8") == "keep-module-addition"
    assert (sys_dir / "system.json").exists()
    assert (ddb_dir / "dragon.bin").stat().st_size == 2 * 1024 * 1024
    assert (ddb_dir / "added-dragon.bin").read_bytes() == b"keep-ddb-addition"
    assert (assets_dir / "map.webp").read_bytes() == b"map-bytes"
    assert (isolated_xdg.data_dir / "container_cache" / "FoundryVTT-huge.zip").read_bytes() == b"excluded"
    assert (logs_dir / "foundry.log").read_text(encoding="utf-8") == "log-line\n"

    # 3. Selective world-only atomic rollback on mid-swap failure preserves both worlds/Config and static dirs
    world_json.write_text(json.dumps({"id": "barovia", "title": "Pre-Fail World"}), encoding="utf-8")
    real_replace = os.replace

    def fail_worlds_swap(src: Any, dst: Any) -> None:
        if str(dst).endswith("/Data/worlds") and ".restore-stage-" in str(src):
            raise OSError("simulated worlds swap failure")
        real_replace(src, dst)

    monkeypatch.setattr("foundryctl.backups.os.replace", fail_worlds_swap)
    with pytest.raises(BackupError, match="Failed atomically swapping"):
        restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True)

    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Pre-Fail World"
    assert (isolated_xdg.data_dir / "Config" / "options.json").exists()
    assert (mod_dir / "added-after-backup.txt").read_text(encoding="utf-8") == "keep-module-addition"
    assert (ddb_dir / "added-dragon.bin").read_bytes() == b"keep-ddb-addition"
    assert list(isolated_xdg.data_dir.parent.glob(".restore-stage-*")) == []
    assert list(isolated_xdg.data_dir.parent.glob(".restore-rollback-*")) == []

    # 4. Unverified restore of world-only archive (missing sidecar) infers scope="world-only" and preserves static dirs
    monkeypatch.setattr("foundryctl.backups.os.replace", real_replace)
    (isolated_xdg.backups_dir / f"{meta.id}.json").unlink()
    world_json.write_text(json.dumps({"id": "barovia", "title": "Mutated Before Unverified"}), encoding="utf-8")
    res_unver_wo = restore_backup(
        f"{meta.id}.tar.gz",
        cfg,
        isolated_xdg,
        no_pre_backup=True,
        allow_unverified=True,
    )
    assert res_unver_wo["scope"] == "world-only"
    assert res_unver_wo["verified"] is False
    assert json.loads(world_json.read_text(encoding="utf-8"))["title"] == "Original Barovia"
    assert (mod_dir / "added-after-backup.txt").read_text(encoding="utf-8") == "keep-module-addition"
    assert (ddb_dir / "added-dragon.bin").read_bytes() == b"keep-ddb-addition"

    # 5. Sidecar with empty sha256 fails without allow_unverified and succeeds cleanly with verified=False under allow_unverified
    (isolated_xdg.backups_dir / f"{meta.id}.json").write_text(
        json.dumps(
            {
                "id": meta.id,
                "created_at": meta.created_at,
                "filename": meta.filename,
                "size_bytes": meta.size_bytes,
                "sha256": "",
                "scope": "world-only",
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(BackupError, match="missing its .json SHA-256"):
        restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True, allow_unverified=False)

    res_empty_sha = restore_backup(meta.id, cfg, isolated_xdg, no_pre_backup=True, allow_unverified=True)
    assert res_empty_sha["verified"] is False
    assert res_empty_sha["scope"] == "world-only"
    assert (ddb_dir / "added-dragon.bin").read_bytes() == b"keep-ddb-addition"
