# EEG / GSR / SpO2 / Neon / HRM ↔ LSL pipeline

Multimodal lab recording with Lab Streaming Layer: g.tec g.Nautilus EEG + physio (GSR, SpO2, HR, PPG, accelerometer) via Simulink, Pupil Labs Neon eye tracking, BLE chest strap (HRM), and central event markers – all recorded by the LabRecorder into one XDF and loaded with one script.

**Documentation:** [`docs/Lab_Session_Setup.md`](docs/Lab_Session_Setup.md) (overview, streams, EEG montages, session procedure) · [`docs/Neon_Integration.md`](docs/Neon_Integration.md) (Neon details and validation)

**Light barrier** (outdoor onset markers, stream `LightBarrier`): separate repository with its own README; `load_session.py` merges its markers automatically.

## The golden rule

1. Start everything that produces LSL streams: Simulink model, Neon app ("Stream over LSL" on), `lab_markers.py` and – if used – `neon_lsl_bridge.py` / `hrm_lsl_bridge.py` / `start_lightbarrier.bat` (light barrier repo) (one terminal each). Every stream must be visible in the LabRecorder (*Update*).
2. **LabRecorder → Start** (tick all streams, **incl. `LabMarkers`** – it carries the EEG montage).
3. **Then** start the native Neon recording (if Neon).
4. Measurement – markers in `lab_markers.py` (`session_start` … `session_end`).
5. **Stop the Neon recording, then stop the LabRecorder.**
6. Stop everything else (Simulink, scripts).

The LabRecorder recording must always enclose the device recordings.

## Repository layout

```
scripts/    lab_markers.py, neon_lsl_bridge.py, hrm_lsl_bridge.py,
            load_session.py, ppg_processing.py
simulink/   gtec_8ch_/gtec_16ch_EEG_Multimodal_Simulink_R2023a.slx
docs/       Lab_Session_Setup.md, Neon_Integration.md
```

| Script | Purpose |
|---|---|
| `lab_markers.py` | Markers by keyboard → `LabMarkers` (+ EEG montage / REF / GND in the stream metadata) and `LabMarkers_PCClock`. **Check `MONTAGE_*` / `REF_*` before every session.** |
| `neon_lsl_bridge.py` | Neon eye events, IMU, clock offset → LSL; forwards `LabMarkers` to the Neon recording. Gaze comes from the Companion app's built-in LSL stream. |
| `hrm_lsl_bridge.py` | BLE chest strap (e.g. Garmin HRM-Dual) → `HRM_HeartRate`, `HRM_RR`, `HRM_PCClock`; optional MQTT messages of the driving simulation (`MQTT_ENABLED`, `MQTT_HOST`). |
| `load_session.py` | Loads an XDF consistently (clock sync, dejitter per stream type, channel names from the montage, merged marker list, wall-clock time), overview, CSV export, quick plot. |
| `ppg_processing.py` | Raw PPG → beats, beat quality, window features (HR, RMSSD, SDNN, pulse amplitude …). |

## Quick start

```
pip install -r requirements.txt

python scripts/lab_markers.py         # always
python scripts/neon_lsl_bridge.py     # if Neon
python scripts/hrm_lsl_bridge.py      # if chest strap
python scripts/load_session.py "path\to\recording.xdf"          # overview + plot
python scripts/load_session.py "path\to\recording.xdf" csv      # + CSV export
python scripts/ppg_processing.py "path\to\recording.xdf" 30 60  # PPG check
```

Note: `start_session.bat`, mentioned in `docs/Lab_Session_Setup.md`, is not part of this repository – start the scripts by hand (one terminal each).

## Simulink models – adapt the save path on a new PC (required)

Requires MATLAB/Simulink **R2023a** with the g.tec **g.HIsys** library. LSL streams: `16ch_EEG_Multimodal_data_stream` (57 ch) / `8ch_EEG_Multimodal_data_stream` (33 ch).

The models are committed **unchanged**. At start (*InitFcn*) they ask for the subject ID and whether the LSL trigger is used; the *To File* block writes `subject_<ID>_<8ch|16ch>_EEG_Multimodal_data.mat` into MATLAB's current folder; at stop (*StopFcn*) the file is moved into an archive folder. **That archive folder is a fixed path of the original PC:**

```
C:\Users\uxdth\Documents\gtec\Recordings\16ch_EEG_Multimodal_measurements   (16ch model)
C:\Users\uxdth\Documents\gtec\Recordings\8ch_EEG_Multimodal_measurements    (8ch model)
```

On any other PC / user account it has to be changed before the first recording, otherwise the data are not archived where you expect them:

1. Open the model in Simulink.
2. *Modeling* tab → *Model Settings* (arrow) → **Model Properties** (or right-click on an empty spot of the canvas → *Model Properties*).
3. Tab **Callbacks**.
4. **InitFcn**: in the line `checkFolder = fullfile('C:\Users\uxdth\...', ['Subject_' subjectID]);` replace the path in quotes by your own folder.
5. **StopFcn**: same in the line `archiveFolder = fullfile('C:\Users\uxdth\...', ['Subject_' subjectID]);` – **use the same folder as in InitFcn.**
6. *OK* → save the model (Ctrl+S). Do this for **both** models (8ch and 16ch).

Tip: instead of a fixed path you can write a user-independent one, e.g.
`fullfile(getenv('USERPROFILE'), 'Documents', 'gtec', 'Recordings', '16ch_EEG_Multimodal_measurements')`
(= the *Documents* folder of whoever is logged in; use `8ch_…` in the 8ch model).

The text note in the model diagram that shows the save path is information only (no effect); update it for clarity if you like – in the 8ch model it still names the 16ch folder.

Do not commit your changed paths back to this repository unless they are meant for everyone.

Recorded data (`.xdf`, `.mat`, exports) is excluded via `.gitignore` and must never be committed.
