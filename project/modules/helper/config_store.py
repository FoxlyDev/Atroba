from __future__ import annotations

"""Split, project-local storage for Helper user settings.

The public API deliberately exposes one merged dict to old callers while keeping
mutable settings in small feature-specific JSON files under data/helper.
"""

import json
import os
import shutil
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1

PARTITIONS: dict[str, tuple[str, ...]] = {
    "settings.json": (
        "model_path", "voice_enabled", "voice_rate", "voice_volume",
        "voice_message_drag_up_pixels", "command_timeout_seconds",
        "search_index_ttl_seconds", "wake_words", "sound_phrases",
        "input_device_name", "input_device_host_api",
    ),
    "voices.json": ("voice_pack", "voice_profiles", "deleted_voice_profiles"),
    "search.json": ("folders", "file_types"),
    "applications.json": ("applications", "application_display_names"),
    "protocols.json": (
        "my_site_url", "xampp_control_panel_path", "xampp_window_wait_seconds",
        "xampp_service_start_timeout_seconds", "xampp_service_stop_timeout_seconds",
        "xampp_site_open_wait_seconds", "valorant_protocol", "button_calibrations",
        "custom_protocols", "generic_protocol_migration", "protocols_enabled",
        "default_browser_exe", "browser_profiles", "custom_sites",
    ),
    "telegram.json": (
        "telegram_contacts", "telegram_open_timeout_seconds", "music_group_url",
        "music_open_timeout_seconds", "music_group_wait_seconds",
        "music_group_navigation_wait_seconds",
    ),
    "weather.json": ("weather",),
}

_DATA_FILE_MIGRATIONS = (
    "command_aliases.json",
    "command_stats.json",
    "reminders.json",
    "calibrations/music_ui_calibration.json",
)

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def data_dir(project_root: str | Path) -> Path:
    return Path(project_root).resolve() / "data" / "helper"


def manifest_path(project_root: str | Path) -> Path:
    return data_dir(project_root) / "config.json"


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            return json.load(stream)
    except (OSError, json.JSONDecodeError):
        return None


def _atomic_json_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


@contextmanager
def _store_lock(directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    key = os.path.normcase(str(directory.resolve()))
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.RLock())
    with lock:
        lock_path = directory / ".config_store.lock"
        lock_path.touch(exist_ok=True)
        with lock_path.open("r+b") as stream:
            if os.name == "nt":
                import msvcrt
                stream.seek(0, os.SEEK_END)
                if stream.tell() == 0:
                    stream.write(b"0")
                    stream.flush()
                deadline = time.monotonic() + 10.0
                while True:
                    try:
                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Не удалось получить блокировку хранилища настроек Helper.")
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    stream.seek(0)
                    try:
                        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _legacy_config_paths(root: Path) -> list[Path]:
    # The module config was the active source in recent releases. An older
    # project-root config is only a fallback for keys absent from the module file.
    return [root / "config.json", root / "modules" / "jarvis" / "config.json", root / "modules" / "helper" / "config.json", root / "data" / "jarvis" / "config.json"]


def _partition_payloads(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    assigned: set[str] = set()
    result: dict[str, dict[str, Any]] = {}
    for filename, keys in PARTITIONS.items():
        selected = {key: config[key] for key in keys if key in config}
        assigned.update(keys)
        # Write every partition, including empty objects. Otherwise deleting the
        # last item from a section leaves its old file behind and it reappears on
        # the next load when the partition files are merged.
        result[filename] = selected
    extra = {key: value for key, value in config.items() if key not in assigned}
    result["extra.json"] = extra
    return result


def _read_partitions(directory: Path) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for filename in (*PARTITIONS.keys(), "extra.json"):
        value = _read_json(directory / filename)
        if isinstance(value, dict):
            merged.update(value)
    return merged


def _backup_legacy_config(path: Path, directory: Path) -> None:
    if not path.is_file():
        return
    backup_dir = directory / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = backup_dir / f"config_before_split_{stamp}.json"
    try:
        shutil.copy2(path, backup)
        # Remove the active monolithic file only after the backup is safely written.
        path.unlink()
    except OSError:
        # Keep the original in place if backup/removal fails; the split store remains
        # authoritative once its manifest exists.
        pass


def _write_manifest(directory: Path, migrated_from: list[str] | None = None) -> None:
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "storage": "split-json",
        "files": {name: name for name in (*PARTITIONS.keys(), "extra.json")},
    }
    if migrated_from:
        manifest["migrated_from"] = migrated_from
        manifest["migrated_at"] = datetime.now().isoformat(timespec="seconds")
    _atomic_json_write(directory / "config.json", manifest)


