"""Cue List Manipulation mixin for MainWindow."""

from __future__ import annotations

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _CueManipMixin:
    def _on_add_media(self, media_type: MediaType) -> None:
        if self._live_mode:
            return
        ext_map = {
            MediaType.VIDEO: "Video (*.mp4 *.mkv *.avi *.mov *.webm)",
            MediaType.AUDIO: "Audio (*.mp3 *.wav *.flac *.ogg *.aac *.m4a)",
            MediaType.IMAGE: "Image (*.png *.jpg *.jpeg *.bmp *.gif *.webp)",
        }
        file_path, _ = QFileDialog.getOpenFileName(
            self, f"Add {media_type.value}", "", ext_map.get(media_type, "All Files (*)")
        )
        if file_path:
            self._add_cue_from_file(file_path, media_type)

    def _add_cue_from_file(self, file_path: str, media_type: MediaType | None = None) -> None:
        if media_type is None:
            media_type = self._detect_media_type(file_path)
        if media_type is None:
            QMessageBox.warning(self, "Unsupported File", f"Cannot determine media type for:\n{file_path}")
            return

        cue = Cue(name=os.path.basename(file_path), media_type=media_type, file_path=file_path)
        if media_type == MediaType.AUDIO:
            # One player per layer: music on L1 would be cut by the next photo
            # or video (also L1) started with it in "Simultanea" mode.
            cue.layer = 2
        self._append_new_cue(cue)

    def _append_new_cue(self, cue: Cue, *, at_top: bool = False) -> None:
        """Validate *cue*, insert it after the selected one (or at top if *at_top*),
        select it and record undo.

        See ``insert_position``: a cue tied to the next one (Simultaneous,
        Auto-GO, a group) gets the new cue after the end of its chain or group.
        """
        errors = cue.validate()
        if errors:
            QMessageBox.warning(self, "Validation Error", "\n".join(errors))
            return

        if self._undo.is_debounce_active():
            self._commit_undo_point()
        cue.status = CueStatus.LOADED
        if at_top:
            sel_row = -1
            pos = 0
            cue.parent_id = None
        else:
            sel_row = self._anchor_row_and_cue()[0] if self._selected_rows() else -1
            pos, parent_id = insert_position(self._cues, sel_row)
            cue.parent_id = parent_id
        self._cues.insert(pos, cue)
        self._refresh_cue_list()
        self._cue_list.setCurrentRow(pos)
        if not getattr(self, "_undo_batch", False):
            self._commit_undo_point()
        self._mark_modified(True)
        if 0 <= sel_row and pos != sel_row + 1:
            self._status_label.setText(
                f"Aggiunta dopo '{self._cues[pos - 1].name}', alla fine della catena "
                "Simultanea / Auto-GO o del gruppo"
            )
        else:
            self._status_label.setText(f"Added: {cue}")
        self._auto_save()
        logger.info("Added cue at row %d: %s", pos, cue)

    # ── Text cues (captions) ──────────────────────────────────────────
    def _on_add_text_cue(self) -> None:
        """Create a caption cue on Layer 3 with soft fades."""
        if self._live_mode:
            return
        from engine.text_render import render_text_png, text_cue_name

        from ui.text_cue_dialog import TextCueDialog

        dlg = TextCueDialog(None, self)
        if hasattr(dlg, "set_reference_cues"):
            dlg.set_reference_cues(
                self._cues,
                preferred_row=self._cue_list.currentRow(),
                layer0_path=getattr(self, "_layer0_image", None),
            )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        spec = dlg.spec()
        try:
            path = render_text_png(spec)
        except OSError as exc:
            QMessageBox.warning(self, "Cue di testo", str(exc))
            return
        cue = Cue(name=text_cue_name(spec), media_type=MediaType.IMAGE, file_path=path)
        cue.text_spec = spec
        cue.layer = 3
        cue.opacity_fade_in = 0.5
        cue.opacity_fade_out = 0.5
        self._append_new_cue(cue)

    def _on_edit_text_cue(self) -> None:
        """Re-open the caption editor for the selected text cue."""
        if self._live_mode:
            return
        from engine.text_render import render_text_png, text_cue_name

        from ui.text_cue_dialog import TextCueDialog

        cue = self._selected_cue()
        if cue is None or not cue.text_spec:
            QMessageBox.information(
                self, "Cue di testo",
                "Il cue selezionato non è un cue di testo. Aggiungine uno con il pulsante \"+ Testo\".",
            )
            return
        dlg = TextCueDialog(cue.text_spec, self)
        if hasattr(dlg, "set_reference_cues"):
            dlg.set_reference_cues(
                self._cues,
                current_cue_id=cue.cue_id,
                preferred_row=self._cue_list.currentRow(),
                layer0_path=getattr(self, "_layer0_image", None),
            )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        spec = dlg.spec()
        try:
            path = render_text_png(spec)
        except OSError as exc:
            QMessageBox.warning(self, "Cue di testo", str(exc))
            return
        if self._undo.is_debounce_active():
            self._commit_undo_point()
        if cue.name == text_cue_name(cue.text_spec):
            cue.name = text_cue_name(spec)
        cue.text_spec = spec
        cue.file_path = path
        self._refresh_cue_list()
        self._on_cue_selected(self._cue_list.currentRow())
        self._commit_undo_point()
        self._mark_modified(True)
        self._auto_save()

    @Slot(dict)
    def _on_inspector_text_spec_edited(self, spec: dict) -> None:
        """Apply live caption edits from the contextual Inspector 'Testo' tab."""
        if self._live_mode:
            return
        from engine.text_render import normalize_spec, render_text_png, text_cue_name

        sel_cues = self._selected_cues()
        if len(sel_cues) != 1:
            return
        cue = sel_cues[0]
        if not cue.text_spec:
            return
        clean = normalize_spec(spec)
        if clean == normalize_spec(cue.text_spec):
            return
        try:
            path = render_text_png(clean)
        except OSError as exc:
            self._status_label.setText(f"Errore rigenerazione testo: {exc}")
            return
        if cue.name == text_cue_name(cue.text_spec):
            cue.name = text_cue_name(clean)
        cue.text_spec = clean
        cue.file_path = path
        row = self._cue_list.currentRow()
        if 0 <= row < len(self._cues):
            self._refresh_rows_in_place([row])
            self._inspector.sync_header_and_text(row, cue)
            self._update_cue_readouts(row, cue)
        self._render_cue_in_preview(cue, load_image=True)
        if self._live_mirror_active:
            self._mirror_active_cue_to_live()
        self._schedule_undo_point()
        self._mark_modified(True)

    @Slot(str)
    def _on_file_dropped(self, file_path: str) -> None:
        if self._live_mode:
            return
        self._add_cue_from_file(file_path)

    def _on_files_dropped_on_list(self, paths: list[str], row: int) -> None:
        """Files dropped on the cue list go after the row they were dropped on.

        Below the last row they go to the end. Each new cue becomes the
        selected one, so several files keep the order they were dropped in.
        """
        if self._live_mode:
            return
        media = [p for p in paths if self._detect_media_type(p) is not None]
        skipped = [os.path.basename(p) for p in paths if p not in media]
        if 0 <= row < len(self._cues):
            self._cue_list.setCurrentRow(row)
        else:
            self._cue_list.clearSelection()
            self._cue_list.setCurrentCell(-1, -1)
        # One drop = one undo step, however many files it brings.
        self._undo_batch = True
        try:
            for path in media:
                self._add_cue_from_file(path)
        finally:
            self._undo_batch = False
        if media:
            self._commit_undo_point()
        if skipped:
            self._status_label.setText(f"File non supportati, ignorati: {', '.join(skipped)}")

    def _move_selected_cue(self, delta: int) -> None:
        sel_rows = self._selected_rows()
        if len(sel_rows) != 1 or delta == 0:
            return
        row = sel_rows[0]
        if not (0 <= row < len(self._cues)):
            return

        moving_cue = self._cues[row]
        new_row: int | None = None

        def _ancestor_with_parent(idx: int, wanted_parent: int | None) -> int:
            cur = idx
            seen: set[int] = set()
            while 0 <= cur < len(self._cues) and self._cues[cur].parent_id != wanted_parent:
                pid = self._cues[cur].parent_id
                if pid is None or pid in seen:
                    break
                seen.add(pid)
                p_idx = next((i for i, c in enumerate(self._cues) if c.cue_id == pid), -1)
                if p_idx < 0:
                    break
                cur = p_idx
            return cur

        if moving_cue.media_type == MediaType.GROUP:
            # Move the entire group block [row .. blk_end] as one contiguous unit so
            # its children never detach and neighboring groups are never split.
            blk_end = block_end(self._cues, row)
            block = self._cues[row:blk_end + 1]
            if delta < 0:
                if row == 0:
                    return
                prev_idx = row - 1
                prev_cue = self._cues[prev_idx]
                if moving_cue.parent_id is not None and prev_cue.cue_id == moving_cue.parent_id:
                    moving_cue.parent_id = prev_cue.parent_id
                elif prev_cue.parent_id != moving_cue.parent_id:
                    prev_idx = _ancestor_with_parent(prev_idx, moving_cue.parent_id)
                if self._undo.is_debounce_active():
                    self._commit_undo_point()
                del self._cues[row:blk_end + 1]
                self._cues[prev_idx:prev_idx] = block
                new_row = prev_idx
            else:
                after_idx = blk_end + 1
                if after_idx >= len(self._cues):
                    return
                if moving_cue.parent_id is not None and self._cues[after_idx].parent_id != moving_cue.parent_id:
                    parent_c = next((c for c in self._cues if c.cue_id == moving_cue.parent_id), None)
                    moving_cue.parent_id = parent_c.parent_id if parent_c is not None else None
                next_end = block_end(self._cues, after_idx)
                if self._undo.is_debounce_active():
                    self._commit_undo_point()
                del self._cues[row:blk_end + 1]
                insert_at = next_end + 1 - len(block)
                self._cues[insert_at:insert_at] = block
                new_row = insert_at
        else:
            target_row = row + delta
            if not (0 <= target_row < len(self._cues)):
                return
            if self._undo.is_debounce_active():
                self._commit_undo_point()

            target_cue = self._cues[target_row]

            if moving_cue.parent_id is None:
                # Root cue: jump over an adjacent group block instead of splitting it.
                if delta < 0 and target_cue.parent_id is not None:
                    dest = _ancestor_with_parent(target_row, None)
                    self._cues.pop(row)
                    self._cues.insert(dest, moving_cue)
                    new_row = dest
                elif delta > 0 and target_cue.media_type == MediaType.GROUP:
                    dest_end = block_end(self._cues, target_row)
                    self._cues.pop(row)
                    self._cues.insert(dest_end, moving_cue)
                    new_row = dest_end
                else:
                    self._cues[row], self._cues[target_row] = self._cues[target_row], self._cues[row]
                    new_row = target_row
            else:
                # Child cue inside a group
                if delta < 0 and moving_cue.parent_id == target_cue.cue_id:
                    moving_cue.parent_id = target_cue.parent_id
                    self._cues[row], self._cues[target_row] = self._cues[target_row], self._cues[row]
                    new_row = target_row
                    self._status_label.setText(
                        f"Estratta cue '{moving_cue.name}' dal gruppo (spostata sopra la scena)"
                    )
                elif delta < 0 and target_cue.parent_id != moving_cue.parent_id:
                    # Jump over a sibling nested sub-group block cleanly.
                    dest = _ancestor_with_parent(target_row, moving_cue.parent_id)
                    self._cues.pop(row)
                    self._cues.insert(dest, moving_cue)
                    new_row = dest
                elif delta > 0 and target_cue.parent_id != moving_cue.parent_id:
                    parent_c = next((c for c in self._cues if c.cue_id == moving_cue.parent_id), None)
                    moving_cue.parent_id = parent_c.parent_id if parent_c is not None else None
                    if target_cue.media_type == MediaType.GROUP:
                        dest_end = block_end(self._cues, target_row)
                        self._cues.pop(row)
                        self._cues.insert(dest_end, moving_cue)
                        new_row = dest_end
                    else:
                        self._cues[row], self._cues[target_row] = self._cues[target_row], self._cues[row]
                        new_row = target_row
                    self._status_label.setText(
                        f"Estratta cue '{moving_cue.name}' dal gruppo (spostata sotto la scena)"
                    )
                elif delta > 0 and target_cue.media_type == MediaType.GROUP:
                    # Jump below a sibling nested sub-group block instead of splitting it.
                    dest_end = block_end(self._cues, target_row)
                    self._cues.pop(row)
                    self._cues.insert(dest_end, moving_cue)
                    new_row = dest_end
                else:
                    self._cues[row], self._cues[target_row] = self._cues[target_row], self._cues[row]
                    new_row = target_row

        if new_row is None:
            return
        self._current_index = new_row
        self._refresh_cue_list(keep_selection=False, select_row=new_row)
        self._sync_inspector_header_and_text(new_row, self._cues[new_row])
        self._commit_undo_point()
        self._mark_modified(True)
        self._auto_save()

    @Slot()
    def _on_move_up(self) -> None:
        if self._live_mode:
            return
        self._move_selected_cue(-1)

    @Slot()
    def _on_move_down(self) -> None:
        if self._live_mode:
            return
        self._move_selected_cue(1)

    @Slot()
    def _on_delete_cue(self) -> None:
        if self._live_mode:
            return
        focus_w = QApplication.focusWidget()
        if isinstance(focus_w, (QLineEdit, QAbstractSpinBox, QComboBox, QPlainTextEdit)):
            return

        sel_rows = self._selected_rows()
        if not sel_rows:
            return
        if self._undo.is_debounce_active():
            self._commit_undo_point()
        anchor_row, _ = self._anchor_row_and_cue()
        self._undo.update_current_index(anchor_row)

        removed = [self._cues.pop(r) for r in sorted(sel_rows, reverse=True)]
        remaining_ids = {c.cue_id for c in self._cues}
        cleared_slots: set[int] = set()
        cancelled_wait_slots: set[int] = set()
        for rem in removed:
            had_phase = rem.cue_id in self._live_phase_tags
            if had_phase:
                self._live_phase_tags.pop(rem.cue_id, None)
            self._live_fractions.pop(rem.cue_id, None)
            if rem.media_type == MediaType.ACTION:
                # No layer of its own: only its pending Pre-Delay / Auto-GO wait goes.
                self.action_cancel_requested.emit(rem.cue_id)
                if getattr(self, "_suspended_checklist_id", None) == rem.cue_id:
                    self._suspended_checklist_id = None
                banner = getattr(self, "_note_banner", None)
                if banner is not None and banner.cue_id() == rem.cue_id:
                    banner.dismiss()
            elif rem.media_type != MediaType.GROUP and (rem.status == CueStatus.LIVE or had_phase):
                slot = self._runtime_slot(rem)
                other_live_on_slot = (
                    rem.status != CueStatus.LIVE
                    and any(
                        c.status == CueStatus.LIVE
                        and c.media_type != MediaType.GROUP
                        and self._runtime_slot(c) == slot
                        for c in self._cues
                    )
                )
                if other_live_on_slot:
                    if slot not in cancelled_wait_slots:
                        cancelled_wait_slots.add(slot)
                        self.waiting_cancel_requested.emit(slot)
                elif slot not in cleared_slots:
                    cleared_slots.add(slot)
                    self._reset_live_label(slot)
                    self.layer_clear_requested.emit(slot)
            if rem.media_type == MediaType.GROUP:
                self._released_groups.discard(rem.cue_id)
                promoted_parent = rem.parent_id if rem.parent_id in remaining_ids else None
                for c in self._cues:
                    if c.parent_id == rem.cue_id:
                        c.parent_id = promoted_parent
        ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)
        first_row = sel_rows[0]
        self._refresh_cue_list(keep_selection=False)
        if self._cues:
            self._cue_list.setCurrentRow(min(first_row, len(self._cues) - 1))
        else:
            self._current_index = -1
            self._reset_idle_preview_ui()
            self._update_inspector(None)
        self._commit_undo_point()
        self._mark_modified(True)
        if len(removed) == 1:
            rem = removed[0]
            self._status_label.setText(
                f"Deleted: {format_cue_ref(first_row, rem)} '{rem.name}' (Ctrl+Z per ripristinare)"
            )
        else:
            self._status_label.setText(
                f"Eliminate {len(removed)} cue selezionate (Ctrl+Z per ripristinare)"
            )
        self._auto_save()
        logger.info("Deleted %d cue(s)", len(removed))
