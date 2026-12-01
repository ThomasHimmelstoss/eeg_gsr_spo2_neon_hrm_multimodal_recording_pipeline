"""
neon_lsl_bridge.py  (v3 – "slim", Marker-Weiterleitung)
=====================================================

Brücke: Pupil Labs Neon (Real-Time API)  -->  Lab Streaming Layer (LSL)

ARBEITSTEILUNG (Ergebnis der Validierung vom 23.10.2026)
-------------------------------------------------------
Gaze, Pupille, Augenposition und Lider kommen über den EINGEBAUTEN LSL-Stream
der Companion App ("Stream over LSL" muss AN sein):
  -> volle ~200 Hz, von LSL automatisch synchronisiert, keine Drift.
  (Die v1-Bridge verlor bei Gaze ca. jedes 4.–5. Sample.)

Diese Bridge liefert NUR noch, was der eingebaute Stream NICHT hat:
  1. "NeonBridge_EyeEvents"   – abgeschlossene Blinks, Fixationen, Sakkaden
                                (die "Beginn"-Events werden verworfen, siehe unten)
  2. "NeonBridge_IMU"         – Beschleunigung, Drehrate, Orientierung (abschaltbar)
  3. "NeonBridge_ClockOffset" – jede Uhren-Messung Handy<->PC (zur Kontrolle)
                                + Wertepaar LSL-Zeit <-> PC-Uhrzeit

MARKER (NEU in v3)
------------------
Die Bridge hat KEINE eigene Marker-Eingabe mehr. Marker kommen zentral aus
lab_markers.py (bzw. später aus dem Paradigma-Skript) als LSL-Stream "LabMarkers".
Die Bridge HÖRT auf diesen Stream und leitet jeden Marker per send_event an die
Neon weiter – mit dem Zeitstempel des Markers, umgerechnet auf die Handy-Uhr.
So landet jeder Marker auch in der nativen Neon-Aufnahme.

ZEITSTEMPEL
-----------
Die Neon stempelt mit der Uhr des HANDYS. Weil die Daten nicht über LSL, sondern
über die Pupil-Labs-API zum PC kommen, kann LSL das nicht automatisch korrigieren
– die Bridge rechnet selbst um:
  Handy-Uhr --(offset, gemessen)--> PC-Unix-Uhr --(fester Abstand)--> LSL-Uhr
NEU in v2: Der Offset wird alle OFFSET_INTERVAL_S Sekunden neu gemessen.
Grund: In der Validierung liefen Handy- und PC-Uhr um ~10 ppm auseinander
(~36 ms pro Stunde) – ohne Nachmessen wären Events nach 1–2 h zu weit verschoben.

WARUM NOCH THREADS?
-------------------
Jede receive_...()-Funktion der Simple API wartet, bis das nächste Datum da ist.
Ein Thread pro Datentyp, damit das Warten auf ein Event nicht den IMU aufhält.
Mit Gaze raus sind es nur noch 2 Daten-Threads + 1 Offset-Thread.

Installation:  pip install pupil-labs-realtime-api pylsl
Start:         python neon_lsl_bridge.py
"""

import threading
import time
import math

from pylsl import (StreamInfo, StreamOutlet, StreamInlet, local_clock, resolve_byprop,
                   IRREGULAR_RATE, cf_float32, cf_double64, proc_clocksync)
from pupil_labs.realtime_api.simple import discover_one_device
from pupil_labs.realtime_api.streaming.eye_events import (
    BlinkEventData, FixationEventData)


# =============================================================================
# 1) KONFIGURATION
# =============================================================================

STREAM_PREFIX     = "NeonBridge"      # Präfix aller Stream-Namen
SOURCE_ID         = "neon_bridge_v2"  # unverändert, damit LabRecorder die Streams wiedererkennt
MARKER_STREAM     = "LabMarkers"      # Name des Marker-Streams, der an die Neon weitergeleitet wird  # eindeutige ID -> LabRecorder erkennt Streams wieder
ENABLE_IMU        = True              # False -> kein IMU-Thread (Nautilus hat selbst Accelerometer)
OFFSET_INTERVAL_S = 60                # alle X Sekunden Uhren-Offset neu messen

