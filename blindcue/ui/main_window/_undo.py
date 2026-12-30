"""Undo / Redo Integration mixin for MainWindow."""

from __future__ import annotations

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _UndoRedoMixin:
    def eventFilter(self, obj, event) -> bool:
        """Route Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y to Cue Undo/Redo unless mid-typing in QLineEdit."""
        if (
            event.type() == QEvent.Type.KeyPress
            and hasattr(obj, "window")
            and obj.window() is self
            and isinstance(obj, QLineEdit)
        ):
            cue_list = getattr(self, "_cue_list", None)
            is_inline = (
                cue_list is not None
                and cue_list.state() == QAbstractItemView.State.EditingState
            )
            mid_typing = is_inline or self._undo.is_debounce_active()
            if event.matches(QKeySequence.StandardKey.Undo):
                if mid_typing and obj.isUndoAvailable():
                    return False
                self._on_undo()
                return True
            if (
                event.matches(QKeySequence.StandardKey.Redo)
                or (event.key() == Qt.Key.Key_Y and event.modifiers() == Qt.KeyboardModifier.ControlModifier)
            ):
                if mid_typing and obj.isRedoAvailable():
                    return False
                self._on_redo()
                return True
        return super().eventFilter(obj, event)

    def _current_row_or_index(self) -> int:
        cue_list = getattr(self, "_cue_list", None)
        return cue_list.currentRow() if cue_list is not None else self._current_index

    def _on_undo_history_changed(self, can_undo: bool, can_redo: bool) -> None:
        live = bool(getattr(self, "_live_mode", False))
        act_undo = getattr(self, "_act_undo", None)
        if act_undo is not None:
            act_undo.setEnabled(bool(can_undo) and not live)
        act_redo = getattr(self, "_act_redo", None)
        if act_redo is not None:
            act_redo.setEnabled(bool(can_redo) and not live)

    def _schedule_undo_point(self) -> None:
        self._undo.schedule_commit()

    @Slot()
    def _commit_undo_point(self) -> None:
        self._undo.commit(self._cues, self._current_row_or_index())

    def _reset_undo_history(self) -> None:
        self._undo.reset(self._cues, self._current_row_or_index())

    def _restore_snapshot(self, snapshot: dict) -> None:
        """Restore cues and settings from a snapshot without interrupting LIVE playback."""
        self._undo.restoring = True
        try:
            self._undo.stop_debounce()

            old_cues = list(self._cues)
            live_ids = {c.cue_id for c in old_cues if c.status == CueStatus.LIVE}
            old_live_slots = {
                c.cue_id: self._runtime_slot(c)
                for c in old_cues
                if c.status == CueStatus.LIVE and c.media_type != MediaType.GROUP
            }
            old_phase_slots = {
                c.cue_id: self._runtime_slot(c)
                for c in old_cues
                if c.cue_id in self._live_phase_tags
                and c.media_type not in (MediaType.GROUP, MediaType.ACTION)
            }
            prev_row = self._cue_list.currentRow()
            prev_cue_id = old_cues[prev_row].cue_id if 0 <= prev_row < len(old_cues) else None
            prev_file = old_cues[prev_row].file_path if 0 <= prev_row < len(old_cues) else None

            restored: list[Cue] = []
            seen_live_slots: set[tuple[str, int]] = set()
            reassigned_live_slots: set[int] = set()
            reassigned_wait_slots: set[int] = set()
            dual_active = bool(getattr(self, "_dual_output_active", False))
            for raw in snapshot.get("cues", []):
                cue = Cue.from_dict(raw)
                if cue.cue_id in live_ids:
                    if cue.media_type == MediaType.GROUP:
                        cue.status = CueStatus.LIVE
                    else:
                        new_slot = self._runtime_slot(cue)
                        old_slot = old_live_slots.get(cue.cue_id)
                        slot_key = (
                            resolve_output_target(getattr(cue, "output_target", "A"), dual_active),
                            cue.layer,
                        )
                        if (old_slot is None or new_slot == old_slot) and slot_key not in seen_live_slots:
                            seen_live_slots.add(slot_key)
                            cue.status = CueStatus.LIVE
                        else:
                            cue.status = CueStatus.LOADED
                            self._live_phase_tags.pop(cue.cue_id, None)
                            self._live_fractions.pop(cue.cue_id, None)
                            if old_slot is not None:
                                reassigned_live_slots.add(old_slot)
                elif raw.get("status") == CueStatus.OFFLINE.value:
                    cue.status = CueStatus.OFFLINE
                else:
                    cue.status = CueStatus.LOADED
                if (
                    cue.cue_id in old_phase_slots
                    and cue.status != CueStatus.LIVE
                    and self._runtime_slot(cue) != old_phase_slots[cue.cue_id]
                ):
                    self._live_phase_tags.pop(cue.cue_id, None)
                    self._live_fractions.pop(cue.cue_id, None)
                    reassigned_wait_slots.add(old_phase_slots[cue.cue_id])
                restored.append(cue)

            if hasattr(self, "_ensure_text_cues_rendered"):
                self._ensure_text_cues_rendered(restored)

            restored_ids = {c.cue_id for c in restored}
            cleared_slots: set[int] = set()
            cancelled_wait_slots: set[int] = set()
            for slot in reassigned_live_slots:
                cleared_slots.add(slot)
                self._reset_live_label(slot)
                self.layer_clear_requested.emit(slot)
            for slot in reassigned_wait_slots:
                if slot not in cleared_slots:
                    cancelled_wait_slots.add(slot)
                    self.waiting_cancel_requested.emit(slot)
            for old in old_cues:
                if old.cue_id in restored_ids:
                    continue
                had_phase = old.cue_id in self._live_phase_tags
                self._live_phase_tags.pop(old.cue_id, None)
                self._live_fractions.pop(old.cue_id, None)
                if old.media_type == MediaType.ACTION:
                    self.action_cancel_requested.emit(old.cue_id)
                    if getattr(self, "_suspended_checklist_id", None) == old.cue_id:
                        self._suspended_checklist_id = None
                    banner = getattr(self, "_note_banner", None)
                    if banner is not None and banner.cue_id() == old.cue_id:
                        banner.dismiss()
                elif old.status == CueStatus.LIVE and old.media_type != MediaType.GROUP:
                    slot = self._runtime_slot(old)
                    if slot not in cleared_slots:
                        cleared_slots.add(slot)
                        self._reset_live_label(slot)
                        self.layer_clear_requested.emit(slot)
                elif had_phase and old.media_type != MediaType.GROUP:
                    slot = self._runtime_slot(old)
                    if slot not in cancelled_wait_slots and slot not in cleared_slots:
                        cancelled_wait_slots.add(slot)
                        self.waiting_cancel_requested.emit(slot)

            ShowEngine.demote_idle_live_groups(restored, self._live_phase_tags)
            if self._live_resume_id is not None and self._live_resume_id not in restored_ids:
                self._live_resume_id = None

            valid_loop_groups = {
                c.cue_id
                for c in restored
                if c.media_type == MediaType.GROUP
                and getattr(c, "group_mode", "") == GroupMode.LOOP.value
            }
            self._released_groups.intersection_update(valid_loop_groups)

            self._cues = restored
            try:
                target_row = int(snapshot.get("current_index", -1))
            except (TypeError, ValueError):
                target_row = -1
            if restored and not (0 <= target_row < len(restored)):
                target_row = min(max(0, prev_row), len(restored) - 1)
            elif not restored:
                target_row = -1

            self._current_index = target_row
            self._last_selection_sig = None
            self._refresh_cue_list(keep_selection=False, select_row=target_row)

            emitted_auto_ids: set[int] = set()
            if 0 <= target_row < len(self._cues):
                cue = self._cues[target_row]
                same_cue = (cue.cue_id == prev_cue_id and cue.file_path == prev_file)
                self._update_inspector(cue)
                self._update_cue_readouts(target_row, cue)

                if same_cue:
                    self._render_cue_in_preview(cue, load_image=True)
                    self._sync_timeline_for_cue(cue)
                    self.live_automation_updated.emit(cue)
                    emitted_auto_ids.add(cue.cue_id)
                    if self._live_mirror_active:
                        self._mirror_active_cue_to_live()
                else:
                    self._on_cue_selected(target_row)
            else:
                self._reset_idle_preview_ui()
                self._update_inspector(None)

            for c in self._cues:
                if c.status == CueStatus.LIVE:
                    self._update_live_layer_label(c, preserve_timing=True)
                    if c.media_type.has_file and c.cue_id not in emitted_auto_ids:
                        self.live_automation_updated.emit(c)
                        emitted_auto_ids.add(c.cue_id)

            self._undo.set_committed_state(self._cues, self._current_row_or_index())
            self._mark_modified(True)
            self._auto_save()
        finally:
            self._undo.restoring = False
            self._on_undo_history_changed(self._undo.can_undo, self._undo.can_redo)

    @Slot()
    def _on_undo(self) -> None:
        if self._live_mode:
            return
        if self._undo.is_debounce_active():
            self._commit_undo_point()
        prev = self._undo.pop_undo(self._cues, self._current_row_or_index())
        if prev is None:
            self._status_label.setText("Nessuna operazione da annullare")
            return
        self._restore_snapshot(prev)
        self._status_label.setText(
            f"↶ Annulla (Ctrl+Z) — Stato precedente ripristinato ({len(self._undo._undo_stack)} nel registro)"
        )

    @Slot()
    def _on_redo(self) -> None:
        if self._live_mode:
            return
        if self._undo.is_debounce_active():
            self._commit_undo_point()
        nxt = self._undo.pop_redo(self._cues, self._current_row_or_index())
        if nxt is None:
            self._status_label.setText("Nessuna operazione da ripetere")
            return
        self._restore_snapshot(nxt)
        self._status_label.setText(
            f"↷ Ripeti — Modifica ripristinata ({len(self._undo._redo_stack)} ripetibili)"
        )

    def _update_window_title(self) -> None:
        name = Path(self._current_project_path).name if self._current_project_path else "Nuovo Show"
        mod = " *" if self._is_modified else ""
        from version import APP_VERSION
        self.setWindowTitle(f"BlindCue – [{name}{mod}] – Director Panel v{APP_VERSION}")

    def _mark_modified(self, modified: bool = True) -> None:
        self._is_modified = modified
        self._update_window_title()
