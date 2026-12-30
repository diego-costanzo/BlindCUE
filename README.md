<p align="center">
  <img src="blindcue/assets/BlindCue-logo.jpeg" alt="BlindCUE logo — open-source audio/video cue player for live shows" width="220">
</p>

<h1 align="center">BlindCUE — Open-Source Audio/Video Cue Player for Live Shows</h1>

<p align="center">
  <b>Free, open-source QLab alternative for Linux (Wayland), Windows 10/11 &amp; macOS.</b><br>
  GPU audio/video cue player for theatre, dance, concerts &amp; live events: separate director console, dual independent projectors (6 layers),<br>
  separate audio/opacity fades, stage countdown, keystone mapping &amp; LAN remote (Web + OSC). 100% offline, MIT licensed.<br>
  <a href="https://diego-costanzo.github.io/BlindCUE/">Project Website (EN/IT/PL)</a> ·
  <a href="https://github.com/diego-costanzo/BlindCUE/releases">Releases &amp; Windows Installer</a> ·
  <a href="docs/MANUAL.md">User Manual</a> ·
  <a href="CONTRIBUTING.md">Contribute / Fork</a>
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+"></a>
  <a href="https://wiki.qt.io/Qt_for_Python"><img src="https://img.shields.io/badge/PySide6-Qt%206-41CD52?logo=qt&logoColor=white" alt="PySide6 Qt6"></a>
  <img src="https://img.shields.io/badge/Linux-Wayland%20only-FCC624?logo=linux&logoColor=black" alt="Linux Wayland only">
  <img src="https://img.shields.io/badge/macOS-Apple%20Silicon%20%7C%20Intel-000000?logo=apple&logoColor=white" alt="macOS">
  <img src="https://img.shields.io/badge/Windows-10%20%7C%2011-0078D6?logo=windows&logoColor=white" alt="Windows">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-yellow.svg" alt="MIT License"></a>
</p>

---

## What is BlindCUE

**BlindCUE** is a free, open-source **cue player** for live shows — theatre,
dance, concerts, contests and performances. You build a cue list of **audio,
video and image** cues, then fire them on stage with fail-safe, panic-ready
controls.

The core idea: **the audience must never see a desktop, a system window or a
technical manoeuvre.** BlindCUE keeps two worlds physically separate:

| Environment | Where | What it shows |
|---|---|---|
| **Director** | Operator's primary monitor | Cue list, inspector, preview, waveform |
| **Stage output** | Projector / stage display (a second screen; a third for dual output) | Only the live video layers, full screen |

## Why BlindCUE — a QLab alternative for Linux and Windows