# Kanäle des Eye-Event-Streams (1 Sample = 1 abgeschlossenes Ereignis)
EVENT_CHANNELS = [
    ("event_type",    "code"),    # 0 = Sakkade, 1 = Fixation, 4 = Blink
    ("start_lsl",     "s"),       # Beginn in LSL-Zeit
    ("end_lsl",       "s"),       # Ende in LSL-Zeit
    ("duration",      "s"),
    ("amplitude_deg", "deg"),     # nur Fixation/Sakkade, sonst NaN
    ("amplitude_px",  "px"),
    ("mean_gaze_x",   "px"),      # mittlerer Blickpunkt im Szenenkamerabild
    ("mean_gaze_y",   "px"),
    ("mean_velocity", "px/deg"),  # Einheit laut Doku
    ("max_velocity",  "px/deg"),
]

IMU_CHANNELS = [
    ("accel_x", "g"), ("accel_y", "g"), ("accel_z", "g"),
    ("gyro_x", "deg/s"), ("gyro_y", "deg/s"), ("gyro_z", "deg/s"),
    ("quat_w", "unit"), ("quat_x", "unit"), ("quat_y", "unit"), ("quat_z", "unit"),
]


# =============================================================================
# 2) ZEIT-UMRECHNUNG mit regelmäßigem Nachmessen
# =============================================================================

class ClockMapper:
    """Rechnet Neon-Zeit (Handy-Uhr) in LSL-Zeit um – alles in ganzzahligen ns.

    Python-ints sind exakt, d.h. Addieren/Subtrahieren verliert nichts. Erst am
    Ende wird EINMAL in Sekunden (float) für LSL umgewandelt, wenn die Zahl schon
    klein ist (LSL-Zeit ~ Sekunden seit PC-Start).
    """

    def __init__(self, device):
        self.device = device
        # Lock = "Schloss": verhindert, dass ein Thread den Offset liest, während
        # der Offset-Thread ihn gerade neu setzt (zwei Werte gehören zusammen).
        self._lock = threading.Lock()
        self.offset_ns = 0
        self.lsl_minus_unix_ns = 0
        self.update()                         # erste Messung sofort

    def update(self):
        """Offset Handy<->PC neu messen.
        Gibt ein Dict zurück: offset_ms, std_ms, sowie ein WERTEPAAR
        (lsl_s, pc_unix_s) = LSL-Stoppuhr und PC-Wanduhr im selben Moment."""
        # estimate_time_offset() schickt mehrmals kleine Pakete hin und her.
        # Laut Doku: Handy-Zeit = PC-Zeit - offset  ->  PC-Zeit = Handy-Zeit + offset
        est = self.device.estimate_time_offset()   # PRÜFEN: parallel zu receive_* ok?
        # Beide PC-Uhren direkt hintereinander ablesen -> das Wertepaar
        lsl_s   = local_clock()                    # LSL-"Stoppuhr" (s seit PC-Start)
        unix_ns = time.time_ns()                   # PC-Wanduhr (ns seit 1970, UTC)
        lsl_minus_unix_ns = round(lsl_s * 1e9) - unix_ns
        if est is None:
            print("WARNUNG: Uhren-Offset nicht messbar, behalte bisherigen Wert.")
            return None
        offset_ns = round(est.time_offset_ms.mean * 1_000_000)
        with self._lock:                      # beide Werte gemeinsam ersetzen
            self.offset_ns = offset_ns
            self.lsl_minus_unix_ns = lsl_minus_unix_ns
        return {"offset_ms": est.time_offset_ms.mean, "std_ms": est.time_offset_ms.std,
                "lsl_s": lsl_s, "pc_unix_s": unix_ns / 1e9}

    def neon_ns_to_lsl(self, neon_unix_ns):
        """Neon-Zeit (int-ns, Handy-Uhr) -> LSL-Zeit (s, float)."""
        with self._lock:
            return (neon_unix_ns + self.offset_ns + self.lsl_minus_unix_ns) / 1e9

    def pc_ns_to_neon_ns(self, pc_ns):
        """PC-Zeit (int-ns) -> Handy-Zeit (int-ns), für Marker an die Neon."""
        with self._lock:
            return pc_ns - self.offset_ns

    def pc_ns_to_lsl(self, pc_ns):
        """PC-Unix-Zeit (int-ns) -> LSL-Zeit (s, float)."""
        with self._lock:
            return (pc_ns + self.lsl_minus_unix_ns) / 1e9

    def lsl_to_neon_ns(self, lsl_s):
        """LSL-Zeit (s, PC-Uhr) -> Handy-Zeit (int-ns), für weitergeleitete Marker.
        Rückwärts durch beide Schritte: LSL -> PC-Unix -> Handy."""
        with self._lock:
            pc_ns = round(lsl_s * 1e9) - self.lsl_minus_unix_ns
            return pc_ns - self.offset_ns


