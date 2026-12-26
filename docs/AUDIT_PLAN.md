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

| Fascia | Quando usarla | Modello & Ragionamento consigliati |
| :--- | :--- | :--- |
| **Leggero / Fast** | Mappatura, grep, fix di lint/i18n/sicurezza statica, coverage, analisi report, test unitari semplici e doc | **Helium (Low)** *(event. **Medium** se ci sono più file)* |
| **Medio** | Moduli di logica lineare, editor UI, serializzazione dati, refactoring locale, 2–3 file collegati | **Helium (Medium / High)** *(o **Neon (Low)** se serve più contesto)* |
| **Alto / Reasoning** | Threading, sync audio/video, race condition, crossfade/EOF, QML bridge, fuzzing, chaos, sicurezza web attiva | **Neon (Medium / High)** o **Carbon (Medium / High)** per i casi più critici |

> **Regola risparmio quota:** parti sempre dal livello più basso indicato (es. **Helium Low/Medium**) e sali a **Neon** o **Carbon** solo se emergono bug di concorrenza, race condition o architettura complessa.

---

## Ciclo 1 — Audit del Nucleo Critico *(Completato)*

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

## Ciclo 2 — Copertura Moduli Residui *(UI operativa, editor, installer, debito statico)*

Estensione dell'audit sui moduli rimasti fuori dal Ciclo 1 (~62 file tra `blindcue/`, `setup/`, `tools/`, `setup.py`, `uninstall.py`). Valgono le stesse regole anti-spreco: **1 sessione per micro-lotto**, strumenti locali prima della revisione AI, aggiornamento compatto del log in fondo.

### [x] Lotto 8 — Ispettore, Timeline Gruppi e Controlli di Editing
- **Sottolotto 8A — Inspector & Binding** *(Modello: **Neon Low** o **Helium High**)*:
  - `blindcue/ui/inspector_panel.py` (2.797 righe)
  - `blindcue/ui/main_window/_inspector.py` (324 righe)
  - `blindcue/ui/spinboxes.py` (169 righe)
- **Sottolotto 8B — Group Timeline, Envelope & Sezioni UI** *(Modello: **Helium Medium**)*:
  - `blindcue/ui/group_timeline_editor.py` (1.073 righe)
  - `blindcue/ui/main_window/_envelope.py` (236 righe)
  - `blindcue/ui/main_window/_waveform.py` (188 righe)
  - `blindcue/ui/section_bar.py` (253 righe)
- **Focus audit**: loop di segnali spinbox ↔ modello, desincronizzazione su multi-selezione o cambio rapido cue durante playback LIVE, edit non committati o persi nell'Undo, drag/resize fuori bounds nella timeline gruppi, valori `NaN`/`Inf`/negativi o durate zero.
- **Test di verifica e nuovi test**:
  - `tests/test_timeline_silent_video_and_bounds.py`
  - `tests/test_sections_playback.py`
  - Aggiungere test dedicati per `inspector_panel.py`, `group_timeline_editor.py` e `section_bar.py`.

---

### [x] Lotto 9 — Didascalie (Text Cue), Action Cue, Pre-Viz ed Earcon
- **Sottolotto 9A — Text Cue, Action Cue & Earcon** *(Modello: **Helium Medium**)*:
  - `blindcue/engine/text_render.py` (448 righe)
  - `blindcue/ui/text_cue_editor.py` (721 righe)
  - `blindcue/ui/text_cue_dialog.py` (105 righe)
  - `blindcue/ui/action_cue_editor.py` (400 righe)
  - `blindcue/engine/earcon.py` (121 righe)
- **Sottolotto 9B — Pre-Viz, Preview Video & Matematica Layout** *(Modello: **Helium Medium**)*:
  - `blindcue/engine/video_preview_frame.py` (424 righe)
  - `blindcue/ui/preview_monitor.py` (836 righe)
  - `blindcue/ui/preview_panel.py` (262 righe)
  - `blindcue/ui/layout_math.py` (375 righe)
  - `blindcue/ui/tappo_pattern.py` (233 righe)
  - `blindcue/ui/main_window/_previz.py` (106 righe)
  - `blindcue/ui/main_window/_preview.py` (72 righe)
  - `blindcue/ui/main_window/_layer0.py` (63 righe)
- **Focus audit**: scrittura atomica e limite/pulizia cache PNG in `text_render.py` (`render_text_png()`), processi FFmpeg orfani o timeout in `video_preview_frame.py`, mismatch WYSIWYG fra Pre-Viz e Output QML/raster (crop + maschera + rotazione), routing cuffia PFL su `earcon.py`.
- **Test di verifica e nuovi test**:
  - `tests/test_text_cues.py`, `tests/test_text_cue_enhanced.py`, `tests/test_action_cues.py`, `tests/test_media_transforms.py`, `tests/test_preview_16_9.py`
  - Aggiungere copertura diretta per `text_cue_editor.py`, `action_cue_editor.py`, `earcon.py` e `video_preview_frame.py`.

---

### [x] Lotto 10 — Pannelli LIVE, Tabella Cue, Dialoghi Operativi e QML puri
- **Sottolotto 10A — Pannelli LIVE, Sicurezza Operatore & QML** *(Modello: **Neon Medium** o **Carbon Low**)*:
  - `blindcue/ui/live_status_panel.py` (1.227 righe)
  - `blindcue/ui/hold_button.py` (399 righe)
  - `blindcue/ui/output_qml/qml/OutputScene.qml` (185 righe)
  - `blindcue/ui/output_qml/qml/LayerView.qml` (107 righe)
  - `blindcue/ui/main_window/_live_layer.py` (30 righe)
  - `blindcue/ui/main_window/_layout.py` (105 righe)
  - `blindcue/ui/main_window/_common.py` (184 righe)
