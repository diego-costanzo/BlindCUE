# Piano di Audit Completo e Chirurgico — BlindCUE

Piano operativo suddiviso in **micro-lotti collegati** per eseguire un audit completo di BlindCUE **senza esaurire la quota giornaliera/settimanale**. Ogni lotto è progettato per essere affrontato in una sessione separata e breve, usando il modello più leggero efficace.

---

## Regole anti-spreco (valide per ogni lotto)
1. **Una sessione/chat per ogni micro-lotto**: chiudi la chat a fine lotto e riparti pulito al successivo.
2. **Prima gli strumenti locali (0 quota AI), poi la revisione**: esegui sempre `pytest`, `ruff` e `bandit` per individuare subito errori e warning reali.
3. **Passaggio di consegne compatto**: a fine lotto aggiorna solo la tabella *Log di avanzamento* in fondo a questo file (*bug trovati*, *file/righe modificate*, *stato test*).
4. **Esclusi dall'audit di bug**: `blindcue/i18n/en.py` (2.039 righe) e `blindcue/i18n/pl.py` (2.257 righe), da toccare solo se cambiano stringhe.
5. **Vincoli di sicurezza (`AGENTS.md`)**: nessun `git merge`, `git push`, `gh pr merge` o modifiche distruttive senza conferma esplicita.

---

## Scelta del modello per fascia

| Fascia | Quando usarla | Modelli consigliati |
| :--- | :--- | :--- |
| **Leggero / Fast** | Mappatura, grep, fix di lint/sicurezza statica, UI semplice, verifiche test e documentazione | Flash / Helium Low |
| **Medio** | Moduli di logica lineare, serializzazione dati, refactoring locale, 2–3 file collegati | Helium Medium / Flash |
| **Alto / Reasoning** | Threading, sync audio/video, race condition, crossfade/EOF, QML bridge, sicurezza server web | Carbon / Neon High (o Pro) |

---

## Micro-Lotti dell'Audit

### [x] Fase 0 — Baseline automatica (0 quota AI)
Comandi da eseguire localmente:
```bash
QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/
.venv/bin/ruff check blindcue/
.venv/bin/bandit -ll -r blindcue/
```
- **Obiettivo**: raccogliere eventuali test rossi o warning reali già presenti prima di aprire qualsiasi audit AI.

---

### [x] Lotto 1 — Modelli dati e persistenza *(Fondamenta)*
- **Modello consigliato**: **Medio**
- **File collegati**:
  - `blindcue/models/cue.py` (964 righe)
  - `blindcue/models/project_manager.py` (612 righe)
  - `blindcue/models/surface.py` (332 righe)
  - `blindcue/models/output_config.py` (87 righe)
  - `blindcue/ui/main_window/_persistence.py` (659 righe)
- **Focus audit**: migrazioni JSON retrocompatibili, default mancanti, `None`/tipi errati al caricamento, salvataggio atomico, riferimenti rotti a file media.
- **Test di verifica**:
  - `tests/test_audit_regressions.py`
  - `tests/test_media_transforms.py`

---

### [x] Lotto 2 — Motore di show puro *(Logica senza Qt)*
- **Modello consigliato**: **Alto**
- **File collegati**:
  - `blindcue/engine/show_engine.py` (287 righe)
  - `blindcue/engine/show_scheduler.py` (157 righe)
  - `blindcue/engine/live_state.py` (172 righe)
  - `blindcue/engine/action_cues.py` (254 righe)
  - `blindcue/engine/envelope.py` (634 righe)
  - `blindcue/engine/runtime_limits.py` (95 righe)
- **Focus audit**: transizioni di stato illegali, calcolo tempi/fade, edge case con cue vuote o concatenate, loop/stop/panico, limiti runtime.
- **Test di verifica**:
  - `tests/test_show_engine_pure.py`
  - `tests/test_show_engine.py`
  - `tests/test_action_cues.py`
  - `tests/test_go_guard.py`
  - `tests/test_exclusive_cue.py`