def _merge_legacy_config(old_config: dict[str, Any], current_config: dict[str, Any]) -> dict[str, Any]:
    """Merge legacy settings beneath the already migrated Helper settings."""
    def merge(old_value: Any, current_value: Any) -> Any:
        if isinstance(old_value, dict) and isinstance(current_value, dict):
            result = dict(old_value)
            for key, value in current_value.items():
                result[key] = merge(result[key], value) if key in result else value
            return result
        return current_value
    return merge(old_config, current_config)


def _migrate_project_root_paths(root: Path, directory: Path) -> None:
    """Rewrite JSON path values rooted at the former sibling project folder named Jarvis."""
    old_prefixes = {
        str(root.parent / "Jarvis"),
        str(root.parent / "jarvis"),
    }
    old_prefixes = {value.rstrip("\\/") for value in old_prefixes if value.rstrip("\\/").casefold() != str(root).rstrip("\\/").casefold()}
    if not old_prefixes:
        return

    def rewrite(value: Any) -> tuple[Any, bool]:
        changed = False
        if isinstance(value, str):
            result = value
            for old in old_prefixes:
                for old_variant in (old, old.replace("\\", "/"), old.replace("/", "\\")):
                    if result.casefold() == old_variant.casefold():
                        result = str(root)
                        changed = True
                    elif result[:len(old_variant)].casefold() == old_variant.casefold() and len(result) > len(old_variant) and result[len(old_variant)] in "\\/":
                        result = str(root) + result[len(old_variant):]
                        changed = True
            return result, changed
        if isinstance(value, list):
            result = []
            for item in value:
                new_item, item_changed = rewrite(item)
                result.append(new_item)
                changed |= item_changed
            return result, changed
        if isinstance(value, dict):
            result = {}
            for key, item in value.items():
                new_item, item_changed = rewrite(item)
                result[key] = new_item
                changed |= item_changed
            return result, changed
        return value, False

    data_root = directory.parent
    for path in data_root.rglob("*.json"):
        try:
            relative_parts = {part.casefold() for part in path.relative_to(data_root).parts}
            if "backups" in relative_parts:
                continue
            payload = _read_json(path)
            if payload is None:
                continue
            updated, changed = rewrite(payload)
            if changed:
                _atomic_json_write(path, updated)
        except (OSError, ValueError, TypeError):
            continue


