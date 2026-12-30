"""Playback Transport (GO / Blackout / Panic) mixin for MainWindow."""

from __future__ import annotations

import math
import time

from i18n import tr

from ui.cue_table import (
    ROLE_IS_LIVE,
    ROLE_IS_STANDBY,
    ROLE_PHASE_TXT,
    ROLE_PLAYED,
)
from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    ShowEngine,
    _AutosaveWorker,
    chain_indices,
)

GO_GUARD_SETTINGS_KEY = "live/go_guard_ms"
GO_GUARD_DEFAULT_MS = 400


def read_go_guard_ms() -> int:
    """Double-GO guard window in ms from QSettings (0 = guard off)."""
    try:
        value = int(QSettings("BlindCue", "BlindCue").value(GO_GUARD_SETTINGS_KEY, GO_GUARD_DEFAULT_MS))
    except (TypeError, ValueError):
        value = GO_GUARD_DEFAULT_MS
    return max(0, min(value, 5000))


FADE_ALL_SETTINGS_KEY = "live/fade_all_sec"
FADE_ALL_DEFAULT_SEC = 1.0

GO_AUTOSAVE_DEBOUNCE_MS = 2500


def read_fade_all_sec() -> float:
    """Fade All duration in seconds from QSettings (0.1–10 s)."""
    try:
        value = float(QSettings("BlindCue", "BlindCue").value(FADE_ALL_SETTINGS_KEY, FADE_ALL_DEFAULT_SEC))
    except (TypeError, ValueError):
        value = FADE_ALL_DEFAULT_SEC
    if not math.isfinite(value):
        value = FADE_ALL_DEFAULT_SEC
    return max(0.1, min(value, 10.0))