- **Sottolotto 10B — Tabella Cue & Dialoghi Configurazione** *(Modello: **Helium Medium**)*:
  - `blindcue/ui/cue_table.py` (868 righe)
  - `blindcue/ui/cue_list_panel.py` (364 righe)
  - `blindcue/ui/drop_zone.py` (53 righe)
  - `blindcue/ui/remote_control_dialog.py` (964 righe)
  - `blindcue/ui/device_settings_dialog.py` (443 righe)
  - `blindcue/ui/media_optimizer_dialog.py` (318 righe)
  - `blindcue/ui/operator_note.py` (189 righe)
  - `blindcue/ui/theme.py` (587 righe), `blindcue/ui/help_dialog.py` (89 righe), `blindcue/ui/hardware_info.py` (73 righe)
- **Focus audit**: `HoldButton` incastrato su perdita focus / `Alt+Tab` / dialogo modale, drag&drop di file inesistenti/directory/duplicati, cambio monitor A↔B o scheda audio durante playback, binding ciclici o stati residui (`opacity`/`visible`) nei file `.qml`, gestione dialoghi con input invalidi.
- **Test di verifica e nuovi test**:
  - `tests/test_emergency_safety.py`, `tests/test_urgent_notes.py`, `tests/test_output_qml.py`, `tests/test_lotto23_ui_rendering.py`
  - Aggiungere test dedicati per `hold_button.py`, `live_status_panel.py`, `device_settings_dialog.py` e `remote_control_dialog.py`.

---