---

### [x] Lotto 3 — Riproduzione Live, Audio/Video e Hardware *(Area più critica)*
- **Modello consigliato**: **Alto**
- **Sottolotto 3A — Player**:
  - `blindcue/engine/player_base.py` (173 righe)
  - `blindcue/engine/player_live.py` (1.534 righe)
- **Sottolotto 3B — Dispositivi & Hardware**:
  - `blindcue/engine/device_manager.py` (732 righe)
  - `blindcue/engine/hardware_profile.py` (350 righe)
  - `blindcue/engine/sleep_inhibitor.py` (154 righe)
- **Focus audit**: race condition su thread/callback audio-video, leak di memoria/handle, freeze a EOF, crossfade, fallback su dispositivo audio disconnesso, errori silenziosi.
- **Test di verifica**:
  - `tests/test_live_robustness.py`
  - `tests/test_eof_freeze.py`
  - `tests/test_crossfade.py`
  - `tests/test_audio_memory.py`
  - `tests/test_precue_warm_deck.py`
  - `tests/test_fade_all.py`

---

### [x] Lotto 4 — Output Video (QML e Finestra Output Classica)
- **Sottolotto 4A — QML** *(Modello consigliato: **Alto**)*:
  - `blindcue/ui/output_qml/bridge.py` (1.194 righe)
  - `blindcue/ui/output_qml/qml_output_window.py` (2.042 righe)
  - `blindcue/ui/output_qml/image_provider.py` (86 righe)
- **Sottolotto 4B — Classica / Mapping** *(Modello consigliato: **Medio**)*:
  - `blindcue/ui/output_window.py` (2.245 righe)
  - `blindcue/ui/surface_mapping_dialog.py` (1.786 righe)
  - `blindcue/ui/mask_dialog.py` (587 righe)
- **Focus audit**: sincronizzazione `player_live` ↔ output, cambio schermo a caldo, leak texture/immagini, geometrie 16:9 / DPI scaling, compatibilità Linux Wayland / Windows / macOS.
- **Test di verifica**:
  - `tests/test_output_qml.py`
  - `tests/test_output_modes.py`
  - `tests/test_dual_output.py`
  - `tests/test_screen_switch.py`
  - `tests/test_display_changes.py`

---

### [x] Lotto 5 — Servizi di rete, Remote Control e Sicurezza
- **Modello consigliato**: **Alto** per `web_server.py` e `osc_server.py`; **Leggero** per `single_instance.py` e `qr_generator.py`.
- **File collegati**:
  - `blindcue/services/web_server.py` (3.018 righe)
  - `blindcue/services/remote_manager.py` (397 righe)
  - `blindcue/services/osc_server.py` (326 righe)
  - `blindcue/services/osc_protocol.py` (134 righe)
  - `blindcue/services/single_instance.py` (129 righe)
  - `blindcue/services/qr_generator.py` (76 righe)
  - `blindcue/ui/main_window/_remote.py` (805 righe)
- **Focus audit**: validazione input HTTP/WebSocket/OSC, path traversal, auth/token, race condition tra server web e thread Qt, porte già occupate, chiusura pulita allo shutdown.
- **Test di verifica**:
  - `tests/test_lotto3_1_security_audio.py`
  - `tests/test_lotto4_1_qrcode_osc.py`
  - `tests/test_single_instance.py`

---

### [x] Lotto 6 — Main Window e flussi operatore
- **Sottolotto 6A — Trasporto & Live** *(Modello: **Medio**)*:
  - `blindcue/ui/main_window/_transport.py` (651 righe)
  - `blindcue/ui/main_window/_actions.py` (135 righe)
  - `blindcue/ui/main_window/_selection.py` (397 righe)
  - `blindcue/ui/live_show_view.py` (1.802 righe)
