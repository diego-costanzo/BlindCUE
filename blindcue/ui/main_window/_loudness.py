"""EBU R128 Loudness Normalization & Jam / Contest Mode mixin for MainWindow."""

from __future__ import annotations

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _LoudnessMixin:
    @Slot(bool)
    def _set_jam_mode(self, enabled: bool) -> None:
        """Toggle global Jam / Contest EBU R128 auto-gain normalization mode."""
        enabled = bool(enabled)
        if self._jam_mode_active == enabled:
            return
        self._jam_mode_active = enabled
        act_jam = getattr(self, "_act_jam_mode", None)
        if act_jam is not None:
            act_jam.blockSignals(True)
            act_jam.setChecked(enabled)
            act_jam.blockSignals(False)
        btn_jam = getattr(self, "_btn_jam_mode", None)
        if btn_jam is not None:
            btn_jam.blockSignals(True)
            btn_jam.set_active(enabled, silent=True)
            btn_jam.blockSignals(False)

        if enabled:
            self._status_label.setText("MODALITÀ JAM / CONTEST ATTIVA — Auto-Gain EBU R128 (-16 LUFS) abilitato su tutti i canali")
            for c in self._cues:
                if c.media_type in (MediaType.VIDEO, MediaType.AUDIO) and c.loudness_lufs is None:
                    self._launch_loudness_scan(c)
        else:
            self._status_label.setText("MODALITÀ JAM / CONTEST DISATTIVATA — Ripristinati livelli originali delle cue")

        # Hot-update active live / test players
        for c in self._cues:
            if c.status == CueStatus.LIVE or self._selected_cue() is c:
                self.live_automation_updated.emit(c)

    def _ensure_loudness_state(self) -> None:
        """Fallback initializer for standalone mixin hosts in isolated unit tests."""
        if not hasattr(self, "_active_loudness_jobs"):
            self._active_loudness_jobs: dict[int, Any] = {}
        if not hasattr(self, "_active_scan_job_ids"):
            self._active_scan_job_ids: dict[str, int] = {}
        if not hasattr(self, "_active_dynamics_job_ids"):
            self._active_dynamics_job_ids: dict[str, int] = {}
        if not hasattr(self, "_pending_loudness_scans"):
            self._pending_loudness_scans: dict[str, list[int]] = {}
        if not hasattr(self, "_pending_dynamics_job"):
            self._pending_dynamics_job: tuple[int, int, str] | None = None
        if not hasattr(self, "_dynamics_gen"):
            self._dynamics_gen: int = 0

    def _find_cue_by_id(self, cue_id: int) -> Cue | None:
        return next((c for c in self._cues if c.cue_id == cue_id), None)

    def _is_loudness_host_alive(self) -> bool:
        alive_fn = getattr(self, "_is_widget_alive", None)
        if callable(alive_fn):
            return bool(alive_fn())
        return True

    def _cancel_active_loudness_jobs(self) -> None:
        """Cancel and disconnect all in-flight loudness scan and dynamics jobs."""
        self._ensure_loudness_state()
        self._dynamics_gen += 1
        self._pending_dynamics_job = None
        self._pending_loudness_scans.clear()
        self._active_scan_job_ids.clear()
        self._active_dynamics_job_ids.clear()
        jobs = list(self._active_loudness_jobs.values())
        self._active_loudness_jobs.clear()
        for job in jobs:
            cancel_fn = getattr(job, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn()
                except Exception:
                    logger.debug("[LOUDNESS] Could not cancel background job", exc_info=True)
            sigs = getattr(job, "signals", None)
            if sigs is None:
                continue
            for sig_name, slot in (
                ("finished", self._on_loudness_scan_finished),
                ("error", self._on_loudness_scan_error),
                ("finished", self._on_dynamics_opt_finished),
                ("error", self._on_dynamics_opt_error),
            ):
                sig = getattr(sigs, sig_name, None)
                if sig is None:
                    continue
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        if self._is_loudness_host_alive():
            inspector = getattr(self, "_inspector", None)
            if inspector is not None and hasattr(inspector, "set_loudness_busy"):
                try:
                    inspector.set_loudness_busy(False)
                except RuntimeError:
                    pass

    def _launch_loudness_scan(self, cue: Cue) -> None:
        """Launch background EBU R128 loudness analysis for *cue* (thread-safe QueuedConnection)."""
        if not (cue.media_type in (MediaType.VIDEO, MediaType.AUDIO) and os.path.isfile(cue.file_path)):
            return
        self._ensure_loudness_state()
        fpath = cue.file_path
        already_running = fpath in self._pending_loudness_scans
        waiting = self._pending_loudness_scans.setdefault(fpath, [])
        if cue.cue_id not in waiting:
            waiting.append(cue.cue_id)
        if self._selected_cue() is cue:
            self._inspector.set_loudness_busy(True, mode="scan")
        if already_running:
            return

        scanner = LoudnessScanner(fpath, target_lufs=-16.0)
        job_id = id(scanner)
        self._active_loudness_jobs[job_id] = scanner
        self._active_scan_job_ids[fpath] = job_id
        scanner.signals.finished.connect(
            self._on_loudness_scan_finished, Qt.ConnectionType.QueuedConnection
        )
        scanner.signals.error.connect(
            self._on_loudness_scan_error, Qt.ConnectionType.QueuedConnection
        )
        self._thread_pool.start(scanner)

    @Slot(str, float, float, float)
    def _on_loudness_scan_finished(self, fpath: str, lufs: float, peak: float, gain_db: float) -> None:
        if not self._is_loudness_host_alive():
            return
        self._ensure_loudness_state()
        job_id = self._active_scan_job_ids.pop(fpath, None)
        if job_id is not None:
            self._active_loudness_jobs.pop(job_id, None)
        cue_ids = self._pending_loudness_scans.pop(fpath, [])
        if self._pending_dynamics_job is None:
            self._inspector.set_loudness_busy(False)
            sel = self._selected_cue()
            if sel is not None and sel.original_file_path:
                self._inspector.set_loudness_optimized(True)
        sign = "+" if gain_db > 0 else ""
        for cid in cue_ids:
            cue = self._find_cue_by_id(cid)
            if cue is None or cue.file_path != fpath:
                continue
            cue.loudness_lufs = lufs
            cue.true_peak_dbfs = peak
            cue.auto_gain_db = gain_db
            if self._selected_cue() is cue:
                self._inspector.set_loudness_result(lufs, peak, gain_db)
                self._status_label.setText(
                    f"Analisi Loudness per '{cue.name}': {lufs:.1f} LUFS (Peak {peak:.1f} dBFS → Gain {sign}{gain_db:.1f} dB)"
                )
            if cue.normalize_audio or self._jam_mode_active:
                self.live_automation_updated.emit(cue)

    @Slot(str, str)
    def _on_loudness_scan_error(self, fpath: str, err: str) -> None:
        if not self._is_loudness_host_alive():
            return
        self._ensure_loudness_state()
        job_id = self._active_scan_job_ids.pop(fpath, None)
        if job_id is not None:
            self._active_loudness_jobs.pop(job_id, None)
        cue_ids = self._pending_loudness_scans.pop(fpath, [])
        if self._pending_dynamics_job is None:
            self._inspector.set_loudness_busy(False)
            sel_cur = self._selected_cue()
            if sel_cur is not None and sel_cur.original_file_path:
                self._inspector.set_loudness_optimized(True)
        sel = self._selected_cue()
        if sel is not None and sel.cue_id in cue_ids:
            self._status_label.setText(f"Analisi Loudness non riuscita per '{sel.name}': {err}")

    @Slot()
    def _on_scan_loudness_requested(self) -> None:
        cue = self._selected_cue()
        if cue is not None and cue.media_type in (MediaType.VIDEO, MediaType.AUDIO):
            self._status_label.setText(f"Scansione Loudness EBU R128 per '{cue.name}' in corso...")
            self._launch_loudness_scan(cue)

    @Slot(bool)
    def _on_normalize_cue_toggled(self, checked: bool) -> None:
        cue = self._selected_cue()
        if cue is None or cue.media_type not in (MediaType.VIDEO, MediaType.AUDIO):
            return
        cue.normalize_audio = checked
        if checked and cue.loudness_lufs is None:
            self._status_label.setText(f"Calcolo guadagno EBU R128 per '{cue.name}'...")
            self._launch_loudness_scan(cue)
        else:
            self.live_automation_updated.emit(cue)
        if hasattr(self, "_commit_undo_point"):
            self._commit_undo_point()
        self._mark_modified(True)
        if hasattr(self, "_auto_save"):
            self._auto_save()

    @Slot()
    def _on_optimize_dynamics_requested(self) -> None:
        if getattr(self, "_live_mode", False):
            self._status_label.setText(
                "Esci dalla modalità LIVE (F5) prima di ottimizzare la dinamica."
            )
            return
        cue = self._selected_cue()
        if cue is None or cue.media_type not in (MediaType.VIDEO, MediaType.AUDIO):
            return
        if not os.path.isfile(cue.file_path):
            self._status_label.setText("File sorgente non trovato per l'ottimizzazione dinamica.")
            return

        self._ensure_loudness_state()
        self._dynamics_gen += 1
        gen = self._dynamics_gen
        src_path = cue.file_path
        self._pending_dynamics_job = (gen, cue.cue_id, src_path)

        self._inspector.set_loudness_busy(True, mode="optimize")
        self._status_label.setText(
            f"Compressione dinamica e normalizzazione EBU R128 per '{cue.name}' in corso..."
        )

        optimizer = DynamicsOptimizer(src_path, target_lufs=-16.0)
        job_id = id(optimizer)
        self._active_loudness_jobs[job_id] = optimizer
        self._active_dynamics_job_ids[src_path] = job_id
        optimizer.signals.finished.connect(
            self._on_dynamics_opt_finished, Qt.ConnectionType.QueuedConnection
        )
        optimizer.signals.error.connect(
            self._on_dynamics_opt_error, Qt.ConnectionType.QueuedConnection
        )
        self._thread_pool.start(optimizer)

    @Slot()
    def _on_cancel_dynamics_requested(self) -> None:
        """Cancel the pending dynamics optimization so ffmpeg stops and its result is discarded."""
        self._ensure_loudness_state()
        self._dynamics_gen += 1
        prev_job = self._pending_dynamics_job
        self._pending_dynamics_job = None
        if prev_job is not None:
            job_id = self._active_dynamics_job_ids.pop(prev_job[2], None)
            if job_id is not None:
                optimizer = self._active_loudness_jobs.pop(job_id, None)
                cancel_fn = getattr(optimizer, "cancel", None)
                if callable(cancel_fn):
                    cancel_fn()
        self._inspector.set_loudness_busy(False)
        sel = self._selected_cue()
        if sel is not None:
            has_orig = bool(sel.original_file_path)
            self._inspector.btn_restore_original.setVisible(has_orig)
            self._inspector.btn_restore_original.setEnabled(has_orig)
        self._status_label.setText("Ottimizzazione dinamica annullata.")

    @Slot(str, str)
    def _on_dynamics_opt_finished(self, orig_path: str, opt_path: str) -> None:
        if not self._is_loudness_host_alive():
            return
        self._ensure_loudness_state()
        job_id = self._active_dynamics_job_ids.pop(orig_path, None)
        if job_id is not None:
            self._active_loudness_jobs.pop(job_id, None)
        job = self._pending_dynamics_job
        if job is None or job[0] != self._dynamics_gen or job[2] != orig_path:
            # Cancelled or superseded by a newer request: discard safely.
            return
        self._pending_dynamics_job = None
        self._inspector.set_loudness_busy(False)

        cue = self._find_cue_by_id(job[1])
        if cue is None:
            return
        if cue.original_file_path is None:
            cue.original_file_path = orig_path
        cue.file_path = opt_path
        cue.loudness_lufs = -16.0
        cue.true_peak_dbfs = -1.5
        cue.auto_gain_db = 0.0
        cue.normalize_audio = True

        if self._selected_cue() is cue:
            self._inspector.set_loudness_result(-16.0, -1.5, 0.0)
            self._inspector.chk_normalize_cue.blockSignals(True)
            self._inspector.chk_normalize_cue.setChecked(True)
            self._inspector.chk_normalize_cue.blockSignals(False)
            self._inspector.set_loudness_optimized(True)
            self._request_waveform(cue)
            self._render_cue_in_preview(cue, load_image=False)

        self._status_label.setText(
            f"Dinamica ottimizzata con successo per '{cue.name}' (-16 LUFS, Limiter -1.5 dBFS)"
        )
        if hasattr(self, "_commit_undo_point"):
            self._commit_undo_point()
        self._mark_modified(True)
        if hasattr(self, "_auto_save"):
            self._auto_save()
        self.live_automation_updated.emit(cue)

    @Slot(str, str)
    def _on_dynamics_opt_error(self, orig_path: str, err: str) -> None:
        if not self._is_loudness_host_alive():
            return
        self._ensure_loudness_state()
        job_id = self._active_dynamics_job_ids.pop(orig_path, None)
        if job_id is not None:
            self._active_loudness_jobs.pop(job_id, None)
        job = self._pending_dynamics_job
        if job is None or job[0] != self._dynamics_gen or job[2] != orig_path:
            return
        self._pending_dynamics_job = None
        self._inspector.set_loudness_busy(False)
        self._status_label.setText(f"Errore ottimizzazione dinamica: {err}")

    @Slot()
    def _on_restore_original_requested(self) -> None:
        if getattr(self, "_live_mode", False):
            self._status_label.setText(
                "Esci dalla modalità LIVE (F5) prima di ripristinare il file originale."
            )
            return
        cue = self._selected_cue()
        if cue is None or not cue.original_file_path:
            return
        self._ensure_loudness_state()
        # Cancel any pending optimization on this cue before restoring
        self._dynamics_gen += 1
        prev_job = self._pending_dynamics_job
        self._pending_dynamics_job = None
        if prev_job is not None:
            job_id = self._active_dynamics_job_ids.pop(prev_job[2], None)
            if job_id is not None:
                optimizer = self._active_loudness_jobs.pop(job_id, None)
                cancel_fn = getattr(optimizer, "cancel", None)
                if callable(cancel_fn):
                    cancel_fn()
        self._inspector.set_loudness_busy(False)

        cue.file_path = cue.original_file_path
        cue.original_file_path = None
        cue.loudness_lufs = None
        cue.true_peak_dbfs = None
        cue.auto_gain_db = 0.0
        cue.normalize_audio = False

        self._inspector.set_loudness_optimized(False)
        self._inspector.lbl_loudness_info.setText("📊 Loudness: Non analizzato")
        self._inspector.lbl_loudness_info.setStyleSheet(
            "background-color: #0b111a; color: #94a3b8; border: 1px solid #1e293b; "
            "border-radius: 4px; font-family: monospace; font-size: 10px; padding: 4px 6px;"
        )
        self._inspector.chk_normalize_cue.blockSignals(True)
        self._inspector.chk_normalize_cue.setChecked(False)
        self._inspector.chk_normalize_cue.blockSignals(False)

        self._request_waveform(cue)
        self._render_cue_in_preview(cue, load_image=False)
        self._status_label.setText(f"File originale ripristinato per '{cue.name}'")
        if hasattr(self, "_commit_undo_point"):
            self._commit_undo_point()
        self._mark_modified(True)
        if hasattr(self, "_auto_save"):
            self._auto_save()
        self.live_automation_updated.emit(cue)