The reference tool for live cueing, [QLab](https://qlab.app), is macOS-only and
commercial. BlindCUE is the open-source alternative for the machines QLab does
not cover:

- **Linux first**: native Wayland only (X11 is not supported), PipeWire/PulseAudio, VA-API hardware video decoding.
- **Also Windows and macOS**: the same codebase runs on Windows 10/11 and on macOS (Apple Silicon and Intel).
- **Lightweight**: no embedded web runtime, no database, no external service. Python + Qt + FFmpeg.
- **Open source only**: no proprietary dependency, no paid API, no account, no cloud.

> **Trademark notice.** QLab is a trademark of Figure 53, LLC. BlindCUE is an
> independent open-source project and is **not affiliated with, endorsed by or
> sponsored by** Figure 53, LLC. The name is used only to describe compatibility
> and as an alternative; BlindCUE does not use the QLab logo or code.

## Project status

**Ready to use, still evolving.** The current version is `0.3.x`: the features
below are implemented and tested, but the project is young.

**How it is built.** BlindCUE is developed by Diego Costanzo with AI pair
programming and verified on real hardware. It is not a commercial product with
guaranteed support: it is an open-source project born from a real show.

**How tested.** Every release passes over 840 automated `pytest` tests on Linux
plus real-hardware dual-monitor stress tests (TV + projector, 6 simultaneous 4K/FHD
video layers, dual-deck loop crossfades, quad keystone, GPU masks, remote OSC and
continuous sessions over 35 minutes).

**Not verified yet.** Deep testing has been on Linux (Wayland). Not yet
covered: codecs beyond H.264 (HEVC, VP9, ProRes), 10-bit HDR video, 5.1/7.1 audio
on an external system, projector edge blending, and deep real-hardware verification
on Windows and macOS. Before a real show, run a full dress rehearsal with your own
computer, projector and files — that applies to any live software.

## Highlights

- Separate **director console** and **stage output**; three projection layers, six with two independent projectors, powered by a **Qt Quick / RHI GPU output backend** (with `BLINDCUE_OUTPUT_BACKEND=raster` fallback).
- **Cue list** for video, audio, images, **text overlays** and groups (scenes) with pre/post-delay, fades and auto-follow.
- **Live Timer & Countdown (`⏱ Timer`)**: system clock, countdown and stopwatch overlays with 5 styles, 9-zone placement, 10-second climax, optional synthesized SFX, optional start actions (fade-clear active layers + launch start cue) and automatic trigger at zero.
- Groups in five modes: **simultaneous, sequential, step, random, loop**.
- **Sections** (A/B/C…) with N-time loops or infinite vamp, jump and skip.
- **Envelopes** for volume and opacity with keyframes and log/S-curve fades.
- **Separate room master and headphone PFL audio routing**, EBU R128 loudness, non-destructive normalisation, **live stereo green/orange/red VU-meter** in Pre-Viz (even while muted), and **exact waveform/playhead sync** for precise IN/OUT cuts.
- **Media optimisation**: automatic scaled decoding of high-resolution photos in memory (no lag on first GO) plus an optional non-destructive **Optimise Show Media (Full HD / 2K)** tool that saves lightweight copies in `<show>_media/optimized/` without touching originals (1-click restore).
- **Projection mapping**: automatic projector detection, span, dual independent outputs, surfaces, masks, keystone.
- **LAN remote**: mobile-first web remote (QR + PIN), director monitor, native OSC server.
- **Accessibility & languages**: UI and built-in manual (`F1`) in **English, Italian and Polish**, selectable themes, optional **operator earcons** (subtle audio cues on GO/STOP/PAUSE).
- **Failsafes**: atomic saves, autosave + crash recovery (including surfaces), OS sleep/screensaver inhibition, global pause, **Fade All (`Shift+Esc`)**, **forced GO (`Ctrl+Space`)**, panic, 40-step undo/redo, dedicated CPU budget.

## Install

**Windows 10 / 11 (easiest):** download the standalone installer (`BlindCue-Setup-*.exe`, FFmpeg bundled) from [GitHub Releases](https://github.com/diego-costanzo/BlindCUE/releases).

**Linux (Wayland) & macOS (or Windows from source):** one command on all three systems:

```bash
git clone https://github.com/diego-costanzo/BlindCUE.git
cd BlindCUE
python3 setup.py            # opens the installer window
```

Installs per-user, no `sudo`, no UAC. On Linux the application is
**Wayland-native only** (X11 is not supported). The installed copy is
self-contained: after setup you can delete the cloned folder; a standalone
uninstaller is left next to the application.

See the Italian guide below for details (requirements, per-system commands,
uninstall).

## Quick start

1. Connect the projector and set the OS to **"Extend display"** (never "Duplicate").
2. Launch BlindCUE: the director window goes on the primary monitor, the output on the second screen.
3. Drop audio/video/image files into the **Drop Zone**, or build cues from the cue list.
4. Tune **pre-delay, fade, volume, layer and surface** in the inspector.
5. Press **`F5`** to enter **LIVE mode**.
6. **`SPACE`** for GO (`Ctrl+Space` forced GO). **`Shift+Esc`** for Fade All (1s). **`Ctrl+B`** for blackout. **`ESC ×2`** (double tap within 0.6s) for Panic (or instant click on the PANIC button). Press **`F1`** anytime for the built-in user manual.

---

## Italiano

La guida completa (installazione, scorciatoie, struttura, test, licenza) è in
italiano qui sotto.

---

## Indice

- [Cos'è BlindCue](#cosè-blindcue)
- [Perché esiste](#perché-esiste)
- [Stato del progetto](#stato-del-progetto)
- [Caratteristiche](#caratteristiche)
- [Screenshot](#screenshot)
- [Requisiti](#requisiti)
- [Installazione](#installazione)
- [Avvio rapido](#avvio-rapido)
- [Esempi rapidi d'uso](#esempi-rapidi-duso)
- [Scorciatoie essenziali](#scorciatoie-essenziali)
- [Struttura del progetto](#struttura-del-progetto)
- [Test](#test)
- [Documentazione](#documentazione)
- [Contribuire](#contribuire)
- [Licenza](#licenza)

---

## Cos'è BlindCue

BlindCue è un **cue player** per teatro, danza, concerti, contest e performance dal vivo. Permette di costruire una scaletta di cue audio, video e immagini, e di eseguirla in scena con comandi a prova di errore.

Il principio è semplice: **il pubblico non deve mai vedere il desktop, una finestra di sistema o una manovra tecnica**. Per questo BlindCue separa fisicamente due ambienti:

| Ambiente | Dove | Cosa mostra |
|---|---|---|
| **Regia** | Monitor primario dell'operatore | Scaletta, ispettore, anteprima, forma d'onda |
| **Uscita** | Proiettore / display di scena (secondo monitor; un terzo monitor per la doppia uscita) | Solo i layer video in onda, a tutto schermo |

---

## Perché esiste

**BlindCue nasce nativo per Linux.** Su Linux mancano strumenti live show validi, leggeri e davvero pensati per il palco: le alternative sono o pesanti, o pensate per altri sistemi operativi, o legate a servizi cloud e licenze.

BlindCue vuole essere l'alternativa che mancava:

- **Linux prima di tutto**: Wayland nativo, PipeWire/PulseAudio, VA-API per la decodifica video hardware. X11 non è supportato.
- **Leggero**: nessun runtime web dentro l'app, nessun database, nessun servizio esterno. Python + Qt + FFmpeg.
- **Solo open source**: nessuna dipendenza proprietaria, nessuna API a pagamento, nessun account.
- **Usabile anche altrove**: la stessa base gira su **macOS** (Apple Silicon e Intel) e **Windows 10/11**, perché lo spettacolo non sempre si fa sul computer giusto.

---

## Stato del progetto

**Pronto per l'uso, in evoluzione.** La versione attuale è la `0.3.x`: le funzioni
descritte qui sotto sono implementate e collaudate, ma il progetto è giovane e
continua a cambiare.

**Come è fatto.** BlindCue è sviluppato da Diego Costanzo con l'assistenza di
strumenti di intelligenza artificiale (pair programming), poi verificato a mano
su hardware reale. Non è un prodotto commerciale con supporto garantito: è un
progetto open source che nasce dal bisogno concreto di uno spettacolo dal vivo.

**Quanto è testato.** Ogni rilascio passa oltre 840 verifiche automatiche su
Linux:

| Verifica | Casi | Copre |
|---|---|---|
| `pytest tests/` | 849 | Macchina a stati, sezioni, envelope, persistenza, robustezza, integrazione, regressioni live, sicurezza, fuzzing, parità backend, collisioni multi-modulo, oracoli numerici/WYSIWYG, mutation guards, invarianti stateful, corpus media ostili |
| suite funzionale | 49 | Rendering pixel-level, media reali, logica, gruppi, persistenza, doppia uscita |
| sezioni live | 11 | Sezioni, skip, vamp, salti su playback audio e video reale |
| gruppi live | 6 | STEP, SEQUENCE, SIMULTANEOUS, LOOP, RANDOM su media veri |
| integrazione | 12 | Gruppi annidati/vuoti, PANIC/BLACKOUT in scena, 300 GO, 100 salti |
| fuzz dei mixin | 5 | 400-600 operazioni UI casuali con invarianti e controllo risorse |

**Cosa non è stato ancora verificato.** Windows e macOS sono supportati
dall'installer ma il collaudo approfondito è stato fatto su Linux (Wayland).
X11 non è supportato. Non sono stati ancora collaudati a fondo: codec oltre H.264
(HEVC, VP9, ProRes), video 10 bit HDR, audio multicanale 5.1/7.1 su impianto
esterno ed edge blending tra due proiettori sovrapposti.

**Consiglio pratico.** Prima di uno spettacolo vero, fai una prova generale con
il tuo computer, il tuo proiettore e i tuoi file. Vale per qualunque software
live, non solo per questo: è l'unico test che nessuna suite automatica può
sostituire.

---

## Caratteristiche

### Tre layer di proiezione + layer di sicurezza

- **Layer 1** sfondo, **Layer 2** principale, **Layer 3** overlay: indipendenti e sovrapponibili in tempo reale.
- Ogni layer gestisce **video e immagine in modo indipendente**, con **deck A/B** per il cambio di media senza buco nero.
- **Layer 0 (Tappo)**: quando non c'è nulla in onda, il proiettore mostra un reticolo di calibrazione ottica oppure un'immagine di blackout personalizzata.

### Cue e scaletta

- Media **video**, **audio**, **immagini** e **gruppi** (scene).
- Tempi separati: **Pre-Delay**, durata media, **Post-Delay**, hold per le immagini.
- Modalità di avanzamento: **manuale**, **auto-follow**, **simultanea**.
- Gruppi con cinque modalità: **simultaneo**, **sequenziale**, **passo-passo**, **random**, **loop**.
- **Studio Timeline** multi-traccia per comporre visivamente le scene su 3 layer.
- **Cue di testo potenziate** (Layer 3 trasparente): font di sistema, pulsanti `−`/`+` per i pixel, colore/opacità fascia, contorno (outline), preset rapidi, posizionamento libero con drag su anteprima `16:9`, **tab contestuale `📝 Testo` nell'Inspector** per modifiche in tempo reale ed effetti di movimento (**slide / zoom** in ingresso e uscita senza rigenerare PNG in Live).
- **Timer & Conto alla Rovescia Live (`⏱ Timer`)**: overlay trasparente in RAM su Uscita A o Uscita B (es. schermo di servizio sul palco), **3 modalità** (**Orologio di sistema** es. `00:00:00` Capodanno o qualsiasi orario target con comparsa automatica a `N` secondi prima, **Conto alla rovescia** per conferenze/quiz con Pausa e `+30 s`, **Cronometro** `00:00 →`), **5 stili grafici** (*Moderno*, *Broadcast/LED*, *Anello*, *Analogico*, *Barra Palco*), **posizionamento 9 zone** + **titolo opzionale** trascinabile liberamente su anteprima `16:9`, **Climax ultimi 10 secondi** (passaggio fluido ai soli numeri grandi al centro senza cerchio/riquadro, pulsazione ritmica, crescendo progressivo ed esplosione allo ZERO), **effetti audio opzionali** (3 suoni ultimi 10 s + 3 suoni allo ZERO sintetizzati localmente), **azioni facoltative all'avvio** (svuotamento in fade out di tutti i layer attivi e/o lancio automatico di una Cue/Gruppo alla partenza del timer), **evento automatico allo ZERO** (lancia subito qualsiasi Cue/Gruppo della scaletta o esegue `GO` + messaggio opzionale), pulsante **Prova rapida 15 s** e stop immediato con PANIC/Blackout.
- **Timeline - Tagli e Automazioni** per singola cue con indicatori `IN` / `OUT` / `Dur` sempre visibili, traccia lineare virtuale anche per i **video senza audio**, limiti `IN`/`OUT` vincolati alla durata reale del media, **forma d'onda allineata al millisecondo con la riproduzione** e **testina fluida a ~50 Hz** per tagli precisi, oltre all'anteprima istantanea del fotogramma esatto mentre trascini o modifichi sia `IN` sia `OUT`.
- **Anteprima Pre-Viz affidabile**: per i file audio mostra un **VU-meter stereo L/R dinamico verde/arancio/rosso** che si muove in tempo reale anche a sala mutata (con azzeramento immediato su pausa/stop); se un video inizia sul nero (es. fade-in già nel file), mostra in sola lettura e in background il primo fotogramma utile con badge `ANTEPRIMA · +Xs (IN nero)`, senza modificare il punto `IN` né il Live Mirror; segnala in modo esplicito file mancanti o illeggibili.
- **Sezioni virtuali** (A/B/C…) con loop N volte o vamp infinito, salto e skip.
- **Loop Audio & Video** con **Dissolvenza loop** opzionale (`0.0–10.0 s`): vera dissolvenza incrociata su doppio deck A/B — legge **Equal-Power** (`cos/sin`, potenza costante senza calo di `-3 dB`) per l'audio e **S-curve** (`z=2` sopra `z=1`, zero flash al nero) per il video.
- **Envelope** di volume e opacità a keyframe, con curve di fade logaritmiche, S-curve o lineari.

### Audio

- Routing separato **Master Sala** e **monitor PFL** in cuffia su dispositivi distinti.
- Analisi **EBU R128** (LUFS integrato e True Peak) per pareggiare il volume tra le tracce.
- Normalizzazione **non distruttiva** e ottimizzazione dinamica con limitazione di picco.
- **Modalità Jam / Contest**: auto-gain su tutte le cue per file non calibrati.

### Video mapping

- **Rilevamento automatico dei proiettori**: BlindCue usa solo gli schermi esterni al monitor di regia. Un proiettore → uscita A; due proiettori → uscita A e B, con scelta esplicita di quale proiettore alimenta ciascuna uscita nel pannello dei layer. Nessun proiettore → uscita in finestra sul monitor di regia, per le prove.
- **Audio multi-scheda**: BlindCue elenca le uscite audio del sistema operativo. Con una sola uscita stereo il monitor cuffia (PFL) viene disattivato; collegando una seconda scheda audio il routing di regia si riattiva.
- **Tre modalità di uscita esplicite**: singolo proiettore, **superficie unica (span)** con due proiettori uniti in un'unica tela continua, oppure **due uscite indipendenti** con tre layer per ciascun proiettore. La modalità è salvata nel progetto e ricordata al riavvio.
- **Assegnazione per uscita**: ogni cue sceglie il proiettore (A o B) e il proprio layer; i conflitti sono calcolati separatamente per le due uscite.
- **Superfici virtuali multiple** con due modalità: rettangolo (split screen, PiP, multi-proiettore) e **quad keystone a 4 punti**.
- **Maschere** rettangolari, ellittiche, forate o da PNG, con feather dei bordi.
- **Soft edge blend** per la sovrapposizione tra proiettori adiacenti.
- **Guide di calibrazione** proiettabili sul palco (reticolo + contorni superfici).

### Controllo remoto

- **Web Remote** mobile-first su LAN: pulsante GO grande, accesso via **QR code**, protezione **PIN** a 6 cifre.
- **Monitor Regista** in sola lettura, per direzione artistica e scena.
- **Server OSC** UDP nativo con comandi `/go`, `/panic`, `/blackout`, `/pause`, `/cue/<id>/go`, `/volume`.
- Tutto **opt-in**: i servizi di rete sono spenti finché non li attivi.

### Resilienza

- Salvataggio **atomico** su file JSON aperto (`.blindcue`).
- **Archivio portatile** opzionale: al salvataggio puoi copiare i media dentro la cartella dello show e lo spettacolo si apre su qualunque computer. I file originali non vengono mai spostati né modificati.
- **Ottimizzazione media leggera e non distruttiva**: le foto ad alta risoluzione vengono ridimensionate automaticamente in memoria al caricamento (niente lag sul primo `GO` e molta meno RAM usata). In più, da **File → `⚡ Ottimizza Media dello Show (Full HD / 2K)…`** puoi creare copie leggere in `<progetto>_media/optimized/` dei soli video 4K e immagini fuori scala, lasciando intatti i file originali e ripristinandoli con un clic quando vuoi.
- **Autosave** ogni 30 secondi e **Crash Recovery** al riavvio (incluse le superfici di proiezione).
- **Inibizione sospensione/screensaver** integrata a livello di sistema operativo (`systemd-inhibit` su Linux) finché BlindCue è aperto.
- **Pausa globale** senza drift e **Panic** a 0 ms (doppia pressione `ESC ×2` anti-errore da tastiera, click istantaneo sul pulsante).
- **Undo/Redo** fino a 40 passaggi.
- **Budget CPU** dedicato: il lavoro in background non satura mai tutti i core.

---

## Screenshot

<p align="center">
  <img src="docs/screenshots/director-console.jpg" alt="Console di regia di BlindCUE con scaletta, ispettore e anteprima" width="880"><br>
  <em>Modalità Progetto: scaletta cue, anteprima Pre-Viz, forma d'onda e ispettore</em>
</p>

<p align="center">
  <img src="docs/screenshots/live-dual-mode.jpg" alt="Modalità LIVE di BlindCUE con due proiettori indipendenti A e B affiancati" width="880"><br>
  <em>Modalità LIVE (F5) con due proiettori indipendenti: Proiettore A e Proiettore B affiancati, blocco sicurezza layer e trasporto GO</em>
</p>

---

## Requisiti

| Componente | Minimo | Note |
|---|---|---|
| **Python** | 3.10 | 3.12+ consigliato |
| **FFmpeg** | qualsiasi build recente | Necessario per waveform, loudness e normalizzazione |
| **RAM** | 4 GB (profilo Eco) | 8 GB+ consigliati per video multipli |
| **GPU** | Qualsiasi con driver aggiornati | VA-API su Linux, VideoToolbox su macOS, D3D11VA su Windows |
| **Display** | 2 schermi consigliati | Il secondo schermo è l'uscita di scena; la doppia uscita indipendente ne richiede un terzo |

L'installer verifica automaticamente Python, RAM, spazio disco, rete, server audio (PipeWire/PulseAudio/ALSA), display (Wayland obbligatorio) e accelerazione GPU.

---

## Installazione

Un solo comando, uguale su tutti e tre i sistemi: `setup.py` riconosce il sistema operativo e delega l'installazione alla cartella giusta (`setup/linux`, `setup/macos`, `setup/windows`).

```bash
git clone https://github.com/diego-costanzo/BlindCUE.git
cd BlindCUE
python3 setup.py            # apre la finestra di installazione
```

La finestra (tema scuro BlindCUE, senza terminale) spiega cosa verrà fatto, mostra l'avanzamento e i controlli in tempo reale, e alla fine offre **Avvia BlindCue**. L'installazione è **per il solo utente e senza password**: nessun `sudo`, nessun UAC.

| Sistema | Dove viene installato | Come si avvia |
|---|---|---|
| **Linux** | `~/.local/share/blindcue` | comando `blindcue`, icona nel menu applicazioni e sul Desktop |
| **macOS** | `~/Applications/BlindCue.app` | icona nel Launchpad / Finder |
| **Windows** | `%LOCALAPPDATA%\Programs\BlindCue` | icona sul Desktop e nel menu Start |

Il programma viene **copiato** nella sua cartella definitiva: la cartella del repository scaricato può anche essere cancellata. I tuoi progetti restano dove li hai salvati e l'autosave vive in `~/.config/blindcue`, quindi un aggiornamento non li tocca.

L'installazione lascia accanto al programma un **disinstallatore autonomo**, che non dipende più dal repository: `blindcue-uninstall` e la voce **Rimuovi BlindCue** su Linux, `BlindCue Uninstall.command` su macOS, `BlindCue-uninstall.bat` e **Uninstall BlindCue** nel menu Start su Windows.

### Opzioni da terminale

```bash
python3 setup.py --terminal    # installazione testuale, senza finestra
python3 setup.py --check       # solo diagnostica, non installa nulla
python3 setup.py --yes         # installazione non interattiva
python3 setup.py --run         # avvia BlindCue se già installato
python3 setup.py --uninstall   # rimuove l'installazione dell'utente
```

### Disinstallazione

```bash
python3 uninstall.py           # finestra di conferma, rimuove programma e collegamenti
python3 uninstall.py --purge   # rimuove anche impostazioni e autosave
```

Puoi anche usare il disinstallatore creato dall'installer, senza il repository:
`blindcue-uninstall` o **Rimuovi BlindCue** nel menu applicazioni (Linux),
`BlindCue Uninstall.command` (macOS), **Uninstall BlindCue** nel menu Start (Windows).

La disinstallazione elimina programma, collegamenti di avvio e icona nel menu di sistema, senza lasciare tracce. **I tuoi progetti `.blindcue` non vengono mai toccati**; l'autosave resta disponibile a meno che tu non scelga `--purge`.

### Linux (piattaforma principale)

```bash
./setup/linux/install.sh       # installazione diretta, senza GUI
./setup/linux/run.sh           # avvio
```

Opzioni di `install.sh`: `--check`, `--yes`, `--no-sudo`, `--no-gpu`, `--prefix DIR` (installa in una cartella alternativa, utile per prove).
Supporto testato per **Debian/Ubuntu**, **Arch/EndeavourOS**, **Fedora**.

BlindCue gira **solo su Wayland**: X11 non è supportato e le librerie `xcb` non vengono installate. L'installer verifica la sessione Wayland e si ferma con un messaggio chiaro se non la trova. L'unica eccezione è la finestra di setup, che usa Tkinter e quindi passa da XWayland: l'applicazione vera e propria è Wayland nativa. L'installer installa anche `python3-tk` per quella finestra.

### macOS

```bash
./setup/macos/install.command
./setup/macos/run.command
```

Crea un bundle vero in `~/Applications`: icona, Launchpad e Finder. Se `tkinter` non è disponibile (Python di Homebrew), l'installer grafico propone `brew install python-tk`. Poiché il bundle non è firmato, al primo avvio può comparire l'avviso di Gatekeeper: tasto destro → **Apri**.

### Windows

```bat
setup\windows\install.bat
setup\windows\run.bat
```

L'installer verifica Python ≥ 3.10, RAM, disco e rete, installa FFmpeg via `winget` se assente e crea i collegamenti con l'icona di BlindCue. I collegamenti puntano a `pythonw.exe`, quindi **non si apre nessuna finestra di terminale**.

### Installazione manuale (sviluppo)

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python blindcue/main.py
```

---

## Avvio rapido

1. Collega il proiettore e imposta il sistema in **"Estendi schermo"** (mai "Duplica").
2. Avvia BlindCue: la finestra di regia va sul monitor primario, l'uscita sul secondo schermo.
3. Trascina file audio/video/immagini nella **Drop Zone**, oppure crea cue dalla scaletta.
4. Regola **Pre-Delay**, **fade**, **volume**, layer e superficie nell'ispettore.
5. Premi **`F5`** per entrare in **Modalità LIVE**.
6. **`SPAZIO`** per il GO (`Ctrl+Spazio` per GO forzato). **`Shift+Esc`** per la dissolvenza totale (1 s). **`Ctrl+B`** per il blackout. **`ESC ×2`** (entro 0,6 s) per il Panic da tastiera. Premi **`F1`** in qualsiasi momento per aprire il manuale utente integrato.

## Esempi rapidi d'uso

- **Teatro (inizio atto):** imposta la locandina come **Layer 0 (Tappo)**. Crea un **Gruppo simultaneo** con una musica di apertura (Audio) e una scritta *"Atto I"* (Testo su Layer 3). In modalità LIVE basta un solo `SPAZIO` per far partire entrambi insieme.
- **Cambio immagine senza nero:** metti due foto consecutive sullo stesso layer (es. Layer 2) con fade di 2 s: il **doppio deck A/B** incrocia automaticamente l'uscita della prima con l'ingresso della seconda.
- **Conferenza / Evento:** apri **`⏱ Timer`**, scegli **Conto alla rovescia** (es. 15 min) e assegnalo a uno schermo di servizio (**Uscita B**). Puoi mettere in pausa o aggiungere `+30 s` in diretta senza toccare la proiezione principale.
- **Imprevisto in sala:** usa `Ctrl+B` per un blackout morbido a fine scena, `Shift+Esc` per sfumare tutto in 1 s (`Fade All`), oppure `ESC ×2` per tagliare tutto a 0 ms (**Panic**).

### Salvare uno show: collegamenti o archivio portatile

Con **Salva con nome** (`Ctrl+Shift+S`) BlindCue chiede come vuoi salvare:

| Scelta | Cosa succede | Quando usarla |
|---|---|---|
| **No** (predefinito) | Salva solo i collegamenti ai file originali | I media restano dove sono e li gestisci tu |
| **Sì** | Copia i media in `<nome>_media/` accanto al file `.blindcue` | Vuoi portare lo show su un altro computer con una chiavetta |

L'archivio portatile usa percorsi relativi (inclusi Layer 0 personalizzato e maschere PNG delle superfici), quindi la cartella dello show si può
spostare o copiare integralmente. I file originali **non vengono mai modificati
né spostati**, i nomi uguali con contenuto diverso vengono disambiguati tramite verifica SHA-256 (`clip.mp4` → `clip_2.mp4`) e,
se un file non è copiabile, lo show viene salvato comunque con un avviso che
elenca i media rimasti collegati. All'apertura BlindCue segnala subito gli
eventuali media mancanti.

---

## Scorciatoie essenziali

| Tasto | Azione |
|---|---|
| `SPAZIO` | GO — esegue la cue in standby |
| `Ctrl+Spazio` | GO forzato (ignora eventuale cue esclusiva attiva) |
| `Shift+Esc` | Dissolvenza totale (Fade All, 1 s) |
| `ESC ×2` / `ESC` | PANIC in LIVE (doppia pressione entro 0,6 s) / stop anteprima in Progetto |
| `Ctrl+B` | Blackout verso il tappo di sicurezza |
| `F1` | Apri il manuale utente integrato |
| `F5` / `Ctrl+L` | Entra/esci dalla Modalità LIVE |
| `F7` | Studio superfici di proiezione e video mapping |
| `Shift+F7` | Mostra/nascondi guide di calibrazione sul proiettore |
| `F8` | Controllo remoto LAN (Web e OSC) |
| `F11` | Finestra di uscita a schermo intero (con singolo monitor) |
| `Ctrl+G` | Raggruppa le cue selezionate in una scena |
| `Ctrl+Shift+G` | Estrai la cue selezionata dal gruppo |
| `Del` / `Backspace` | Elimina cue selezionate |
| `Alt+↑` / `Alt+↓` | Sposta la cue su o giù |
| `I` / `O` | Aggancia IN / OUT al playhead |
| `Ctrl+Z` / `Ctrl+Shift+Z` / `Ctrl+Y` | Undo / Redo |
| `Ctrl+N` `Ctrl+O` `Ctrl+S` `Ctrl+Shift+S` | Nuovo, Apri, Salva, Salva con nome |

Il riferimento completo è nel [Manuale Utente](docs/MANUAL.md#scorciatoie).

---

## Struttura del progetto

```text
BlindCUE/
├── blindcue/
│   ├── main.py              # Entry point, bootstrap, wiring dei player
│   ├── version.py           # Nome e versione dell'app (unica fonte di verità)
│   ├── assets/              # Logo usato dal programma (Layer 0 e icona finestra)
│   ├── help/                # Manuali HTML integrati generati da docs/manual/
│   ├── models/              # Cue, superfici di proiezione, persistenza
│   ├── engine/              # Player live, scheduler, envelope, loudness, show engine
│   ├── services/            # Web Remote (HTTP+SSE), OSC, QR, coordinamento remoto
│   └── ui/                  # Widget Qt; il pacchetto main_window/ è suddiviso in mixin
├── tests/                   # Suite headless: robustezza, integrazione, show engine
├── docs/                    # MANUAL.md, ARCHITECTURE.md, sorgenti manuali IT/EN/PL, screenshots/
├── tools/                   # build_manual.py, i18n_check.py e script per manuali/traduzioni
├── site/                    # Pagina pubblica GitHub Pages (diego-costanzo.github.io/BlindCUE)
├── packaging/               # Script di pacchettizzazione (Windows installer)
├── setup.py                 # installer universale: rileva l'OS e apre la GUI
├── uninstall.py             # disinstallazione guidata: rimuove tutto, senza tracce
├── setup/
│   ├── common/              # finestra di installazione (tkinter) e logica condivisa
│   ├── linux/               # install.sh + run.sh
│   ├── macos/               # install.command + run.command (bundle .app)
│   ├── windows/             # install.bat + run.bat
│   └── assets/              # icone png/ico/icns del programma
└── run.sh / run.bat         # avvio dal codice sorgente (per lo sviluppo)
```

Dettaglio dei moduli, flusso dati e guida all'estensione: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

---

## Test

La suite gira **headless** (backend Qt `offscreen`) e non richiede un display:

```bash
# Tutta la suite (oltre 840 test)
QT_QPA_PLATFORM=offscreen pytest -q tests/

# Solo la macchina a stati dello show (nessuna dipendenza Qt, millisecondi)
pytest -q tests/test_show_engine_pure.py

# Smoke test rapido dell'applicazione (usato anche dalla CI sul binario Windows congelato)
QT_QPA_PLATFORM=offscreen QSG_RHI_BACKEND=software python blindcue/main.py --smoke-test

# Backend di uscita (opzionale, default: auto = Qt Quick / RHI GPU su display reali, raster in offscreen)
BLINDCUE_OUTPUT_BACKEND=raster ./run.sh   # forza il backend raster legacy in caso di problemi driver GPU
```

| File | Copre |
|---|---|
| `test_show_engine_pure.py` | Transizioni LIVE/LOADED, catene, gruppi, auto-follow (puro Python) |
| `test_show_engine.py` | GO, pre-delay, gruppi, sezioni, envelope con finestre reali |
| `test_sections_playback.py` | Sezioni su playback reale: loop, skip, vamp, salti, break |
| `test_media_transforms.py` | Crop, scala, posizione, rotazione, aspect ratio, colore |
| `test_output_modes.py` | Uscita singola, span, doppia uscita indipendente |
| `test_output_qml.py` | Backend GPU Zero-Copy Qt Quick / RHI (`QmlOutputWindow`, Dual-Deck, crossfade, quad, maschere, multi-monitor, `BLINDCUE_OUTPUT_BACKEND`) |
| `test_dual_output.py` | Deck A/B, handoff senza stutter, layer per uscita |
| `test_live_robustness.py` | Stress OSC, fuzz, file corrotti, zombie FFmpeg, archivio portatile |
| `test_live_integration.py` | Remote manager, segnali, cache stato, autosave, boot headless |
| `test_audit_regressions.py` | Regressioni audit live: shortcut, fallback race, lock layer, deck swap, SSE/OSC, sleep inhibitor |

Oltre a pytest, il collaudo include harness che guidano la vera applicazione con
media reali e controllano il comportamento osservabile (posizione del playhead,
stato dei player, pixel renderizzati, file JSON prodotto). Non fanno parte del
repository perché richiedono file multimediali campione e sono stati pensati per
girare su una macchina dedicata:

| Harness | Casi | Cosa verifica |
|---|---|---|
| funzionale | 49 | Rendering, media reali, logica, gruppi, persistenza, doppia uscita |
| sezioni | 11 | Sezioni su playback audio e video reale |
| gruppi live | 6 | Le cinque modalità di gruppo su media veri |
| integrazione | 12 | Casi limite: gruppi annidati/vuoti, PANIC/BLACKOUT, 300 GO, 100 salti |
| fuzz mixin | 5 | 400-600 operazioni UI casuali, invarianti dopo ogni passo, fd/thread |

## Documentazione

- **[Manuale Utente](docs/MANUAL.md)** — uso quotidiano, tutte le funzioni, scorciatoie, emergenze, troubleshooting.
- **[Architettura](docs/ARCHITECTURE.md)** — struttura interna, flusso dati, concorrenza, come estendere o fare fork.
- **[Guida ai contributi e fork](CONTRIBUTING.md)** — come configurare l'ambiente di sviluppo, eseguire i test e inviare Pull Request.

---

## Contribuire

Il progetto è aperto a contributi, segnalazioni e fork.

- **Bug**: apri una issue con sistema operativo, versione Python, cosa hai fatto e cosa ti aspettavi.
- **Modifiche**: mantieni verde la suite (`pytest -q tests/`). I test sono la rete di sicurezza dello show: una modifica senza test verdi non entra.
- **Stile**: Python 3.10+, type hints moderni, nessuna dipendenza proprietaria, nessun servizio cloud obbligatorio.
- **Nuove funzioni**: se toccano la logica di scena, aggiungi prima il test in `tests/test_show_engine_pure.py`.

Prima di mettere mano al codice, leggi [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): spiega dove vive ogni responsabilità e perché il confine tra UI e motore è dove è.

---

## Licenza

Rilasciato sotto licenza **MIT** — Copyright (c) 2026 **Diego Costanzo**.

Puoi usare, modificare, distribuire e vendere il software, anche in progetti chiusi, senza obblighi oltre a mantenere l'avviso di copyright. Vedi [LICENSE](LICENSE).
