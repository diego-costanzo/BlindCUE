"""Waveform Background Worker mixin for MainWindow."""

from __future__ import annotations

import shiboken6

from ui.main_window._common import *
from ui.main_window._common import (  # noqa: F401
    _DEFAULT_TOP_RATIOS,
    _MEDIA_ICONS,
    _AutosaveWorker,
    _demote_live_on_layer,
)


class _WaveformWorkerMixin:
    _WAVEFORM_CACHE_MAX = 32

    def _ensure_silent_tracks(self) -> set[str]:
        """Return ``_silent_tracks`` (initialized in MainWindow, fallback for test doubles)."""
        if not hasattr(self, "_silent_tracks"):
            self._silent_tracks = set()
        return self._silent_tracks

    def _request_waveform(self, cue: Cue) -> None:
        # Group containers and broken/offline cues have no media of their own:
        # running ffprobe on an empty path only spams the log with decode
        # errors and wastes a worker slot on every selection.
        if cue.media_type in (MediaType.IMAGE, MediaType.GROUP) or not cue.media_type.has_file or not cue.file_path:
            self._waveform.set_silent_track(False)
            self._waveform.set_peaks(np.array([]))
            return
        path = os.path.abspath(cue.file_path)
        cached = self._waveform_cache.get(path)
        if isinstance(cached, np.ndarray):
            # Promote to most-recently-used position so active cues stay warm.
            self._waveform_cache.pop(path, None)
            self._waveform_cache[path] = cached
            self._waveform.set_silent_track(False)
            self._waveform.set_peaks(cached)
            return
        if cue.media_type == MediaType.VIDEO and path in self._ensure_silent_tracks():
            self._waveform.set_peaks(np.array([]))
            self._waveform.set_silent_track(True)
            self._waveform_panel.set_envelope_mode("opacity")
            return
        self._waveform.set_silent_track(False)
        stale_dead = [a for a in self._active_analyzers if isinstance(a, QRunnable) and not shiboken6.isValid(a)]
        for a in stale_dead:
            self._active_analyzers.discard(a)
        if any(os.path.abspath(a.file_path) == path for a in self._active_analyzers):
            # Already decoding this exact file in the background.  One job per
            # selection change floods the worker pool (a GO storm queues
            # hundreds of full-file decodes) and the cue that is finally
            # selected would see its waveform only seconds later.
            return
        try:
            analyzer = WaveformAnalyzer(cue.file_path, max(3200, self._waveform.width() * 6))
            self._active_analyzers.add(analyzer)
            analyzer.signals.duration_ready.connect(
                self._on_analyzer_duration, Qt.ConnectionType.QueuedConnection
            )
            analyzer.signals.finished.connect(
                self._on_analyzer_finished, Qt.ConnectionType.QueuedConnection
            )
            analyzer.signals.error.connect(
                self._on_analyzer_error, Qt.ConnectionType.QueuedConnection
            )
            self._thread_pool.start(analyzer)
        except Exception as exc:  # noqa: BLE001 - worker waveform isolato dal main thread
            logger.error("Waveform request failed: %s", exc)

    def _cancel_active_analyzers(self) -> None:
        """Cancel and disconnect pending analyzer jobs so closed/reset windows never receive callbacks."""
        analyzers = list(getattr(self, "_active_analyzers", ()))
        if hasattr(self, "_active_analyzers"):
            self._active_analyzers.clear()
        for a in analyzers:
            cancel_fn = getattr(a, "cancel", None)
            if callable(cancel_fn):
                try:
                    cancel_fn()
                except Exception:
                    logger.debug("[WAVEFORM] Could not cancel analyzer", exc_info=True)
            sigs = getattr(a, "signals", None)
            if sigs is None or (isinstance(sigs, QObject) and not shiboken6.isValid(sigs)):
                continue
            for sig, slot in (
                (sigs.duration_ready, self._on_analyzer_duration),
                (sigs.finished, self._on_analyzer_finished),
                (sigs.error, self._on_analyzer_error),
            ):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass

    def _cancel_background_workers(self) -> None:
        """Cancel all in-flight waveform, loudness and dynamics background jobs."""
        self._cancel_active_analyzers()
        cancel_loudness = getattr(self, "_cancel_active_loudness_jobs", None)
        if callable(cancel_loudness):
            cancel_loudness()

    def _discard_analyzer_for_path(self, path: str) -> None:
        abs_path = os.path.abspath(path)
        stale = [
            a for a in self._active_analyzers
            if os.path.abspath(a.file_path) == abs_path
        ]
        for a in stale:
            self._active_analyzers.discard(a)

    def _is_widget_alive(self) -> bool:
        """Return False once MainWindow or its cue table has been torn down in C++."""
        try:
            if isinstance(self, QObject) and not shiboken6.isValid(self):
                return False
            cue_list = getattr(self, "_cue_list", None)
            return not (isinstance(cue_list, QObject) and not shiboken6.isValid(cue_list))
        except RuntimeError:
            return False

    @Slot(str, float)
    def _on_analyzer_duration(self, path: str, dur_sec: float) -> None:
        """Apply the ffprobe duration when Qt never reports it for this cue."""
        if not self._is_widget_alive():
            return
        cue = self._selected_cue()
        if cue is None or not cue.file_path or os.path.abspath(cue.file_path) != os.path.abspath(path):
            return
        if cue.media_type not in (MediaType.VIDEO, MediaType.AUDIO) or dur_sec <= 0:
            return
        self.set_known_duration(cue.file_path, dur_sec)
        if self._active_test_duration <= 0:
            self.update_waveform_duration(dur_sec)

    @Slot(str, object)
    def _on_analyzer_finished(self, path: str, peaks: object) -> None:
        if not self._is_widget_alive():
            return
        self._discard_analyzer_for_path(path)
        self._on_analyzer_ready(None, path, peaks)

    @Slot(str, str)
    def _on_analyzer_error(self, path: str, msg: str) -> None:
        if not self._is_widget_alive():
            return
        self._discard_analyzer_for_path(path)
        self._on_analyzer_failed(None, path, msg)

    def _on_analyzer_ready(self, analyzer, path: str, peaks: object) -> None:
        if analyzer is not None:
            self._active_analyzers.discard(analyzer)
        if isinstance(peaks, np.ndarray):
            self._ensure_silent_tracks().discard(os.path.abspath(path))
            self._cache_waveform(path, peaks)
            cue = self._selected_cue()
            if cue and cue.file_path and os.path.abspath(cue.file_path) == os.path.abspath(path):
                self._waveform.set_silent_track(False)
                self._waveform.set_peaks(peaks)

    def _cache_waveform(self, path: str, peaks: np.ndarray) -> None:
        """Keep the decoded peaks (LRU) so re-selecting a cue does not re-decode it."""
        abs_path = os.path.abspath(path)
        self._waveform_cache.pop(abs_path, None)
        self._waveform_cache[abs_path] = peaks
        while len(self._waveform_cache) > self._WAVEFORM_CACHE_MAX:
            self._waveform_cache.pop(next(iter(self._waveform_cache)))

    def _on_analyzer_failed(self, analyzer, path: str, msg: str) -> None:
        if analyzer is not None:
            self._active_analyzers.discard(analyzer)
        abs_path = os.path.abspath(path)
        cue = self._selected_cue()
        is_selected = cue is not None and cue.file_path and os.path.abspath(cue.file_path) == abs_path
        known_dur = getattr(self, "_known_file_durations", {}).get(path, 0.0)
        eff_dur = max(self._active_test_duration if is_selected else 0.0, known_dur)
        is_silent_video = (
            cue is not None
            and is_selected
            and cue.media_type == MediaType.VIDEO
            and "no audio" in msg.lower()
            and eff_dur > 0
        )
        if is_silent_video:
            self._ensure_silent_tracks().add(abs_path)
            self._waveform.set_peaks(np.array([]))
            self._waveform.set_silent_track(True)
            self._waveform_panel.set_envelope_mode("opacity")
            self._sync_timeline_for_cue(cue)
            logger.info("Video without audio track detected (%s): using linear silent timeline", path)
            return
        logger.warning("Waveform error for %s: %s", path, msg)
        if is_selected:
            self._waveform.set_silent_track(False)
            self._waveform.set_peaks(np.array([]))