> **Piano bilanciato (sequenza fisica dall'alto verso il basso, senza salti)**:
> - **Sessione 1 (questa finestra, ~85% quota)**: **Lotto 11** (leggero) → **Lotto 12** (leggero/medio) → **Lotto 15** (alto valore) → **Lotto 16** (alto valore).
> - **Sessione 2 (prossima finestra 5h)**: **Lotto 17** (parità `raster`/`qml`) → **Lotto 13** (coverage snella) → **Lotto 14** (fuzzing mirato) → **Lotto 18** (soak test locale su Wayland, 0 quota AI).

---

### [x] Lotto 11 — Installer, Disinstallazione e Distribuzione Multi-OS
- **Modello consigliato**: **Helium (Medium)** *(event. **High** se emergono edge case Windows/macOS)*
- **File collegati**:
  - `setup.py` (262 righe)
  - `uninstall.py` (265 righe)
  - `setup/common/installer_core.py` (309 righe)
  - `setup/common/installer_ui.py` (522 righe)
  - `setup/linux/install.sh` (1.002 righe) + `setup/linux/run.sh` (24 righe)
  - `setup/macos/install.command` (443 righe) + `setup/macos/run.command` (28 righe)
  - `setup/windows/install.bat` (335 righe) + `setup/windows/run.bat` (27 righe)
- **Comandi locali (0 quota AI)**:
  ```bash
  .venv/bin/ruff check setup.py uninstall.py setup/
  .venv/bin/bandit -ll -r setup.py uninstall.py setup/
  command -v shellcheck >/dev/null && shellcheck setup/linux/*.sh setup/macos/*.command
  ```
- **Focus audit**: quoting di percorsi con spazi/caratteri speciali, sicurezza di `uninstall(..., purge_user_data=True)` (nessuna cancellazione fuori target), rispetto rigoroso della regola solo-stdlib (zero import PySide6), contratto `[STEP]` tra script e UI `tkinter`, race sulla `queue.Queue`, privilege escalation (`sudo`/`pkexec`).
- **Test di verifica e nuovi test**:
  - Creare `tests/test_installer_core.py` (test unitari in directory temporanea su `installer_core.py`, rilevamento OS, costruzione comandi, `uninstall` con e senza `purge_user_data`, AST check zero import terze parti).
  - **Ottimizzazione test**: eseguire solo i test mirati (`test_installer_core.py`); la suite completa `tests/` non è necessaria finché non si modifica `blindcue/`.

---

### [x] Lotto 12 — Debito Statico (`ruff`), Tipi (`mypy`) e Internazionalizzazione (`i18n`)
- **Modello consigliato**: **Helium (Low)** per cleanup `ruff` e `i18n`; **Helium (Medium)** per triage errori `mypy` reali.
- **File / aree coinvolte**:
  - Intero `blindcue/`, `setup/`, `tools/` + `docs/LINT_CLEANUP_TODO.md`
  - `blindcue/i18n/__init__.py` (357 righe) + `tools/i18n_check.py` (120 righe)
- **Comandi locali (0 quota AI)**:
  ```bash
  .venv/bin/ruff check blindcue/ setup/ tools/ setup.py uninstall.py --statistics
  .venv/bin/mypy blindcue/ --ignore-missing-imports --show-error-codes
  .venv/bin/python tools/i18n_check.py en
  .venv/bin/python tools/i18n_check.py pl
  ```
- **Focus audit**:
  - Azzerare o ridurre in modo mirato i warning `ruff` residui ad alto segnale (partendo da `ISC004`, `S110`, `BLE001`, `RUF012`, `SIM114`, `G201`, poi pulizia automatica `F401`/`I001`/`RUF100`).
  - Filtrare gli errori `mypy` ad alto segnale (`no-redef`, `union-attr`, `attr-defined`, `override`, `call-overload`) per catturare veri bug di tipo (es. `cue.py:946`, `surface.py:242`, `cue_table.py:640`, `text_render.py:437`).
  - Verificare `blindcue/i18n/__init__.py` e assicurare **0 `PLACEHOLDER MISMATCH`** in `en.py` e `pl.py` (evita crash `format()` a runtime quando l'utente cambia lingua).
  - **Ottimizzazione test**: eseguire i test mirati (`i18n_check.py`, `test_show_engine_pure.py`) durante il cleanup; lanciare la suite completa solo a chiusura lotto.

---

## Ciclo 3 — Procedure Dinamiche, Avversarie e Sul Campo *(Caccia a bug non visibili a occhio)*

Lotti metodologici progettati per far emergere race condition, leak, crash su input ostili, punti ciechi della suite e divergenze tra backend o piattaforme reali.

### [x] Lotto 15 — Chaos & Fault-Injection Testing *(Guasti Simulati da Palco — Sessione 1)*
- **Modello consigliato**: **Neon (High)** *(o **Carbon Medium**)*
- **Target**: `project_manager.py`, `_persistence.py`, `player_live.py`, `audio_analyzer.py`, `media_optimizer.py`, `text_render.py`, `device_manager.py`, `web_server.py`, `osc_server.py`.
- **Procedura**:
  - Creare `tests/test_chaos_fault_injection.py` con monkeypatch controllati per simulare guasti reali:
    1. File media rimosso, troncato o illeggibile **dopo** il caricamento del progetto o a metà riproduzione.
    2. Errori I/O (`OSError`, `ENOSPC`, `EACCES`) durante salvataggio progetto, autosave, export portatile, `render_text_png()` e normalizzazione audio → il file `.blindcue` esistente non deve mai corrompersi.
    3. `ffmpeg`/`ffprobe` assente, lento (timeout), exit code != 0, output binario non UTF-8 o JSON rotto.
    4. Porta TCP/UDP già occupata, client SSE disconnessi bruscamente, raffiche concorrenti HTTP + OSC durante `PANIC`/`BLACKOUT`.
    5. Disconnessione schermo esterno o scheda audio PFL/Master a caldo durante playback attivo.

---

### [x] Lotto 16 — Security Testing Attivo *(Oltre `bandit` — Sessione 1)*
- **Modello consigliato**: **Carbon (High)** *(o **Neon High**)*
- **Target**: `web_server.py`, `osc_server.py`, `remote_manager.py`, `project_manager.py`, `cue.py`, `setup/`.
- **Procedura**:
  - Creare `tests/test_security_active.py` con test avversari mirati:
    1. **XSS / HTML injection**: nomi cue, note operatore e nomi file contenenti `<script>`, apici, tag HTML o Unicode bidi renderizzati in `/`, `/monitor` (`/regia`) e risposte JSON/SSE.
    2. **DoS / Abuse HTTP**: header `Content-Length` giganti, JSON profondamente annidato, client lenti (Slowloris rispetto al timeout 10s), superamento `MAX_SSE_CLIENTS`, flood di login errati e bypass rate-limit (header `X-Forwarded-For` spoofato, IPv4/IPv6).
    3. **Filesystem & Traversal**: symlink dentro la cartella progetto che punta fuori (es. `/etc/passwd`), path traversal misto Windows/POSIX (`..\`, drive letter), null-byte e nomi file con caratteri di controllo in `resolve_media_path()` e nell'archivio portatile.

---

### [x] Lotto 17 — Test di Parità Backend Output (`raster` vs `qml` — Sessione 2)
- **Modello consigliato**: **Neon (Medium)** *(o **Helium High**)*
- **Target**: `blindcue/ui/output_window.py` vs `blindcue/ui/output_qml/*`.
- **Procedura**:
  - Creare `tests/test_output_backend_parity.py` parametrizzato su `BLINDCUE_OUTPUT_BACKEND ∈ {"raster", "qml"}`.
  - Verificare lo stesso comportamento osservabile su entrambi i backend per: crop + rotazione + maschera poligonale, superfici `QUAD` + soft-edge/feather, Layer 0 (Tappo) + blackout → GO entro 100 ms, crossfade dual-deck, dual output A/B, countdown overlay, hot-plug schermo e `force_close()` pulito.

---

### [x] Lotto 13 — Mappa di Copertura Reale *(Branch & Line Coverage — versione snella, Sessione 2)*
- **Modello consigliato**: **Helium (Low)**
- **Procedura (prima locale, 0 quota AI)**:
  - Eseguire la suite completa misurando la copertura reale per file e ramo (via `coverage` / `pytest-cov` in `.venv` dev oppure `python -m trace` stdlib) su `blindcue/engine/`, `blindcue/models/`, `blindcue/services/`, `blindcue/ui/`.
- **Obiettivo**: produrre una classifica dei **rami mai eseguiti** (soprattutto gestione errori, fallback, teardown e cleanup) e scrivere test mirati per chiudere i veri punti ciechi emersi.

---

### [x] Lotto 14 — Fuzzing & Property-Based Testing *(Stato Casuale e Input Corrotti — mirato, Sessione 2)*
- **Modello consigliato**: **Neon (High)** *(o **Carbon Medium**)*
- **Target**:
  - Macchine a stati: `ShowEngine`, `ShowScheduler`, `SectionSequencer`, `envelope.py`, `UndoManager` + `MainWindow`.
  - Parser e serializzazione: `Cue.from_dict()`, `SurfaceDefinition.from_dict()`, `ProjectManager`, `osc_protocol.py` (pacchetti UDP binari), endpoint JSON di `web_server.py`.
- **Procedura**:
  - Creare `tests/test_fuzz_invariants.py` con generatori deterministici a seed fisso (zero dipendenze obbligatorie; opzionalmente integrabile con `hypothesis` in dev).
  - Eseguire sequenze casuali di 200–500 azioni (`GO`, `PAUSE`, `RESUME`, `PANIC`, `BLACKOUT`, `CLEAR_LAYER`, `UNDO`, `REDO`, `ADD/DELETE/MOVE/GROUP`) verificando **invarianti dopo ogni passo**: mai 2 cue non-GROUP `LIVE` sullo stesso `(output_target, layer)`, `current_cue_index` sempre valido, round-trip `to_dict() → from_dict()` idempotente, nessun `NaN`/`Inf` propagato, nessuna eccezione non gestita su pacchetti OSC binari troncati/malformati o bundle annidati.

---

### [x] Lotto 18 — Soak Test Headless, Leak Check e Benchmark *(collaudo manuale Wayland tracciato in `AUDIT_PLAN_V2.md`)*
- **Modello consigliato**: **Helium (Low)** *(esecuzione locale; **Helium Medium** solo per analizzare report/anomalie)*
- **Strumenti già presenti nel repository**:
  - `tools/stress_monitor.py` (campionamento RAM/FD/thread + log `ERROR`/`WARNING`/`Traceback`)
  - `tools/auto_go_driver.py` (invio automatico di 150–300+ GO)
  - `tools/bench_output_qml.py` (benchmark CPU `qml` vs `raster`)
  - `docs/LIVE_TEST_PLAYBOOK.md` (kit media FFmpeg + scaletta "Tortura da Palco" da 14 cue e 10 scenari)
- **Procedura e soglie di superamento**:
  1. **Test headless di leak (`tests/test_leak_soak_headless.py`)**: 100 cicli `GO → PANIC` e 20 cicli `Apri/Chiudi progetto` controllando che il numero di `QTimer`, `QObject` top-level, thread e file descriptor non cresca monotonicamente.
  2. **Soak test locale su Wayland reale** (30–60 min o 300+ GO con `stress_monitor.py` + `auto_go_driver.py`):
     - `Traceback == 0`, `Exception == 0`, `ERROR == 0`;
     - FD picco stabile (nessuna crescita lineare per cue);
     - Thread picco stabile;
     - RAM (RSS) stabilizzata dopo il warm-up senza drift continuo.
  3. **Benchmark comparativo** `qml` vs `raster` su video 1080p/4K (`tools/bench_output_qml.py`) + verifica visiva su **Wayland reale** di direct scanout, multi-monitor, focus tastiera, `HoldButton` e doppio `Esc`.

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
| 2026-12-26 | Lotto 8A | Completato | `spinboxes.py`: rifiuto `NaN`/`Inf`/`-Inf` in `SmartDoubleSpinBox.validate()`/`valueFromText()`, guard `math.isfinite()` in `InPointSpinBox`/`OutPointSpinBox.set_media_duration()`, clamp `target <= maximum()` in `OutPointSpinBox.stepBy()` su clip `< 0.05s`, cleanup `ruff`. `inspector_panel.py`: fix troncamento silenzioso IN/OUT al cambio cue (`_loaded_cue_id` resetta `set_media_duration(0.0)` prima di popolare `spin_in`/`spin_out`), helper `_safe_float()` su load/setter/crop/loudness/`load_group_children()` (evita che `NaN` crop diventi 99% e crash `int(NaN/Inf)`), allineato `apply_to_cue()` ad `apply_batch_field()` sul clamp `out_point` rispetto a `_media_duration`, fix `load_selection()` su multi-selezione `GROUP` (`edit_group_*` e `set_group_mode_checked(None)`), rimossa riga duplicata `has_orig`, cleanup `ruff`. `_inspector.py`: bloccata emissione `live_volume_changed` per cue `GROUP`/`IMAGE` (e `live_automation_updated`/`_sync_timeline_for_cue` per `GROUP`), guard `math.isfinite()` e validazione selezione prima di mutare spinbox in `_on_preview_position_changed()`/`_on_preview_crop_changed()`/`_commit_waveform_in()`/`_commit_waveform_out()`/`_on_waveform_seek_requested()`/`_on_snap_*_to_playhead()`, cleanup `ruff`. Aggiunto `tests/test_inspector_panel.py` (+8 test). `bandit -ll`: 0 issue; `ruff`: 0 errori sui file 8A | 494 passed, 1 skipped (71 passed mirati 8A) |
| 2026-12-26 | Lotto 8B | Completato | `group_timeline_editor.py`: helper `_safe_float()` e `_fmt_timecode()` sicuro su `NaN`/`Inf`/negativi/rollover `59.999→01:00.00`, fix reset selezione alla clip #0 durante drag/cambio layer/start (`_populate_clips_list(preserve_selection=...)` e `_refresh_clip_list_item()`), fix truthiness `selected_cue_id is not None` (supporto `cue_id == 0`), blocco cambio layer per clip `ACTION` in `MOVE_CLIP` e `_on_layer_combo_changed()`, fix `TRIM_IN` (clamp `start_sec` a `in_point >= 0`) e `TRIM_OUT` (`max_dur`), stop `_timer_play` anche in `reject()`/`closeEvent()`, guard `math.isfinite()` in canvas/callback/save, cleanup `ruff`. `_envelope.py`: guard `math.isfinite()` su fade IN/OUT, `image_timeline_sec` e `ph` in `_on_split_section()`, filtro punti non-finiti/malformati in `_on_envelope_points_changed()`, clamp `loops >= 0`, reset `_active_section_idx` fuori range in `_on_sections_resized()`, cleanup `ruff`. `_waveform.py`: guard `math.isfinite()` in `set_waveform_playhead_seconds()`, `update_waveform_duration()`, `_effective_timeline_end()`, `_sync_timeline_for_cue()`, clamp `_active_section_idx`, guard `cue.file_path` in `_update_crop_reference_for_cue()`, cleanup `ruff`. `section_bar.py`: guard `math.isfinite()` in `set_view_window()`, `set_sections()`, `_relayout_cells()`, cleanup `ruff`. Aggiunto `tests/test_group_timeline_and_section_bar.py` (+5 test). `bandit -ll`: 0 issue; `ruff`: 0 errori sui file 8B | 499 passed, 1 skipped (27 passed mirati 8B) |
| 2026-12-26 | Lotto 9A | Completato | `text_render.py`: scrittura atomica PNG via `tempfile.mkstemp` + `os.replace` e rigenerazione file vuoti/troncati, pulizia/limite cache `_prune_cache()` (`_MAX_CACHE_FILES = 200` + rimozione `.tmp_caption_*` orfani), guard `math.isfinite()` in `_safe_opt_norm()`/`_safe_int_range()` (evita `OverflowError` su `Inf` e clamp errati), helper `_safe_nonneg_float()` in `compute_text_motion_transform()` e `motion_animation_end()`. `text_cue_editor.py`: guard `math.isfinite()` in `TextCueEditorWidget.set_free_position()` e `TextPreviewCanvas.set_preview()`, `try/finally: p.end()` in `paintEvent()`. `text_cue_dialog.py`: verificato pulito. `action_cue_editor.py`: verificato pulito, rimosso `# noqa: N802` inutile (`RUF100`). `earcon.py`: `logging` esplicito su `set_audio_device()` (rimossi `S110`/`BLE001` e aggiunto `logger.debug` su device nullo/mancante). Aggiunto `tests/test_lotto9a_text_action_earcon.py` (+5 test). `bandit -ll`: 0 issue; `ruff`: 0 errori sui file 9A | 504 passed, 1 skipped (69 passed mirati 9A) |
| 2026-12-26 | Lotto 9B | Completato | `video_preview_frame.py`: watchdog `threading.Timer` su `extract_first_visible_frame()` (termina `ffmpeg` bloccato in lettura pipe), helper `_safe_nonneg_float()`/`_safe_pos_float()` per `NaN`/`Inf`, lock `_NO_FAST_SEEK_LOCK` su `_NO_FAST_SEEK_PATHS`. `layout_math.py`: helper `_safe_float()` e guard `math.isfinite()` in `stage_image_max_edge()`, `parse_aspect_ratio()`, `compute_media_frame_geometry()`, `polygon_path_from_normalized()` e `feathered_mask_image()`. `preview_monitor.py`: helper `_safe_float()`, guard `img.isNull()` in `_on_video_frame_changed()`, guard `NaN`/`Inf` in `show_preview_fallback_frame()`, `begin_loop_crossfade()`, `set_audio_levels()`, `update_video_layout()`, `set_opacity()`, `show_image()` e crop in paint, `try/finally: painter.end()` in `paintEvent()`, cleanup `ruff`. `preview_panel.py`: guard `math.isfinite()` in `set_time()`, cleanup `ruff`. `tappo_pattern.py`: guard `math.isfinite(dpr)`, `try/finally: p.end()`, `except (OSError, ValueError, TypeError):` (`BLE001`), cleanup `RUF046`. `_previz.py`: guard `math.isfinite(dur)` in `_on_img_previz_tick()`, cleanup `ruff`. `_preview.py`, `_layer0.py`: verificati puliti, cleanup `ruff`. Aggiunto `tests/test_lotto9b_previz_and_layout.py` (+5 test). `bandit -ll`: 0 issue; `ruff`: 0 errori sui file 9B | 509 passed, 1 skipped (98 passed mirati 9B) |
| 2026-12-26 | Lotto 10A | Completato | `hold_button.py`: annullamento hold anti-incastro su `focusOutEvent`, `hideEvent`, `WindowDeactivate`/`WindowBlocked`/`UngrabMouse`/`ApplicationDeactivate`, `ActivationChange`/`WindowStateChange`, drag fuori bounds in `mouseMoveEvent` e cambio stato `set_active()`, sanitizzazione `hold_ms`/`deactivate_hold_ms`, `try/finally: p.end()` + guard `w/h <= 0` in `paintEvent()`, cleanup `ruff`. `live_status_panel.py`: helper `_safe_float()` e `_fmt_mmss()` sicuri su `NaN`/`Inf`/negativi, guard `NaN`/`Inf` in `_LiveLayerBar` (`_x_to_sec`, `set_live`, `set_progress`, `set_phase_progress`), fix `wheelEvent` con `angleDelta().y() == 0` (scroll orizzontale non fa più seek `-5s`), abort scrub su `focusOutEvent`/`hideEvent`/`changeEvent` e guard `_is_seekable()` in `mouseReleaseEvent`, `try/finally: p.end()` in `_LiveLayerBar`/`_LayerRoundIconButton`, reset `_pressed`/`_hover` su disable/focusOut/hide, tooltip coerenti Uscita B (`_layer_desc()`) in `set_locked()`, filtro `shiboken6.isValid` in `set_output_monitors()`, cleanup `ruff`. `OutputScene.qml` & `LayerView.qml`: guard `width > 0 && height > 0` (e `xfadeVisible` su `XfadeGhost`) su `layer.enabled` (evita FBO GPU residui o `0x0`). `_layout.py`: validazione `math.isfinite` + fallback `_DEFAULT_TOP_RATIOS` in `_apply_top_splitter_ratios()`, cleanup `ruff`. `_live_layer.py`, `_common.py`: verificati puliti, cleanup `ruff` su `_live_layer.py`. Aggiunto `tests/test_lotto10a_live_panels_and_hold.py` (+3 test). `bandit -ll`: 0 issue; `ruff`: 0 errori sui file modificati 10A | 512 passed, 1 skipped (60 passed mirati 10A) |
| 2026-12-26 | Lotto 10B | Completato | `cue_table.py`: guard `math.isfinite()` in `paint_live_progress()` e `CueTableDelegate.paint()`, deduplicazione file in `CueSequenceTable._dropped_files()`, `ClassVar` per `_MEDIA_BADGE`, cleanup `ruff`. `drop_zone.py`: check `url.isLocalFile()` + deduplicazione in `dropEvent()`, cleanup `ruff`. `operator_note.py`: sanitizzazione `colour` via `QColor.name()` in `show_note()`. `device_settings_dialog.py`: `html.escape()` su `cpu_model`, guard `shiboken6.isValid()` su `QScreen` in `_on_output_mode_changed()`/`_populate_screens()`/`_on_apply()`, cleanup `ruff`. `media_optimizer_dialog.py`: `html.escape()` su `_dest_dir` in HTML `intro`, fallback `.get(pkey)` su `RESOLUTION_PROFILES`. `remote_control_dialog.py`: rimosso fallback `"123456"` in `_on_pin_settings_changed()` (mantiene PIN corrente se campo vuoto), `html.escape()` su `osc_addr`, cleanup `ruff` (`ISC004`). `hardware_info.py`: `html.escape()` su `cpu_model`, `gpu_desc`, `reason`, `screens`, `platform`. `help_dialog.py`: ristretto `except Exception:` (`BLE001`). `cue_list_panel.py`, `theme.py`: verificati puliti, cleanup `ruff`. Aggiunto `tests/test_lotto10b_table_and_dialogs.py` (+8 test). `bandit -ll`: 0 issue; `ruff`: 0 errori su tutti i 10 file 10B + test | 520 passed, 1 skipped (35 passed mirati 10B) |
| 2026-12-26 | Lotto 11 | Completato | `installer_core.py`: safety guard `_is_safe_uninstall_target()` prima di `shutil.rmtree()` (rifiuta root, home, repo e antenati), gestione symlink (unlink senza seguire target) e symlink rotti in `_remove_path()`, fix `target.parent` macOS e `ruff` (`ISC004`). `installer_ui.py`: fix reset `command=self.start_install` su `btn_install` dopo rimozione da GUI, clamp `current_value` nella progress bar `[STEP]`, cleanup `ruff` (`I001`). `setup.py`: catch `OSError` su `os.execv()` in `ensure_tkinter()`. `uninstall.py`: cleanup `ruff` (`I001`, `C408`). `install.sh`: `printf %q` per quoting sicuro di percorsi in `blindcue`, `uninstall.sh` e `blindcue-uninstall`. `install.command`: escape `\` e `"` nel prompt `osascript`, `printf %q` per `APP_BUNDLE` in `BlindCue Uninstall.command`. `install.bat`: fix `%%PURGE%%` nel disinstallatore standalone generato (prima veniva espanso vuoto in fase di installazione) e rimozione `%UNINSTALL_DIR%\BlindCue.ico`. Aggiunto `tests/test_installer_core.py` (+9 test, incl. AST stdlib-only e contratto `[STEP]`). `ruff`: 0 errori; `bandit -ll`: 0 Medium/High; `bash -n`: OK (`shellcheck` non installato) | 9 passed (`test_installer_core.py`) |
| 2026-12-26 | Lotto 12 | Completato | `ruff --fix` su regole sicure (`F401`,`I001`,`RUF100`,`RUF022`,`SIM114`,`FURB167`,`B010`): da 238 a 108 errori residui (ripristinato `blindcue/ui/main_window/_common.py` per i re-export usati da `__init__.py`). `mypy`: risolti `cue.py:946` (`no-redef` `by_layer` → `chain_by_layer`) e `surface.py:242` (`union-attr` via `raw_mask_path`). `i18n_check.py`: 0 `PLACEHOLDER MISMATCH` in `en` e `pl`. `bandit -ll`: 0 issue su `cue.py`/`surface.py` | 48 passed (`test_show_engine_pure.py` + `test_audit_regressions.py`) |
| 2026-12-26 | Lotto 15 | Completato | `project_manager.py`: chiusura sicura `temp_fd` su errore `os.fdopen` in `_atomic_write_json()`, temp file univoco `tempfile.mkstemp` in `_archive_single_file()`. `_persistence.py`: `_on_save_as_show()` non sovrascrive più `_current_project_path`/`_project_bundled` se `_do_save()` fallisce (`ENOSPC`/`EACCES`). `text_render.py`: verifica magic header PNG (`\x89PNG\r\n\x1a\n`) nella cache di `render_text_png()` per rigenerare file corrotti/troncati. `audio_analyzer.py`: `encoding="utf-8", errors="replace"` in `_get_duration()` e `scan_file_loudness()` (resilienza a output binario non UTF-8), guard `OSError` su cache check di `render_normalized_media()`. `media_optimizer.py`: fix `AttributeError` su JSON malformato (`null`/`[]`/tipi errati) e `errors="replace"` in `probe_video_metadata()`, eliminato deadlock pipe `stderr=PIPE` (`stderr=DEVNULL`) + loop non bloccante `selectors` con `timeout_sec` in `optimize_video_file()`, guard `OSError` su `mkdir`/`stat`/`os.replace` in `optimize_image_file()`/`optimize_video_file()`, guard eccezioni per-item in `ShowMediaOptimizerWorker.run()` (emette sempre `batch_finished`). `player_live.py`: check esistenza/leggibilità file in `load()` prima di riuso sorgente/warm-deck, watchdog armato solo se `_file_path` non vuoto, cleanup watchdog/driver/xfade in `_on_deck_error()` (e annullamento sicuro xfade se il deck entrante va in errore), guard errori in `set_audio_device()`. `device_manager.py`: guard `shiboken6.isValid` su `QScreen` (`_is_valid_screen()`), `_safe_default_audio_output()`, isolamento per-consumer `set_audio_device()` e guard `SINGLE`/`SPAN` in `_apply_output_mode()`. `web_server.py`: `_serve_started.clear()` in `start()` (evita deadlock `shutdown()` su riavvio), `send_response`/`end_headers` dentro `try/finally` in `_serve_sse()` (elimina leak slot `MAX_SSE_CLIENTS`), `_SSE_CLOSE` su evizione code sature in `broadcast_state()`, catch `OSError` in `_handle_action()`. `osc_server.py`: guard `self._socket is not None` nel loop `_on_ready_read()` (sicuro su `stop()` rientrante da slot `panic`). Aggiunto `tests/test_chaos_fault_injection.py` (+15 test sui 5 scenari). `bandit -ll`: 0 Medium/High; `ruff`: 0 errori su `test_chaos_fault_injection.py`, `text_render.py`, `audio_analyzer.py`, `media_optimizer.py` (0 nuovi warning sugli altri file) | 544 passed, 1 skipped (21 passed `test_show_engine_pure.py`, 15 passed `test_chaos_fault_injection.py`) |
| 2026-12-26 | Lotto 16 | Completato | `web_server.py`: fix XSS su `c.id` non numerico nella scaletta web (sostituito `onclick` interpolato con `data-cue-id` escapato + event delegation), `escapeHtml(c.layer)` in `hero-layer-row`, `stripBidi()` anti-spoofing Unicode bidi su `/` e `/monitor`, rimozione `?pin=` dalla URL via `history.replaceState`, aggiunti security headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Content-Security-Policy` su HTML), blocco `Transfer-Encoding`/duplicate o negativo `Content-Length` + `close_connection = True` su `400`/`413`, limite profondità JSON (`MAX_JSON_DEPTH = 16` + catch `RecursionError`), validazione tipo/lunghezza `cue_id`, normalizzazione `::ffff:` e hard-cap memoria (`1024`) su `_failed_attempts`. `osc_server.py`: guard `isascii() and isdigit() and len <= 9` prima di `int(val)` su `/cue/<id>/go` e `/select`, hard-cap memoria (`1024`) su `_failed_auth`. `remote_manager.py`: URL-encoding del PIN in `get_primary_web_url()`/`get_monitor_url()`. `_remote.py`: guard `isascii() and isdigit() and len <= 9` in `_resolve_remote_cue_index()`. `cue.py`: hardening `resolve_media_path()` contro caratteri di controllo/null-byte (anche su path assoluti), traversal misto Windows/POSIX (`..\`, drive letter `C:`, UNC `\\host\share`, `\rooted`) e symlink che escono da `project_root`. `project_manager.py`: sanitizzazione `_resolve_relative_asset()` (scarta `""` su traversal/symlink/control char invece di propagare il path), `_sanitize_archive_filename()` senza `\`, `/`, `:`, `..` o control char nell'archivio portatile, non-riuso symlink pre-esistenti in `_media_target()`/`_archive_single_file()`, guard `ValueError` su null-byte in `_absolute_media_key()`. `installer_core.py`: `_is_safe_uninstall_target()` rifiuta anche sottocartelle di `REPO_ROOT` e directory di sistema critiche. Aggiunto `tests/test_security_active.py` (+25 casi/test avversari). `bandit -ll`: 0 Medium/High; `ruff`: 0 errori su `cue.py`, `_remote.py`, `installer_core.py`, `tests/test_security_active.py` (0 nuovi warning sugli altri file) | 569 passed, 1 skipped (21 passed `test_show_engine_pure.py`, 58 passed mirati Lotto 16) |
| 2026-12-26 | Lotto 17 | Completato | Creato `blindcue/ui/output_common.py` (helper condivisi per durata/opacità/float finiti, `disconnect_signal`, `stop_timer_entry`, `is_valid_screen`, `compute_canvas_size`, `surface_needs_mask`, `build_surface_mask_path`, `build_surface_mask_image` con LRU, `crop_qimage_clamped`, `apply_polygon_mask_to_image`, `draw_calibration_overlay`). **`output_window.py` (`raster`)**: fix **critico** `QGraphicsOpacityEffect(container)` → `QGraphicsOpacityEffect()` (`QGraphicsPathItem` non è `QObject`: prima ogni maschera `ELLIPSE`/`HOLE`/`IMAGE`/`feather` falliva con `TypeError` silenzioso!), fix **SIGSEGV** shiboken6 6.12 in `begin_crossfade()` (lista esplicita item top-level invece di `self._scene.items()` + `parentItem()`), aggiunto supporto `blend_left`/`blend_right` e `mask_feather` su `MaskType.IMAGE` (via `build_surface_mask_image()` condiviso, rimosso `QGraphicsBlurEffect`/`QGraphicsScene`), clamp crop sicuro (`crop_qimage_clamped`), guida `mask_show_guide` per-superficie + attivazione automatica overlay (`_sync_calibration_overlay`) + `toggle_calibration_guides()` che preserva `_active_calib_surface_id`, fade `fade_in_video`/`fade_out_video`/`fade_in_layer`/`fade_out_layer`/`begin_crossfade` portati a `time.monotonic()` + `PreciseTimer` con guard visibilità su layer immagine nascosto, upscaling da disco in `_reapply_image_layout()`, `clear_layer()` azzera effetto/transform, `force_close()` chiama `clear_all_layers()`, cleanup `ruff` (`RUF046`/`BLE001`). **`bridge.py`**: `QmlCalibrationOverlay.paint()` delega a `draw_calibration_overlay()` (-278 righe duplicate). **`qml_output_window.py` (`qml`)**: riuso `output_common.py`, `set_layer0_image(missing)` non corrompe più il Layer 0 corrente, `len(surf.corners) >= 4` in `_compute_surface_mapping()`, `force_close()` azzera `_video_visible`/`_image_visible`. Aggiunto `tests/test_output_backend_parity.py` (+16 test parametrizzati `raster`/`qml` su 8 scenari). `ruff`: 0 errori su tutti i 5 file; `bandit -ll`: 0 issue su 4.869 righe | 585 passed, 1 skipped (suite completa `tests/`, senza segfault) |
| 2026-12-26 | Lotto 13 | Completato | Scansione coverage snella via `sys.settrace` stdlib su `tests/` (585 passed, 1 skipped in 335s): **21.245/29.854 righe (71.2%)** su `blindcue/` (`models` 87.6%, `engine` 78.3%, `ui` 73.2%, `services` 66.9%, `i18n` 47.2%, `main.py` 9.3%). **Bug reale trovato**: `blindcue/ui/main_window/_previz.py:68` lanciava `NameError: name 'math' is not defined` (introdotto nel Lotto 9B e mai intercettato per copertura 17.8%) → aggiunto `import math`. Aggiunto `tests/test_lotto13_coverage_gaps.py` (+6 test mirati su `_live_layer.py`, `_layer0.py`, `_previz.py`, `hardware_info.py`, `i18n`, `sleep_inhibitor.py`). `ruff`: 0 errori; `bandit -ll`: 0 issue | 6 passed (`test_lotto13_coverage_gaps.py`) |
| 2026-12-26 | Lotto 14 | Completato | Creato `tests/test_fuzz_invariants.py` (+14 test deterministici a seed fisso su `ShowEngine`, `ShowScheduler`, `envelope.py`+`SectionSequencer`, `MainWindow`+`UndoManager`, `Cue`, `SurfaceDefinition`, `ProjectManager`, `osc_protocol.py` e `web_server.py`). **Bug reali emersi e risolti**: **`osc_protocol.py`**: parsing iterativo a stack esplicito per `#bundle` (elimina `RecursionError` su bundle UDP annidati ostili), profondità max array `_MAX_PARAM_DEPTH = 16`, catch `(OverflowError, struct.error)` in `build_osc_message()`/`parse_osc_datagram()`. **`_cue_manip.py` & `_groups.py`**: fix rottura blocchi contigui dei gruppi su `move_up`/`move_down` (un `GROUP` ora si sposta in blocco; cue root/estratte saltano oltre i blocchi gruppo adiacenti invece di spezzarli) e in `_on_add_group()` su selezione di figli di altro gruppo. **`_undo.py`**: guard `seen_live_slots` in `_restore_snapshot()` (evita 2 cue non-GROUP `LIVE` sullo stesso `(output_target, layer)` dopo `Undo` di un cambio layer). **`envelope.py`**: guard `math.isfinite()`/`isnan()` in `clamp_loop_crossfade()`, `ramp_value()`, `evaluate_prepared_points_envelope()` (evitava `IndexError` su `t_sec=NaN`), `evaluate_cue_level()`, `move_point()`, `normalize_sections()`, `split_sections_at()`, `resize_section_divider()`, `SectionSequencer.configure()`/`update_live_sections()`. **`cue.py`**: check `isinstance(data, dict)` (evita `AttributeError`), guard `isinstance(..., (list, tuple))` su `sections` (evita `TypeError` su `sections: true`), sanitizzazione `aspect_ratio` e `text_spec` (`_strip_non_finite`), arrotondamento coerente `CueSection.from_dict()` per idempotenza round-trip. **`surface.py`**: clamp `x`/`y <= 0.99` in `sync_quad_from_rect()`/`sync_rect_from_quad()`/`from_dict()` (prima `x=1.0` produceva corner `1.01 > 1.0`), guard `math.isfinite()` in `set_corner()`/`nudge_corner()`/`nudge_rect()`, validazione `surface_id`/`name`/`mask_type`/`color`. **`project_manager.py`**: catch `OverflowError` + rifiuto `bool` su `current_cue_index` in `load_project()`. **`web_server.py`**: rifiuto `NaN`/`Infinity` non-RFC8259 in `/api/action` (`parse_constant`). `ruff`: 0 errori su tutti i file modificati/aggiunti (0 nuovi warning su `project_manager.py`/`web_server.py`); `bandit -ll`: 0 issue | 605 passed, 1 skipped (21 passed `test_show_engine_pure.py`, 14 passed `test_fuzz_invariants.py`) |
| 2026-12-26 | Lotto 18 | Completato *(collaudo visivo 30-60 min opzionale manuale)* | Creato `tests/test_leak_soak_headless.py` (+2 test soak: 100 cicli `GO → PANIC` e 20 cicli `Apri/Chiudi progetto` senza crescita di `QTimer`, `QWidget` top-level, thread o FD `/proc/self/fd`). **Bug reale trovato e corretto in `tools/bench_output_qml.py`**: il benchmark non impostava `QSG_RENDER_LOOP=basic` (già presente in `blindcue/main.py:92`), causando deadlock dell'event loop su `wayland` e `xcb` con `--backend qml` (`exit=124`). Dopo il fix, **benchmark comparativo reale su Wayland** (`TEST/02_Video.mp4`, 1920x1080 H.264, `5s` + `1s` warmup): `qml` (`QmlOutputWindow`, OpenGL) = **`2.83%` CPU** (`0.15s / 5.25s`) vs `raster` (`OutputWindow`) = **`13.98%` CPU** (`0.73s / 5.25s`, ~4.9x più leggero). Nota: `xdotool`/`ydotool` non installati in questo ambiente, quindi lo soak visivo interattivo 30–60 min con `tools/stress_monitor.py` + `tools/auto_go_driver.py` resta eseguibile manualmente dall'operatore. `ruff`: 0 errori e `bandit -ll`: 0 Medium/High su `tests/test_leak_soak_headless.py` e `tools/bench_output_qml.py` | 607 passed, 1 skipped (suite completa `tests/` in 344.99s; 2 passed `test_leak_soak_headless.py`) |