# =============================================================================
# 3) HILFSFUNKTION: LSL-Outlet mit Kanal-Metadaten
# =============================================================================

def make_outlet(name, stype, channels, fmt=cf_float32):
    """Legt einen LSL-Stream an. IRREGULAR_RATE: keine feste Rate behaupten –
    es zählen die Zeitstempel der einzelnen Samples."""
    info = StreamInfo(name=f"{STREAM_PREFIX}_{name}", type=stype,
                      channel_count=len(channels), nominal_srate=IRREGULAR_RATE,
                      channel_format=fmt, source_id=f"{SOURCE_ID}_{name}")
    chns = info.desc().append_child("channels")
    for label, unit in channels:
        ch = chns.append_child("channel")
        ch.append_child_value("label", label)
        ch.append_child_value("unit", unit)
    info.desc().append_child_value("manufacturer", "Pupil Labs (via neon_lsl_bridge.py v2)")
    return StreamOutlet(info)


# =============================================================================
# 4) THREADS
# =============================================================================

def eye_event_worker(device, clock, stop):
    """Abgeschlossene Blinks/Fixationen/Sakkaden (App: 'Compute fixations' AN)."""
    outlet = make_outlet("EyeEvents", "EyeEvents", EVENT_CHANNELS, cf_double64)
    # cf_double64: LSL-Zeitstempel als KANALWERT brauchen mehr Stellen als float32
    nan = math.nan

    while not stop.is_set():
        ev = device.receive_eye_events(timeout_seconds=1.0)
        if ev is None:
            continue

        if isinstance(ev, BlinkEventData):
            start = clock.neon_ns_to_lsl(ev.start_time_ns)
            end   = clock.neon_ns_to_lsl(ev.end_time_ns)
            sample = [ev.event_type, start, end, end - start,
                      nan, nan, nan, nan, nan, nan]
        elif isinstance(ev, FixationEventData):          # abgeschlossene Fixation/Sakkade
            start = clock.neon_ns_to_lsl(ev.start_time_ns)
            end   = clock.neon_ns_to_lsl(ev.end_time_ns)
            sample = [ev.event_type, start, end, end - start,
                      ev.amplitude_angle_deg, ev.amplitude_pixels,
                      ev.mean_gaze_x, ev.mean_gaze_y,
                      ev.mean_velocity, ev.max_velocity]
        else:
            # "Beginn"-Events (FixationOnsetEventData, Typ 2/3) werden verworfen:
            # In der Validierung kamen ~4x so viele Beginn- wie abgeschlossene
            # Events -> als Kennzahl nicht brauchbar, kostet nur Durchsatz.
            continue

        # Sample-Zeitstempel = Beginn des Ereignisses (kommt erst nach dessen Ende an)
        outlet.push_sample([float(v) for v in sample], start)


def imu_worker(device, clock, stop):
    """Kopfbewegung: Beschleunigung, Drehrate, Orientierung."""
    outlet = make_outlet("IMU", "IMU", IMU_CHANNELS, cf_float32)
    while not stop.is_set():
        d = device.receive_imu_datum(timeout_seconds=1.0)
        if d is None:
            continue
        sample = [d.accel_data.x, d.accel_data.y, d.accel_data.z,
                  d.gyro_data.x,  d.gyro_data.y,  d.gyro_data.z,
                  d.quaternion.w, d.quaternion.x, d.quaternion.y, d.quaternion.z]
        outlet.push_sample([float(v) for v in sample],
                           clock.neon_ns_to_lsl(d.timestamp_unix_ns))