def _ensure_data_layout_unlocked(root: Path) -> Path:
    """Migrate legacy mutable files while the cross-process store lock is held."""
    directory = data_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    legacy_module = root / "modules" / "helper"
    old_module = root / "modules" / "jarvis"
    old_data = root / "data" / "jarvis"
    backup_dir = directory / "backups"

    # A previous release stored Helper's settings in data/jarvis. Merge that
    # directory into data/helper before reading partitions. Existing target data
    # wins on conflicting keys; every old copy is backed up before removal.
    if old_data.is_dir():
        old_monolithic = _read_json(old_data / "config.json")
        if isinstance(old_monolithic, dict) and old_monolithic.get("storage") != "split-json":
            try:
                current_partitions = _read_partitions(directory)
                merged_legacy = _merge_legacy_config(old_monolithic, current_partitions)
                for filename, payload in _partition_payloads(merged_legacy).items():
                    _atomic_json_write(directory / filename, payload)
                _write_manifest(directory, ["data/jarvis/config.json"])
            except (OSError, TypeError, ValueError):
                # Preserve the source tree; its config.json remains available for retry.
                raise

        def merge_values(old_value, new_value):
            if isinstance(old_value, dict) and isinstance(new_value, dict):
                combined = dict(old_value)
                for key, value in new_value.items():
                    combined[key] = merge_values(combined[key], value) if key in combined else value
                return combined
            return new_value

        for source in sorted(old_data.rglob("*")):
            if not source.is_file():
                continue
            relative = source.relative_to(old_data)
            target = directory / relative
            try:
                if relative.as_posix().casefold() == "config.json":
                    # data/helper/config.json is the split-store manifest. The old
                    # monolithic file was already merged above; keep a recovery copy.
                    backup = backup_dir / "legacy_jarvis" / "config.json"
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if not backup.exists():
                        shutil.copy2(source, backup)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.copy2(source, target)
                elif source.suffix.lower() == ".json":
                    old_value = _read_json(source)
                    new_value = _read_json(target)
                    if isinstance(old_value, (dict, list)) and isinstance(new_value, (dict, list)):
                        if isinstance(old_value, dict) and isinstance(new_value, dict):
                            _atomic_json_write(target, merge_values(old_value, new_value))
                        else:
                            # Keep the active target; retain the old array in backup.
                            backup = backup_dir / "legacy_jarvis" / relative
                            backup.parent.mkdir(parents=True, exist_ok=True)
                            if not backup.exists(): shutil.copy2(source, backup)
                    else:
                        backup = backup_dir / "legacy_jarvis" / relative
                        backup.parent.mkdir(parents=True, exist_ok=True)
                        if not backup.exists(): shutil.copy2(source, backup)
                else:
                    backup = backup_dir / "legacy_jarvis" / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if not backup.exists(): shutil.copy2(source, backup)
            except OSError:
                # Do not remove the legacy tree when any file could not be copied.
                raise
        try:
            shutil.rmtree(old_data)
        except OSError:
            # Files already copied/backed up remain safe; leave old tree for retry.
            pass

    # Vosk models are downloaded binary data, not Python module code. If the
    # configured model path is relative and the model currently lives in the old
    # module or project models folder, move that exact model directory into Data.
    # Absolute custom paths are left untouched because the user may intentionally
    # keep a model on another disk.
    model_settings: dict[str, Any] = {}
    for settings_source in (directory / "settings.json", old_data / "settings.json", old_module / "config.json", legacy_module / "config.json", root / "config.json"):
        value = _read_json(settings_source)
        if isinstance(value, dict) and value.get("model_path"):
            model_settings = value
            break
    raw_model_path = str(model_settings.get("model_path", "models/vosk-model-small-ru-0.22") or "models/vosk-model-small-ru-0.22").strip()
    try:
        relative_model = Path(os.path.expandvars(os.path.expanduser(raw_model_path)))
        if not relative_model.is_absolute() and ".." not in relative_model.parts:
            model_target = directory / relative_model
            if not (model_target / "am").is_dir():
                for model_source in (legacy_module / relative_model, old_module / relative_model, root / relative_model):
                    if (model_source / "am").is_dir() and model_source.resolve() != model_target.resolve():
                        try:
                            model_target.parent.mkdir(parents=True, exist_ok=True)
                            if not model_target.exists():
                                shutil.move(str(model_source), str(model_target))
                        except OSError:
                            # Keep the original model in place; runtime resolution
                            # still checks the legacy module/root locations.
                            pass
                        break
    except (OSError, ValueError):
        pass

    for relative in _DATA_FILE_MIGRATIONS:
        target = directory / relative
        candidates = [legacy_module / relative, old_module / relative, root / relative]
        source = next((candidate for candidate in candidates if candidate.is_file()), None)
        if source is None or source.resolve() == target.resolve():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(source, target)
            else:
                # Preserve a second legacy copy instead of overwriting project Data.
                # This is rare (for example after a partial manual migration), but
                # keeping a backup is safer than silently choosing one file.
                backup_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                backup = backup_dir / f"legacy_{source.name}_{stamp}.bak"
                shutil.copy2(source, backup)
            # Delete the source only after the target or its backup is complete.
            source.unlink()
        except OSError:
            # Leave any unreadable/unwritable legacy source intact for recovery.
            pass

    # Calibration JSON files are user-generated values; calibration Python files
    # remain with the module as tools. Move every JSON calibration without moving
    # the executable calibration scripts themselves.
    legacy_calibrations = legacy_module / "calibrations"
    old_calibrations = old_module / "calibrations"
    target_calibrations = directory / "calibrations"
    for calibration_source_dir in (legacy_calibrations, old_calibrations):
        if not calibration_source_dir.is_dir():
            continue
        for source in calibration_source_dir.glob("*.json"):
            target = target_calibrations / source.name
            try:
                target_calibrations.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.copy2(source, target)
                else:
                    backup = backup_dir / "calibrations_legacy" / source.name
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if not backup.exists():
                        shutil.copy2(source, backup)
                source.unlink()
            except OSError:
                # Keep any source file that could not be safely moved.
                pass

    sounds_target = directory / "sounds"
    sound_sources = (legacy_module / "sounds", old_module / "sounds", root / "sounds")
    for sounds_legacy in sound_sources:
        if not sounds_legacy.is_dir() or sounds_legacy.resolve() == sounds_target.resolve():
            continue
        try:
            sounds_target.mkdir(parents=True, exist_ok=True)
            for source_file in sounds_legacy.rglob("*"):
                if not source_file.is_file():
                    continue
                relative = source_file.relative_to(sounds_legacy)
                target_file = sounds_target / relative
                target_file.parent.mkdir(parents=True, exist_ok=True)
                if not target_file.exists():
                    shutil.copy2(source_file, target_file)
                else:
                    # Existing Data wins, while the duplicate legacy sound is backed up.
                    backup = backup_dir / "sounds_legacy" / relative
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    if not backup.exists():
                        shutil.copy2(source_file, backup)
            # All files are now present either in Data or its collision backup.
            shutil.rmtree(sounds_legacy)
        except OSError:
            # Keep the source tree if any part of the merge fails.
            pass

    # Panel interaction files are one-shot IPC signals. Old copies can contain a
    # stale choice/run request, so discard them rather than migrating and replaying.
    for transient_name in (".helper_panel_run.json", ".helper_panel_choice.json", ".helper_panel_stop", ".helper_runtime_control.json", ".jarvis_panel_run.json", ".jarvis_panel_choice.json", ".jarvis_panel_stop", ".jarvis_runtime_control.json"):
        # NOTE: `directory` (data/helper) is deliberately NOT in this list. The panel and
        # the helper process exchange these files there while running; deleting them on
        # every load_config()/save_config() call silently turned Push-to-talk off.
        for legacy_path in (old_data / transient_name, legacy_module / transient_name, old_module / transient_name, root / transient_name):
            try:
                legacy_path.unlink(missing_ok=True)
            except OSError:
                pass
    _migrate_project_root_paths(root, directory)
    return directory


