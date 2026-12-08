# Lab session setup – LSL/LabRecorder (overview)

Status: 03.11.2026 (light barrier added 08.12.2026). Central overview: which scripts, which streams, which procedure, which EEG montage. Details on the Neon: `Neon_Integration.md`; on the light barrier: `README.md` of the separate light barrier repository.

## Principle
- Every device sends its own LSL stream(s); **LabRecorder** records whatever is ticked → **any device combination works** (no required streams in the config).
- Synchronization between streams: LSL (clock offsets in the XDF, applied when loading via `load_session.py`).
- **Markers always come from one central place:** `lab_markers.py` (later the paradigm script, same stream name `LabMarkers`). Exception: device-generated markers with their own stream (light barrier → `LightBarrier`).

## Scripts (one terminal each, only for the devices in use)

| Script | When | Streams |
|---|---|---|
| `lab_markers.py` | **always** | `LabMarkers` (markers you type; **stream metadata carries the EEG montage names**), `LabMarkers_PCClock` (value pair LSL time ↔ PC clock time every 60 s) |
| `hrm_lsl_bridge.py` | HRM chest strap (Garmin HRM-Dual, BLE) | `HRM_HeartRate` (hr_bpm, contact, energy; ~1/s), `HRM_RR` (1 sample per heartbeat, rr_ms), `HRM_PCClock`, optional `HRM_MQTT` (simulation MQTT messages as markers, `MQTT_ENABLED`) |
| `neon_lsl_bridge.py` v3 | Neon eye tracking | `NeonBridge_EyeEvents`, `NeonBridge_IMU`, `NeonBridge_ClockOffset`; **forwards `LabMarkers` to the Neon** (send_event, timestamp converted to the phone clock, `proc_clocksync` → also works if the marker stream comes from another PC) |
| `start_lightbarrier.bat` (light barrier repo) | outdoor measurement with light barrier | `LightBarrier` markers: `break` (car enters the beam = onset), `clear` (car gone), `signal_lost` / `signal_ok` (barrier silent / sending again); backup CSV in `logs\`. Checks the PC setup at every start; on a new PC it asks for admin rights once and sets it up (static IP 192.168.1.102 on the cable adapter, routing, firewall, pylsl) |
| `start_session.bat [neon] [hrm]` | optional | opens the required terminals in one go (each in its own titled window, `cmd /k` keeps errors visible); Python command adjustable in `PY` |

Not via Python: Simulink (g.tec EEG/physio → its own LSL stream), Neon Companion app (built-in LSL: gaze + Neon events).

## Simulink models (one file per use case, multimodal)

| EEG setup | Stream name (LSL Send) | Channels | Amp port 1 (Multiport Selector) |
|---|---|---|---|
| 16ch Nautilus PRO (`gtec_16ch_EEG_Multimodal_Simulink_R2023a.slx`) | `16ch_EEG_Multimodal_data_stream` | 57 | `{[1:16], [20], [17:19]}` (16 EEG, battery, acc) |
| 8ch Nautilus Research (copy of the 16ch file) | `8ch_EEG_Multimodal_data_stream` | 33 | `{[1:8], [12], [9:11]}` (8 EEG, battery, acc) |

Mux structure identical: N× OSCAR | artifact | N× Notch+HP | N× Raw | acc x/y/z | trigger | gsr | spo2 | hr | ppg → **3N + 9 channels** (EEG-only models: 3N + 5).
`load_session.py` names the EEG channels from the montage (e.g. `Fz_notchhp`), see next section.

## EEG montages (from November 2026)

Full write-up for the team (before/after tables, overlap, rationale): document "EEG-Montagen – finales Setup" (team-internal).
Goal: **mental workload** (primary: frontal theta ↑, parietal alpha ↓), affect (F3/F4, AF3/AF4), gait initiation (Cz). Reference dataset: **COG-BCI** (STEW dropped: no midline electrodes). Channel order: front to back, left to right per row.

| Ch | 16ch before (LEGACY16_v0) | **MWL16_v1** (standard) | **MWL16C_v1** (crossing) |
|---|---|---|---|
| 1–5 | Fp1 Fp2 F3 Fz F4 | AF3 AF4 F3 Fz F4 | same |
| 6–8 | T7 C3 Cz | FC3 FCz FC4 | **C3** FCz **C4** |
| 9 | C4 | Cz | Cz |
| 10–14 | T8 P3 Pz P4 PO7 | P7 P3 Pz P4 P8 | same |
| 15–16 | PO8 Oz | PO3 PO4 | same |

| Ch | 8ch before (LEGACY8_v0) | **MWL8_v1** (standard) | **MWL8C_v1** (crossing) |
|---|---|---|---|
| 1–8 | FC5 FC6 C3 C4 P3 P4 O1 O2 | F3 Fz F4 FCz Cz P3 Pz P4 | **C3** Fz **C4** FCz Cz P3 Pz P4 |

- 8ch variants are strict subsets of the matching 16ch variants (8ch system can be simulated from 16ch data).
- Switching standard ↔ crossing: 16ch Ch6/Ch8 (FC3/FC4 ↔ C3/C4), 8ch Ch1/Ch3 (F3/F4 ↔ C3/C4); cables keep their numbers.
- Unicorn Hybrid Black (fixed): Fz C3 Cz C4 Pz PO7 Oz PO8 – shared with all g.tec montages: Fz, Cz, Pz.
- **GND AFz** on both g.tec systems. **REF**: 16ch left mastoid (adhesive) → left ear clip after upgrade to the gel cap; 8ch left ear clip.
- Key decisions: AF3/AF4 instead of Fp1/Fp2 (blinks); no F7/F8 (horizontal eye movements between screens / scanning before crossing); no FC5/FC6, T7/T8 (EMG); no Oz/O1/O2 (poor contact above the wireless amp → PO3/PO4); C3/C4 only for crossing (contrast to Cz).
- COG-BCI: 64-ch Brain Products cap assumed – verify `channels.tsv`; FCz is the actiCAP default reference, recoverable via average re-referencing.

**How montage + REF/GND get into the data:** `lab_markers.py` (`MONTAGE_8CH`, `MONTAGE_16CH`, `REF_*`, `GND_*`) writes them into the metadata of `LabMarkers` → XDF header → `load_session.py` names the channels (`MONTAGES`) and stores `session.montage` / `session.electrodes`. Without that info (older recordings): LEGACY montages, with a notice. Manual override: `load_session(path, montage={"16ch": "MWL16C_v1"})`.
**Rule:** never edit an existing montage name once data are recorded with it – add a new version.

**Pilot check per system (~10 min):** eyes open/closed 1 min each (alpha ↑ at Pz/P3/P4/PO3/PO4), short workload contrast (rest vs. mental arithmetic / n-back), standing vs. walking (artifacts per channel).

## Session procedure
**Start:**
1. Start the Simulink run (16ch or 8ch model)
2. Neon app: "Stream over LSL" ON (if Neon)
3. Check `MONTAGE_*` / `REF_*` in `lab_markers.py` match the caps and the study (standard vs. crossing; printed at start)
4. `start_session.bat …` (or start the scripts by hand); light barrier (if used, cable plugged in): `start_lightbarrier.bat` → console shows `light barrier is sending (heartbeat OK)`
5. LabRecorder: Update, tick the streams (**incl. `LabMarkers`** – carries the montage; `LightBarrier` if used), Participant/Session/Task/Acq/Run → **Start**
6. Start the native recording on the Neon (if Neon)
7. In `lab_markers.py`: `session_start` → experiment, markers …

**End:**
1. `session_end`
2. Stop the Neon recording
3. **Stop LabRecorder**
4. Stop Simulink
5. Close the scripts (`q` / Ctrl+C; light barrier window: Ctrl+C)

## Timing notes
- HRM: no device timestamp → stamped on arrival. HR (bpm) fine; RR: absolute beat times only rough (BLE delay), **RR intervals themselves exact** → HRV over windows of ≥30 s OK, not for beat-precise EEG alignment (use g.tec PPG for that).
- Neon: see `Neon_Integration.md` (offset measurement every 60 s, drift ~10 ppm).
- Light barrier: stamped on arrival (PC LSL clock); true edge ≤ ~6 ms before (one packet period). `clear` is sent 0.25 s late (`gap_s`) but carries the edge time. Between `signal_lost` and `signal_ok` a pass can be missed.

## Network (outdoor)
- Laptop on Wi-Fi (LSL devices) **and** cable (light barrier) at the same time; both may be `192.168.1.x`. The light barrier setup routes only the board (`192.168.1.204`) via the cable, everything else via Wi-Fi → Wi-Fi can stay on. Details: light barrier `README.md`, section 6.

## Clock time
`load_session.py` uses value pairs from **all** streams with a `pc_unix_s` channel (`LabMarkers_PCClock`, `HRM_PCClock`, `NeonBridge_ClockOffset`) → since `lab_markers.py` is always running, the clock time is **always exact**. Without any pairs (old recordings): `wallclock_approx` from the XDF header (±1–2 s).

## Analysis (`load_session.py`)
- Markers merged: `LabMarkers` = source `PC`, Neon copy = `Neon`, MQTT = `MQTT`, light barrier = `LightBarrier` (all four marker types; no code change needed); duplicates (same text ≤20 ms) shown only once. Passes table (break/clear pairs, durations, silent periods of the barrier): `load_lightbarrier.py` in the light barrier repo.
- EEG channel names from the montage (`session.montage` shows which one was used; printed in the overview).
- Note on the g.tec HR channel: shows ~147 bpm without a sensor (offset subsystems) → only trust it when SpO2 > 0 / a PPG pulse is visible.
- Plot: two columns (EEG/physio left, Neon right); the EEG panel automatically takes the first `_notchhp` channel; configurable via `PLOT_SKIP`, `PLOT_RIGHT_CHANNELS`, `PLOT_PANELS`, `PLOT_TITLES`.

## Open
- Simulink trigger (push button) crashed the model → not in use, markers come via `lab_markers.py`.
- Battery displays in Simulink not wired.
- Re-plug both caps to MWL16_v1 / MWL8_v1, run pilot check (PO3/PO4 contact).
- Verify COG-BCI channel list (`channels.tsv`) contains all 16 positions.
- Light barrier: test `start_lightbarrier.bat` on the recording laptop (check, setup, routing with cable + Wi-Fi); determine `gap_s` with real cars in the pilot.
- Test `lab_markers.py` (incl. montage metadata in the XDF), `hrm_lsl_bridge.py`, `neon_lsl_bridge.py` v3, `start_session.bat` and the 8ch multimodal model with hardware.