"""Persistence & Crash Recovery mixin for MainWindow."""

from __future__ import annotations

import warnings

from models.output_config import OutputConfig

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _PersistenceMixin:
    # Last opened/saved projects, most recent first. Kept in QSettings (not in
    # the project file) so the list survives across sessions and machines.
    _RECENT_PROJECTS_KEY = "file/recent_projects"
    _RECENT_PROJECTS_LIMIT = 5

    def _output_settings(self) -> dict[str, str]:
        """Return the persistable output routing block, if hardware is wired."""
        if self._device_mgr is None:
            return {}
        return {"mode": self._device_mgr.get_output_mode()}

    def _apply_output_settings(self, settings: object) -> None:
        """Restore the output routing stored in a project or autosave payload."""
        if self._device_mgr is None or not isinstance(settings, dict):
            return
        raw = settings.get("output")
        if not raw:
            return
        mode = OutputConfig.from_dict(raw).mode
        if not self._device_mgr.set_output_mode(mode):
            logger.warning(
                "[PROJECT] Modalità uscita '%s' non applicabile con gli schermi attuali", mode
            )

    def _countdown_settings(self) -> dict[str, Any]:
        """Return the persistable CountdownConfig dictionary, if wired."""
        ctrl = getattr(self, "_countdown_ctrl", None)
        if ctrl is None or not hasattr(ctrl, "config"):
            return {}
        try:
            return ctrl.config().to_dict()
        except Exception as exc:  # noqa: BLE001 - persistenza timer best-effort
            logger.warning("[PROJECT] Cannot serialize countdown config: %s", exc)
            return {}

    def _apply_countdown_settings(self, settings: object) -> None:
        """Restore the CountdownConfig from a project or autosave (always disarmed)."""
        ctrl = getattr(self, "_countdown_ctrl", None)
        if ctrl is None or not hasattr(ctrl, "set_config"):
            return
        try:
            from engine.countdown_engine import CountdownConfig

            raw = settings.get("countdown") if isinstance(settings, dict) else None
            cfg = CountdownConfig.from_dict(raw if isinstance(raw, dict) else None)
            ctrl.set_config(cfg)
            dlg = getattr(self, "_countdown_dialog", None)
            if dlg is not None and hasattr(dlg, "load_config"):
                dlg.load_config(cfg)
        except Exception as exc:  # noqa: BLE001 - ripristino timer non fatale
            logger.warning("[PROJECT] Cannot restore countdown config: %s", exc)

    def _auto_save(self) -> None:
        go_timer = getattr(self, "_go_autosave_timer", None)
        if go_timer is not None and go_timer.isActive():
            go_timer.stop()
        if not (self._cues or self._layer0_image):
            return
        if self._autosave_in_progress:
            # A previous background write is still running: remember to re-run
            # once it finishes so the latest state is never lost.
            self._autosave_retry_pending = True
            return
        try:
            if not self._live_mode and not getattr(self._undo, "restoring", False):
                self._apply_inspector_to_cue()
            settings: dict[str, Any] = {"layer0_image": self._layer0_image} if self._layer0_image else {}
            settings["surfaces"] = [s.to_dict() for s in self._surfaces]
            output = self._output_settings()
            if output:
                settings["output"] = output
            countdown_cfg = self._countdown_settings()
            if countdown_cfg:
                settings["countdown"] = countdown_cfg
            payload = self._project_manager.build_autosave_payload(
                self._cues,
                current_index=self._current_index,
                active_project_path=self._current_project_path,
                settings=settings,
            )
        except Exception as exc:
            logger.warning("[AUTOSAVE] Auto-save payload error: %s", exc, exc_info=True)
            return

        self._autosave_in_progress = True
        worker = _AutosaveWorker(self._project_manager, payload)
        worker.signals.finished.connect(self._on_autosave_finished)
        self._autosave_worker = worker  # keep alive until finished is delivered
        self._autosave_pool.start(worker)

    def _on_autosave_finished(self) -> None:
        """Clear the in-flight flag and flush any autosave that was deferred."""
        self._autosave_worker = None
        self._autosave_in_progress = False
        if self._autosave_retry_pending:
            self._autosave_retry_pending = False
            self._auto_save()

    def _check_crash_recovery(self) -> None:
        if self._cues:
            return
        recovery = self._project_manager.check_crash_recovery()
        if not recovery:
            return

        saved_at = recovery.get("saved_at", "sconosciuto")
        cues_count = recovery.get("cues_count", len(recovery.get("cues", [])))
        box = QMessageBox(
            QMessageBox.Icon.Question,
            "BlindCue — Ripristino Sessione (Crash Recovery)",
            f"È stata rilevata una sessione precedente interrotta o non salvata!\n\n"
            f"• Data ultimo autosave: {saved_at}\n"
            f"• Cue recuperabili: {cues_count}\n\n"
            f"Vuoi ripristinare il progetto da dove era stato interrotto?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        box.setDefaultButton(QMessageBox.StandardButton.Yes)
        # A reflex Esc restores (nothing is lost); only "No" sets the show aside.
        box.setEscapeButton(QMessageBox.StandardButton.Yes)
        box.exec()
        reply = box.standardButton(box.clickedButton())

        if reply == QMessageBox.StandardButton.Yes:
            self._cues.clear()
            for item in recovery.get("cues", []):
                try:
                    cue = Cue.from_dict(item)
                    self._ensure_text_cues_rendered([cue])
                    if not cue.media_type.has_file:
                        cue.status = CueStatus.LOADED
                    else:
                        cue.status = CueStatus.LOADED if os.path.isfile(cue.file_path) else CueStatus.OFFLINE
                    self._cues.append(cue)
                except Exception as exc:  # noqa: BLE001 - recovery cue best-effort
                    logger.warning("[RECOVERY] Error recovering cue: %s", exc)
            raw_idx = recovery.get("current_cue_index", -1)
            try:
                idx_val = int(raw_idx)
            except (TypeError, ValueError):
                idx_val = -1
            if not self._cues:
                self._current_index = -1
            elif 0 <= idx_val < len(self._cues):
                self._current_index = idx_val
            else:
                self._current_index = 0
            self._live_resume_id = None
            self._live_design_dirty = False
            self._last_selection_sig = None
            self._played_ids.clear()
            self._released_groups.clear()  # cue ids repeat between shows
            self._checklist_ticks = {}
            self._current_project_path = recovery.get("active_project_path")
            self._project_bundled = bool(self._current_project_path) and \
                self._project_manager.uses_media_archive(self._current_project_path, self._cues)

            rec_settings = recovery.get("settings", {})
            lay0 = rec_settings.get("layer0_image") if isinstance(rec_settings, dict) else None
            if lay0 == "__black__" or (isinstance(lay0, str) and lay0 and os.path.isfile(lay0)):
                self.set_layer0_image(lay0)
            else:
                self._on_reset_layer0()
            surfaces_raw = rec_settings.get("surfaces") if isinstance(rec_settings, dict) else None
            if isinstance(surfaces_raw, list) and surfaces_raw:
                parsed_surfaces: list[SurfaceDefinition] = []
                for d in surfaces_raw:
                    if not isinstance(d, dict):
                        continue
                    try:
                        parsed_surfaces.append(SurfaceDefinition.from_dict(d))
                    except Exception as exc:  # noqa: BLE001 - recovery surface best-effort
                        logger.warning("[RECOVERY] Error restoring surface: %s", exc)
                self._surfaces = parsed_surfaces or [create_default_surface()]
            else:
                self._surfaces = [create_default_surface()]
            self._output.set_surfaces(self._surfaces)
            if self._output_b is not None:
                self._output_b.set_surfaces(self._surfaces)
            self._inspector.set_available_surfaces(self._surfaces)
            self._apply_output_settings(rec_settings)
            self._apply_countdown_settings(rec_settings)

            self._refresh_cue_list(keep_selection=False)
            if 0 <= self._current_index < len(self._cues):
                self._cue_list.setCurrentRow(self._current_index)
            elif self._cues:
                self._cue_list.setCurrentRow(0)
            self._reset_undo_history()
            self._mark_modified(True)
            self._status_label.setText(f"Sessione ripristinata con successo ({len(self._cues)} cue)")
            logger.info("[RECOVERY] Restored %d cues from autosave", len(self._cues))
        else:
            kept = self._project_manager.discard_autosave()
            if kept is not None:
                self._status_label.setText(f"Sessione precedente messa da parte: {kept}")
            logger.info("[RECOVERY] User discarded autosave recovery (kept as %s)", kept)

    def _confirm_save_if_modified(self, title: str, message: str) -> bool:
        """Prompt user to save dirty state; returns True to continue action or False to abort."""
        if not (self._is_modified and self._cues):
            return True
        ret = QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if ret == QMessageBox.StandardButton.Save:
            return self._on_save_show()
        return ret != QMessageBox.StandardButton.Cancel

    @Slot()
    def _on_new_show(self) -> None:
        if self._live_mode:
            self._status_label.setText(
                "Esci dalla modalità LIVE (F5) prima di creare un nuovo show"
            )
            return
        if not self._confirm_save_if_modified(
            "Nuovo Show",
            "Ci sono modifiche non salvate nel progetto corrente.\nVuoi salvarle prima di creare un nuovo show?",
        ):
            return

        if any(c.status == CueStatus.LIVE for c in self._cues) or bool(self._live_phase_tags):
            self._on_panic()
        cancel_bg = getattr(self, "_cancel_background_workers", None)
        if callable(cancel_bg):
            cancel_bg()
        if hasattr(self, "_waveform_cache"):
            self._waveform_cache.clear()
        if hasattr(self, "_silent_tracks"):
            self._silent_tracks.clear()
        self.show_reset_requested.emit()

        self._cues.clear()
        self._current_index = -1
        self._live_resume_id = None
        self._live_design_dirty = False
        self._last_selection_sig = None
        self._played_ids.clear()
        self._released_groups.clear()  # cue ids repeat between shows
        self._checklist_ticks = {}
        self._suspended_checklist_id = None
        if getattr(self, "_note_banner", None) is not None and self._note_banner.is_shown():
            self._note_banner.dismiss()
        self._current_project_path = None
        self._project_bundled = False
        self._surfaces = [create_default_surface()]
        self._output.set_surfaces(self._surfaces)
        if self._output_b is not None:
            self._output_b.set_surfaces(self._surfaces)
        self._inspector.set_available_surfaces(self._surfaces)
        self._apply_countdown_settings({})
        self._on_reset_layer0()
        self._refresh_cue_list()
        self._reset_idle_preview_ui()
        self._update_inspector(None)
        self._reset_undo_history()
        self._mark_modified(False)
        self._status_label.setText("Nuovo show creato")
        self._auto_save()

    @Slot()
    def _on_open_show(self) -> None:
        if self._live_mode:
            self._status_label.setText(
                "Esci dalla modalità LIVE (F5) prima di aprire un altro show"
            )
            return
        if not self._confirm_save_if_modified(
            "Apri Show",
            "Ci sono modifiche non salvate.\nVuoi salvare prima di aprire un altro show?",
        ):
            return

        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Apri Show BlindCue",
            "",
            "BlindCue Show (*.blindcue *.json);;Tutti i file (*)",
        )
        if not file_path:
            return
        self._open_project_file(file_path)

    # ── Recent projects ───────────────────────────────────────────────

    @staticmethod
    def _settings() -> QSettings:
        """Return the application QSettings store (overridable in tests)."""
        return QSettings("BlindCue", "BlindCue")

    def _recent_projects(self) -> list[str]:
        """Return the recent-project paths, most recent first (never raises)."""
        try:
            raw = self._settings().value(
                self._RECENT_PROJECTS_KEY, [], type=list
            )
        except Exception as exc:  # noqa: BLE001 - a broken settings backend must not block the UI
            logger.warning("[PROJECT] Cannot read recent projects: %s", exc)
            return []
        if not isinstance(raw, (list, tuple)):
            return []
        paths = [str(p) for p in raw if isinstance(p, str) and p.strip()]
        return paths[: self._RECENT_PROJECTS_LIMIT]

    @staticmethod
    def _recent_key(file_path: str) -> str:
        """Normalise a path the way it is stored in the recent list."""
        return str(Path(file_path).expanduser())

    def _remember_recent_project(self, file_path: str) -> None:
        """Move *file_path* to the top of the recent list and persist it."""
        try:
            path = self._recent_key(file_path)
        except Exception:  # noqa: BLE001 - percorso non risolvibile, ignora recent project
            return
        if not path:
            return
        recent = [p for p in self._recent_projects() if p != path]
        recent.insert(0, path)
        recent = recent[: self._RECENT_PROJECTS_LIMIT]
        try:
            self._settings().setValue(self._RECENT_PROJECTS_KEY, recent)
        except Exception as exc:  # noqa: BLE001 - settings recent projects best-effort
            logger.warning("[PROJECT] Cannot store recent projects: %s", exc)

    def _forget_recent_project(self, file_path: str) -> None:
        """Drop one entry (used when the file disappeared from disk)."""
        try:
            gone = {str(file_path), self._recent_key(file_path)}
        except Exception:  # noqa: BLE001 - percorso non risolvibile, rimuovi voce
            gone = {str(file_path)}
        recent = [p for p in self._recent_projects() if p not in gone]
        try:
            self._settings().setValue(self._RECENT_PROJECTS_KEY, recent)
        except Exception as exc:  # noqa: BLE001 - settings recent projects best-effort
            logger.warning("[PROJECT] Cannot update recent projects: %s", exc)

    def _clear_recent_projects(self) -> None:
        """Empty the recent list."""
        try:
            self._settings().remove(self._RECENT_PROJECTS_KEY)
        except Exception as exc:  # noqa: BLE001 - settings recent projects best-effort
            logger.warning("[PROJECT] Cannot clear recent projects: %s", exc)

    def _open_recent_project(self, file_path: str) -> None:
        """Open a project chosen from the recent list, guarding a missing file."""
        if self._live_mode:
            self._status_label.setText(
                "Esci dalla modalità LIVE (F5) prima di aprire un altro show"
            )
            return
        if not os.path.isfile(file_path):
            self._forget_recent_project(file_path)
            QMessageBox.warning(
                self,
                "Progetto non trovato",
                f"Il file non esiste più e verrà rimosso dall'elenco recenti:\n{file_path}",
            )
            return
        if not self._confirm_save_if_modified(
            "Apri Show",
            "Ci sono modifiche non salvate.\nVuoi salvare prima di aprire un altro show?",
        ):
            return
        self._open_project_file(file_path)

    def _ensure_text_cues_rendered(self, cues: list[Cue]) -> None:
        """Re-render cached PNGs for text cues whose image file is missing (GUI thread)."""
        for cue in cues:
            if cue.text_spec and not os.path.isfile(cue.file_path):
                try:
                    from engine.text_render import render_text_png
                    cue.file_path = render_text_png(cue.text_spec)
                    if os.path.isfile(cue.file_path):
                        cue.status = CueStatus.LOADED
                except Exception as exc:  # noqa: BLE001 - rigenerazione text cue non fatale
                    logger.warning("Could not re-render text cue %s: %s", cue.cue_id, exc)

    def _open_project_file(self, file_path: str) -> None:
        """Load *file_path* into the window, restoring every project setting."""
        try:
            cues, current_idx, settings = self._project_manager.load_project(file_path)
            self._ensure_text_cues_rendered(cues)
            if any(c.status == CueStatus.LIVE for c in self._cues) or bool(self._live_phase_tags):
                self._on_panic()
            cancel_bg = getattr(self, "_cancel_background_workers", None)
            if callable(cancel_bg):
                cancel_bg()
            if hasattr(self, "_waveform_cache"):
                self._waveform_cache.clear()
            if hasattr(self, "_silent_tracks"):
                self._silent_tracks.clear()
            self.show_reset_requested.emit()
            self._cues = cues
            if not cues:
                self._current_index = -1
            elif 0 <= current_idx < len(cues):
                self._current_index = current_idx
            else:
                self._current_index = 0
            self._live_resume_id = None
            self._live_design_dirty = False
            self._last_selection_sig = None
            self._played_ids.clear()
            self._released_groups.clear()  # cue ids repeat between shows
            self._checklist_ticks = {}
            self._suspended_checklist_id = None
            if getattr(self, "_note_banner", None) is not None and self._note_banner.is_shown():
                self._note_banner.dismiss()
            self._current_project_path = file_path
            # A show saved as a portable bundle must stay one on the next Ctrl+S.
            self._project_bundled = self._project_manager.uses_media_archive(file_path, cues)

            layer0 = settings.get("layer0_image") if isinstance(settings, dict) else None
            if layer0 == "__black__" or (isinstance(layer0, str) and layer0 and os.path.isfile(layer0)):
                self.set_layer0_image(layer0)
            else:
                self._on_reset_layer0()

            surfaces_raw = settings.get("surfaces") if isinstance(settings, dict) else None
            if isinstance(surfaces_raw, list) and surfaces_raw:
                parsed_surfaces: list[SurfaceDefinition] = []
                for d in surfaces_raw:
                    if not isinstance(d, dict):
                        continue
                    try:
                        parsed_surfaces.append(SurfaceDefinition.from_dict(d))
                    except Exception as exc:  # noqa: BLE001 - ripristino surface non fatale
                        logger.warning("[PROJECT] Error restoring surface: %s", exc)
                self._surfaces = parsed_surfaces or [create_default_surface()]
            else:
                self._surfaces = [create_default_surface()]
            self._output.set_surfaces(self._surfaces)
            if self._output_b is not None:
                self._output_b.set_surfaces(self._surfaces)
            self._inspector.set_available_surfaces(self._surfaces)
            self._apply_output_settings(settings)
            self._apply_countdown_settings(settings)

            self._refresh_cue_list(keep_selection=False)
            if 0 <= self._current_index < len(self._cues):
                self._cue_list.setCurrentRow(self._current_index)
            elif self._cues:
                self._cue_list.setCurrentRow(0)
            self._reset_undo_history()
            self._mark_modified(False)
            self._remember_recent_project(file_path)
            self._status_label.setText(f"Caricato: {Path(file_path).name} ({len(cues)} cue)")
            missing = [
                c.name for c in cues
                if c.media_type.has_file
                and c.file_path
                and not os.path.isfile(c.file_path)
            ]
            if missing:
                shown = "\n".join(f"• {name}" for name in missing[:10])
                more = f"\n… e altre {len(missing) - 10} cue" if len(missing) > 10 else ""
                QMessageBox.warning(
                    self,
                    "File media mancanti",
                    f"{len(missing)} cue puntano a file che non esistono più "
                    "(verranno mostrate come OFFLINE):\n\n"
                    f"{shown}{more}\n\n"
                    "Ricollega i file dalla Cue Inspector prima dello spettacolo.",
                )
            self._auto_save()
        except Exception as exc:
            logger.exception("[PROJECT] Error loading %s", file_path)
            QMessageBox.critical(self, "Errore di Caricamento", f"Impossibile aprire il file:\n{exc}")

    @Slot()
    def _on_save_show(self) -> bool:
        if not self._current_project_path:
            return self._on_save_as_show()
        return self._do_save(self._current_project_path)

    @Slot()
    def _on_save_as_show(self) -> bool:
        suggested = self._current_project_path or "my_show.blindcue"
        file_path, _ = QFileDialog.getSaveFileName(
            self,
            "Salva Show Con Nome",
            suggested,
            "BlindCue Show (*.blindcue);;JSON File (*.json)",
        )
        if not file_path:
            return False
        if not file_path.endswith((".blindcue", ".json")):
            file_path += ".blindcue"
        bundled = self._ask_bundle_media()
        if self._do_save(file_path, bundled=bundled):
            self._project_bundled = bundled
            self._current_project_path = file_path
            return True
        return False

    def _ask_bundle_media(self) -> bool:
        """Ask whether the media files should be copied beside the project."""
        answer = QMessageBox.question(
            self,
            "Salvataggio show",
            "Vuoi copiare i file audio/video dentro la cartella dello show?\n\n"
            "Sì: archivio portatile, lo show si apre anche su un altro PC.\n"
            "No: salva solo i collegamenti ai file originali (nessuna copia).\n\n"
            "In entrambi i casi i file originali non vengono mai modificati.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _do_save(self, file_path: str, *, bundled: bool | None = None) -> bool:
        if not self._live_mode:
            self._apply_inspector_to_cue()
        settings = {"layer0_image": self._layer0_image} if self._layer0_image else {}
        settings["surfaces"] = [s.to_dict() for s in self._surfaces]
        output = self._output_settings()
        if output:
            settings["output"] = output
        countdown_cfg = self._countdown_settings()
        if countdown_cfg:
            settings["countdown"] = countdown_cfg
        problems: list[str] = []
        copied = 0
        use_bundled = self._project_bundled if bundled is None else bool(bundled)
        if use_bundled:
            success, problems, copied = self._project_manager.save_project_bundled(
                file_path,
                self._cues,
                current_index=self._current_index,
                settings=settings,
                surfaces=self._surfaces,
            )
        else:
            success = self._project_manager.save_project(
                file_path,
                self._cues,
                current_index=self._current_index,
                settings=settings,
                surfaces=self._surfaces,
            )
        if success:
            self._mark_modified(False)
            self._remember_recent_project(file_path)
            if copied:
                self._status_label.setText(
                    f"Salvato {Path(file_path).name} con {copied} file media copiati"
                )
            else:
                self._status_label.setText(f"Salvato con successo: {Path(file_path).name}")
            if problems:
                shown = "\n".join(problems[:10])
                more = f"\n… e altri {len(problems) - 10}" if len(problems) > 10 else ""
                QMessageBox.warning(
                    self,
                    "File media non copiati",
                    "Lo show è stato salvato, ma questi file non sono stati "
                    "copiati (restano collegati al percorso originale):\n\n"
                    f"{shown}{more}",
                )
            self._auto_save()
            return True
        QMessageBox.critical(self, "Errore Salvataggio", f"Impossibile salvare il file in:\n{file_path}")
        return False

    @Slot()
    def _on_open_media_optimizer(self) -> None:
        """Open the non-destructive Show Media Optimizer (preparation mode only)."""
        if self._live_mode or self._show_running():
            QMessageBox.information(
                self,
                "Ottimizza Media dello Show",
                "L'ottimizzazione dei file multimediali è disponibile solo a spettacolo fermo "
                "(fuori dalla modalità LIVE e senza cue in riproduzione).",
            )
            return
        if not self._cues:
            QMessageBox.information(
                self,
                "Ottimizza Media dello Show",
                "La scaletta è vuota. Aggiungi prima video o immagini al progetto.",
            )
            return
        if not self._current_project_path:
            ans = QMessageBox.question(
                self,
                "Salva prima il progetto",
                "Per creare la cartella dedicata '<progetto>_media/optimized/' accanto allo show, "
                "salva prima il progetto.\n\nVuoi salvarlo ora?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if ans != QMessageBox.StandardButton.Yes or not self._on_save_as_show():
                return

        from ui.media_optimizer_dialog import MediaOptimizerDialog

        dlg = MediaOptimizerDialog(self._cues, self._current_project_path, self)
        dlg.file_optimized.connect(self._on_show_media_file_optimized)
        dlg.restore_originals_requested.connect(self._on_restore_all_visual_originals)
        dlg.exec()

    @Slot(str, str)
    def _on_show_media_file_optimized(self, src_path: str, opt_path: str) -> None:
        """Relink matching cues to *opt_path* while preserving *original_file_path*."""
        if not os.path.isfile(opt_path):
            return
        abs_src = os.path.abspath(src_path)
        changed_rows: list[int] = []
        for idx, cue in enumerate(self._cues):
            if cue.media_type not in (MediaType.IMAGE, MediaType.VIDEO) or cue.text_spec:
                continue
            cur_abs = os.path.abspath(cue.file_path) if cue.file_path else ""
            orig_abs = os.path.abspath(cue.original_file_path) if cue.original_file_path else ""
            if abs_src in (cur_abs, orig_abs):
                if not cue.original_file_path:
                    cue.original_file_path = cue.file_path
                cue.file_path = opt_path
                cue.status = CueStatus.LOADED
                changed_rows.append(idx)

        if not changed_rows:
            return
        self._media_res_cache.pop(opt_path, None)
        self._refresh_rows_in_place(changed_rows)
        sel = self._selected_cue()
        if sel is not None and os.path.abspath(sel.file_path) == os.path.abspath(opt_path):
            self._render_cue_in_preview(sel, load_image=True)
            row = self._cue_list.currentRow()
            if 0 <= row < len(self._cues):
                self._update_cue_readouts(row, sel)
        self._commit_undo_point()
        self._mark_modified(True)
        if self._current_project_path:
            self._do_save(self._current_project_path)
        self._status_label.setText(
            f"Ottimizzato '{os.path.basename(src_path)}' → {os.path.basename(opt_path)} ({len(changed_rows)} cue aggiornate)"
        )

    @Slot()
    def _on_restore_all_visual_originals(self) -> None:
        """Restore original high-resolution source files for all optimized image/video cues."""
        from ui.media_optimizer_dialog import is_visual_optimized_cue

        restored_rows: list[int] = []
        missing_orig: list[str] = []
        for idx, cue in enumerate(self._cues):
            if not is_visual_optimized_cue(cue) or not cue.original_file_path:
                continue
            if os.path.isfile(cue.original_file_path):
                cue.file_path = cue.original_file_path
                cue.original_file_path = None
                cue.status = CueStatus.LOADED
                restored_rows.append(idx)
            else:
                missing_orig.append(cue.name)

        if restored_rows:
            self._refresh_rows_in_place(restored_rows)
            sel = self._selected_cue()
            if sel is not None:
                self._render_cue_in_preview(sel, load_image=True)
                row = self._cue_list.currentRow()
                if 0 <= row < len(self._cues):
                    self._update_cue_readouts(row, sel)
            self._commit_undo_point()
            self._mark_modified(True)
            if self._current_project_path:
                self._do_save(self._current_project_path)
            self._status_label.setText(
                f"Ripristinati i file originali su {len(restored_rows)} cue"
            )
        if missing_orig:
            QMessageBox.warning(
                self,
                "Alcuni file originali non trovati",
                "Le seguenti cue hanno mantenuto la copia ottimizzata perché il file originale "
                "non è più presente nel percorso originario:\n\n• "
                + "\n• ".join(missing_orig[:10]),
            )

    @Slot()
    def _on_quit(self) -> None:
        self.close()

    def closeEvent(self, event) -> None:
        """Ask to save unsaved changes before the main window closes.

        During a show (LIVE, or something plays or waits) Alt+F4 or a stray
        click on × asks first, with "stay" as the safe default.
        """
        if not self._force_closing and (self._live_mode or self._show_running()):
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                "Chiusura BlindCue",
                "Lo spettacolo è in corso.\nChiudere il programma ferma tutto ciò che è in onda.",
                QMessageBox.StandardButton.NoButton,
                self,
            )
            stay = box.addButton("Resta nel programma", QMessageBox.ButtonRole.RejectRole)
            box.addButton("Chiudi il programma", QMessageBox.ButtonRole.DestructiveRole)
            box.setDefaultButton(stay)
            box.setEscapeButton(stay)
            box.exec()
            if box.clickedButton() is stay:
                event.ignore()
                return
        if not self._force_closing and self._is_modified and self._cues:
            ret = QMessageBox.question(
                self,
                "Chiusura BlindCue",
                "Ci sono modifiche non salvate nel progetto.\nVuoi salvare prima di uscire?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save,
            )
            if ret == QMessageBox.StandardButton.Save:
                if not self._on_save_show():
                    event.ignore()
                    return
            elif ret == QMessageBox.StandardButton.Cancel:
                event.ignore()
                return

        cancel_bg = getattr(self, "_cancel_background_workers", None)
        if callable(cancel_bg):
            cancel_bg()
        else:
            cancel_analyzers = getattr(self, "_cancel_active_analyzers", None)
            if callable(cancel_analyzers):
                cancel_analyzers()
        analysis_pool = getattr(self, "_thread_pool", None)
        if analysis_pool is not None and hasattr(analysis_pool, "waitForDone"):
            analysis_pool.waitForDone(1500)
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
            for sig in (app.focusWindowChanged, app.applicationStateChanged):
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", RuntimeWarning)
                        sig.disconnect(self._schedule_focus_check)
                except (RuntimeError, TypeError):
                    pass
        # Stop the periodic autosave, flush any debounced GO autosave, and wait
        # for any in-flight background write to finish, so a late worker cannot
        # overwrite the clean-exit marker and trigger a spurious crash-recovery
        # prompt on the next launch.
        for t in getattr(self, "_director_check_timers", ()) or ():
            try:
                t.stop()
            except RuntimeError:
                pass
        autosave_timer = getattr(self, "_autosave_timer", None)
        if autosave_timer is not None:
            autosave_timer.stop()
        if hasattr(self, "_flush_pending_go_autosave"):
            self._flush_pending_go_autosave()
        self._autosave_retry_pending = False
        autosave_pool = getattr(self, "_autosave_pool", None)
        if autosave_pool is not None:
            autosave_pool.waitForDone(5000)
        self._project_manager.mark_clean_exit()
        self._output.force_close()
        output_b = getattr(self, "_output_b", None)
        if output_b is not None:
            output_b.force_close()
        event.accept()
