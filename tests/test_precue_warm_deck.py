"""Targeted unit tests for conservative Pre-Cue Warm Deck (Lotto 2.4)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "blindcue"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import pytest
from engine.player_live import LivePlayer
from main import resolve_standby_warm_target
from models.cue import Cue, CueSection, CueStatus, MediaType
from PySide6.QtCore import QUrl
from PySide6.QtMultimedia import QMediaPlayer
from PySide6.QtWidgets import QApplication


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class _FakeAudio:
    def __init__(self, vol: float = 1.0) -> None:
        self.vol = float(vol)

    def setVolume(self, v: float) -> None:
        self.vol = float(v)

    def volume(self) -> float:
        return self.vol


class _FakeDeck:
    def __init__(
        self,
        src: QUrl | None = None,
        status: QMediaPlayer.MediaStatus = QMediaPlayer.MediaStatus.NoMedia,
    ) -> None:
        self.src = src or QUrl()
        self.pos = 0
        self.dur = 12000
        self.state = QMediaPlayer.PlaybackState.StoppedState
        self.status = status
        self.loops = QMediaPlayer.Loops.Once
        self.play_calls = 0
        self.pause_calls = 0
        self.stop_calls = 0
        self.set_source_calls: list[QUrl] = []
        self.set_pos_calls: list[int] = []

    def source(self) -> QUrl:
        return self.src

    def setSource(self, u: QUrl) -> None:
        self.src = u
        self.set_source_calls.append(u)
        if u.isEmpty():
            self.status = QMediaPlayer.MediaStatus.NoMedia
        else:
            # Real Qt FFmpeg backend enters LoadingMedia asynchronously on setSource()
            self.status = QMediaPlayer.MediaStatus.LoadingMedia

    def setPosition(self, ms: int) -> None:
        self.pos = int(ms)
        self.set_pos_calls.append(int(ms))

    def position(self) -> int:
        return self.pos

    def duration(self) -> int:
        return self.dur

    def play(self) -> None:
        self.play_calls += 1
        self.state = QMediaPlayer.PlaybackState.PlayingState

    def pause(self) -> None:
        self.pause_calls += 1
        self.state = QMediaPlayer.PlaybackState.PausedState

    def stop(self) -> None:
        self.stop_calls += 1
        self.state = QMediaPlayer.PlaybackState.StoppedState

    def setLoops(self, val: int) -> None:
        self.loops = val

    def playbackState(self) -> QMediaPlayer.PlaybackState:
        return self.state

    def mediaStatus(self) -> QMediaPlayer.MediaStatus:
        return self.status


def _attach_fake_dual_decks(lp: LivePlayer) -> tuple[_FakeDeck, _FakeAudio, _FakeDeck, _FakeAudio]:
    d0, a0 = _FakeDeck(), _FakeAudio(1.0)
    d1, a1 = _FakeDeck(), _FakeAudio(0.8)
    lp._player, lp._audio = d0, a0
    lp._standby_player, lp._standby_audio = d1, a1
    lp._active_deck = 0
    return d0, a0, d1, a1


# ── (a) Warm-load skipped when active cue uses loop, _loop_xfade_active or Virtual Sections ──


def test_warm_load_skipped_when_loop_or_xfade_or_sections_or_reserved(qapp, tmp_path) -> None:
    next_file = tmp_path / "next_track.wav"
    next_file.write_bytes(b"0")

    lp = LivePlayer()
    try:
        d0, _a0, d1, _a1 = _attach_fake_dual_decks(lp)
        d0.state = QMediaPlayer.PlaybackState.PlayingState

        # 1. Active loop
        lp._is_looping = True
        assert lp.warm_cue(str(next_file), 1.5) is False
        assert lp._warm_file_path is None
        assert d1.set_source_calls == []
        lp._is_looping = False

        # 2. Active loop crossfade
        lp._loop_xfade_active = True
        assert lp.warm_cue(str(next_file), 1.5) is False
        assert lp._warm_file_path is None
        assert d1.set_source_calls == []
        lp._loop_xfade_active = False

        # 3. Active virtual sections
        lp.configure_automation(
            sections=[
                CueSection(label="A", start=0.0, end=5.0),
                CueSection(label="B", start=5.0, end=10.0),
            ]
        )
        assert lp._sequencer.active is True
        assert lp.warm_cue(str(next_file), 1.5) is False
        assert lp._warm_file_path is None
        lp._sections_cfg.clear()
        lp._sequencer.configure([], 0.0, 0.0)

        # 4. Standby jump target already booked
        lp._standby_target_ms = 2500
        assert lp.warm_cue(str(next_file), 1.5) is False
        assert lp._warm_file_path is None
        lp._standby_target_ms = None

        # 5. Video warm-load refused while another video is actively playing on same layer
        lp._is_video_cue = True
        d0.state = QMediaPlayer.PlaybackState.PlayingState
        assert lp.warm_cue(str(next_file), 1.0, is_video=True) is False
        assert lp._warm_file_path is None
    finally:
        lp.shutdown()


def test_resolve_standby_warm_target_filters_media_and_busy_active_cues(tmp_path) -> None:
    audio_a = tmp_path / "a.wav"
    audio_b = tmp_path / "b.wav"
    video_v = tmp_path / "v.mp4"
    img_f = tmp_path / "pic.png"
    for p in (audio_a, audio_b, video_v, img_f):
        p.write_bytes(b"0")

    c_live = Cue(name="Live", media_type=MediaType.AUDIO, file_path=str(audio_a), cue_id=1, layer=1)
    c_live.status = CueStatus.LIVE
    c_next_aud = Cue(name="NextA", media_type=MediaType.AUDIO, file_path=str(audio_b), cue_id=2, layer=1, in_point=2.0)
    c_img = Cue(name="Img", media_type=MediaType.IMAGE, file_path=str(img_f), cue_id=3, layer=1)
    c_txt = Cue(
        name="Txt",
        media_type=MediaType.VIDEO,
        file_path=str(video_v),
        cue_id=4,
        layer=1,
        text_spec={"text": "Titolo"},
    )
    c_grp = Cue(name="Grp", media_type=MediaType.GROUP, file_path="", cue_id=5, layer=1)
    c_act = Cue(name="Wait", media_type=MediaType.ACTION, file_path="", cue_id=6, layer=1)
    c_miss = Cue(name="Miss", media_type=MediaType.AUDIO, file_path=str(tmp_path / "missing.wav"), cue_id=7, layer=1)

    cues = [c_live, c_next_aud, c_img, c_txt, c_grp, c_act, c_miss]

    def eff_fn(c: Cue) -> int:
        return c.layer

    # Valid audio standby cue when active cue on L1 is plain one-shot audio
    res = resolve_standby_warm_target(cues, 1, {1: c_live}, effective_layer_fn=eff_fn)
    assert res == (1, c_next_aud)

    # Ignored non-warmable types (image, text_spec, group, action/wait, missing file)
    for bad_idx in (2, 3, 4, 5, 6):
        assert resolve_standby_warm_target(cues, bad_idx, {1: c_live}, effective_layer_fn=eff_fn) is None

    # Skipped if active cue on target layer enables loop, loop_fade, or sections
    c_live.loop = True
    assert resolve_standby_warm_target(cues, 1, {1: c_live}, effective_layer_fn=eff_fn) is None
    c_live.loop = False

    c_live.loop_fade = 1.0
    assert resolve_standby_warm_target(cues, 1, {1: c_live}, effective_layer_fn=eff_fn) is None
    c_live.loop_fade = 0.0

    c_live.sections = [CueSection(label="S1", start=0.0, end=3.0)]
    assert resolve_standby_warm_target(cues, 1, {1: c_live}, effective_layer_fn=eff_fn) is None


# ── (b) Warm-load executed when standby is free + seek deferred until LoadedMedia ──


def test_warm_load_defers_seek_until_loaded_media_at_zero_volume(qapp, tmp_path) -> None:
    next_file = tmp_path / "cue2.wav"
    next_file.write_bytes(b"0")
    want_url = QUrl.fromLocalFile(str(next_file.resolve()))

    lp = LivePlayer()
    try:
        _d0, _a0, d1, a1 = _attach_fake_dual_decks(lp)
        a1.vol = 0.75

        assert lp.warm_cue(str(next_file), in_point=3.25) is True

        # Deck 1 is paused at volume 0.0, currently in LoadingMedia -> NO seek issued yet!
        assert a1.vol == 0.0
        assert d1.source() == want_url
        assert d1.playbackState() == QMediaPlayer.PlaybackState.PausedState
        assert d1.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia
        assert d1.set_pos_calls == []
        assert lp._standby_ready is False
        assert lp._standby_seek_pending is True

        # Still LoadingMedia -> must not seek
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadingMedia)
        assert d1.set_pos_calls == []
        assert lp._standby_ready is False

        # Transition to LoadedMedia -> now seek to 3250 ms happens!
        d1.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
        assert lp._standby_ready is True
        assert lp._standby_seek_pending is False
        assert d1.set_pos_calls == [3250]
        assert d1.position() == 3250
        assert a1.vol == 0.0
    finally:
        lp.shutdown()


# ── (c) Clean invalidation on standby change, loop/sections activation, Stop, Fade Out, Panic ──


def test_warm_load_invalidation_on_change_loop_sections_stop_and_fade_out(qapp, tmp_path) -> None:
    f1 = tmp_path / "one.wav"
    f2 = tmp_path / "two.wav"
    f1.write_bytes(b"0")
    f2.write_bytes(b"0")

    lp = LivePlayer()
    try:
        _d0, a0, d1, _a1 = _attach_fake_dual_decks(lp)

        # Warm f1 @ 1.0s and reach LoadedMedia
        assert lp.warm_cue(str(f1), 1.0) is True
        d1.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
        assert lp._standby_ready is True
        assert d1.position() == 1000

        # 1. Standby cue changes in_point on same file -> updates immediately without reloading source
        src_calls_before = len(d1.set_source_calls)
        assert lp.warm_cue(str(f1), 2.5) is True
        assert len(d1.set_source_calls) == src_calls_before
        assert lp._warm_in_ms == 2500
        assert d1.position() == 2500

        # 2. Standby cue changes to another file -> resets ready flag, loads f2, defers seek
        assert lp.warm_cue(str(f2), 0.8) is True
        assert lp._warm_file_path == str(f2.resolve())
        assert lp._warm_in_ms == 800
        assert lp._standby_ready is False
        assert lp._standby_seek_pending is True

        # Mark ready, then test explicit standby clear / invalidation
        d1.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
        assert lp._standby_ready is True
        lp.invalidate_warm_cue()
        assert lp._warm_file_path is None
        assert lp._warm_in_ms is None
        assert lp._standby_ready is False
        assert d1.playbackState() == QMediaPlayer.PlaybackState.StoppedState

        # 3. Enabling loop on active cue invalidates warm deck
        assert lp.warm_cue(str(f1), 0.5) is True
        lp.set_loop(True, 0)
        assert lp._warm_file_path is None
        assert lp._standby_ready is False
        lp.set_loop(False, 0)

        # 4. Activating virtual sections invalidates warm deck
        assert lp.warm_cue(str(f1), 0.5) is True
        lp.configure_automation(sections=[CueSection(label="A", start=0.0, end=4.0)])
        assert lp._warm_file_path is None
        lp._sections_cfg.clear()
        lp._sequencer.configure([], 0.0, 0.0)

        # 5. Manual fade_out (Layer Clear / Blackout / Fade All) invalidates warm deck
        assert lp.warm_cue(str(f1), 0.5) is True
        a0.vol = 0.0
        lp.fade_out(0.0, stop_after=False)
        assert lp._warm_file_path is None
        assert lp._standby_ready is False

        # 6. stop() (Stop / 0ms PANIC) stops both decks and clears warm state
        assert lp.warm_cue(str(f1), 0.5) is True
        d1.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.LoadedMedia)
        stops_before = d1.stop_calls
        lp.stop()
        assert lp._warm_file_path is None
        assert lp._warm_in_ms is None
        assert lp._standby_ready is False
        assert lp._standby_seek_pending is False
        assert d1.stop_calls > stops_before
        assert lp._active_deck == 0
    finally:
        lp.shutdown()


# ── (d) GO swaps ONLY on exact (file_path, in_point) & ready deck; clean fallback otherwise ──


def test_go_swaps_on_exact_match_and_falls_back_on_mismatch(qapp, tmp_path) -> None:
    cue_a = tmp_path / "cue_a.wav"
    cue_b = tmp_path / "cue_b.mp4"
    cue_c = tmp_path / "cue_c.wav"
    for p in (cue_a, cue_b, cue_c):
        p.write_bytes(b"0")

    switched_decks: list[int] = []
    durations_emitted: list[float] = []

    lp = LivePlayer()
    try:
        lp.set_deck_switch_callback(lambda idx: switched_decks.append(idx))
        lp.signals.duration_changed.connect(lambda d: durations_emitted.append(d))
        d0, a0, d1, a1 = _attach_fake_dual_decks(lp)

        # Simulate cue_a currently playing on Deck 0
        d0.src = QUrl.fromLocalFile(str(cue_a.resolve()))
        d0.status = QMediaPlayer.MediaStatus.BufferedMedia
        d0.state = QMediaPlayer.PlaybackState.PlayingState
        a0.vol = 0.9

        # Warm-load video cue_b at in_point=1.5s on Deck 1 and finish buffering
        assert lp.warm_cue(str(cue_b), 1.5, is_video=True) is True
        d1.dur = 18500
        lp._on_deck_dur(1, 18500)
        d1.status = QMediaPlayer.MediaStatus.BufferedMedia
        lp._on_deck_status(1, QMediaPlayer.MediaStatus.BufferedMedia)
        assert d1.position() == 1500

        # Exact match GO: load(cue_b, start=1.5) + configure_automation + play()
        d1_src_calls_before_go = len(d1.set_source_calls)
        lp.load(str(cue_b), start=1.5, end=10.0)
        lp.configure_automation(base_volume=0.8, is_video=True)
        lp.play()

        # Verify instant swap to Deck 1 WITHOUT re-opening source on Deck 1 or Deck 0
        assert lp._active_deck == 1
        assert len(d1.set_source_calls) == d1_src_calls_before_go
        assert d0.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        assert a0.vol == 0.0
        assert d1.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        assert a1.vol == pytest.approx(0.8)
        assert switched_decks == [1]
        assert durations_emitted and durations_emitted[-1] == pytest.approx(18.5)
        assert lp._warm_file_path is None

        # Now Deck 1 is active; warm-load cue_c at 2.0s on idle Deck 0
        lp._is_video_cue = False
        assert lp.warm_cue(str(cue_c), 2.0, is_video=False) is True
        d0.status = QMediaPlayer.MediaStatus.LoadedMedia
        lp._on_deck_status(0, QMediaPlayer.MediaStatus.LoadedMedia)
        assert d0.position() == 2000

        # MISMATCH case 1: GO requests same file cue_c, but DIFFERENT in_point (4.0s != 2.0s)
        # Must fallback cleanly to standard Deck 0 load()
        lp.load(str(cue_c), start=4.0)
        assert lp._active_deck == 0
        assert lp._start_ms == 4000
        assert d0.position() == 4000
        assert lp._warm_file_path is None
        assert lp._standby_ready is False

        # MISMATCH case 2: Warm-load cue_a at 1.0s on Deck 1, but leave it in LoadingMedia (not ready)
        assert lp.warm_cue(str(cue_a), 1.0) is True
        assert d1.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia
        assert lp._standby_ready is False

        # GO arrives before Deck 1 finished loading -> clean fallback to Deck 0
        lp.load(str(cue_a), start=1.0)
        assert lp._active_deck == 0
        assert d1.playbackState() == QMediaPlayer.PlaybackState.StoppedState
        assert d0.source() == QUrl.fromLocalFile(str(cue_a.resolve()))
        assert d0.position() == 1000
        assert lp._warm_file_path is None
    finally:
        lp.shutdown()


def test_standby_warm_sync_caches_state_and_invalidates_on_change(tmp_path, monkeypatch):
    """create_standby_warm_sync skips redundant os.path.isfile() polling when state is unchanged."""
    import main as main_mod

    f1 = tmp_path / "a.wav"
    f2 = tmp_path / "b.wav"
    f1.write_bytes(b"RIFF")
    f2.write_bytes(b"RIFF")

    cue1 = Cue(cue_id=1, name="A", media_type=MediaType.AUDIO, file_path=str(f1), in_point=0.0, layer=1)
    cue2 = Cue(cue_id=2, name="B", media_type=MediaType.AUDIO, file_path=str(f2), in_point=1.0, layer=1)
    cues = [cue1, cue2]
    state = {"idx": 0}
    active_cues: dict[int, Cue] = {}
    fading: set[int] = set()

    class _SpyPlayer:
        def __init__(self) -> None:
            self.warm_calls: list[tuple[str, float, bool]] = []
            self.inv_calls = 0

        def warm_cue(self, path: str, in_pt: float, *, is_video: bool = False) -> bool:
            self.warm_calls.append((path, in_pt, is_video))
            return True

        def invalidate_warm_cue(self) -> None:
            self.inv_calls += 1

    lp1 = _SpyPlayer()
    lp2 = _SpyPlayer()

    stat_calls = 0
    orig_isfile = main_mod.os.path.isfile

    def _counting_isfile(p: str) -> bool:
        nonlocal stat_calls
        stat_calls += 1
        return orig_isfile(p)

    monkeypatch.setattr(main_mod.os.path, "isfile", _counting_isfile)

    sync = main_mod.create_standby_warm_sync(
        cues_fn=lambda: cues,
        go_target_index_fn=lambda: state["idx"],
        active_live_cues=active_cues,
        live_players={1: lp1, 2: lp2},
        effective_layer_fn=lambda c: c.layer,
        waiting_layers_fn=set,
        fading_layers_set=fading,
    )

    # First tick evaluates and warm-loads cue1
    sync()
    assert stat_calls == 1
    assert lp1.warm_calls == [(str(f1), 0.0, False)]
    assert lp2.inv_calls == 1

    # Repeated ticks with identical state must NOT re-stat or re-warm
    sync()
    sync()
    assert stat_calls == 1
    assert len(lp1.warm_calls) == 1

    # Changing in_point invalidates the cache
    cue1.in_point = 2.5
    sync()
    assert stat_calls == 2
    assert lp1.warm_calls[-1] == (str(f1), 2.5, False)

    # Changing standby index invalidates the cache
    state["idx"] = 1
    sync()
    assert stat_calls == 3
    assert lp1.warm_calls[-1] == (str(f2), 1.0, False)