def ensure_data_layout(project_root: str | Path) -> Path:
    """Move legacy mutable helper data to project Data without losing collisions."""
    root = Path(project_root).resolve()
    directory = data_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    with _store_lock(directory):
        return _ensure_data_layout_unlocked(root)


def load_config(project_root: str | Path) -> dict[str, Any]:
    root = Path(project_root).resolve()
    directory = data_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    manifest_file = directory / "config.json"
    with _store_lock(directory):
        _ensure_data_layout_unlocked(root)
        manifest = _read_json(manifest_file)
        merged = _read_partitions(directory)
        migrated_from: list[str] = []

        # First-run migration: import the module config (or old root config) exactly
        # once, partition it, then preserve a dated backup before removing old files.
        if not isinstance(manifest, dict) or manifest.get("storage") != "split-json":
            legacy_values: dict[str, Any] = {}
            for legacy in _legacy_config_paths(root):
                value = _read_json(legacy)
                if isinstance(value, dict):
                    legacy_values.update(value)
                    migrated_from.append(str(legacy.relative_to(root)))
            if legacy_values:
                # Existing split values take precedence over their legacy counterparts.
                legacy_values.update(merged)
                merged = legacy_values
                for filename, payload in _partition_payloads(merged).items():
                    _atomic_json_write(directory / filename, payload)
                for legacy in _legacy_config_paths(root):
                    _backup_legacy_config(legacy, directory)
                _write_manifest(directory, migrated_from)
            else:
                # A manifest can be lost/corrupted while the partition files are
                # still intact. Accept a complete set of JSON objects (including
                # deliberately empty ones) as a valid split store.
                required_files = (*PARTITIONS.keys(), "extra.json")
                invalid_files = [
                    filename for filename in required_files
                    if not isinstance(_read_json(directory / filename), dict)
                ]
                if invalid_files:
                    backup_dir = directory / "backups"
                    recovery_sources = sorted(backup_dir.glob("config_before_split_*.json"), reverse=True) if backup_dir.is_dir() else []
                    recovered: dict[str, Any] = {}
                    for source in recovery_sources:
                        value = _read_json(source)
                        if isinstance(value, dict):
                            for key, item in value.items():
                                recovered.setdefault(key, item)
                    for key, value in recovered.items():
                        merged.setdefault(key, value)
                    for filename in invalid_files:
                        broken = directory / filename
                        if broken.is_file():
                            try:
                                backup_dir.mkdir(parents=True, exist_ok=True)
                                stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                                shutil.copy2(broken, backup_dir / f"corrupt_{filename}_{stamp}.bak")
                            except OSError:
                                pass
                    if not merged and not recovery_sources:
                        raise FileNotFoundError(
                            f"Не найдены настройки Helper: {directory / 'config.json'} и старый modules/helper/config.json."
                        )
                    for filename, payload in _partition_payloads(merged).items():
                        _atomic_json_write(directory / filename, payload)
                _write_manifest(directory)
        else:
            # Recover missing/corrupt partitions only when the split store is
            # incomplete. Valid empty objects are intentional and must not be
            # repopulated from an old monolithic file.
            required_files = (*PARTITIONS.keys(), "extra.json")
            invalid_files = [
                filename for filename in required_files
                if not isinstance(_read_json(directory / filename), dict)
            ]
            if invalid_files:
                recovery_sources: list[Path] = []
                # The module config historically superseded the old project-root copy.
                recovery_sources.extend(reversed(_legacy_config_paths(root)))
                backup_dir = directory / "backups"
                if backup_dir.is_dir():
                    recovery_sources.extend(sorted(backup_dir.glob("config_before_split_*.json"), reverse=True))
                legacy_recovery: dict[str, Any] = {}
                for source in recovery_sources:
                    value = _read_json(source)
                    if isinstance(value, dict):
                        # Prefer the newest recovery source and never overwrite a
                        # value already recovered from a newer source.
                        for key, item in value.items():
                            legacy_recovery.setdefault(key, item)
                missing = {key: value for key, value in legacy_recovery.items() if key not in merged}
                if missing:
                    merged.update(missing)
                # Preserve broken JSON before replacing it with recovered data.
                for filename in invalid_files:
                    broken = directory / filename
                    if broken.is_file():
                        try:
                            backup_dir.mkdir(parents=True, exist_ok=True)
                            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                            shutil.copy2(broken, backup_dir / f"corrupt_{filename}_{stamp}.bak")
                        except OSError:
                            pass
                for filename, payload in _partition_payloads(merged).items():
                    _atomic_json_write(directory / filename, payload)
            # A complete split store is authoritative. Archive and retire any
            # stale monolithic copies regardless of whether recovery was needed.
            for legacy in _legacy_config_paths(root):
                _backup_legacy_config(legacy, directory)

        # A manifest is a small index, not a second copy of the settings.
        # If all partitions already exist, an empty merged object is still a valid
        # store (for example after the user deliberately removed every entry).
        if not manifest_file.is_file() or not isinstance(manifest, dict):
            _write_manifest(directory)
        return merged


def save_config(project_root: str | Path, config: dict[str, Any]) -> bool:
    if not isinstance(config, dict):
        raise TypeError("Настройки helper должны быть JSON-объектом.")
    root = Path(project_root).resolve()
    directory = data_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    with _store_lock(directory):
        _ensure_data_layout_unlocked(root)
        for filename, payload in _partition_payloads(config).items():
            _atomic_json_write(directory / filename, payload)
        _write_manifest(directory)
    return True


def load_json_data(project_root: str | Path, relative_path: str, fallback: Any = None) -> Any:
    """Read a user-data JSON file under data/helper without escaping its directory."""
    base = data_dir(project_root).resolve()
    path = (base / relative_path).resolve()
    if base not in path.parents and path != base:
        raise ValueError("Путь выходит за пределы data/helper.")
    return _read_json(path) if path.is_file() else fallback