class _TransportMixin:
    def _exclusive_blocker(self) -> Cue | None:
        """The live cue marked exclusive that refuses a manual GO, if any.

        A ``MediaType.GROUP`` container keeps ``CueStatus.LIVE`` after its
        children finish, so an exclusive group blocks GO only while at least
        one descendant is actually live or waiting in a PRE/POST phase.
        """
        tags = getattr(self, "_live_phase_tags", {}) or {}

        def _has_running_descendant(group_id: int, visited: set[int]) -> bool:
            if group_id in visited:
                return False
            visited.add(group_id)
            for child in ShowEngine.children_of(self._cues, group_id):
                if child.media_type == MediaType.GROUP:
                    if _has_running_descendant(child.cue_id, visited):
                        return True
                elif child.status == CueStatus.LIVE or child.cue_id in tags:
                    return True
            return False

        for cue in self._cues:
            if not getattr(cue, "exclusive", False) or cue.status != CueStatus.LIVE:
                continue
            if cue.media_type == MediaType.GROUP:
                if _has_running_descendant(cue.cue_id, set()):
                    return cue
                continue
            return cue
        return None

    def _manual_go_allowed(self) -> bool:
        """Gate shared by every manual GO: exclusive cue first, then the double-GO guard.

        A forced GO (Ctrl+Space) skips the exclusive check only.
        """
        forced = bool(getattr(self, "_go_force_once", False))
        self._go_force_once = False
        if not forced:
            blocker = self._exclusive_blocker()
            if blocker is not None:
                self._status_label.setText(
                    f"GO bloccato: '{blocker.name}' è esclusiva ed è in onda — Ctrl+Spazio per forzare"
                )
                logger.info("[GO] Refused: exclusive cue #%d is live", blocker.cue_id)
                return False
        return self._go_guard_allows()

    @Slot()
    def _on_go_forced(self) -> None:
        """Ctrl+Space: GO even while an exclusive cue is live."""
        if self._is_text_input_focused():
            return
        self._go_force_once = True
        try:
            self._on_go()
        finally:
            self._go_force_once = False

    def _go_guard_allows(self) -> bool:
        """Swallow a second GO that arrives within the guard window.

        A double press of Space, a bouncing remote button or a double-click
        would otherwise fire two cues in a row. The window is measured from
        the last GO that was accepted; ``live/go_guard_ms`` = 0 disables it.
        """
        guard_ms = getattr(self, "_go_guard_ms", None)
        if guard_ms is None:
            guard_ms = self._go_guard_ms = read_go_guard_ms()
        now = time.monotonic()
        last = getattr(self, "_last_go_at", None)
        if guard_ms > 0 and last is not None and (now - last) * 1000.0 < guard_ms:
            self._status_label.setText(f"GO ignorato: secondo GO entro {guard_ms} ms")
            logger.info("[GO] Ignored second GO within %d ms", guard_ms)
            return False
        self._last_go_at = now
        return True

    @Slot()
    def _on_go_shortcut(self) -> None:
        """Keyboard Space trigger: suppressed while typing in text/spin/combo inputs."""
        if self._is_text_input_focused():
            return
        self._on_go()

    @Slot()
    def _on_go(self) -> None:
        """Direct GO trigger (GO buttons, double-click, programmatic calls): always fires."""
        if not self._cues:
            self._status_label.setText("Scaletta vuota — Aggiungi prima dei file multimediali")
            return
        if not self._manual_go_allowed():
            return

        if hasattr(self, "_earcon_mgr"):
            self._earcon_mgr.play_go()

        if not self._live_mode:
            self._apply_inspector_to_cue()

        target_idx = self._go_target_index()
        self._remember_manual_go(target_idx)
        self._fire_cue_chain(target_idx)

    def _set_standby_row_for_go(self, row: int) -> None:
        """Advance standby selection without triggering redundant selection signals in LIVE mode."""
        if not (0 <= row < len(self._cues)):
            return
        if self._live_mode:
            self._updating_cue_list = True
            try:
                self._cue_list.setCurrentRow(row)
            finally:
                self._updating_cue_list = False
            self._current_index = row
            self._undo.update_current_index(row)
        else:
            self._cue_list.setCurrentRow(row)

    def _schedule_go_autosave(self) -> None:
        """Debounce autosave by 2.5 s after a GO to avoid GUI JSON serialization stalls."""
        timer = getattr(self, "_go_autosave_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._auto_save)
            self._go_autosave_timer = timer
        timer.start(GO_AUTOSAVE_DEBOUNCE_MS)

    def _flush_pending_go_autosave(self) -> None:
        """Flush a pending debounced GO autosave immediately (e.g. on LIVE exit or close)."""
        timer = getattr(self, "_go_autosave_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
            self._auto_save()

    def _note_fired(self, cue: Cue) -> None:
        """A cue was started (GO, Auto-GO, chain, group): ✓ in the list, and in which order."""
        self._played_ids.add(cue.cue_id)
        self._fire_seq += 1
        self._fired_at[cue.cue_id] = self._fire_seq
        if cue.parent_id is not None and cue.parent_id in self._released_groups:
            # A released Loop Scena never comes back to its first child by
            # itself: starting that child again starts the loop again.
            kids = ShowEngine.children_of(self._cues, cue.parent_id)
            if kids and kids[0] is cue:
                self._released_groups.discard(cue.parent_id)

    def _go_target_index(self) -> int:
        """Row the next GO fires: the selected one, else the last fired, else the top."""
        row, _ = self._anchor_row_and_cue()
        if 0 <= row < len(self._cues):
            return row
        if 0 <= self._current_index < len(self._cues):
            return self._current_index
        return 0

    def _remember_manual_go(self, idx: int) -> None:
        """Note the cue an operator started by hand (GO, remote, forced start).

        After a stop the next GO points back at it, so a GO given too early
        can simply be repeated at the right moment. A hand-given GO also
        moves past the operator note on screen (an Auto-GO does not).
        """
        if 0 <= idx < len(self._cues):
            self._last_manual_go_cue = self._cues[idx]
        self._dismiss_note_on_go()

    def _fire_cue_chain(self, start_idx: int, auto: bool = False) -> None:
        """Fire cue at *start_idx*, advancing immediately across any SIMULTANEOUS chain or Group execution.

        *auto*: started by an Auto-GO, not by the operator. Then the GO
        pointer only moves forward: if the operator already set it past this
        cue (e.g. to the cue after a released Loop Scena), it stays there.
        """
        if not (0 <= start_idx < len(self._cues)):
            return
        held_row = self._go_target_index() if auto else -1

        start_cue = self._cues[start_idx]

        # Auto-expand if cue belongs to a collapsed group
        if start_cue.parent_id is not None:
            parent_cue = next((c for c in self._cues if c.cue_id == start_cue.parent_id), None)
            if parent_cue and parent_cue.collapsed:
                p_row = self._cues.index(parent_cue)
                self._toggle_group_collapsed(p_row)

        if start_cue.media_type == MediaType.GROUP:
            self._fire_group_cue(start_idx, start_cue)
            return

        chain = chain_indices(self._cues, start_idx)
        last_fired_idx = chain[-1]
        prev_live_rows = (
            [i for i, c in enumerate(self._cues) if c.status == CueStatus.LIVE]
            if self._live_mode else []
        )
        prev_standby_row = self._go_target_index() if self._live_mode else -1
        self._live_show_panel.notify_first_go()
        extra_dirty_rows: set[int] = set()
        for c_idx in chain:
            cue = self._cues[c_idx]
            self._note_fired(cue)
            if cue.media_type == MediaType.GROUP:
                self._fire_group_child(cue, depth=0)
                extra_dirty_rows.update(range(c_idx, block_end(self._cues, c_idx) + 1))
                self._current_index = c_idx
                logger.info("[GO] Fired chained group #%d: %s", cue.cue_id, cue)
                continue
            # An action cue takes no layer: it must not demote what plays there.
            if cue.pre_delay <= 0.02 and cue.media_type != MediaType.ACTION:
                ShowEngine.promote_to_live(self._cues, cue, dual_active=self._dual_output_active)
                self._update_live_layer_label(cue)
            self._current_index = c_idx
            self.cue_fired.emit(cue)
            logger.info("[GO] Fired cue #%d: %s", cue.cue_id, cue)

        if not self._live_mode:
            ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)
            self._refresh_cue_list(keep_selection=False)
        else:
            ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)

        first_cue = self._cues[start_idx]
        ref = format_cue_ref(start_idx, first_cue)
        fired_cue = self._cues[last_fired_idx]
        last_block_end = block_end(self._cues, last_fired_idx)
        if fired_cue.media_type == MediaType.GROUP:
            kids = ShowEngine.children_of(self._cues, fired_cue.cue_id)
            g_mode = getattr(fired_cue, "group_mode", GroupMode.STEP.value)
            if not kids:
                next_idx = last_fired_idx + 1
            elif g_mode in (GroupMode.SIMULTANEOUS.value, GroupMode.RANDOM.value, GroupMode.LOOP.value):
                next_idx = last_block_end + 1
                if g_mode == GroupMode.LOOP.value and next_idx >= len(self._cues):
                    next_idx = self._cues.index(kids[0])
            elif len(kids) > 1:
                next_idx = self._cues.index(kids[1])
            else:
                next_idx = last_block_end + 1
        else:
            next_idx = last_fired_idx + 1
            if (ShowEngine.group_mode_of(self._cues, fired_cue) == GroupMode.LOOP.value
                    and fired_cue.parent_id not in self._released_groups):
                # Loop Scena: the standby returns to the first element instead of
                # falling past the container once the last child has fired
                # (not after a release: then the scene ends and the show goes on).
                kids = ShowEngine.children_of(self._cues, fired_cue.parent_id)
                inside = next_idx < len(self._cues) and any(
                    kid is self._cues[next_idx] for kid in kids)
                if kids and not inside:
                    next_idx = next(
                        (i for i, c in enumerate(self._cues) if c is kids[0]), next_idx)
        if held_row > last_block_end and held_row < len(self._cues):
            next_idx = held_row  # an Auto-GO never pulls the GO pointer back
        # An action cue has already written what it did on the status line.
        is_action = first_cue.media_type == MediaType.ACTION
        target_standby_idx = next_idx if next_idx < len(self._cues) else last_fired_idx
        if next_idx < len(self._cues):
            self._set_standby_row_for_go(next_idx)
            next_ref = format_cue_ref(next_idx, self._cues[next_idx])
            if not is_action:
                self._status_label.setText(
                    f"LIVE → {ref} '{first_cue.name}' (Layer {first_cue.layer}) | Standby: {next_ref} '{self._cues[next_idx].name}'"
                )
        else:
            self._set_standby_row_for_go(last_fired_idx)
            if not is_action:
                self._status_label.setText(
                    f"LIVE → {ref} '{first_cue.name}' (Layer {first_cue.layer}) — Fine scaletta (premi GO per rilanciare)"
                )
        if not self._live_mode and self._live_resume_id is not None:
            # The show moved on while the editor is open: LIVE resumes from here.
            self._live_resume_id = self._cues[target_standby_idx].cue_id

        if self._live_mode:
            self._live_design_dirty = True
            dirty_rows = set(prev_live_rows) | set(chain) | extra_dirty_rows | {target_standby_idx}
            if 0 <= prev_standby_row < len(self._cues):
                dirty_rows.add(prev_standby_row)
            if not self._sync_live_rows_fast(dirty_rows, target_standby_idx):
                self._sync_live_view()
        else:
            self._sync_live_view()
        self._schedule_go_autosave()

    def _fire_group_cue(self, group_idx: int, group_cue: Cue, depth: int = 0) -> None:
        """Execute a MediaType.GROUP container cue according to its group_mode."""
        prev_live_rows = (
            [i for i, c in enumerate(self._cues) if c.status == CueStatus.LIVE]
            if (self._live_mode and depth == 0) else []
        )
        prev_standby_row = self._go_target_index() if (self._live_mode and depth == 0) else -1
        children = ShowEngine.children_of(self._cues, group_cue.cue_id)
        # The container is "executed" even when empty: keeping it LOADED made
        # the operator think the GO was swallowed.
        group_cue.status = CueStatus.LIVE
        self._note_fired(group_cue)
        self._released_groups.discard(group_cue.cue_id)  # a new run loops again
        if not children:
            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            next_idx = group_idx + 1
            if next_idx < len(self._cues):
                self._set_standby_row_for_go(next_idx)
            target_standby_idx = next_idx if next_idx < len(self._cues) else group_idx
            if self._live_mode and depth == 0:
                self._live_design_dirty = True
                dirty_rows = set(prev_live_rows) | {group_idx, target_standby_idx}
                if 0 <= prev_standby_row < len(self._cues):
                    dirty_rows.add(prev_standby_row)
                if not self._sync_live_rows_fast(dirty_rows, target_standby_idx):
                    self._sync_live_view()
            else:
                self._sync_live_view()
            self._schedule_go_autosave()
            return

        self._live_show_panel.notify_first_go()
        mode = getattr(group_cue, "group_mode", GroupMode.STEP.value)

        if group_cue.collapsed:
            self._toggle_group_collapsed(group_idx)

        fired_child_rows: set[int] = set()

        if mode == GroupMode.SIMULTANEOUS.value:
            for child in children:
                self._fire_group_child(child, depth)
                fired_child_rows.add(self._cues.index(child))

            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            last_child_idx = self._cues.index(children[-1])
            target_standby_idx = ShowEngine.next_standby_index(self._cues, last_child_idx)
            self._set_standby_row_for_go(target_standby_idx)

        elif mode == GroupMode.RANDOM.value:
            import random
            pool = children
            if len(children) > 1:
                # The inspector promises "senza ripetere due volte di fila lo
                # stesso elemento": draw from the other children only.
                last_id = getattr(group_cue, "_last_random_child_id", None)
                fresh = [c for c in children if c.cue_id != last_id]
                if fresh:
                    pool = fresh
            chosen = random.choice(pool)  # nosec B311  # Non-cryptographic cue shuffle
            group_cue._last_random_child_id = chosen.cue_id
            self._fire_group_child(chosen, depth)
            fired_child_rows.add(self._cues.index(chosen))
            logger.info("[GO-GROUP-RANDOM] Fired random child #%d '%s'", chosen.cue_id, chosen.name)
            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            last_child_idx = self._cues.index(children[-1])
            next_idx = last_child_idx + 1
            if next_idx < len(self._cues):
                self._set_standby_row_for_go(next_idx)
                target_standby_idx = next_idx
            else:
                target_standby_idx = self._go_target_index()

        elif mode == GroupMode.SEQUENCE.value:
            first_child = children[0]
            self._fire_group_child(first_child, depth)
            fired_child_rows.add(self._cues.index(first_child))
            logger.info("[GO-GROUP-SEQ] Fired child 0 #%d '%s'", first_child.cue_id, first_child.name)
            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            if len(children) > 1:
                target_standby_idx = self._cues.index(children[1])
                self._set_standby_row_for_go(target_standby_idx)
            else:
                next_idx = self._cues.index(first_child) + 1
                if next_idx < len(self._cues):
                    self._set_standby_row_for_go(next_idx)
                    target_standby_idx = next_idx
                else:
                    target_standby_idx = self._go_target_index()

        elif mode == GroupMode.LOOP.value:
            first_child = children[0]
            self._fire_group_child(first_child, depth)
            fired_child_rows.add(self._cues.index(first_child))
            logger.info("[GO-GROUP-LOOP] Fired child 0 #%d '%s'", first_child.cue_id, first_child.name)
            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            # Loop Scena cascades automatically across its children; place Standby
            # past the group so the next GO (keyboard or Web/OSC remote) reaches
            # the following cue (e.g. ACTION_RELEASE or the next scene) instead of
            # staying trapped inside the loop forever.
            after_idx = block_end(self._cues, group_idx) + 1
            if after_idx < len(self._cues):
                target_standby_idx = after_idx
            else:
                target_standby_idx = self._cues.index(first_child)
            self._set_standby_row_for_go(target_standby_idx)

        else:  # STEP
            first_child = children[0]
            self._fire_group_child(first_child, depth)
            fired_child_rows.add(self._cues.index(first_child))
            logger.info("[GO-GROUP-STEP] Fired child 0 #%d '%s'", first_child.cue_id, first_child.name)
            if not self._live_mode:
                self._refresh_cue_list(keep_selection=False)
            if len(children) > 1:
                target_standby_idx = self._cues.index(children[1])
                self._set_standby_row_for_go(target_standby_idx)
            else:
                next_idx = self._cues.index(first_child) + 1
                if next_idx < len(self._cues):
                    self._set_standby_row_for_go(next_idx)
                    target_standby_idx = next_idx
                else:
                    target_standby_idx = self._go_target_index()

        if (
            depth == 0
            and ShowEngine.demote_idle_live_groups(self._cues, self._live_phase_tags)
            and not self._live_mode
        ):
            self._refresh_cue_list(keep_selection=True)
        if not self._live_mode and self._live_resume_id is not None and depth == 0 and 0 <= target_standby_idx < len(self._cues):
            self._live_resume_id = self._cues[target_standby_idx].cue_id

        if self._live_mode and depth == 0:
            self._live_design_dirty = True
            dirty_rows = set(prev_live_rows) | {group_idx, target_standby_idx} | fired_child_rows
            if 0 <= prev_standby_row < len(self._cues):
                dirty_rows.add(prev_standby_row)
            if not self._sync_live_rows_fast(dirty_rows, target_standby_idx):
                self._sync_live_view()
        elif not self._live_mode:
            self._sync_live_view()
        if depth == 0:
            self._schedule_go_autosave()

    def _fire_group_child(self, child: Cue, depth: int) -> None:
        """Launch one group child; a nested container expands recursively.

        Without this, a group holding another group emitted ``cue_fired`` for
        the container, ``main.py`` had no media branch for it, and the inner
        media silently never played.
        """
        if child.media_type == MediaType.GROUP:
            if depth >= 3:
                logger.warning("[GO-GROUP] Annidamento troppo profondo su '%s'", child.name)
                return
            self._fire_group_cue(self._cues.index(child), child, depth + 1)
            return
        if child.pre_delay <= 0.02 and child.media_type != MediaType.ACTION:
            ShowEngine.promote_to_live(self._cues, child, dual_active=self._dual_output_active)
            self._update_live_layer_label(child)
        self._note_fired(child)
        self.cue_fired.emit(child)

    def _sync_live_rows_fast(self, rows: set[int], standby_row: int) -> bool:
        """O(1) per-row update of *rows* in ``live_table`` during LIVE Show Mode.

        Avoids iterating or rebuilding all ``N`` rows of ``live_table`` when
        only the fired cue(s), demoted live cue(s) and next standby row changed.
        Returns False if ``live_table`` is not yet populated for all cues so
        the caller can fall back to a full ``_sync_live_view()``.
        """
        self._update_go_button_text()
        if not hasattr(self, "_live_show_panel"):
            self._live_fast_standby_row = standby_row
            return True
        panel = self._live_show_panel
        table = panel.live_table
        total = len(self._cues)
        if table.rowCount() != total:
            return False

        phases = self._live_phase_tags or {}
        played_ids = self._played_ids
        panel._updating_table = True
        prev_updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        try:
            for r in rows:
                if not (0 <= r < total):
                    continue
                cue = self._cues[r]
                is_live = cue.status == CueStatus.LIVE
                is_standby = (r == standby_row and not is_live)
                phase_txt = phases.get(cue.cue_id, "")
                is_waiting = bool(phase_txt)
                status_txt = (
                    "LIVE"
                    if is_live
                    else ("STANDBY" if is_standby else ("ATTESA" if is_waiting else "PRONTO"))
                )
                status_clr = (
                    "#4ade80"
                    if is_live
                    else ("#fcd34d" if is_standby else ("#7dd3fc" if is_waiting else "#94a3b8"))
                )
                is_played = cue.cue_id in played_ids
                for c_idx in range(6):
                    it = table.item(r, c_idx)
                    if it is None:
                        return False
                    if it.data(ROLE_IS_LIVE) != is_live:
                        it.setData(ROLE_IS_LIVE, is_live)
                    if it.data(ROLE_IS_STANDBY) != is_standby:
                        it.setData(ROLE_IS_STANDBY, is_standby)
                    if it.data(ROLE_PHASE_TXT) != phase_txt:
                        it.setData(ROLE_PHASE_TXT, phase_txt)
                    if it.data(ROLE_STATUS_TXT) != status_txt:
                        it.setData(ROLE_STATUS_TXT, status_txt)
                    if it.data(ROLE_STATUS_CLR) != status_clr:
                        it.setData(ROLE_STATUS_CLR, status_clr)
                    if it.data(ROLE_PLAYED) != is_played:
                        it.setData(ROLE_PLAYED, is_played)
                    if c_idx == 4:
                        panel._apply_live_time(it, panel._live_times.get(cue.cue_id))
                    elif c_idx == 5 and it.text() != status_txt:
                        it.setText(status_txt)

            if 0 <= standby_row < total:
                table.selectRow(standby_row)
                sb_cue = self._cues[standby_row]
                ref = format_cue_ref(standby_row, sb_cue)
                q_badge = (
                    f"[{sb_cue.q_label.strip()}] "
                    if (sb_cue.q_label and sb_cue.q_label.strip())
                    else ""
                )
                if sb_cue.media_type == MediaType.GROUP:
                    layer_badge = "[SCENA]"
                elif sb_cue.media_type == MediaType.ACTION:
                    layer_badge = ""
                else:
                    sb_prefix = (
                        "B·"
                        if normalize_output_target(getattr(sb_cue, "output_target", "A")) == "B"
                        else ""
                    )
                    layer_badge = f"[{sb_prefix}L{sb_cue.layer}]"
                type_map = {
                    MediaType.VIDEO: "VID",
                    MediaType.AUDIO: "AUD",
                    MediaType.IMAGE: "IMG",
                    MediaType.GROUP: "GRP",
                    MediaType.ACTION: "ACT",
                }
                type_tag = (
                    "TXT"
                    if sb_cue.text_spec
                    else type_map.get(sb_cue.media_type, sb_cue.media_type.value[:3])
                )
                extra_tags: list[str] = []
                if sb_cue.pre_delay > 0:
                    extra_tags.append(f"⏳ Pre +{sb_cue.pre_delay:.1f}s")
                if sb_cue.follow_mode == FollowMode.AUTO_FOLLOW.value:
                    extra_tags.append(tr("⤵ Auto-GO al termine"))
                elif sb_cue.follow_mode == FollowMode.SIMULTANEOUS.value:
                    extra_tags.append(tr("⇉ + Cue successiva simultanea"))
                if sb_cue.loop:
                    extra_tags.append(tr("🔁 Loop"))
                extras_str = ("   │   " + " · ".join(extra_tags)) if extra_tags else ""
                notes_str = f"   │   {tr('📝 Note:')} {sb_cue.notes}" if sb_cue.notes else ""
                panel.lbl_standby_banner.setText(
                    f"PROSSIMA IN STANDBY:  #{standby_row + 1} {q_badge}'{sb_cue.name}'  "
                    f"{layer_badge} [{type_tag}]{extras_str}{notes_str}"
                )
                panel.btn_go.setToolTip(
                    f"Esegui cue in Standby: {ref} '{sb_cue.name}'\n"
                    "Scorciatoia principale da tastiera: [ BARRA SPAZIATRICE ]"
                )
            else:
                table.clearSelection()
                panel.lbl_standby_banner.setText("Nessuna cue pronta in scaletta")
                panel.btn_go.setToolTip(
                    "Esegui prossima cue\n"
                    "Scorciatoia principale da tastiera: [ BARRA SPAZIATRICE ]"
                )

            has_live_inf_sec = any(
                c.status == CueStatus.LIVE
                and any(s.loops == 0 and not s.skip for s in c.sections)
                for c in self._cues
            )
            panel.btn_break_loop.setVisible(has_live_inf_sec)
        finally:
            table.blockSignals(False)
            table.setUpdatesEnabled(prev_updates)
            panel._updating_table = False
        self._live_fast_standby_row = standby_row
        return True

    @Slot()
    def _on_blackout(self) -> None:
        if hasattr(self, "_earcon_mgr"):
            self._earcon_mgr.play_stop()
        self._last_go_at = None
        sel = self._selected_cue()
        if sel is not None and sel.status == CueStatus.LIVE:
            self.set_live_section_index(sel.cue_id, -1)
        self._live_phase_tags.clear()
        self._released_groups.clear()
        self._output.show_fallback()
        if getattr(self, "_output_b", None) is not None:
            self._output_b.show_fallback()
        ShowEngine.demote_all_live(self._cues)
        self._live_fast_standby_row = None
        self._refresh_cue_list()
        for sp in self._for_each_status_panel():
            sp.reset_all_layers()
        self._clear_all_live_clocks()
        self.set_global_paused(False, silent=True)
        self.blackout_requested.emit()
        self._status_label.setText("BLACKOUT — Output ripristinato a Layer 0 (Tappo)")
        logger.info("[BLACKOUT] Activated")

    def _stopped_manual_go_index(self) -> int | None:
        """Row of the last hand-started cue if it is still running or waiting.

        Called before a stop. Only the cue the operator started counts:
        background music started earlier in the act must not take the next
        GO, and a cue already in its Post-Delay has finished playing.
        """
        cue = getattr(self, "_last_manual_go_cue", None)
        if cue is None:
            return None
        idx = next((i for i, c in enumerate(self._cues) if c is cue), None)
        if idx is None:
            return None
        tags = getattr(self, "_live_phase_tags", {}) or {}

        def running(c: Cue) -> bool:
            return c.status == CueStatus.LIVE or str(tags.get(c.cue_id, "")).startswith("PRE")

        if cue.media_type == MediaType.GROUP:
            kids = ShowEngine.children_of(self._cues, cue.cue_id)
            return idx if any(running(k) for k in kids) else None
        return idx if running(cue) else None

    def _standby_on_first_stopped(self, first_stopped: int | None) -> None:
        """After a stop, put the next GO back on the hand-started cue that was stopped."""
        if first_stopped is not None and 0 <= first_stopped < len(self._cues):
            self._current_index = first_stopped
            self._cue_list.setCurrentRow(first_stopped)

    @Slot()
    def _on_fade_all(self) -> None:
        """Fade All: every layer fades out together (Shift+Esc), a softer PANIC."""
        seconds = read_fade_all_sec()
        first_stopped = self._stopped_manual_go_index()
        if hasattr(self, "_earcon_mgr"):
            self._earcon_mgr.play_stop()
        self._last_go_at = None
        sel = self._selected_cue()
        if sel is not None and sel.status == CueStatus.LIVE:
            self.set_live_section_index(sel.cue_id, -1)
        self._live_phase_tags.clear()
        self._released_groups.clear()
        ShowEngine.demote_all_live(self._cues)
        for sp in self._for_each_status_panel():
            sp.reset_all_layers()
        self._clear_all_live_clocks()
        self.set_global_paused(False, silent=True)
        self.fade_all_requested.emit(seconds)
        self._standby_on_first_stopped(first_stopped)
        self._live_fast_standby_row = None
        self._refresh_cue_list()
        self._status_label.setText(f"Dissolvenza totale in {seconds:.1f} s")
        logger.info("[FADE ALL] %.2fs", seconds)

    @Slot()
    def _on_panic(self) -> None:
        """Immediate 0ms PANIC hard cut across every active player, delay timer, and output layer."""
        first_stopped = self._stopped_manual_go_index()
        self._last_go_at = None
        sel = self._selected_cue()
        if sel is not None and sel.status == CueStatus.LIVE:
            self.set_live_section_index(sel.cue_id, -1)
        self._live_phase_tags.clear()
        self._released_groups.clear()
        ShowEngine.demote_all_live(self._cues)
        for sp in self._for_each_status_panel():
            sp.reset_all_layers()
        self._clear_all_live_clocks()
        self.set_global_paused(False, silent=True)
        self.panic_requested.emit()
        self._output.panic_blackout()
        if getattr(self, "_output_b", None) is not None:
            self._output_b.panic_blackout()
        self._standby_on_first_stopped(first_stopped)
        self._live_fast_standby_row = None
        self._refresh_cue_list()
        self._status_label.setText("🚨 PANIC (0ms) — STOP TOTALE ESEGUITO")
        logger.warning("[PANIC] Executed hard stop all layers")
