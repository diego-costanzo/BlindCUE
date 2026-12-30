"""Show file persistence and crash recovery for BlindCue.

Follows open-source best practices:
- Standard JSON format with schema versioning.
- Atomic file operations (write to .tmp then os.replace) to prevent file corruption.
- Automatic autosave every N seconds or on modification.
- Crash recovery detection on startup.
- Safe path handling and validation of referenced media.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from models.cue import Cue, CueStatus, MediaType

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
APP_NAME = "BlindCue"
DEFAULT_AUTOSAVE_DIR = Path.home() / ".config" / "blindcue"
AUTOSAVE_FILENAME = "autosave.json"
# Folder created next to the project file when the operator wants a portable
# archive: "<project name>_media/".
MEDIA_DIR_SUFFIX = "_media"
BLACK_TAPPO_TOKEN = "__black__"


class ProjectManager:
    """Manages saving, loading, autosaving, and crash recovery for show files."""

    def __init__(self, autosave_dir: Path | None = None) -> None:
        """Create the project manager and make sure the autosave folder exists."""
        self.autosave_dir = autosave_dir or DEFAULT_AUTOSAVE_DIR
        self.autosave_file = self.autosave_dir / AUTOSAVE_FILENAME
        self._ensure_dirs()

    def _ensure_dirs(self) -> None:
        """Ensure config and autosave directories exist."""
        try:
            self.autosave_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            logger.warning("[PROJECT] Could not create autosave dir %s: %s", self.autosave_dir, exc)

    # ── Atomic JSON File Write ────────────────────────────────────────

    @staticmethod
    def _atomic_write_json(file_path: Path, data: dict[str, Any]) -> None:
        """Write JSON data atomically to avoid corrupting files on crash or power loss."""
        target_dir = file_path.parent
        target_dir.mkdir(parents=True, exist_ok=True)

        # Create temporary file in the same directory to ensure same filesystem for os.replace
        temp_fd, temp_path = tempfile.mkstemp(
            prefix=f".{file_path.stem}_",
            suffix=".tmp",
            dir=str(target_dir),
        )
        fd_owned = False
        try:
            with os.fdopen(temp_fd, "w", encoding="utf-8") as f:
                fd_owned = True
                json.dump(data, f, indent=2, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())  # Ensure data is flushed to physical storage
            # Atomic rename replaces existing file in a single operation
            os.replace(temp_path, str(file_path))
            logger.debug("[PROJECT] Atomically wrote: %s", file_path)
        except BaseException:
            if not fd_owned:
                try:
                    os.close(temp_fd)
                except OSError:
                    pass
            # Clean up temp file on failure
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise

    # ── Project Save & Load ───────────────────────────────────────────

    @staticmethod
    def media_dir_for(project_path: str | Path) -> Path:
        """Return the ``<project name>_media/`` archive folder of a project."""
        project = Path(project_path)
        return project.parent / f"{project.stem}{MEDIA_DIR_SUFFIX}"

    def uses_media_archive(self, project_path: str | Path, cues: list[Cue]) -> bool:
        """True when a loaded show takes its media from its own archive folder.

        Such a show was saved as a portable bundle: later saves must keep it
        portable, otherwise Ctrl+S writes absolute paths again.
        """
        try:
            media_dir = self.media_dir_for(project_path).resolve()
            opt_dir = (media_dir / "optimized").resolve()
        except OSError:
            return False
        for cue in cues:
            if cue.media_type == MediaType.GROUP or not cue.file_path:
                continue
            try:
                resolved = Path(cue.file_path).resolve()
                if resolved.is_relative_to(media_dir) and not resolved.is_relative_to(opt_dir):
                    return True
            except (OSError, ValueError):
                continue
        return False

    @staticmethod
    def _absolute_media_key(file_path: str) -> str:
        """Normalise a media path so the same file maps to one archive copy."""
        try:
            return str(Path(file_path).expanduser().resolve())
        except (OSError, ValueError):
            try:
                return os.path.abspath(os.path.expanduser(file_path))
            except (OSError, ValueError):
                return str(file_path)

    @staticmethod
    def _file_sha256(path: Path) -> str:
        """Compute SHA-256 digest of *path* in bounded 64 KiB chunks."""
        digest = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()

    @classmethod
    def _files_identical(cls, path_a: Path, path_b: Path) -> bool:
        """Return True iff *path_a* and *path_b* have identical size and SHA-256 content."""
        try:
            st_a = path_a.stat()
            st_b = path_b.stat()
        except OSError:
            return False
        if st_a.st_size != st_b.st_size:
            return False
        try:
            if path_a.resolve() == path_b.resolve():
                return True
        except OSError:
            pass
        try:
            return cls._file_sha256(path_a) == cls._file_sha256(path_b)
        except OSError:
            return False

    def _archive_single_file(
        self,
        source_path: str,
        label: str,
        media_dir: Path,
        mapping: dict[str, str],
        claimed: set[str],
        problems: list[str],
    ) -> str | None:
        """Archive one file into *media_dir* atomically, returning its relative path."""
        if not isinstance(source_path, str) or any(ord(ch) < 32 or ord(ch) == 127 for ch in source_path):
            problems.append(f"{label}: percorso non valido (caratteri di controllo)")
            return None
        source = Path(source_path).expanduser()
        key = self._absolute_media_key(str(source))
        if key in mapping:
            return mapping[key]
        if not source.is_file():
            problems.append(f"{label}: file non trovato ({source})")
            return None
        temp_target: Path | None = None
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
            media_dir_resolved = media_dir.resolve()
            target = self._media_target(media_dir, source, claimed)
            if target.parent.resolve() != media_dir_resolved:
                raise ValueError(f"percorso di destinazione fuori archivio: {target}")
            claimed.add(target.name)
            # Never trust or reuse a pre-existing symlink inside media_dir
            reuse_existing = (
                not target.is_symlink()
                and target.is_file()
                and self._files_identical(target, source)
            )
            if not reuse_existing:
                tmp_fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{target.name}_",
                    suffix=".tmp",
                    dir=str(media_dir),
                )
                os.close(tmp_fd)
                temp_target = Path(tmp_name)
                shutil.copy2(source, temp_target)
                os.replace(temp_target, target)
                temp_target = None
            if target.stat().st_size != source.stat().st_size:
                raise OSError("copia incompleta")
            rel = f"{media_dir.name}/{target.name}"
            mapping[key] = rel
            return rel
        except (OSError, ValueError) as exc:
            if temp_target is not None and temp_target.exists():
                try:
                    temp_target.unlink()
                except OSError:
                    pass
            logger.error("[PROJECT] Cannot archive media %s: %s", source, exc)
            problems.append(f"{label}: copia non riuscita ({exc})")
            return None

    def import_media(
        self, cues: list[Cue], project_path: str | Path
    ) -> tuple[dict[str, str], list[str]]:
        """Copy every referenced media file next to the project file.

        The archive lives in ``<project name>_media/`` beside the project and
        the returned mapping lets the saved show reference the copies with
        *relative* paths, so the whole folder can be moved to another machine.
        Originals are only read: they are never moved or deleted.  Re-saving
        the same show reuses identical copies already present.

        Returns ``(mapping, problems)`` where *mapping* maps the absolute
        source path to the relative path to store in the project, and
        *problems* lists files that could not be copied.
        """
        project = Path(project_path)
        media_dir = project.parent / f"{project.stem}{MEDIA_DIR_SUFFIX}"
        mapping: dict[str, str] = {}
        problems: list[str] = []
        claimed: set[str] = set()

        for cue in cues:
            if cue.media_type == MediaType.GROUP or not cue.file_path:
                continue
            self._archive_single_file(
                cue.file_path, cue.name, media_dir, mapping, claimed, problems
            )

        logger.info(
            "[PROJECT] Archived %d media file(s) into %s", len(mapping), media_dir
        )
        return mapping, problems

    @staticmethod
    def _sanitize_archive_filename(raw_name: str) -> str:
        """Sanitize a filename for portable archives (strips control chars, separators, and traversal)."""
        cleaned = "".join(
            "_" if (ord(ch) < 32 or ord(ch) == 127 or ch in ("/", "\\", ":")) else ch
            for ch in (raw_name or "")
        ).strip()
        while ".." in cleaned:
            cleaned = cleaned.replace("..", "_")
        # Prevent hidden traversal names or empty results
        cleaned = cleaned.lstrip(".")
        if not cleaned or cleaned in (".", ".."):
            return "media"
        return cleaned

    @classmethod
    def _media_target(cls, media_dir: Path, source: Path, claimed: set[str]) -> Path:
        """Pick a free destination name, keeping distinct same-named files side by side."""
        name = cls._sanitize_archive_filename(source.name)
        target = media_dir / name
        target_is_same = (
            not target.is_symlink()
            and target.is_file()
            and cls._files_identical(target, source)
        )
        if name in claimed or ((target.is_file() or target.is_symlink()) and not target_is_same):
            stem, suffix = os.path.splitext(name)
            index = 2
            while True:
                candidate = f"{stem}_{index}{suffix}"
                candidate_path = media_dir / candidate
                if candidate not in claimed and not candidate_path.is_file() and not candidate_path.is_symlink():
                    return candidate_path
                if (
                    candidate not in claimed
                    and not candidate_path.is_symlink()
                    and candidate_path.is_file()
                    and cls._files_identical(candidate_path, source)
                ):
                    return candidate_path
                index += 1
        return target

    def save_project(
        self,
        file_path: str | Path,
        cues: list[Cue],
        current_index: int = -1,
        settings: dict[str, Any] | None = None,
        surfaces: list[Any] | None = None,
        media_map: dict[str, str] | None = None,
    ) -> bool:
        """Save show cues, project state, and virtual surfaces to a .blindcue JSON file.

        ``media_map`` (absolute source → relative path), when given, makes the
        saved cues reference archived copies instead of the original paths.

        Returns True on success, False on error.
        """
        path = Path(file_path)
        try:
            eff_settings = dict(settings or {})
            if surfaces is not None:
                eff_settings["surfaces"] = [
                    s.to_dict() if hasattr(s, "to_dict") else s for s in surfaces
                ]

            project_dir = path.parent.resolve()
            media_dir_root = self.media_dir_for(path).resolve()
            cue_dicts = [cue.to_dict() for cue in cues]
            for cue, item in zip(cues, cue_dicts):
                if cue.media_type == MediaType.GROUP or not cue.file_path:
                    continue
                if media_map:
                    relative = media_map.get(self._absolute_media_key(cue.file_path))
                    if relative:
                        item["file_path"] = relative
                        continue
                # Keep paths inside <project>_media/ (e.g. optimized/ copies) portable automatically
                try:
                    resolved_fp = Path(cue.file_path).expanduser().resolve()
                    if resolved_fp.is_relative_to(media_dir_root):
                        item["file_path"] = resolved_fp.relative_to(project_dir).as_posix()
                except (OSError, ValueError):
                    pass

            project_data: dict[str, Any] = {
                "app": APP_NAME,
                "schema_version": SCHEMA_VERSION,
                "saved_at": datetime.now().isoformat(),
                "project_name": path.stem,
                "current_cue_index": current_index,
                "cues_count": len(cues),
                "settings": eff_settings,
                "surfaces": eff_settings.get("surfaces", []),
                "cues": cue_dicts,
            }

            self._atomic_write_json(path, project_data)
            logger.info("[PROJECT] Successfully saved show to: %s (%d cues)", path, len(cues))
            return True
        except Exception:
            logger.exception("[PROJECT] Failed to save show to %s", path)
            return False

    def save_project_bundled(
        self,
        file_path: str | Path,
        cues: list[Cue],
        current_index: int = -1,
        settings: dict[str, Any] | None = None,
        surfaces: list[Any] | None = None,
    ) -> tuple[bool, list[str], int]:
        """Save the show as a self-contained folder (media copied next to it).

        Returns ``(saved, problems, copied)``.
        """
        media_map, problems = self.import_media(cues, file_path)
        project = Path(file_path)
        media_dir = project.parent / f"{project.stem}{MEDIA_DIR_SUFFIX}"
        claimed = {Path(rel).name for rel in media_map.values()}

        eff_settings = copy.deepcopy(settings) if isinstance(settings, dict) else {}
        layer0 = eff_settings.get("layer0_image")
        if (
            isinstance(layer0, str)
            and layer0
            and layer0 != BLACK_TAPPO_TOKEN
            and os.path.isfile(layer0)
        ):
            rel_l0 = self._archive_single_file(
                layer0, "Layer 0 (Tappo)", media_dir, media_map, claimed, problems
            )
            if rel_l0:
                eff_settings["layer0_image"] = rel_l0

        surf_dicts: list[Any] | None = None
        if surfaces is not None:
            surf_dicts = [
                copy.deepcopy(s.to_dict() if hasattr(s, "to_dict") else s)
                for s in surfaces
            ]
        elif isinstance(eff_settings.get("surfaces"), list):
            surf_dicts = copy.deepcopy(eff_settings["surfaces"])

        if surf_dicts is not None:
            for sd in surf_dicts:
                if isinstance(sd, dict):
                    mask_p = sd.get("mask_image_path")
                    if isinstance(mask_p, str) and mask_p and os.path.isfile(mask_p):
                        rel_mask = self._archive_single_file(
                            mask_p,
                            f"Maschera superficie '{sd.get('name', 'surface')}'",
                            media_dir,
                            media_map,
                            claimed,
                            problems,
                        )
                        if rel_mask:
                            sd["mask_image_path"] = rel_mask
            eff_settings["surfaces"] = surf_dicts

        saved = self.save_project(
            file_path,
            cues,
            current_index=current_index,
            settings=eff_settings,
            surfaces=surf_dicts,
            media_map=media_map,
        )
        return saved, problems, len(media_map)

    def load_project(
        self, file_path: str | Path
    ) -> tuple[list[Cue], int, dict[str, Any]]:
        """Load show cues and project state from a .blindcue JSON file.

        Returns (cues, current_index, settings).
        Raises ValueError or IOError if the file is invalid.
        """
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Project file not found: {path}")

        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)

            if not isinstance(data, dict):
                raise ValueError("Corrupted show file: root is not a dictionary.")  # noqa: TRY004 - contratto pubblico load_project

            # Validate app compatibility
            app_id = data.get("app")
            if app_id != APP_NAME:
                logger.warning("[PROJECT] File app tag '%s' differs from '%s'", app_id, APP_NAME)

            current_index = data.get("current_cue_index", -1)
            try:
                if isinstance(current_index, bool):
                    raise TypeError("bool is not a valid cue index")
                current_index = int(current_index)
            except (TypeError, ValueError, OverflowError):
                logger.warning("[PROJECT] Invalid current_cue_index %r, defaulting to -1", current_index)
                current_index = -1

            settings = data.get("settings", {})
            if not isinstance(settings, dict):
                logger.warning("[PROJECT] Invalid settings block (%s), ignoring", type(settings).__name__)
                settings = {}
            if "surfaces" in data and "surfaces" not in settings:
                settings["surfaces"] = data["surfaces"]
            raw_cues = data.get("cues", [])
            if not isinstance(raw_cues, list):
                logger.warning("[PROJECT] Invalid cues block (%s), ignoring", type(raw_cues).__name__)
                raw_cues = []

            loaded_cues: list[Cue] = []
            proj_dir = path.parent.resolve()

            # Resolve optional relative asset paths inside settings safely (Layer 0 & surface masks)
            def _resolve_relative_asset(raw_path: Any, *, allow_black_tappo: bool = False) -> Any:
                if allow_black_tappo and isinstance(raw_path, str) and raw_path.strip() == BLACK_TAPPO_TOKEN:
                    return BLACK_TAPPO_TOKEN
                if not isinstance(raw_path, str) or not raw_path.strip():
                    return raw_path
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_path):
                    logger.warning("[PROJECT] Dropped asset path with control chars: %r", raw_path)
                    return ""
                p = Path(raw_path)
                if p.is_absolute():
                    return raw_path
                if (len(raw_path) >= 2 and raw_path[0].isalpha() and raw_path[1] == ":") or raw_path.startswith("\\"):
                    logger.warning("[PROJECT] Dropped rooted/drive asset path: %r", raw_path)
                    return ""
                normalized = raw_path.replace("\\", "/")
                try:
                    candidate = (proj_dir / Path(normalized)).resolve()
                except (OSError, ValueError):
                    return ""
                if not candidate.is_relative_to(proj_dir):
                    logger.warning("[PROJECT] Dropped traversal/symlink asset path: %r", raw_path)
                    return ""
                if candidate.is_file():
                    return str(candidate)
                return raw_path

            if "layer0_image" in settings:
                settings["layer0_image"] = _resolve_relative_asset(
                    settings.get("layer0_image"), allow_black_tappo=True
                )
            if isinstance(settings.get("surfaces"), list):
                for sd in settings["surfaces"]:
                    if isinstance(sd, dict) and sd.get("mask_image_path"):
                        sd["mask_image_path"] = _resolve_relative_asset(sd["mask_image_path"])

            for item in raw_cues:
                try:
                    cue = Cue.from_dict(item, project_root=proj_dir)
                    if not cue.media_type.has_file:
                        # Groups and action cues have no media file: always LOADED
                        cue.status = CueStatus.LOADED
                        loaded_cues.append(cue)
                        continue

                    # Check if file exists at recorded absolute path
                    file_p = Path(cue.file_path)
                    if not file_p.is_file():
                        # Normalize Windows backslashes when falling back on POSIX
                        fallback_name = Path(cue.file_path.replace("\\", "/")).name
                        if fallback_name in ("", ".", ".."):
                            cue.status = CueStatus.OFFLINE
                            loaded_cues.append(cue)
                            continue
                        # Attempt safe resolution by base filename in project folder
                        base_candidate = (proj_dir / fallback_name).resolve()
                        if not base_candidate.is_relative_to(proj_dir):
                            raise ValueError(
                                f"Path traversal detected: '{fallback_name}' resolves outside project root '{proj_dir}'"
                            )
                        if base_candidate.is_file():
                            cue.file_path = str(base_candidate)
                        else:
                            # A bundle saved with absolute paths: its copy sits
                            # in <name>_media/ next to the show.
                            media_candidate = (self.media_dir_for(path) / fallback_name).resolve()
                            if media_candidate.is_relative_to(proj_dir) and media_candidate.is_file():
                                cue.file_path = str(media_candidate)

                    # Reset LIVE or PREVIZ runtime status to OFFLINE or LOADED
                    cue.status = CueStatus.LOADED if Path(cue.file_path).is_file() else CueStatus.OFFLINE
                    loaded_cues.append(cue)
                except Exception as cue_exc:  # noqa: BLE001 - una cue corrotta non blocca il caricamento
                    # A single corrupted/traversal cue must never abort the whole show load
                    logger.warning("[PROJECT] Skipping invalid cue item: %s (%s)", item, cue_exc)

            logger.info("[PROJECT] Loaded %d cues from %s", len(loaded_cues), path)
            return loaded_cues, current_index, settings

        except json.JSONDecodeError as exc:
            logger.error("[PROJECT] JSON decode error in %s: %s", path, exc)
            raise ValueError(f"Invalid JSON format in {path}: {exc}") from exc
        except Exception:
            logger.exception("[PROJECT] Failed to load %s", path)
            raise

    # ── Autosave & Crash Recovery ─────────────────────────────────────

    def build_autosave_payload(
        self,
        cues: list[Cue],
        current_index: int = -1,
        active_project_path: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build the crash-recovery payload in memory.

        This must be called from the GUI thread: it reads the live ``cues``
        objects (which are mutated by the GUI thread) and produces a plain,
        deeply-serialized ``dict`` snapshot with no disk I/O.  The returned
        payload can then be handed to a worker thread for the actual write.
        """
        return {
            "app": APP_NAME,
            "schema_version": SCHEMA_VERSION,
            "saved_at": datetime.now().isoformat(),
            "clean_exit": False,  # Marked as false during runtime; set to true on clean shutdown
            "active_project_path": active_project_path,
            "current_cue_index": current_index,
            "cues_count": len(cues),
            "settings": copy.deepcopy(settings) if settings else {},
            "cues": [cue.to_dict() for cue in cues],
        }

    def write_autosave_payload(self, payload: dict[str, Any]) -> bool:
        """Atomically persist a pre-built recovery payload.

        Safe to call from any thread: it only touches the filesystem (atomic
        write via ``_atomic_write_json``) and never reads GUI state.
        """
        try:
            self._ensure_dirs()
            self._atomic_write_json(self.autosave_file, payload)
            logger.debug("[AUTOSAVE] Saved %d cues to %s", payload.get("cues_count", 0), self.autosave_file)
            return True
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("[AUTOSAVE] Autosave failed: %s", exc)
            return False

    def autosave(
        self,
        cues: list[Cue],
        current_index: int = -1,
        active_project_path: str | None = None,
        settings: dict[str, Any] | None = None,
    ) -> bool:
        """Perform a synchronous automatic save with recovery metadata."""
        try:
            payload = self.build_autosave_payload(
                cues,
                current_index=current_index,
                active_project_path=active_project_path,
                settings=settings,
            )
        except Exception as exc:
            logger.warning("[AUTOSAVE] Autosave payload build failed: %s", exc, exc_info=True)
            return False
        return self.write_autosave_payload(payload)

    def mark_clean_exit(self) -> None:
        """Mark the autosave state as cleanly closed so no crash prompt is shown next time."""
        try:
            if self.autosave_file.is_file():
                with open(self.autosave_file, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    return
                data["clean_exit"] = True
                data["exit_at"] = datetime.now().isoformat()
                self._atomic_write_json(self.autosave_file, data)
                logger.info("[PROJECT] Marked session clean exit")
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("[PROJECT] Could not mark clean exit: %s", exc)

    def check_crash_recovery(self) -> dict[str, Any] | None:
        """Check if an unclosed session exists that can be recovered.

        Returns the recovery dictionary if an abnormal termination was detected,
        or None if previous session was clean or nonexistent.
        """
        if not self.autosave_file.is_file():
            return None

        try:
            with open(self.autosave_file, encoding="utf-8") as f:
                data = json.load(f)

            if not isinstance(data, dict):
                return None

            # If clean_exit is explicitly True, no crash occurred
            if data.get("clean_exit") is True:
                return None

            cues_list = data.get("cues", [])
            if not isinstance(cues_list, list) or not cues_list:
                return None

            logger.info("[PROJECT] Unclean session found! (saved_at: %s, cues: %d)",
                        data.get("saved_at"), len(cues_list))
            return data
        except (OSError, ValueError, TypeError) as exc:
            logger.warning("[PROJECT] Failed to read autosave for recovery check: %s", exc)
            return None

    def discard_autosave(self) -> Path | None:
        """Set the autosave aside instead of deleting it (the operator said "no").

        A reflex answer must never destroy a show: the file becomes
        ``autosave.discarded.json`` (replacing an older discarded one) and can
        still be opened by hand. Returns the new path, or None.
        """
        target = self.autosave_file.with_name("autosave.discarded.json")
        try:
            if self.autosave_file.is_file():
                self.autosave_file.replace(target)
                logger.info("[PROJECT] Autosave set aside as %s", target)
                return target
        except OSError as exc:
            logger.warning("[PROJECT] Could not set the autosave aside: %s", exc)
        return None

    def clear_autosave(self) -> None:
        """Remove the autosave file."""
        try:
            if self.autosave_file.is_file():
                self.autosave_file.unlink()
                logger.info("[PROJECT] Cleared autosave file")
        except OSError as exc:
            logger.warning("[PROJECT] Could not delete autosave file: %s", exc)