def offset_worker(clock, stop):
    """Misst den Uhren-Offset regelmäßig neu und protokolliert jede Messung als
    LSL-Sample. Zwei Zwecke:
      1. Drift-Kontrolle: Wie stark laufen Handy- und PC-Uhr auseinander?
      2. Echte Uhrzeit: Jedes Sample ist ein Wertepaar
         (Sample-Zeitstempel = LSL-Zeit, Kanal pc_unix_s = PC-Wanduhr im selben Moment).
         Damit rechnet load_session.py jeden LSL-Zeitpunkt in eine Uhrzeit um.
    """
    outlet = make_outlet("ClockOffset", "ClockOffset",
                         [("offset_ms", "ms"), ("std_ms", "ms"),
                          ("pc_unix_s", "s")],           # PC-Wanduhr, Unix-Sekunden (UTC)
                         cf_double64)

    def measure_and_log():
        r = clock.update()
        if r is not None:
            # Zeitstempel = die LSL-Zeit, die zum selben Moment wie pc_unix_s gehört
            outlet.push_sample([r["offset_ms"], r["std_ms"], r["pc_unix_s"]], r["lsl_s"])

    # Erste protokollierte Messung erst nach 10 s: Die Bridge läuft meist schon,
    # BEVOR LabRecorder gestartet wird – ein Sample direkt beim Start ginge verloren.
    # stop.wait(x) wartet x Sekunden – bricht aber sofort ab, wenn "stop" gesetzt wird
    if stop.wait(10):
        return
    measure_and_log()
    while not stop.wait(OFFSET_INTERVAL_S):
        measure_and_log()


def marker_forward_worker(device, clock, stop):
    """
    Hört auf den LSL-Marker-Stream (MARKER_STREAM, z.B. aus lab_markers.py) und
    schickt jeden Marker per send_event an die Neon.

    proc_clocksync: Falls der Marker-Stream von einem ANDEREN PC kommt (z.B. später
    vom Simulator-PC), rechnet LSL dessen Zeitstempel automatisch auf die Uhr
    DIESES PCs um. Auf demselben PC ändert sich nichts.
    """
    inlet = None
    while not stop.is_set():
        if inlet is None:
            # Stream suchen (blockiert max. 2 s), solange er noch nicht da ist
            found = resolve_byprop("name", MARKER_STREAM, timeout=2.0)
            if not found:
                continue
            inlet = StreamInlet(found[0], processing_flags=proc_clocksync)
            print(f"[Marker] verbunden mit '{MARKER_STREAM}' -> Marker gehen an die Neon")
        sample, ts = inlet.pull_sample(timeout=1.0)
        if sample is None:
            continue
        label = sample[0]
        device.send_event(label, event_timestamp_unix_ns=clock.lsl_to_neon_ns(ts))
        print(f"[Marker] an Neon weitergeleitet: '{label}'")


def run_safely(worker, name, *args):
    """Fehler in einem Thread anzeigen, statt ihn still sterben zu lassen."""
    try:
        worker(*args)
    except Exception as e:
        print(f"\n!!! [{name}] Thread beendet wegen Fehler: {type(e).__name__}: {e}")


# =============================================================================
# 5) HAUPTPROGRAMM
# =============================================================================

def main():
    print("Suche Neon im Netzwerk ...")
    device = discover_one_device(max_search_duration_seconds=10)
    if device is None:
        print("Keine Neon gefunden. Gleiches WLAN? Companion App offen?")
        return
    print(f"Verbunden: {device}")

    clock = ClockMapper(device)
    print(f"Uhren-Offset Handy<->PC: {clock.offset_ns / 1e6:.2f} ms "
          f"(wird alle {OFFSET_INTERVAL_S} s neu gemessen)")
    stop = threading.Event()

    jobs = [(eye_event_worker, "EyeEvents", device, clock, stop),
            (offset_worker, "ClockOffset", clock, stop),
            (marker_forward_worker, "Marker", device, clock, stop)]
    if ENABLE_IMU:
        jobs.append((imu_worker, "IMU", device, clock, stop))
    threads = [threading.Thread(target=run_safely, args=job, daemon=True) for job in jobs]
    for t in threads:
        t.start()

    print("\nBridge läuft (EyeEvents" + (", IMU" if ENABLE_IMU else "") +
          ", ClockOffset, Marker-Weiterleitung).")
    print("Gaze/Pupille/Lider kommen über den eingebauten LSL-Stream der App.")
    print(f"Marker bitte in lab_markers.py eintippen – sie werden automatisch an die Neon weitergeleitet.")
    print("Hinweis: Die Neon speichert Events nur während einer laufenden AUFNAHME.")
    print("'q' + Enter (oder Strg+C) zum Beenden.\n")

    try:
        while input().strip().lower() != "q":
            pass
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        print("Beende ...")
        stop.set()
        for t in threads:
            t.join(timeout=3)
        device.close()
        print("Fertig.")


if __name__ == "__main__":
    main()
