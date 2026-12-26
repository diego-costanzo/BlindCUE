# Piano di Audit Chirurgico V2 — Chiusura Gap Residui, Multi-OS e Pre-Merge (`BlindCUE`)

Secondo ciclo **snello e ad alto segnale**, progettato dopo il completamento dei Lotti 1–18 (`docs/AUDIT_PLAN.md`, 607 test verdi, 0 issue `bandit -ll`).

> **Valutazione complessiva post-Audit V1:** il nucleo di BlindCUE (modelli, motore puro, dual-deck, parità `raster`/`qml`, sicurezza attiva HTTP/OSC, fuzzing e chaos fault-injection) è **solido**. Non serve un nuovo audit a tappeto: questo piano isola **solo i 6 gap reali e verificati** (1 crash `NameError` a runtime, 1 blocco CI su `pr-gatekeeper.yml`, 2 rischi multipiattaforma Wayland/Windows, il punto cieco di copertura su `main.py`/`services/` e lo smoke test reale del binario Windows frozen), dopodiché il branch `feat/output-qtquick` è pronto per PR e palco.

---

## Regole anti-spreco di quota (valide per ogni micro-lotto)
1. **1 sessione = 1 micro-lotto indipendente**: chiudi la chat a fine lotto e apri una sessione pulita per il successivo.
2. **Prima strumenti locali (0 quota AI), poi l'agente**: lancia i comandi di verifica indicati nel lotto prima di leggere file grandi.
3. **Test mirati durante il lavoro**: esegui solo il file di test del lotto; lancia la suite completa `QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q tests/` una sola volta a chiusura (o prima della PR).
4. **Passaggio di consegne compatto**: a fine lotto aggiorna solo la tabella *Log di avanzamento V2* in fondo a questo file.
5. **Vincoli `AGENTS.md` (HARD)**: nessun `git commit`, `git merge`, `git push`, `gh pr merge` o comando distruttivo senza conferma esplicita dell'utente.

---

## Scelta del modello per fascia

| Fascia | Quando usarla in V2 | Modello consigliato |
| :--- | :--- | :--- |
| **Leggero / Fast** | Fix puntuali già localizzati, cleanup `ruff`, `[tool.ruff]`, `.gitignore`, smoke test script | **Helium (Low)** *(o **Helium Medium** su >5 file)* |
| **Medio** | Guardie Wayland/Windows su geometria schermi, socket esclusivi, test servizi e dialoghi | **Helium (Medium)** *(o **Helium High**)* |
| **Alto / Reasoning** | Estrazione/test dell'orchestrazione live annidata in `blindcue/main.py` (timings, crossfade, action cue) | **Neon (Medium / High)** o **Carbon (Medium)** |

---

## Micro-Lotti Indipendenti

### [x] Lotto V2-1 — Fix Bug Runtime Verificati (`_selection.py`, `help_dialog.py`) e Ordine Binding `main.py`
- **Rischio coperto**: **ALTO** (crash `NameError` su cambio colore cue + `RuntimeError` su `HelpDialog` + `nonlocal` anticipato).
- **Modello consigliato**: **Helium (Low)**
- **File coinvolti**:
  - `blindcue/ui/main_window/_selection.py` (riga 384)
  - `blindcue/ui/help_dialog.py` (righe 86–96)
  - `blindcue/main.py` (righe 1676, 1700, 1839–1879)
- **Comandi locali preliminari (0 quota AI)**:
  ```bash
  .venv/bin/mypy blindcue/ui/main_window/_selection.py blindcue/ui/help_dialog.py blindcue/main.py --ignore-missing-imports --show-error-codes
  ```
