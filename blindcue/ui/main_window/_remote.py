"""Remote Control & LAN Automation (Web & OSC) mixin for MainWindow."""

from __future__ import annotations

import math

from engine.action_cues import describe_action

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    MediaType,
    ShowEngine,
    _AutosaveWorker,
)
from ui.tappo_pattern import is_black_tappo_path, is_default_tappo_path


class _RemoteMixin:
    def set_remote_manager(self, mgr: Any) -> None:
        """Register the central RemoteManager and wire its triggers to MainWindow."""
        self._remote_mgr = mgr
        if mgr is not None:
            mgr.set_state_provider(self.get_remote_state)
            mgr.go_requested.connect(self._on_remote_go, Qt.ConnectionType.QueuedConnection)
            mgr.panic_requested.connect(self._on_remote_panic, Qt.ConnectionType.QueuedConnection)
            mgr.blackout_requested.connect(self._on_remote_blackout, Qt.ConnectionType.QueuedConnection)
            mgr.pause_toggle_requested.connect(self._on_remote_pause_toggle, Qt.ConnectionType.QueuedConnection)
            mgr.pause_requested.connect(self._on_remote_pause, Qt.ConnectionType.QueuedConnection)
            mgr.resume_requested.connect(self._on_remote_resume, Qt.ConnectionType.QueuedConnection)
            mgr.next_cue_requested.connect(self._on_remote_next_cue, Qt.ConnectionType.QueuedConnection)
            mgr.prev_cue_requested.connect(self._on_remote_prev_cue, Qt.ConnectionType.QueuedConnection)
            mgr.cue_go_requested.connect(self._on_remote_cue_go, Qt.ConnectionType.QueuedConnection)
            mgr.cue_select_requested.connect(self._on_remote_cue_select, Qt.ConnectionType.QueuedConnection)
            mgr.volume_change_requested.connect(self._on_remote_volume_change, Qt.ConnectionType.QueuedConnection)
            mgr.activity_updated.connect(self._update_remote_status_bar, Qt.ConnectionType.QueuedConnection)
            self._update_remote_status_bar()

    def open_remote_control_dialog(self) -> None:
        """Open the Remote Control & Smartphone QR Code setup dialog."""
        if self._remote_mgr is None:
            return
        from ui.remote_control_dialog import RemoteControlDialog
        dlg = RemoteControlDialog(self._remote_mgr, self)
        dlg.exec()
        self._update_remote_status_bar()

    def _update_remote_status_bar(self) -> None:
        """Update discrete remote control button in status bar."""
        if hasattr(self, "_btn_remote_status") and self._remote_mgr:
            if self._remote_mgr.is_web_active():
                url = self._remote_mgr.get_primary_web_url()
                display_url = url.replace("http://", "")
                c_cnt = self._remote_mgr.web_server.get_connected_clients_count()
                suffix = f" ({c_cnt} 📱)" if c_cnt > 0 else ""
                self._btn_remote_status.setText(f"📡 Web: {display_url}{suffix}")
                self._btn_remote_status.setStyleSheet("color: #38bdf8; font-weight: bold;")
            elif self._remote_mgr.is_osc_active():
                port = self._remote_mgr.get_osc_port()
                self._btn_remote_status.setText(f"📡 OSC: UDP {port}")
                self._btn_remote_status.setStyleSheet("color: #a855f7; font-weight: bold;")
            else:
                self._btn_remote_status.setText("📡 Remoto: OFF")
                self._btn_remote_status.setStyleSheet("color: #64748b;")

    def get_remote_state(self) -> dict[str, Any]:
        """Provide a complete real-time JSON snapshot for web remotes, Director Monitor, and OSC clients."""
        row, standby_cue = self._anchor_row_and_cue()
        active_cues_data = []
        layers_data: dict[str, Any] = {}

        # Default empty layer state for all active runtime layers (1-3, plus 4-6 in dual output)
        dual_active = bool(getattr(self, "_dual_output_active", False))
        active_slot_ids = (1, 2, 3, 4, 5, 6) if dual_active else (1, 2, 3)
        for l_idx in active_slot_ids:
            layers_data[str(l_idx)] = {
                "layer": l_idx,
                "is_live": False,
                "title": "— Inattivo / Nero —",
                "q_label": "",
                "cue_id": -1,
                "pos_sec": 0.0,
                "end_sec": 0.0,
                "start_sec": 0.0,
                "is_paused": False,
                "is_looping_inf": False,
                "phase": "IDLE",
            }

        def _safe_nonneg_sec(val: object) -> float:
            try:
                num = float(val)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return 0.0
            if not math.isfinite(num) or num < 0.0:
                return 0.0
            return round(num, 2)

        if hasattr(self, "_live_status") and hasattr(self._live_status, "_layer_labels"):
            for l_idx, bar in self._live_status._layer_labels.items():
                if bar._is_live and bar._layer_idx in active_slot_ids:
                    cue_entry = {
                        "layer": bar._layer_idx,
                        "cue_id": bar._cue_id,
                        "title": bar._title or f"Media L{bar._layer_idx}",
                        "q_label": bar._q_label,
                        "pos_sec": _safe_nonneg_sec(bar._pos_sec),
                        "end_sec": _safe_nonneg_sec(bar._end_sec),
                        "start_sec": _safe_nonneg_sec(bar._start_sec),
                        "is_paused": bool(bar._is_paused),
                        "is_looping_inf": bool(getattr(bar, "_is_looping_inf", False)),
                        "phase": bar._phase or "ON AIR",
                    }
                    active_cues_data.append(cue_entry)
                    layers_data[str(bar._layer_idx)] = {
                        "layer": bar._layer_idx,
                        "is_live": True,
                        "title": bar._title or f"Media L{bar._layer_idx}",
                        "q_label": bar._q_label,
                        "cue_id": bar._cue_id,
                        "pos_sec": _safe_nonneg_sec(bar._pos_sec),
                        "end_sec": _safe_nonneg_sec(bar._end_sec),
                        "start_sec": _safe_nonneg_sec(bar._start_sec),
                        "is_paused": bool(bar._is_paused),
                        "is_looping_inf": bool(getattr(bar, "_is_looping_inf", False)),
                        "phase": bar._phase or "ON AIR",
                    }

        phase_tags = getattr(self, "_live_phase_tags", {}) or {}

        def _effective_cue_duration(cue: Cue) -> float:
            if cue.media_type in (MediaType.ACTION, MediaType.GROUP):
                raw_td = float(getattr(cue, "target_duration", 0.0) or 0.0)
                return max(0.0, raw_td) if math.isfinite(raw_td) else 0.0
            if cue.media_type == MediaType.IMAGE:
                raw_ht = float(cue.hold_time or 0.0)
                return max(0.0, raw_ht) if math.isfinite(raw_ht) else 0.0
            in_pt = max(0.0, float(getattr(cue, "in_point", 0.0) or 0.0))
            out_pt = max(0.0, float(getattr(cue, "out_point", 0.0) or 0.0))
            if out_pt > 0.0:
                return max(0.0, out_pt - in_pt)
            known = float(self._known_file_durations.get(cue.file_path, 0.0) or 0.0)
            if known > 0.0 and math.isfinite(known):
                return max(0.0, known - in_pt)
            raw_td = float(getattr(cue, "target_duration", 0.0) or 0.0)
            return max(0.0, raw_td) if math.isfinite(raw_td) else 0.0

        cues_data = []
        for idx, c in enumerate(self._cues):
            c_dur = _effective_cue_duration(c)
            action_label = ""
            if c.media_type == MediaType.ACTION:
                try:
                    action_label = describe_action(c.action_spec, self._cues)
                except (TypeError, ValueError, KeyError):
                    action_label = ""
            cues_data.append({
                "index": idx,
                "id": c.cue_id,
                "name": c.name,
                "ref": format_cue_ref(idx, c),
                "type": c.media_type.value,
                "layer": c.layer,
                "output_target": getattr(c, "output_target", "A"),
                "status": c.status.value,
                "phase_tag": str(phase_tags.get(c.cue_id, "") or ""),
                "action_label": action_label,
                "duration": round(float(c_dur), 2),
                "fade_in": round(float(getattr(c, "fade_in", 0.0) or 0.0), 1),
                "fade_out": round(float(getattr(c, "fade_out", 0.0) or 0.0), 1),
                "opacity_fade_in": round(float(getattr(c, "opacity_fade_in", 0.0) or 0.0), 1),
                "opacity_fade_out": round(float(getattr(c, "opacity_fade_out", 0.0) or 0.0), 1),
                "follow_mode": getattr(c, "follow_mode", "MANUAL"),
                "notes": getattr(c, "notes", ""),
                "surface_id": getattr(c, "surface_id", "default"),
                "is_standby": (idx == row),
            })

        sb_dur = _effective_cue_duration(standby_cue) if standby_cue else 0.0

        # Layer 0 (Tappo) status for parity with local stage view
        l0_path = getattr(self, "_layer0_image", None)
        if is_black_tappo_path(l0_path):
            layer0_mode = "black"
            layer0_label = "Tappo Nero"
        elif is_default_tappo_path(l0_path):
            layer0_mode = "default"
            layer0_label = "Logo Predefinito"
        else:
            layer0_mode = "image"
            layer0_label = Path(str(l0_path)).name if l0_path else "Immagine"

        # Live Countdown / Timer status for parity with director status bar
        countdown_data: dict[str, Any] = {"state": "IDLE", "text": "", "remaining_sec": 0.0}
        cd_ctrl = getattr(self, "_countdown_ctrl", None)
        if cd_ctrl is not None and hasattr(cd_ctrl, "state"):
            cd_state = str(cd_ctrl.state() or "IDLE")
            cd_text = str(getattr(self, "_countdown_status_text", "") or "")
            cd_rem = 0.0
            if cd_state in ("RUNNING", "PAUSED") and hasattr(cd_ctrl, "_remaining_sec"):
                try:
                    raw_rem = float(cd_ctrl._remaining_sec())
                    cd_rem = round(max(0.0, raw_rem), 1) if math.isfinite(raw_rem) else 0.0
                except (TypeError, ValueError):
                    cd_rem = 0.0
            countdown_data = {"state": cd_state, "text": cd_text, "remaining_sec": cd_rem}

        return {
            "show_title": Path(self._current_project_path).stem if self._current_project_path else "Nuovo Spettacolo",
            "is_live_mode": self.is_live_mode(),
            "is_paused": getattr(self, "_is_global_paused", False),
            "dual_output_active": dual_active,
            "layer0_mode": layer0_mode,
            "layer0_label": layer0_label,
            "countdown": countdown_data,
            "current_index": row,
            "standby_cue": {
                "id": standby_cue.cue_id,
                "name": standby_cue.name,
                "ref": format_cue_ref(row, standby_cue),
                "type": standby_cue.media_type.value,
                "layer": standby_cue.layer,
                "output_target": getattr(standby_cue, "output_target", "A"),
                "duration": round(float(sb_dur), 2),
                "fade_in": round(float(getattr(standby_cue, "fade_in", 0.0) or 0.0), 1),
                "fade_out": round(float(getattr(standby_cue, "fade_out", 0.0) or 0.0), 1),
                "opacity_fade_in": round(float(getattr(standby_cue, "opacity_fade_in", 0.0) or 0.0), 1),
                "opacity_fade_out": round(float(getattr(standby_cue, "opacity_fade_out", 0.0) or 0.0), 1),
                "notes": getattr(standby_cue, "notes", ""),
            } if standby_cue else None,
            "active_cues": active_cues_data,
            "layers": layers_data,
            "cues": cues_data,
        }

    @Slot()
    def _on_remote_go(self) -> None:
        logger.info("[REMOTE] Triggering GO from Remote")
        if not self._cues:
            return
        if not self._manual_go_allowed():
            if self._remote_mgr:
                self._remote_mgr.trigger_state_broadcast()
            return
        if hasattr(self, "_earcon_mgr"):
            self._earcon_mgr.play_go()
        if not self._live_mode:
            self._apply_inspector_to_cue()
        target_idx = self._go_target_index()
        self._remember_manual_go(target_idx)
        self._fire_cue_chain(target_idx)
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_panic(self) -> None:
        logger.info("[REMOTE] Triggering PANIC from Remote")
        self._on_panic()
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_blackout(self) -> None:
        logger.info("[REMOTE] Triggering BLACKOUT from Remote")
        self._on_blackout()
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_pause_toggle(self) -> None:
        logger.info("[REMOTE] Toggling Pause from Remote")
        self.pause_all_toggled.emit()
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_pause(self) -> None:
        logger.info("[REMOTE] Pausing show from Remote (idempotent)")
        self.pause_all_set.emit(True)
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_resume(self) -> None:
        logger.info("[REMOTE] Resuming show from Remote (idempotent)")
        self.pause_all_set.emit(False)
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_next_cue(self) -> None:
        if not self._cues:
            return
        cur = self._cue_list.currentRow()
        nxt = min(len(self._cues) - 1, (cur + 1) if cur >= 0 else 0)
        self._cue_list.setCurrentRow(nxt)
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _on_remote_prev_cue(self) -> None:
        if not self._cues:
            return
        cur = self._cue_list.currentRow()
        prv = max(0, (cur - 1) if cur > 0 else 0)
        self._cue_list.setCurrentRow(prv)
        if self._remote_mgr:
            self._remote_mgr.trigger_state_broadcast()

    def _resolve_remote_cue_index(self, target: Any) -> int | None:
        """Resolve an OSC/Web cue target by exact cue_id, q_label/name, or 1-based cue number."""
        if isinstance(target, int) and not isinstance(target, bool):
            for idx, c in enumerate(self._cues):
                if c.cue_id == target:
                    return idx
            # Match 1-based cue number (/cue/3/go -> 3rd cue) without silently aliasing 0-based index
            if 1 <= target <= len(self._cues):
                return target - 1
            return None
        if isinstance(target, str):
            target_clean = target.strip().lower()
            if not target_clean:
                return None
            for idx, c in enumerate(self._cues):
                q_lbl = (c.q_label or "").strip().lower()
                if str(c.cue_id) == target_clean or (q_lbl and q_lbl == target_clean) or c.name.lower() == target_clean:
                    return idx
            if target_clean.isascii() and target_clean.isdigit() and len(target_clean) <= 9:
                num = int(target_clean)
                if 1 <= num <= len(self._cues):
                    return num - 1
        return None

    @Slot(object)
    def _on_remote_cue_go(self, target: Any) -> None:
        """Jump to and immediately execute specific cue by id, Q-label, or 1-based cue number."""
        if not self._cues:
            return
        found_idx = self._resolve_remote_cue_index(target)
        if found_idx is not None and 0 <= found_idx < len(self._cues):
            if not self._manual_go_allowed():
                if self._remote_mgr:
                    self._remote_mgr.trigger_state_broadcast()
                return
            if hasattr(self, "_earcon_mgr"):
                self._earcon_mgr.play_go()
            if not self._live_mode:
                self._apply_inspector_to_cue()
            logger.info("[REMOTE] Jump and fire cue at index %d (#%d)", found_idx, self._cues[found_idx].cue_id)
            self._cue_list.setCurrentRow(found_idx)
            self._remember_manual_go(found_idx)
            self._fire_cue_chain(found_idx)
            if self._remote_mgr:
                self._remote_mgr.trigger_state_broadcast()
        else:
            logger.warning("[REMOTE] Ignored cue_go for unknown target: %r", target)

    @Slot(object)
    def _on_remote_cue_select(self, target: Any) -> None:
        """Set standby selection to specific cue without executing."""
        if not self._cues:
            return
        found_idx = self._resolve_remote_cue_index(target)
        if found_idx is not None and 0 <= found_idx < len(self._cues):
            self._cue_list.setCurrentRow(found_idx)
            if self._remote_mgr:
                self._remote_mgr.trigger_state_broadcast()
        else:
            logger.warning("[REMOTE] Ignored cue_select for unknown target: %r", target)

    @Slot(float)
    def _on_remote_volume_change(self, vol: float) -> None:
        """Adjust volume from OSC or Web remote."""
        try:
            vol_f = float(vol)
        except (TypeError, ValueError):
            return
        if not math.isfinite(vol_f):
            return
        cue = self._selected_cue()
        if cue and cue.media_type not in (MediaType.ACTION, MediaType.GROUP):
            new_vol = max(0.0, min(1.0, vol_f))
            if abs(new_vol - float(cue.volume)) < 1e-6:
                return
            cue.volume = new_vol
            vol_pct = round(cue.volume * 100)
            self._inspector.slider_volume.blockSignals(True)
            self._inspector.slider_volume.setValue(vol_pct)
            self._inspector.slider_volume.blockSignals(False)
            if hasattr(self._inspector, "lbl_volume"):
                self._inspector.lbl_volume.setText(f"{vol_pct}%")
            self._sync_timeline_for_cue(cue)
            self.live_volume_changed.emit(vol_pct)
            self.live_automation_updated.emit(cue)
            if not getattr(self, "_live_mode", False):
                if hasattr(self, "_schedule_undo_point"):
                    self._schedule_undo_point()
                if hasattr(self, "_mark_modified"):
                    self._mark_modified(True)
            if self._remote_mgr:
                self._remote_mgr.trigger_state_broadcast()

    @Slot()
    def _open_surface_mapping_dialog(self) -> None:
        """Open the visual Surface Mapping & Virtual Screen Studio Dialog (F7)."""
        dlg = SurfaceMappingDialog(
            self._output,
            surfaces=self._surfaces,
            parent=self,
            device_manager=self._device_mgr,
        )
        dlg.surfaces_changed.connect(self._on_surfaces_updated)
        if dlg.exec():
            self._on_surfaces_updated(dlg._surfaces)
        if hasattr(self, "_act_calib_guides"):
            self._act_calib_guides.blockSignals(True)
            self._act_calib_guides.setChecked(self._output.is_calibration_guides_visible())
            self._act_calib_guides.blockSignals(False)

    def _on_surfaces_updated(self, surfaces: list[SurfaceDefinition]) -> None:
        """Propagate updated surfaces list to OutputWindow, Inspector, and modified show state."""
        self._surfaces = [s.clone() for s in surfaces]
        self._output.set_surfaces(self._surfaces)
        if getattr(self, "_output_b", None) is not None:
            self._output_b.set_surfaces(self._surfaces)
        self._inspector.set_available_surfaces(self._surfaces)
        self._mark_modified(True)
        if hasattr(self, "_auto_save"):
            self._auto_save()
        if self._live_mirror_active:
            self._mirror_active_cue_to_live()
        else:
            live_cues = [c for c in self._cues if c.status == CueStatus.LIVE]
            for c in live_cues:
                self._push_cue_to_output(c)

    @Slot(bool)
    def _toggle_calibration_guides(self, enabled: bool) -> None:
        """Toggle live on-projector calibration overlay (Shift+F7) on active outputs."""
        self._output.set_calibration_guides_visible(enabled)
        output_b = getattr(self, "_output_b", None)
        if output_b is not None and hasattr(output_b, "set_calibration_guides_visible"):
            output_b.set_calibration_guides_visible(bool(enabled) and bool(self._dual_output_active))
        if hasattr(self, "_act_calib_guides"):
            self._act_calib_guides.blockSignals(True)
            self._act_calib_guides.setChecked(self._output.is_calibration_guides_visible())
            self._act_calib_guides.blockSignals(False)

    def set_known_duration(self, file_path: str, dur_sec: float) -> None:
        """Cache the real duration measured for *file_path*.

        Durations are probed once per media file (FFmpeg) and reused for the
        progress bars and the remote snapshot: re-probing during a show would
        stall the UI thread, so the value is memoised here.
        """
        if file_path and dur_sec > 0:
            prev = self._known_file_durations.get(file_path)
            if prev is not None and abs(prev - dur_sec) < 0.05:
                return
            self._known_file_durations[file_path] = dur_sec
            self._sync_live_view()

    def set_cue_phase_badge(self, cue_id: int, badge_text: str) -> None:
        """Show a transient phase badge (PRE-DELAY, FADE OUT, …) on a cue.

        Passing an empty *badge_text* clears the badge. The live view is only
        refreshed when the text actually changes, so the 30 fps progress timer
        does not repaint the list needlessly.
        """
        prev = self._live_phase_tags.get(cue_id, "")
        if badge_text:
            self._live_phase_tags[cue_id] = badge_text
        else:
            self._live_phase_tags.pop(cue_id, None)
        if prev != badge_text:
            if hasattr(self, "_live_show_panel") and self._live_show_panel.update_phase_badge(cue_id, badge_text):
                return
            self._sync_live_view()

    def set_global_paused(self, paused: bool, *, silent: bool = False) -> None:
        """Mirror the global transport pause (PANIC/PAUSE) in the live panel.

        A short earcon confirms the state change to the operator even without
        looking at the screen — useful when pause is triggered from a remote.
        """
        paused = bool(paused)
        changed = (getattr(self, "_is_global_paused", False) != paused)
        self._is_global_paused = paused
        if not silent and changed and hasattr(self, "_earcon_mgr"):
            self._earcon_mgr.play_pause()
        if hasattr(self, "_live_show_panel"):
            self._live_show_panel.set_global_paused(paused)

    def _sync_live_view(self) -> None:
        self._update_go_button_text()
        if not hasattr(self, "_live_show_panel"):
            return
        standby_row, _ = self._anchor_row_and_cue()
        if standby_row < 0 and self._cues:
            standby_row = 0
        has_live_inf_sec = any(
            c.status == CueStatus.LIVE and any(s.loops == 0 and not s.skip for s in c.sections)
            for c in self._cues
        )
        self._live_show_panel.sync_cues(
            self._cues,
            standby_row,
            self._known_file_durations,
            self._live_phase_tags,
            show_break_loop=has_live_inf_sec,
            layer_conflicts=self._layer_conflicts,
            played=self._played_ids,
        )
        self._live_fast_standby_row = standby_row

    def _update_live_layer_label(self, cue: Cue, preserve_timing: bool = False) -> None:
        dur = 0.0
        if cue.media_type == MediaType.IMAGE and cue.hold_time > 0:
            dur = cue.hold_time
        elif self._selected_cue() is cue and self._active_test_duration > 0:
            dur = self._active_test_duration
        elif cue.file_path in self._known_file_durations:
            dur = self._known_file_durations[cue.file_path]
        slot = self._runtime_slot(cue)
        for sp in self._for_each_status_panel():
            sp.set_layer_live(
                cue,
                duration_sec=dur,
                preserve_timing=preserve_timing,
                layer_idx=slot,
            )
        if not preserve_timing:
            timed = cue.media_type in (MediaType.AUDIO, MediaType.VIDEO) or (
                cue.media_type == MediaType.IMAGE and cue.hold_time > 0
            )
            self._live_clocks.start(slot, cue.cue_id, timed, dur)
            self._run_live_clock()

    def update_live_layer_phase(self, layer: int, cue: Cue, phase: str, elapsed: float, total: float) -> None:
        """Forward the current automation phase of *layer* to every layer panel.

        Called by the show scheduler on each tick; the panel draws the phase
        name together with elapsed/total so the operator sees section loops
        and pre-delays without watching the cue list.
        """
        for sp in self._for_each_status_panel():
            sp.set_layer_phase_progress(layer, cue, phase, elapsed, total)
        self._live_clocks.phase(layer, cue.cue_id, phase, elapsed, total)
        self._run_live_clock()

    def _run_live_clock(self) -> None:
        if not self._live_clock_timer.isActive():
            self._live_clock_timer.start()

    def _on_live_clock_tick(self) -> None:
        """10 Hz: redraw the time cells of the cues on air, nothing else.

        The lists are not rebuilt (that sets dozens of roles per cell); only
        the remaining time, the played bar and the ends-soon warning change.
        The warning shows only when the next GO is the operator's (the cue
        does not hand over to the next one by Auto-GO).
        """
        on_air = {c.cue_id for c in self._cues if c.status == CueStatus.LIVE}
        on_air |= set(self._live_phase_tags)
        self._live_clocks.forget_cues(on_air)
        times: dict[int, tuple[str, float, bool]] = {}
        for cue in self._cues:
            if cue.cue_id not in on_air:
                continue
            t = self._live_clocks.cue_time(cue.cue_id)
            if t is None:
                continue
            warn = ends_soon(t) and not self._hands_over_by_itself(cue)
            times[cue.cue_id] = (short_time_text(t), t.fraction, warn)
        if hasattr(self, "_live_show_panel"):
            self._live_show_panel.set_live_times(times)
        self._set_live_fractions({cid: (v[1], v[2]) for cid, v in times.items()})
        if self._live_clocks.is_empty():
            self._live_clock_timer.stop()

    def _hands_over_by_itself(self, cue: Cue) -> bool:
        """The end of *cue* starts the next one without a GO (delegated to ShowEngine)."""
        return ShowEngine.follows_on_its_own(self._cues, cue, self._released_groups)

    def _set_live_fractions(self, fractions: dict[int, tuple[float, bool]]) -> None:
        """Played bar in the name cell of the design list (see _populate_cue_row)."""
        prev_map = self._live_fractions
        changed = {
            cid for cid in (set(prev_map) | set(fractions))
            if prev_map.get(cid) != fractions.get(cid)
        }
        self._live_fractions = fractions
        if not changed:
            return
        for row, cue in enumerate(self._cues):
            if cue.cue_id in changed:
                item = self._cue_list.item(row, 2)
                if item is not None:
                    frac, warn = fractions.get(cue.cue_id, (-1.0, False))
                    if item.data(ROLE_LIVE_FRACTION) != frac:
                        item.setData(ROLE_LIVE_FRACTION, frac)
                    if item.data(ROLE_LIVE_WARN) != warn:
                        item.setData(ROLE_LIVE_WARN, warn)

    def update_live_layer_progress(
        self,
        layer: int,
        pos_sec: float,
        end_sec: float | None = None,
        start_sec: float | None = None,
        is_looping_inf: bool | None = None,
    ) -> None:
        """Push playback position to the layer progress bars.

        *start_sec*/*end_sec* delimit the section being played: the bar shows
        the position inside the section, not the whole file, which is what the
        operator needs when a cue is split into loops.
        """
        for sp in self._for_each_status_panel():
            sp.set_layer_progress(
                layer,
                pos_sec,
                start_sec=start_sec,
                end_sec=end_sec,
                is_looping_inf=is_looping_inf,
            )
        self._live_clocks.progress(layer, pos_sec, start_sec, end_sec, is_looping_inf)

    def set_live_layer_paused(self, layer: int, paused: bool) -> None:
        """Toggle the paused indicator on the panel of *layer*."""
        for sp in self._for_each_status_panel():
            sp.set_layer_paused(layer, paused)

    def _reset_live_label(self, layer: int) -> None:
        for sp in self._for_each_status_panel():
            sp.reset_layer(layer)
        self._live_clocks.clear(layer)

    def _clear_playing_clock(self, layer: int) -> None:
        """Drop only the playing clock on *layer*, keeping any pending Pre-Delay wait."""
        self._live_clocks.clear_playing(layer)

    def _clear_waiting_clock(self, layer: int) -> None:
        """Drop only a pending Pre-Delay wait clock on *layer*, keeping what plays there."""
        self._live_clocks.clear_waiting(layer)

    def _clear_all_live_clocks(self) -> None:
        """Clear all live clocks, time cells and progress bars immediately (Blackout/Panic/Fade All)."""
        self._live_clocks.clear_all()
        if hasattr(self, "_live_clock_timer"):
            self._live_clock_timer.stop()
        if hasattr(self, "_live_show_panel"):
            self._live_show_panel.set_live_times({})
        self._set_live_fractions({})

    def promote_cue_to_live(self, cue: Cue) -> None:
        """Promote a cue to LIVE status once its Pre-Delay completes."""
        self._live_phase_tags.pop(cue.cue_id, None)
        prev_live_rows = (
            {i for i, c in enumerate(self._cues) if c.status == CueStatus.LIVE}
            if self._live_mode else set()
        )
        ShowEngine.promote_to_live(self._cues, cue, dual_active=self._dual_output_active)
        ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)
        self._update_live_layer_label(cue)
        if self._live_mode:
            self._live_design_dirty = True
            dirty_rows = prev_live_rows | {
                i for i, c in enumerate(self._cues) if c.cue_id == cue.cue_id
            }
            standby_row = self._go_target_index() if self._cues else -1
            if not self._sync_live_rows_fast(dirty_rows, standby_row):
                self._sync_live_view()
            return
        self._refresh_cue_list(keep_selection=True)

    def finish_live_cue_status(self, cue: Cue) -> None:
        """Mark cue finished (LOADED) and clean up phase badges safely (even after Undo)."""
        self._live_phase_tags.pop(cue.cue_id, None)
        prev_live_rows = (
            {i for i, c in enumerate(self._cues) if c.status == CueStatus.LIVE}
            if self._live_mode else set()
        )
        if cue.status == CueStatus.LIVE:
            cue.status = CueStatus.LOADED
        for item in self._cues:
            if item.cue_id == cue.cue_id and item.status == CueStatus.LIVE:
                item.status = CueStatus.LOADED
        ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)
        if self._live_mode:
            self._live_design_dirty = True
            dirty_rows = prev_live_rows | {
                i for i, c in enumerate(self._cues) if c.cue_id == cue.cue_id
            }
            standby_row = self._go_target_index() if self._cues else -1
            if not self._sync_live_rows_fast(dirty_rows, standby_row):
                self._sync_live_view()
            return
        self._refresh_cue_list(keep_selection=True)

    def trigger_auto_follow_from(self, finished_cue: Cue) -> None:
        """Start the next cue in sequence when an AUTO_FOLLOW cue completes.

        Not when the operator already started that cue by hand while this one
        was still playing or waiting for its Auto-GO: it would start twice.
        """
        next_idx = ShowEngine.auto_follow_target(self._cues, finished_cue, self._released_groups)
        if next_idx < 0:
            return
        target = self._cues[next_idx]
        source_at = self._fired_at.get(finished_cue.cue_id)
        target_at = self._fired_at.get(target.cue_id)
        if source_at is not None and target_at is not None and target_at > source_at:
            logger.info("[AUTO-GO] '%s' already started by hand: no second start", target.name)
            return
        self._fire_cue_chain(next_idx, auto=True)

    def release_loop_scene_of(self, cue: Cue | None) -> bool:
        """A release-loop action reached *cue*: its "Loop Scena" group ends after this pass.

        Returns True when *cue* belongs to such a group (released now).
        """
        parent = ShowEngine.group_parent(self._cues, cue) if cue is not None else None
        if parent is None or getattr(parent, "group_mode", "") != GroupMode.LOOP.value:
            return False
        if parent.cue_id in self._released_groups:
            return False
        self._released_groups.add(parent.cue_id)
        logger.info("[ACTION] Loop group '%s' released: it ends after this pass", parent.name)
        # The GO may already point back at the first child (the last one has
        # started): move it past the scene, which will not loop any more.
        kids = ShowEngine.children_of(self._cues, parent.cue_id)
        target = self._go_target_index()
        if kids and 0 <= target < len(self._cues) and self._cues[target] is kids[0]:
            p_row = next((i for i, c in enumerate(self._cues) if c is parent), -1)
            after = block_end(self._cues, p_row) + 1 if p_row >= 0 else -1
            if 0 <= after < len(self._cues):
                self._cue_list.setCurrentRow(after)
        return True

    @Slot(int)
    def _on_live_double_click_armed(self, row: int) -> None:
        """Double-click in LIVE armed the cue as next instead of starting it."""
        if 0 <= row < len(self._cues):
            ref = format_cue_ref(row, self._cues[row])
            self._status_label.setText(f"{ref} pronta — premi GO per avviarla (il doppio clic in LIVE non avvia)")

    @Slot(int)
    def _on_live_row_double_clicked(self, row: int) -> None:
        """Double-click on the live list (only when ``live/double_click_fires`` is on): a GO."""
        if 0 <= row < len(self._cues) and self._manual_go_allowed():
            self._remember_manual_go(row)
            self._fire_cue_chain(row)

    @Slot(int)
    def _on_live_row_forced(self, row: int) -> None:
        """Right-click "start this cue now": deliberate, skips the GO guards."""
        if 0 <= row < len(self._cues):
            self._remember_manual_go(row)
            self._fire_cue_chain(row)

    @Slot(int, int)
    def _on_cue_cell_double_clicked(self, row: int, col: int) -> None:
        if not (0 <= row < len(self._cues)):
            return
        if col == 0:
            self._on_go()
        elif col in (1, 2):
            item = self._cue_list.item(row, col)
            if item is not None:
                self._cue_list.editItem(item)

    @Slot(QTableWidgetItem)
    def _on_cue_item_changed(self, item: QTableWidgetItem) -> None:
        """Handle inline editing of Q (col 1) or Nome (col 2) in the cue table."""
        if self._updating_cue_list:
            return
        row, col = item.row(), item.column()
        if not (0 <= row < len(self._cues)) or col not in (1, 2):
            return

        cue = self._cues[row]
        new_val = item.text().strip()
        old_val = cue.q_label if col == 1 else cue.name

        if col == 2 and not new_val:
            self._updating_cue_list = True
            self._cue_list.blockSignals(True)
            item.setText(old_val)
            self._cue_list.blockSignals(False)
            self._updating_cue_list = False
            return

        if new_val == old_val:
            return

        if self._undo.is_debounce_active():
            self._commit_undo_point()
        if col == 1:
            cue.q_label = new_val
        else:
            cue.name = new_val

        self._updating_cue_list = True
        self._cue_list.blockSignals(True)
        item.setText(new_val)
        tooltip = self._cue_tooltip(row, cue)
        for c_idx in range(3):
            cell = self._cue_list.item(row, c_idx)
            if cell is not None:
                cell.setToolTip(tooltip)
        self._cue_list.blockSignals(False)
        self._updating_cue_list = False

        self._sync_inspector_header_and_text(row, cue)
        self._update_go_button_text()  # the GO buttons name the cue
        if cue.status == CueStatus.LIVE:
            self._update_live_layer_label(cue, preserve_timing=True)
        self._commit_undo_point()
        self._mark_modified(True)
        self._auto_save()

    def _update_selected_list_item(self, cue: Cue) -> None:
        """Lightweight in-place update for the active table row without focus stealing."""
        row = self._cue_list.currentRow()
        if not (0 <= row < len(self._cues)):
            return
        self._updating_cue_list = True
        self._cue_list.blockSignals(True)
        try:
            self._populate_cue_row(row, cue, is_standby=(cue.status != CueStatus.LIVE))
        finally:
            self._cue_list.blockSignals(False)
            self._updating_cue_list = False
        self._sync_live_view()

        ref = format_cue_ref(row, cue)
        self._inspector.setTitle(f"ISPETTORE CUE — {ref} [{cue.media_type.value}] '{cue.name}'")
        self._update_cue_readouts(row, cue)
        if cue.status == CueStatus.LIVE:
            self._update_live_layer_label(cue, preserve_timing=True)

    def _refresh_rows_in_place(self, rows: list[int]) -> None:
        """Update table cell visuals for *rows* in place without altering selection."""
        self._layer_conflicts = detect_layer_conflicts(
            self._cues, dual_active=self._dual_output_active
        )
        anchor_row, _ = self._anchor_row_and_cue()
        self._updating_cue_list = True
        self._cue_list.blockSignals(True)
        try:
            for row in rows:
                if 0 <= row < len(self._cues):
                    cue = self._cues[row]
                    is_standby = (row == anchor_row and cue.status != CueStatus.LIVE)
                    self._populate_cue_row(row, cue, is_standby=is_standby)
        finally:
            self._cue_list.blockSignals(False)
            self._updating_cue_list = False
        self._sync_live_view()

    def _refresh_cue_list(self, keep_selection: bool = True,
                          select_row: int | None = None) -> None:
        """Rebuild the 3-column table from the cue list with progressive row numbers."""
        self._layer_conflicts = detect_layer_conflicts(
            self._cues, dual_active=self._dual_output_active
        )
        prev_selected = self._selected_rows() if (keep_selection and select_row is None) else []

        if select_row is not None:
            target_row = select_row
        elif keep_selection:
            target_row = self._cue_list.currentRow()
            if target_row < 0 and 0 <= self._current_index < len(self._cues):
                target_row = self._current_index
        else:
            target_row = -1

        total_cues = len(self._cues)
        group_count = sum(1 for c in self._cues if c.media_type == MediaType.GROUP)
        if total_cues == 0:
            self._lbl_cue_count.setText("0 Cue")
            self._lbl_cue_standby.setText("Standby: Nessuna")
            self._update_inspector(None)
        else:
            if group_count > 0:
                self._lbl_cue_count.setText(f"{total_cues} Cue ({group_count} scene)")
            else:
                self._lbl_cue_count.setText(f"{total_cues} Cue")
            standby_row = target_row if (0 <= target_row < total_cues) else 0
            standby_cue = self._cues[standby_row]
            self._lbl_cue_standby.setText(
                f"Standby: {format_cue_ref(standby_row, standby_cue)} [{standby_cue.media_type.value}]"
            )

        self._updating_cue_list = True
        self._cue_list.blockSignals(True)
        try:
            self._cue_list.setRowCount(total_cues)
            self._cue_list._last_emitted_row = -1
            for i, cue in enumerate(self._cues):
                is_standby = (total_cues > 0 and i == target_row and cue.status != CueStatus.LIVE)
                self._populate_cue_row(i, cue, is_standby=is_standby)

            valid_prev = [r for r in prev_selected if 0 <= r < total_cues]
            if len(valid_prev) > 1 and select_row is None and keep_selection:
                self._cue_list.select_rows(valid_prev, anchor_row=target_row if target_row in valid_prev else valid_prev[0])
            elif 0 <= target_row < total_cues:
                self._cue_list.setCurrentRow(target_row)
                if select_row is not None:
                    self._current_index = target_row
                    if hasattr(self, "_undo"):
                        self._undo.update_current_index(target_row)
                    self._last_selection_sig = None
            else:
                self._cue_list.clearSelection()
                if select_row is not None or total_cues == 0:
                    self._current_index = -1
                    if hasattr(self, "_undo"):
                        self._undo.update_current_index(-1)
                self._last_selection_sig = None
        finally:
            self._cue_list.blockSignals(False)
            self._updating_cue_list = False
        self._sync_live_view()

    def _selected_rows(self) -> list[int]:
        if not hasattr(self, "_cue_list"):
            return []
        return [r for r in self._cue_list.selected_rows() if 0 <= r < len(self._cues)]

    def _selected_cues(self) -> list[Cue]:
        return [self._cues[r] for r in self._selected_rows()]

    def _anchor_row_and_cue(self) -> tuple[int, Cue | None]:
        rows = self._selected_rows()
        if not rows:
            return -1, None
        curr = self._cue_list.currentRow()
        anchor_row = curr if curr in rows else rows[0]
        return anchor_row, self._cues[anchor_row]

    def _selected_cue(self) -> Cue | None:
        _, cue = self._anchor_row_and_cue()
        return cue
