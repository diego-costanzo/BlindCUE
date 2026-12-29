"""Regressione: la modalità delle sezioni deve valere a ogni passaggio.

Bug storico: la sezione marcata "Salta" veniva rispettata al primo giro e poi
ignorata, perché (a) il sequencer ripartiva dall'ultima sezione suonata invece
che dalla prima e (b) un secondo report di posizione in ritardo sullo stesso
confine faceva avanzare il sequencer due volte, bruciando un'iterazione o un
taglio.

Esecuzione:
    QT_QPA_PLATFORM=offscreen pytest -q tests/test_sections_playback.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from engine.envelope import SectionSequencer
from models.cue import CueSection


@pytest.fixture(scope="session")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _abc() -> list[CueSection]:
    """A normale, B da saltare, C normale (30 s totali)."""
    return [
        CueSection(label="A", start=0.0, end=10.0),
        CueSection(label="B", start=10.0, end=20.0, skip=True),
        CueSection(label="C", start=20.0, end=None),
    ]


# ── Sequencer ─────────────────────────────────────────────────────────

class TestSkipIsHonouredEveryPass:
    def test_second_pass_still_skips(self) -> None:
        seq = SectionSequencer()
        seq.configure(_abc(), 0.0, 30.0)

        assert seq.advance_at_boundary() == ("JUMP", 2, 20.0)
        assert seq.advance_at_boundary()[0] == "EOF"
        assert seq.current_index == 2, "dopo EOF l'indice resta sull'ultima sezione"

        seq.restart()
        assert seq.current_index == 0, "il replay deve ripartire dalla prima sezione utile"
        assert seq.advance_at_boundary() == ("JUMP", 2, 20.0), "B deve restare saltata"

    def test_loop_repeats_then_cut(self) -> None:
        seq = SectionSequencer()
        seq.configure(
            [
                CueSection(label="A", start=0.0, end=4.0, loops=2),
                CueSection(label="B", start=4.0, end=8.0, skip=True),
                CueSection(label="C", start=8.0, end=None),
            ],
            0.0,
            20.0,
        )
        assert seq.advance_at_boundary() == ("JUMP", 0, 0.0)   # prima ripetizione
        assert seq.advance_at_boundary() == ("JUMP", 2, 8.0)   # taglio della sezione B
        assert seq.advance_at_boundary()[0] == "EOF"

    def test_marking_playing_section_as_skip_leaves_it(self) -> None:
        seq = SectionSequencer()
        seq.configure(_abc(), 0.0, 30.0)
        assert seq.current_index == 0

        changed = _abc()
        changed[0].skip = True
        seq.update_live_sections(changed, 30.0)

        assert seq.current_index == 2, "non deve continuare a suonare la sezione appena saltata"

    def test_scrub_inside_skipped_section_snaps_forward(self) -> None:
        seq = SectionSequencer()
        seq.configure(_abc(), 0.0, 30.0)
        assert seq.section_index_for_time(15.0) == 2, "15 s cade in B, che è da saltare"
        assert seq.section_index_for_time(5.0) == 0

    def test_jump_onto_skipped_section_moves_forward(self) -> None:
        seq = SectionSequencer()
        seq.configure(_abc(), 0.0, 30.0)
        assert seq.jump_to(1) == 20.0
        assert seq.current_index == 2


# ── Latch sui confini (doppio avanzamento) ────────────────────────────

class _StubAudio:
    def setVolume(self, value: float) -> None:
        self.volume = value

    def setMuted(self, muted: bool) -> None:
        self.muted = muted


class _StubDeck:
    """Minimal QMediaPlayer stand-in: only what the boundary logic touches."""

    def __init__(self) -> None:
        self.pos = 0

    def playbackState(self):
        return QMediaPlayer.PlaybackState.PlayingState

    def setPosition(self, ms: int) -> None:
        self.pos = ms

    def position(self) -> int:
        return self.pos

    def pause(self) -> None:
        pass


class TestBoundaryLatch:
    def test_preview_does_not_advance_twice(self, qt_app) -> None:
        from engine.player_test import TestPlayer

        player = TestPlayer()
        try:
            player.is_playing = lambda: True  # type: ignore[assignment]
            player.configure_automation(
                sections=[
                    CueSection(label="A", start=0.0, end=4.0, loops=2),
                    CueSection(label="B", start=4.0, end=8.0, skip=True),
                    CueSection(label="C", start=8.0, end=None),
                ]
            )
            player._driver_timer.stop()

            player._check_boundaries(3990)
            assert player._sequencer.iteration == 1, "prima ripetizione della sezione A"

            # Report di posizione in ritardo: non deve contare come un nuovo confine.
            player._check_boundaries(3990)
            assert player._sequencer.iteration == 1
            assert player._sequencer.current_index == 0

            player._check_boundaries(20)          # il seek è atterrato: latch riarmato
            player._check_boundaries(3990)        # vero secondo confine
            assert player._sequencer.current_index == 2, "B deve essere saltata"
        finally:
            player.shutdown()

    def test_live_does_not_advance_twice(self, qt_app) -> None:
        from engine.player_live import LivePlayer

        player = LivePlayer()
        try:
            deck = _StubDeck()
            player._deck_pair = lambda idx=None: (deck, _StubAudio())  # type: ignore[assignment]
            player.configure_automation(
                sections=[
                    CueSection(label="A", start=0.0, end=4.0, loops=2),
                    CueSection(label="B", start=4.0, end=8.0, skip=True),
                    CueSection(label="C", start=8.0, end=None),
                ]
            )
            player._driver_timer.stop()

            player._check_boundaries(3990)
            assert player._sequencer.iteration == 1

            player._check_boundaries(3990)
            assert player._sequencer.iteration == 1, "un confine non va conteggiato due volte"

            player._check_boundaries(20)
            player._check_boundaries(3990)
            assert player._sequencer.current_index == 2
        finally:
            player._driver_timer.stop()
            player.shutdown()

    def test_preview_ignores_stale_end_of_media(self, qt_app) -> None:
        from engine.player_test import TestPlayer

        player = TestPlayer()
        try:
            player.is_playing = lambda: True  # type: ignore[assignment]
            player.configure_automation(
                sections=[
                    CueSection(label="A", start=0.0, end=4.0, loops=2),
                    CueSection(label="B", start=4.0, end=8.0, skip=True),
                    CueSection(label="C", start=8.0, end=None),
                ]
            )
            player._driver_timer.stop()

            player._check_boundaries(3990)  # primo confine: riavvia A, disarmato
            assert player._sequencer.iteration == 1

            # EndOfMedia in ritardo dallo stesso bordo: non deve contare.
            player._on_media_status_changed(QMediaPlayer.MediaStatus.EndOfMedia)
            assert player._sequencer.iteration == 1
            assert player._sequencer.current_index == 0
        finally:
            player.shutdown()

    def test_live_ignores_stale_end_of_media(self, qt_app) -> None:
        from engine.player_live import LivePlayer

        player = LivePlayer()
        try:
            deck = _StubDeck()
            player._deck_pair = lambda idx=None: (deck, _StubAudio())  # type: ignore[assignment]
            player.configure_automation(
                sections=[
                    CueSection(label="A", start=0.0, end=4.0, loops=2),
                    CueSection(label="B", start=4.0, end=8.0, skip=True),
                    CueSection(label="C", start=8.0, end=None),
                ]
            )
            player._driver_timer.stop()

            player._check_boundaries(3990)
            assert player._sequencer.iteration == 1

            player._on_deck_status(0, QMediaPlayer.MediaStatus.EndOfMedia)
            assert player._sequencer.iteration == 1
            assert player._sequencer.current_index == 0
        finally:
            player._driver_timer.stop()
            player.shutdown()


class TestV305LiveSectionHotUpdates:
    def test_section_index_for_time_exact_boundary_picks_next_section(self) -> None:
        seq = SectionSequencer()
        seq.configure(
            [
                CueSection(label="A", start=0.0, end=10.0, loops=2),
                CueSection(label="B", start=10.0, end=20.0, loops=1),
            ],
            0.0,
            20.0,
        )
        assert seq.section_index_for_time(9.99) == 0
        assert seq.section_index_for_time(10.0) == 1
        assert seq.section_index_for_time(20.0) == 1

    def test_hot_update_clears_adds_and_all_skips_sections_cleanly(self, qt_app) -> None:
        from engine.player_live import LivePlayer

        class _LiveDeck(_StubDeck):
            def __init__(self) -> None:
                super().__init__()
                self.loops = QMediaPlayer.Loops.Once

            def setLoops(self, val) -> None:
                self.loops = val

            def stop(self) -> None:
                pass

        player = LivePlayer()
        try:
            deck = _LiveDeck()
            audio = _StubAudio()
            player._player = deck  # type: ignore[assignment]
            player._audio = audio  # type: ignore[assignment]
            player._active_deck = 0
            player._duration_sec = 30.0

            sec_events: list[int] = []
            eof_events: list[bool] = []
            player.signals.section_changed.connect(sec_events.append)
            player.signals.eof_reached.connect(lambda: eof_events.append(True))

            # 1. Start with loop=True + sections; clearing sections live must deactivate sequencer and restore Infinite loop
            player.configure_automation(sections=_abc())
            player.set_loop(True, 0)
            assert player._sequencer.active is True
            assert deck.loops == QMediaPlayer.Loops.Once

            player.hot_update_automation(sections=[])
            assert player._sequencer.active is False
            assert deck.loops == QMediaPlayer.Loops.Infinite
            assert sec_events[-1] == -1

            # 2. Adding sections while playhead is already at 22s aligns current_index to section C (2), not A (0)
            deck.pos = 22000
            player.hot_update_automation(sections=_abc())
            assert player._sequencer.active is True
            assert player._sequencer.current_index == 2
            assert deck.loops == QMediaPlayer.Loops.Once
            assert deck.pos == 22000

            # 3. Marking ALL sections as skip=True closes the cue instead of playing the last skipped section
            all_skipped = [
                CueSection(label="A", start=0.0, end=10.0, skip=True),
                CueSection(label="B", start=10.0, end=20.0, skip=True),
                CueSection(label="C", start=20.0, end=None, skip=True),
            ]
            player.hot_update_automation(sections=all_skipped)
            assert eof_events == [True]
        finally:
            player._driver_timer.stop()
            player.shutdown()