- **Interventi chirurgici**:
  1. **`_selection.py:6-11, 384`**: importare esplicitamente `_sanitize_hex_color` da `ui.main_window._common` (`import *` ignora i simboli con prefisso `_`, causando `NameError` a ogni chiamata di `_set_cue_color`).
  2. **`help_dialog.py:86-96`**: proteggere il singleton `_dialog` con `shiboken6.isValid(_dialog)` (evita `RuntimeError: Internal C++ object already deleted` se il parent viene distrutto) e ricaricare `manual_file()` in `show_help()` quando la lingua UI (`it`/`en`/`pl`) è cambiata.
  3. **`main.py:1839-1879`**: spostare l'inizializzazione di `preview_probe_gen`, `cut_seek_throttle_timer` e `cut_seek_fallback_timer` **prima** di `def _on_preview_seek` (elimina l'errore `mypy` `No binding for nonlocal "preview_probe_gen" found` e il rischio di `UnboundLocalError`).
  4. **`main.py:1676, 1700`**: chiamare `lp.invalidate_warm_cue()` su tutti i `live_players` anche in `_on_blackout_requested()` e `_on_panic_requested()` (allineandoli a `_on_layer_clear_requested()`).
- **Verifica**: aggiungere test di regressione su `_set_cue_color` e `show_help()` (cambio lingua + distruzione parent) in `tests/test_audit_regressions.py` o `tests/test_lotto13_coverage_gaps.py`.

---

