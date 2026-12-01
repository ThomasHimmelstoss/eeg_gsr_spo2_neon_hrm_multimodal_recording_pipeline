# Pupil Labs Neon – integration into the LSL/LabRecorder setup

Status: 26.10.2026 – **completed and validated** (test recordings 21.–26.10., final test `sub-002_ses-002_task-Test_acq-Multimodal_run-001.xdf`). **Update 26.10. afternoon:** markers now come centrally from `lab_markers.py`; bridge v3 forwards them to the Neon (see `Lab_Session_Setup.md`), confirmed in the full multimodal test `sub-004_ses-005` (all markers `[PC+Neon]`).

## Architecture (hybrid)

| Data | Source | Stream (LabRecorder) |
|---|---|---|
| Gaze x/y, pupil L/R, eyeball center, optical axis, eyelid angles + aperture (22 ch) | **Built-in LSL** of the Companion app ("Stream over LSL" ON) | `NeonStream_Neon Gaze (localhost)` – nominal 200 Hz, effectively ~187–199 Hz |
| Neon events (recording.begin/end + markers forwarded to the Neon) | built-in LSL | `NeonStream_Neon Events (localhost)` – string |
| Completed blinks (4), fixations (1), saccades (0) | **Bridge** `neon_lsl_bridge.py` (Real-Time API) | `NeonBridge_EyeEvents` – 1 sample per event, start/end in LSL time |
| IMU (accel, gyro, quaternion) | Bridge (`ENABLE_IMU`) | `NeonBridge_IMU` – effectively ~61–67 Hz (not 110) |
| Markers | **`lab_markers.py`** (central); the bridge listens to `LabMarkers` and forwards each marker via `send_event` to the Neon | `LabMarkers` (until v2: `NeonBridge_Markers` from the bridge terminal) |
| Clock offset phone↔PC (every 60 s) + value pair LSL time ↔ PC clock time | Bridge | `NeonBridge_ClockOffset` (offset_ms, std_ms, pc_unix_s) |

Device name in the Companion app: `NeonStream`.

**Marker redundancy is intentional:** `LabMarkers` (PC, reference) and `Neon Events` (copy, only while a Neon recording is running and the phone is connected) contain the same markers. Both are recorded in the XDF as insurance; in the analysis they are merged into one list.

## Companion app settings
- Cloud upload **OFF**, upload over mobile data **OFF** (data must stay local)
- Eye state ON, eyelid ON, **Compute fixations ON**
- **Stream over LSL ON** (gaze comes from there)
- Silent watchdog recommended for experiments (no vibration/LED → no startle reactions in the affective measures); keep Neon Monitor open in that case

## Validation results
- **Bridge v1 gaze** lost ~every 4th–5th sample (5/10 ms intervals) → gaze moved to the built-in LSL.
- **Timing bridge vs. built-in**: same samples (19,786/19,790 matched), offset −2.5 ms, spread 0.5 ms.
- **Markers** LSL vs. Neon events: consistently 1–3 ms apart → offset sign correct.
- **Clock drift** phone↔PC: ~8–10 ppm (≈36 ms/h), confirmed three times. → the bridge re-measures the offset every 60 s; spread per measurement ~1.5–3 ms. The absolute offset varies from day to day (780 ms, −22 ms, −14 ms, **+4076 ms** on 26.10.) → regular re-measurement is necessary.
- **Blinks**: every eyelid closure < 3 mm lies inside a blink event in the final test (51/51); duration median ~220–240 ms.
- **Long-term alignment bridge events ↔ built-in eyelid aperture** (4.4 min, 63 blinks): eyelid < 50% a median **46 ms after the blink start** (IQR 36–56 ms), constant (definitional difference), **no trend** → drift correction works.
- **Clock time conversion** works (cross-check with the XDF header start time).
- **Deliberate test with markers (26.10., `sub-004_ses-005`)** – the raw data show everything, the live events are incomplete:
  - `blink_now` #1: eyelid aperture 0.0 mm right at the marker (−0.05 s), **but no blink event** (live detector missed it).
  - `blink_now` #2: blink event +0.05 s (410 ms), eyelid 0.0 mm at +0.11 s → matches.
  - `fixation_now`: gaze spread only **~1–3 px/s** from ~−3 s to +2 s (clean ~4.5 s fixation), **no fixation event** in this window.
- **Conclusion: live fixations/blinks of the Neon are incomplete** (fixations cover only ~20% of the time; long fixations may not be reported at all – a guess). The **raw data** (gaze, eyelid aperture from the built-in LSL) are reliable and correctly timed.
- "Onset" events (types 2/3) discarded in the bridge.
- **Pupil diameter is held constant during blinks** → exclude blink phases from analysis.

## Recommendation for analysis
- Compute **blinks and fixations yourself from the raw data** (blinks: eyelid aperture below threshold; fixations: dispersion/velocity threshold, I-DT/I-VT) or recompute offline from the native recording in Neon Player.
- Use the live events (`NeonBridge_EyeEvents`) only as a rough real-time indicator for the later online system.

## Session procedure
See `Lab_Session_Setup.md` (applies to all device combinations). Neon-specific: LabRecorder starts **before** the Neon recording and stops **after** it, so `recording.begin/end` end up in the XDF.

## LabRecorder
- Windows ZIP `LabRecorder-1.18.0-Win_amd64.zip`, SmartScreen warning is normal (unsigned).
- Study root `D:\RecordingStorage\LabRecorder`, template `sub-%p\ses-%s\sub-%p_ses-%s_task-%b_acq-%a_run-%n.xdf`, BIDS checkbox off, Acq = device combination.
- Config: save via **File → Save Configuration** (backslashes in a hand-written .cfg get swallowed by Qt).
- No OnlineSync; sync happens at load time.

## Analysis
- `load_session.py`: synchronize_clocks; dejitter only for streams with a fixed rate (not Neon/NeonBridge/HRM); channel maps; CSV export with a clock time column (`wallclock` exact from all `pc_unix_s` value pairs, `wallclock_approx` fallback ±1–2 s); merged marker list (`source` column); two-column quick plot.
- Timestamps across streams are never identical → combine via time windows / `np.interp`, see `Multimodal_Analysis_Notes.md`.

## Open / later
- Own blink/fixation detector on the raw data (see recommendation).
- AOIs: fixations carry `mean_gaze_x/y` in **scene camera pixels** → mapping needed (AprilTags/Marker Mapper, Unity object positions as LSL).
- IMU only ~65 Hz live; if needed, Async API.
- Optional: compare live fixations vs. native recording (Neon Player export).
- Paradigm script (PsychoPy/Unity) later sends `LabMarkers` itself → the bridge forwards unchanged.