- **Sottolotto 6B — Tabella, Gruppi & Undo** *(Modello: **Medio**)*:
  - `blindcue/ui/main_window/_cue_table.py` (399 righe)
  - `blindcue/ui/main_window/_cue_manip.py` (297 righe)
  - `blindcue/ui/main_window/_groups.py` (277 righe)
  - `blindcue/ui/main_window/_undo.py` (167 righe)
  - `blindcue/ui/undo_manager.py` (125 righe)
- **Sottolotto 6C — Setup & Bootstrap** *(Modello: **Leggero**)*:
  - `blindcue/main.py` (2.317 righe)
  - `blindcue/ui/main_window/window.py` (218 righe)
  - `blindcue/ui/main_window/_window_setup.py` (346 righe)
  - `blindcue/ui/main_window/_menu.py` (635 righe)
- **Focus audit**: stati incoerenti dopo Undo/Redo, doppi click in live, shortcut bloccate, focus perso in emergenza, ordine di avvio/chiusura.
- **Test di verifica**:
  - `tests/test_startup_order.py`
  - `tests/test_emergency_safety.py`
  - `tests/test_focus_warning.py`
  - `tests/test_live_double_click.py`
  - `tests/test_live_integration.py`

---

### [x] Lotto 7 — Strumenti accessori e QA finale
- **Sottolotto 7A — Countdown & Test Player** *(Modello: **Leggero**)*:
  - `blindcue/engine/countdown_engine.py` (773 righe)
  - `blindcue/ui/countdown_dialog.py` (1.128 righe)
  - `blindcue/engine/countdown_sfx.py` (457 righe)
  - `blindcue/engine/player_test.py` (814 righe)
- **Sottolotto 7B — Waveform, Analyzer & Optimizer** *(Modello: **Medio**)*:
  - `blindcue/ui/waveform_widget.py` (1.776 righe)
  - `blindcue/engine/audio_analyzer.py` (600 righe)
  - `blindcue/engine/media_optimizer.py` (550 righe)
  - `blindcue/ui/main_window/_waveform_worker.py` (147 righe)
  - `blindcue/ui/main_window/_loudness.py` (281 righe)
- **Test di verifica**:
  - `tests/test_countdown.py`
  - `tests/test_media_optimizer.py`
  - `tests/test_audio_preview_meter_and_sync.py`

---

## Log di avanzamento