### [x] Lotto V2-2 — Sblocco CI (`pr-gatekeeper.yml`), Configurazione `ruff` e Igiene Repo
- **Rischio coperto**: **ALTO** (`pr-gatekeeper.yml` esegue `ruff check` su tutti i 140 file `.py` modificati rispetto a `origin/main` e oggi fallisce con **143 errori**; `229` sull'intero repo).
- **Modello consigliato**: **Helium (Low)** *(event. **Helium Medium** per restringere i `BLE001` residui)*
- **File coinvolti**:
  - `pyproject.toml`, `.gitignore`
  - `blindcue/ui/main_window/_common.py` (131 `F401` da modulo hub di re-export)
  - `tests/test_audit_regressions.py` (26), `tests/test_live_integration.py` (12), `tests/test_audio_memory.py` (7)
  - File applicativi con warning residui: `blindcue/main.py` (24), `blindcue/models/project_manager.py` (11), `blindcue/ui/surface_mapping_dialog.py` (10), `blindcue/ui/main_window/_persistence.py` (10), `blindcue/engine/hardware_profile.py` (9), `blindcue/engine/player_live.py` (5), `blindcue/engine/player_test.py` (5), `blindcue/engine/device_manager.py` (5), `blindcue/engine/sleep_inhibitor.py` (3), `setup.py` (3) e 8 file minori (1–2 warning ciascuno).
- **Comandi locali preliminari (0 quota AI)**:
  ```bash
  mapfile -d '' CHANGED_MAIN < <(git diff -z --name-only --diff-filter=ACMR "origin/main...HEAD" -- '*.py')
  .venv/bin/ruff check "${CHANGED_MAIN[@]}" --statistics
  .venv/bin/ruff check blindcue/ setup/ tools/ tests/ setup.py uninstall.py --statistics
  ```
- **Interventi chirurgici**:
  1. Aggiungere `/.stitch/` a `.gitignore`.
  2. Definire una sezione `[tool.ruff]` esplicita in `pyproject.toml` (fissando `target-version = "py310"` e `per-file-ignores = {"blindcue/ui/main_window/_common.py" = ["F401"]}`) così l'esito di `ruff` è deterministico tra locale e GitHub Actions.
  3. Pulire i 40 fix automatici sicuri (`RUF100`, `I001` inclusi i file `tests/`), i 13 `RUF046`, 7 `G201`, 4 `S110`, `EXE001`, `C408`, `TRY004`, `SIM102/103`, `RUF012`, `RUF059` e restringere o motivare con `# noqa: BLE001` solo i boundary top-level failsafe da palco dove un crash non catturato fermerebbe lo show.
  4. **Obiettivo di uscita**: `.venv/bin/ruff check blindcue/ setup/ tools/ tests/ setup.py uninstall.py` → **0 errori** e `bandit -ll` → **0 issue**.
  5. *(Promemoria PR)*: poiché il branch modifica >15 file / >500 righe rispetto a `main`, ricordarsi di applicare la label `approved-large` sulla PR come richiesto da `.github/workflows/pr-gatekeeper.yml`.

---

### [x] Lotto V2-3 — Hardening Multipiattaforma Wayland Multi-Monitor (`frameGeometry` vs `QScreen`)
- **Rischio coperto**: **MEDIO-ALTO** (falsi positivi di riposizionamento schermo su Wayland a `+1.5s` / `+4.0s` dopo hot-plug HDMI e messaggio X11 incoerente).
- **Modello consigliato**: **Helium (Medium)**
- **File coinvolti**:
  - `blindcue/ui/output_qml/qml_output_window.py` (righe 1693–1720, 1783–1795)
  - `blindcue/ui/output_window.py` (righe 1735–1765, 1829–1845)
  - `blindcue/ui/main_window/_cue_table.py` (righe 290–315)
  - `blindcue/engine/device_manager.py` (righe 604–615)
- **Interventi chirurgici**:
  1. **`ensure_on_target_screen()` (`qml_output_window.py` e `output_window.py`)**: su piattaforma `wayland*` (`QGuiApplication.platformName().lower().startswith("wayland")`), verificare `self.screen() == target` prima di `target.geometry().contains(self.frameGeometry().center())`, poiché su Wayland `xdg_toplevel` riporta coordinate locali `(0, 0, w, h)` anche quando la finestra è correttamente fullscreen sul secondo monitor (`x > 0`).
  2. **`_ensure_director_visible()` (`_cue_table.py:290-315`)**: su Wayland, determinare `on_screen` tramite `self.screen() in app.screens()` e `covered` confrontando `out.screen() == self.screen()` (invece della sola intersezione `frameGeometry()` a `(0, 0)`), mantenendo invariata la logica basata su coordinate globali per Windows 10/11 e macOS.
  3. **`_show_fullscreen_on()` (`qml_output_window.py` e `output_window.py`)**: su Wayland evitare il `self.show()` intermedio non-fullscreen (necessario solo per il bug di posizionamento Windows 11), andando direttamente con `setScreen(screen)` + `showFullScreen()` per evitare 1 frame sul monitor di regia.
  4. **`device_manager.py:609`**: rimuovere il suggerimento `"usa X11"` da `span_warning()` (X11 è bloccato in `main.py:75-83`), lasciando l'indicazione corretta alla modalità **due uscite indipendenti (`dual`)**.
- **Verifica**: test unitari in `tests/test_display_changes.py` e `tests/test_output_backend_parity.py` simulando `platformName() == "wayland"` con secondo schermo a `QRect(1920, 0, 1920, 1080)` e `frameGeometry()` locale `QRect(0, 0, 1920, 1080)`.

---

### [x] Lotto V2-4 — Hardening Socket Windows 10/11 e Copertura `blindcue/services/` (66.9% → >85%)
- **Rischio coperto**: **MEDIO** (su Windows `SO_REUSEADDR` consente bind duplicati/hijacking sulla porta TCP 8080 del Web Remote e fa fallire il rilevamento porta occupata; UDP OSC senza `DontShareAddress`; rami di fallback non coperti in `services/`).
- **Modello consigliato**: **Helium (Medium)**
- **File coinvolti**:
  - `blindcue/services/web_server.py` (riga 2557, `_ThreadingHttpServer`)
  - `blindcue/services/osc_server.py` (riga 114, `OscServer.start`)
  - `blindcue/services/remote_manager.py`
  - `blindcue/services/single_instance.py`
- **Interventi chirurgici**:
  1. **`web_server.py` (`_ThreadingHttpServer`)**: impostare `allow_reuse_address = os.name != "nt"` e, su Windows (`os.name == "nt"`), applicare `socket.SO_EXCLUSIVEADDRUSE` in `server_bind()` prima di `super().server_bind()`, così una porta già occupata restituisce sempre `OSError` (`start() -> False`) e nessun altro processo locale può agganciarsi alla porta del Web Remote.
  2. **`osc_server.py:114`**: passare `QUdpSocket.BindFlag.DontShareAddress` a `self._socket.bind(QHostAddress.SpecialAddress.AnyIPv4, self._port, QUdpSocket.BindFlag.DontShareAddress)`.
  3. **Copertura `services/`**: aggiungere un file `tests/test_services_coverage.py` che copra i rami mancanti di `RemoteManager` (toggle `set_web_enabled`/`set_osc_enabled`, eccezione nello `state_provider`, fallback `native_qr_generate` quando l'SVG fallisce, URL con/senza PIN e monitor), `SingleInstance` (ramo lock file non scrivibile che non blocca lo show, `bring_to_front` con dialogo modale attivo) e `OscServer.send_feedback()`.

---

### [x] Lotto V2-5 — Copertura Orchestrazione Live di `blindcue/main.py` (9.3% → Testabile Headless)
- **Rischio coperto**: **MEDIO** (~1.800 righe di regia live in `blindcue/main.py` mai eseguite da `pytest` perché chiuse dentro `def main()`).
- **Modello consigliato**: **Neon (Medium / High)** *(o **Carbon Medium**)*
- **File coinvolti**:
  - `blindcue/main.py` (righe 550–1770)
  - Nuovo test `tests/test_main_live_wiring.py`
- **Interventi chirurgici (senza riscrivere l'architettura)**:
  1. Estrarre il cablaggio live (attualmente annidato in `main()`) in una funzione/builder a livello modulo (es. `wire_live_controller(...)`) che riceve `main_win`, `output_win`, `output_win_b`, `live_players`, `test_player`, `device_mgr`, `remote_mgr`, `countdown_ctrl`, `countdown_sfx`, `scheduler` senza lanciare `app.exec()`, `SingleInstance` o `SleepInhibitor`.
  2. Scrivere test headless mirati in `tests/test_main_live_wiring.py` (con fake `LivePlayer` leggeri + `OutputWindow` offscreen) per verificare i flussi oggi a copertura 0%:
     - `cue_fired` con e senza `pre_delay` → `post_delay` → `_finalize_cue_exit` + `AUTO_FOLLOW` (incluso `preserve_for_crossfade`);
     - `ACTION_STOP` (`STOP_SILENCE` durante `PRE` e `STOP_CANCEL_START`), `ACTION_RELEASE` su gruppo `LOOP`, `ACTION_LEVEL` e `ACTION_OPACITY`;
     - `_set_global_paused(True/False)` con immagini temporizzate + cue in `PRE`/`POST`;
     - `_on_output_mode_changed` (`dual` → `single` ferma e pulisce i layer 4–6 dell'Uscita B);
     - `_on_live_error` (recovery failsafe sul singolo layer senza fermare gli altri) e `_perform_shutdown` idempotente.

---

### [x] Lotto V2-6 — Smoke Test Reale Binario Frozen Windows / macOS *(codice/CI)*
- **Rischio coperto**: **BASSO-MEDIO** (`windows-installer.yml` testa il `.venv` di build invece di `dist\BlindCue\BlindCue.exe`; installer macOS/Windows non istanziano `QmlOutputWindow()` nello step di verifica; soak visivo Wayland).
- **Modello consigliato**: **Helium (Low)** per flag `--smoke-test` e script; **0 quota AI** per il collaudo manuale su palco.
- **File coinvolti**:
  - `blindcue/main.py` (`_parse_args` + uscita rapida `--smoke-test`)
  - `.github/workflows/windows-installer.yml` (righe 71–86)
  - `setup/macos/install.command` (righe 345–365), `setup/windows/install.bat` (righe 243–253)
- **Interventi chirurgici**:
  1. Aggiungere un argomento CLI `--smoke-test` in `blindcue/main.py` che inizializza `QApplication`, `QmlOutputWindow()` (`OutputScene.qml` + RHI/software) e `MainWindow`, li chiude pulitamente con `force_close()` e termina con `exit 0` senza acquisire `SingleInstance` né entrare in `app.exec()`.
  2. In `.github/workflows/windows-installer.yml`, eseguire direttamente `dist\BlindCue\BlindCue.exe --smoke-test` tramite `Start-Process -Wait -PassThru` (essendo binario GUI `console=False`, evita falsi OK di `&` in PowerShell), con `QT_QPA_PLATFORM=offscreen` e `QSG_RHI_BACKEND=software`, validando il vero eseguibile PyInstaller frozen senza Python esterno.
  3. Allineare lo step `[5/6]` di `setup/macos/install.command` e `setup/windows/install.bat` a `setup/linux/install.sh`, istanziando e chiudendo `QmlOutputWindow()` sotto `QT_QPA_PLATFORM=offscreen`.

### [ ] Collaudo Manuale Operatore su Palco Wayland *(0 quota AI — da eseguire post-merge / pre-palco)*
- Collegare un secondo monitor/proiettore HDMI su **Wayland reale**;
- Eseguire 30 min di soak con `tools/stress_monitor.py` + `tools/auto_go_driver.py` e gli scenari di `docs/LIVE_TEST_PLAYBOOK.md` (hot-plug HDMI, hot-plug scheda audio USB, doppio `Esc` PANIC, `HoldButton` + `Alt+Tab`, cambio lingua IT/EN/PL + `F1`);
- Su Windows reale, verificare il ciclo spegni/riaccendi Web Remote (`set_web_enabled`) con client collegato (`SO_EXCLUSIVEADDRUSE`).

---

## Log di avanzamento V2

| Data | Lotto | Stato | Modifiche / Bug risolti | Verifica Test / Lint |
| :--- | :--- | :--- | :--- | :--- |
| 2026-12-26 | Lotto V2-1 | Completato | Fix import `_sanitize_hex_color` in `_selection.py`; guardia `shiboken6.isValid` + reload lingua in `help_dialog.py`; riordino `preview_probe_gen` e timer seek prima di `_on_preview_seek` in `main.py`; `invalidate_warm_cue()` in blackout/panic (`main.py`); 2 test regressione in `test_audit_regressions.py`. | `pytest -k v2_1`: 2/2 OK; `bandit -ll`: 0 issue; `ruff`: 0 nuovi warning (2 `BLE001` preesistenti in `_selection.py` demandati a V2-2) |
| 2026-12-26 | Lotto V2-2 | Completato | Aggiunto `/.stitch/` in `.gitignore`; configurato `[tool.ruff]` in `pyproject.toml` (`target-version = "py310"`, `per-file-ignores` `F401` su `_common.py`); applicati fix automatici `ruff` (102 + 7 `F841`), puliti warning `G201`/`S110`/`RUF046`/`RUF012`/`RUF059`/`SIM102`/`SIM103`/`C408`/`EXE001`/`TRY401`, preservato `ValueError` in `project_manager.py:441` (`# noqa: TRY004`); annotati boundary failsafe `BLE001`; silenziati 8 falsi positivi `bandit -ll` (`B310`/`B108`) in 4 file `tests/`. | `ruff` full & `CHANGED_MAIN`: 0 errori; `bandit -ll` full & `CHANGED_MAIN`: 0 issue; `pytest`: 607 passed, 1 skipped + 2/2 fixati dopo ripristino `ValueError` |
| 2026-12-26 | Lotto V2-3 | Completato | Guardie Wayland in `ensure_on_target_screen()` e `_show_fullscreen_on()` (`qml_output_window.py`, `output_window.py`); controllo `QScreen` in `_ensure_director_visible()` (`_cue_table.py`); rimosso suggerimento `"usa X11"` in `span_warning()` (`device_manager.py`) e allineate traduzioni `en.py`/`pl.py`; test Wayland in `test_display_changes.py` e `test_output_backend_parity.py`. | `pytest` (3 file): 33/33 OK; `ruff`: 0 errori; `bandit -ll`: 0 issue |
| 2026-12-26 | Lotto V2-4 | Completato | `allow_reuse_address = os.name != "nt"` e `socket.SO_EXCLUSIVEADDRUSE` in `_ThreadingHttpServer.server_bind()` (`web_server.py`); `QUdpSocket.BindFlag.DontShareAddress` in `OscServer.start()` (`osc_server.py`); nuovo `tests/test_services_coverage.py` (10 test su socket esclusivi, `send_feedback`, toggle/cache/URL/QR fallback `RemoteManager`, lock non scrivibile e `bring_to_front` modale `SingleInstance`). | `pytest` full: 623 passed, 1 skipped (397.72s); `ruff`: 0 errori; `bandit -ll`: 0 issue *(nota: `pytest-cov`/`coverage` non installati nel `.venv`, quindi copertura % non rimisurata)* |
| 2026-12-26 | Lotto V2-5 | Completato | Estratto `wire_live_controller(...)` a livello modulo in `blindcue/main.py` (con helper `_ALL_RUNTIME_LAYERS` / `_local_layer` e guardie su parametri opzionali); fix di hardening in `_on_output_mode_changed` (cancellazione finestre `PRE`/`POST` e badge residui sui layer 4–6 + pulizia `paused_layers_by_global`/`fading_layers`), `_on_live_error` (pulizia completa `POST`/`fading_layers`/`paused_layers_by_global`/`live_image_envelopes` sul singolo layer) e guardie `.get()` in `ACTION_RELEASE`/`ACTION_LEVEL`; nuovo `tests/test_main_live_wiring.py` (9 test headless su `cue_fired` + `pre_delay`/`post_delay`/`AUTO_FOLLOW`/`preserve_for_crossfade`, `ACTION_STOP` `STOP_SILENCE`+`STOP_CANCEL_START`, `ACTION_RELEASE` su `GroupMode.LOOP`, `ACTION_LEVEL`/`ACTION_OPACITY`, `_set_global_paused`, `_on_output_mode_changed` `dual`→`single`, `_on_live_error`, `_perform_shutdown` idempotente). | `pytest` mirati: 9/9 OK (9.89s); `pytest` full: 632 passed, 1 skipped (435.29s); `ruff`: 0 errori; `bandit -ll`: 0 issue |
| 2026-12-26 | Lotto V2-6 | Completato (codice/CI) | Aggiunto flag `--smoke-test` in `blindcue/main.py` (istanza e chiude `QmlOutputWindow` + `MainWindow(smoke_out)` senza `SingleInstance`/`app.exec()`); aggiornato `.github/workflows/windows-installer.yml` per eseguire direttamente `dist\BlindCue\BlindCue.exe --smoke-test`; allineati gli step smoke test di `setup/macos/install.command` e `setup/windows/install.bat` a istanziare e chiudere `QmlOutputWindow()`. Resta solo il collaudo manuale su palco Wayland (0 quota AI). | `--smoke-test` offscreen/software: exit 0; `ruff check blindcue/main.py`: 0 errori; `bandit -ll blindcue/main.py`: 0 issue; `bash -n setup/macos/install.command`: OK |
| 2026-12-26 | Verifica incrociata V1↔V2 & Chiusura Pre-Merge | Completato *(collaudo manuale aperto)* | Fix CI Windows (`Start-Process -Wait -PassThru` per binario GUI `console=False` in `.github/workflows/windows-installer.yml`); mitigazione riavvio Web Remote Windows con `SO_EXCLUSIVEADDRUSE` (`close_active_requests()` sui socket client in `_ThreadingHttpServer` + breve retry su `stop()->start()` in `web_server.py` + 2 test in `test_services_coverage.py`); puliti errori `mypy` segnalati (`live_status_panel.py`, `cue.py`, `cue_table.py`, `web_server.py`); rimisurata copertura reale via `sys.settrace` (`services/`: **90.7%**, `main.py`: **43.2%**); aggiornati `docs/ARCHITECTURE.md`, `README.md`, chiuso `docs/LINT_CLEANUP_TODO.md` e separato il collaudo manuale su palco Wayland come voce aperta `[ ]`. | `pytest` full: 634 passed, 1 skipped (424.28s); `test_show_engine_pure.py`: 21 passed; `ruff` full: 0 errori; `bandit -ll`: 0 issue |