| Data | Lotto | Stato | Bug trovati / Fix applicati | Test |
| :--- | :--- | :--- | :--- | :--- |
| 2026-12-23 | Fase 0 | Completato | Fix race condition in `tests/test_lotto3_1_security_audio.py` (test 503); `bandit -ll`: 0 Medium/High; `ruff`: 425 warning | 456 passed, 1 skipped |
| 2026-12-23 | Lotto 1 | Completato | `cue.py`: guard `self.file_path` non vuoto in `resolve_media_path()`, safe `Cue.from_dict()` per `name`/`file_path`/`cue_id` mancanti o `None`, `text_spec` non-dict e `original_file_path` non-stringa (mantenuto `CueStatus` strict per contratto `test_live_robustness.py`), `CueSection.from_dict()` fallback `label` `None`. `surface.py`: guard `NaN`/`Inf` in `sync_quad_from_rect()`, guard non-dict in `from_dict()`, sanitizzazione `mask_image_path` non-stringa/vuoto, cleanup warning `ruff` `SIM102`. `project_manager.py`: guard `isinstance(data, dict)` in `mark_clean_exit()`/`check_crash_recovery()` e `isinstance(cues_list, list)` in `check_crash_recovery()`. `_persistence.py`: `int()` sicuro per `current_cue_index` in `_check_crash_recovery()`, parsing resiliente per-superficie in `_check_crash_recovery()` e `_open_project_file()`, check `c.media_type.has_file` su file mancanti. `output_config.py`: verificato pulito. +1 test `test_lotto1_models_and_persistence_resilience` in `tests/test_audit_regressions.py` | 65 passed (`test_audit_regressions.py` + `test_media_transforms.py` + `test_live_robustness.py`). Nota: nella run completa `tests/` rilevato segfault esterno in `audio_analyzer.py:196` (thread pool, da verificare nel Lotto 7B); `bandit -ll`: 0 Medium/High |
| 2026-12-23 | Lotto 2 | Completato | `show_engine.py`: fix `chain_indices` su GROUP `SIMULTANEOUS` (salta discendenti via `block_end`), guard out-of-range su `block_end`/`next_standby_index`/`auto_follow_target`. `show_scheduler.py`: fix time-warp su `schedule()` con timer attivo (`_initial_skew`), guard re-entrancy in `_advance_windows`, sanitizzazione `duration_sec` non-finita. `live_state.py`: guard `NaN`/`Inf` in `LiveClocks`/`fmt_clock`, `remaining` clampato su `pos < start`, dedup `_waits` in `phase()`. `action_cues.py`: `ACTION_RELEASE` raggiunge `IMAGE` in gruppi `LOOP`, guard `NaN`/`Inf` in `level_trim_after`. `envelope.py`: fix `clamp01(NaN)` e punti non-finiti, fix `normalize_sections` (mai oltre `eff_end`), fix loop infinito `SectionSequencer` su sezioni tutte `skip=True`, reset `released_index` + idempotenza `release_current_loop`, fix `merge_section_at` OOB, ordinamento `add_or_update_point`. `runtime_limits.py`: budget core su 1-2 core per `performance`, `except OSError`. Test di regressione in `test_show_engine_pure.py`, `test_show_engine.py`, `test_live_times.py`, `test_action_cues.py` | 470 passed, 1 skipped (21 passed `test_show_engine_pure.py`) |
| 2026-12-23 | Lotto 3A/3B | Completato | 3A: fix freeze/deadlock `EndOfMedia` su dual-deck/crossfade, guard timer `fade_in`/`fade_out`, sync `_deck_switch_cb(0)` (`player_live.py`). 3B: hotplug audio da dispositivo assente/nullo (`device_manager.py`), cleanup `try/finally` OpenGL/OffscreenSurface + `/dev/dri/renderD*` (`hardware_profile.py`), unregister `atexit` anti-leak (`sleep_inhibitor.py`) | 460 passed, 1 skipped |
| 2026-12-23 | Lotto 4A | Completato | `image_provider.py`: lock thread-safe su `_images`/`_rev`. `bridge.py`: sanitizzazione `NaN`/`Inf` in tutti i setter numerici + guard `QUAD` (`len(corners) >= 4`) e `QColor` invalido in `QmlCalibrationOverlay.paint()`. `LayerView.qml`/`OutputScene.qml`: guard `maskUrl !== ""`/`xfadeMaskUrl !== ""` su `layer.enabled` (`MultiEffect`). `qml_output_window.py`: lettura `videoSize()` dal deck attivo in `update_video_layout()`, fix leak `QTimer` + stale `deckVisible` + refresh geometria in `activate_video_deck()`, preservazione opacità durante dissolve dual-deck e `fade_in`/`fade_out` (`set_layer_opacity`, `_reapply_video_layout`), rilascio `QVideoFrame` sui sink in `hide_video_widget`/`_apply_image_to_layer`/`force_close`, disconnect pulito `sceneGraphInitialized` + cleanup layout/L0 in `force_close`, guard `update_image_layout` su rimozione `mask_polygon`, clamp crop su `mask_polygon`, upscaling automatico L0/immagini su ingrandimento finestra/hot-plug 4K, sanitizzazione durate `NaN`/`Inf`, guard `shiboken6.isValid` su `QScreen` disconnessi a caldo, fix uscita da Span Mode via `set_target_screen()`, guard `_force_close_allowed` in `_show_fullscreen_on()`. +8 test di regressione in `tests/test_output_qml.py` | 478 passed, 1 skipped (77 passed, 1 skipped Lotto 4A + `test_loop_fade.py`) |
| 2026-12-23 | Lotto 4B | Completato | `mask_dialog.py`: guard `math.isfinite` e clamp bordi in `_cropped_pixmap()`. `surface_mapping_dialog.py`: sync `self._active_id` e controlli su click di altra superficie sul canvas, preserva prospettiva `QUAD` in `_duplicate_surface()`, min `w`/`h` (`0.01`) in `_on_rect_spins_changed()`, pulizia `mask_show_guide` anche in `done()`, `deleteLater()` su label orfane in `_load_active_surface_to_controls()`, guard `QUAD`/`QColor` in `paintEvent()`. `output_window.py`: `nativeSize()` dal deck attivo in `update_video_layout()`, fix leak `QTimer`/stato nascosto/dissolve opacity/refresh geometria in `activate_video_deck()` e `set_layer_opacity()`, cleanup `_master_fade_clocks`/`_video_layouts`/`_image_layouts`/`countdown` in `panic_blackout()`/`force_close()`, sanitizzazione durate/opacità `NaN`/`Inf`, guard `shiboken6.isValid` su `QScreen` e uscita da Span Mode via `set_target_screen()`, guard `_force_close_allowed` in `_show_fullscreen_on()`, binding schermo/reapply layout in `enter_span_mode()` e `toggle_fullscreen()`, guard `QUAD`/`QColor` in `SurfaceCalibrationOverlayItem.paint()`. +3 test di regressione in `tests/test_audit_regressions.py` | 126 passed, 1 skipped (Lotto 4B + regressioni + media/loop) |
| 2026-12-23 | Lotto 5 | Completato | Fix OSC PIN leak in log/status/signal, confronto constant-time path PIN, blocco PIN vuoto (OSC+Web), `time.monotonic()` rate-limit Web, revoca sessioni su cambio PIN (`osc_server.py`, `web_server.py`, `remote_manager.py`); verificati `single_instance.py`, `qr_generator.py`, `_remote.py` | 457 passed, 1 skipped |
| 2026-12-23 | Lotto 6A | Completato | `_transport.py`: guard `math.isfinite()` in `read_fade_all_sec()`, reset `_live_fast_standby_row = None` in `_on_blackout()`/`_on_fade_all()`/`_on_panic()`. `_selection.py`: filtro `MediaType.IMAGE`/`VIDEO` in `_mirror_active_cue_to_live()` (allineato a `_restore_live_output()`). `live_show_view.py`: ignora auto-repeat su `Space`, sync `standby_selected` su `Home`/`End` (`Ctrl+Home`/`Ctrl+End`), guard `math.isfinite()` su `pre_delay`/`post_delay`/`frac`, doppio click su chevron gruppo (col 0) non avvia il gruppo, cleanup 8 warning `ruff`. `_actions.py`: verificato pulito + cleanup import `ruff`. +3 test di regressione (`test_live_double_click.py`, `test_audit_regressions.py`). `bandit -ll`: 0 Medium/High; `ruff`: 0 errori sui file 6A | 71 passed (Lotto 6A + regressioni + guard/fade/exclusive) |
| 2026-12-23 | Lotto 6B | Completato | `_cue_manip.py`: blocco swap di un `GROUP` giù sul proprio figlio in `_move_selected_cue()`, pulizia `_live_fractions` in `_on_delete_cue()`, cleanup `ruff`. `_groups.py`: guard `if self._live_mode: return` in `_on_remove_child_from_group`/`_extract_selected_from_group`/`_on_ctrl_shift_g`/`_set_group_mode`, filtro `sel_ids` (`cue_id`) in `_on_add_group()`, batch undo unico + `_auto_save()` in `_extract_selected_from_group()`, commit debounce pre-dialog + `_auto_save()` in `_on_open_group_timeline()`, `_auto_save()` in `_set_group_mode()`, cleanup `ruff`. `_undo.py`: commit debounce in `_on_redo()` (non sovrascrive edit non committati), guard `int()` per `current_index` in `_restore_snapshot()`. `undo_manager.py`: cleanup import `ruff`. `_cue_table.py`: verificato pulito. +1 test `test_lotto6b_groups_move_and_undo_fixes` in `tests/test_audit_regressions.py`. `bandit -ll`: 0 Medium/High; `ruff`: 0 errori sui file 6B | 134 passed (Lotto 6B + regressioni + live/text/action) |
| 2026-12-23 | Lotto 6C | Completato | `window.py`: verificato pulito (0 errori `ruff`). `_window_setup.py`: verificati setup, focus warning, doppio `Esc` → PANIC; cleanup import/noqa `ruff`. `_menu.py`: verificati menu bar, shortcut (`Space`, `Ctrl+B`, `F5`, `F7`, `Shift+F7`, `F8`), UI composition; cleanup import/noqa `ruff`. `main.py`: verificati graceful shutdown (`SIGINT`/`SIGTERM`/`aboutToQuit`), ordine `deleteLater()`, `gc.freeze()`, `QTimer.singleShot(150, _check_crash_recovery)`. `bandit -ll`: 0 Medium/High | 24 passed (`test_startup_order.py` + `test_emergency_safety.py` + `test_focus_warning.py` + `test_live_double_click.py` + `test_live_integration.py`) |
| 2026-12-23 | Lotto 7A | Completato | `countdown_engine.py`: guard `math.isfinite()` in `_safe_int()`, `format_countdown_text()` e `render_countdown_image()` (evita `OverflowError` su `Inf`/`NaN`), guard `isinstance(data, dict)` in `CountdownConfig.from_dict()`. `countdown_sfx.py`, `countdown_dialog.py`, `player_test.py`: verificati puliti. `bandit -ll`: 0 Medium/High; `ruff`: 0 errori sui file 7A | 23 passed (`test_countdown.py` + `test_audio_preview_meter_and_sync.py`) |
| 2026-12-23 | Lotto 7B | Completato | `audio_analyzer.py`: fix ownership `setAutoDelete(False)` su `WaveformAnalyzer`/`LoudnessScanner`/`DynamicsOptimizer` (elimina race double-free/segfault con `QThreadPool` + riferimenti Python), `read1(65536)` al posto di `read(65536)` con `selectors`, guard `math.isfinite()` in `_get_duration()`, `np.nan_to_num()` prima di `peaks.max()`, `try/except TimeoutExpired` su `proc.wait(timeout=5)` e `try/except OSError` su `os.stat()` in `render_normalized_media()`, cleanup `ruff` (`check=False`, `logger.exception`). `_waveform_worker.py`: **risolto segfault su teardown Qt** (`QueuedConnection`, `_cancel_active_analyzers()` chiamato in `_persistence.py:closeEvent` tramite `getattr` safe, check `_is_widget_alive()` con `try/except RuntimeError` prima di `_discard_analyzer_for_path()`), guard `not cue.file_path` / `not cue.media_type.has_file`, cleanup `shiboken6.isValid` su `_active_analyzers`, cleanup `ruff`. `media_optimizer.py`: guard `math.isfinite(dur)` in `probe_video_metadata()`, `try/except OSError` su `_target_filename()`. `waveform_widget.py`: guard `math.isfinite()` in `_format_playhead_time()`, `set_fades()`, `set_in_out_seconds()`, `set_playhead()`, `set_zoom()`, cleanup `ruff` import. `_loudness.py`: verificato pulito, cleanup `ruff` (0 errori su tutti i 5 file 7B). `bandit -ll`: 0 Medium/High (6 Low `subprocess` standard) | 486 passed, 1 skipped (suite completa senza segfault) |
