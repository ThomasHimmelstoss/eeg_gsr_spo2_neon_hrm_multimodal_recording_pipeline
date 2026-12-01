"""
lab_markers.py
==============

Zentrale Marker-Eingabe für ALLE Laborsessions – unabhängig davon, welche
Geräte laufen (EEG, Physio, HRM-Gurt, Neon ...).

ERZEUGTE LSL-STREAMS
--------------------
  1. "LabMarkers"          – jeder eingetippte Marker (Text), Zeitstempel = Moment
                             des Enter-Drückens (LSL-Zeit dieses PCs)
  2. "LabMarkers_PCClock"  – alle 60 s ein Wertepaar LSL-Zeit <-> PC-Uhrzeit
                             -> load_session.py zeigt damit EXAKTE Uhrzeiten,
                                egal welche Geräte in der Session laufen

ZUSAMMENSPIEL MIT DER NEON
--------------------------
Dieses Skript spricht NICHT selbst mit der Neon. Läuft neon_lsl_bridge.py, hört
die Bridge auf den Stream "LabMarkers" und leitet jeden Marker (mit passend
umgerechnetem Zeitstempel) per send_event an die Neon weiter -> der Marker landet
auch in der nativen Neon-Aufnahme. Ohne Neon passiert einfach nichts davon.

EEG-MONTAGE
-----------
Die g.tec-Streams schicken keine Kanalnamen mit. Deshalb schreibt dieses Skript
die Namen der verwendeten Montagen (MONTAGE_8CH / MONTAGE_16CH unten) in die
Metadaten des Streams "LabMarkers". LabRecorder speichert sie im Kopf der XDF,
load_session.py benennt damit die EEG-Kanäle (Positionen: MONTAGES dort).
-> Vor jeder Session prüfen, ob die Einträge unten zur gesteckten Haube passen!
   Neue Montage = in load_session.py MONTAGES ergänzen + hier eintragen.

SPÄTER
------
Ein Paradigma-Skript (PsychoPy, Unity ...) kann dieses Skript ersetzen, indem es
einen Marker-Stream mit demselben Namen "LabMarkers" sendet – die Neon-Bridge und
load_session.py funktionieren dann unverändert weiter.

Installation:  pip install pylsl
Start:         python lab_markers.py      Marker eintippen + Enter, 'q' = Ende
"""

import threading
import time

from pylsl import StreamInfo, StreamOutlet, local_clock, IRREGULAR_RATE, cf_string, cf_double64

STREAM_NAME        = "LabMarkers"      # Name, auf den die Neon-Bridge hört – NICHT ändern
SOURCE_ID          = "lab_markers_v1"  # eindeutige ID -> LabRecorder erkennt Stream wieder
PCCLOCK_INTERVAL_S = 60                # alle X s ein Wertepaar LSL-Zeit <-> PC-Uhrzeit

# Verwendete EEG-Montagen (Namen aus MONTAGES in load_session.py).
# Gilt nur für Systeme, die in der Session laufen – der andere Eintrag stört nicht.
#   Standard:  MWL8_v1  / MWL16_v1   (Mental Workload, sitzend)
#   Crossing:  MWL8C_v1 / MWL16C_v1  (Gangstart: C3/C4 statt F3/F4 bzw. FC3/FC4)
MONTAGE_8CH  = "MWL8_v1"
MONTAGE_16CH = "MWL16_v1"

# Referenz und Masse (GND) je System. Getrennt von der Montage, weil sie von der
# Haube abhängen, nicht von den Positionen (z.B. nach Upgrade des 16ch auf die
# Gel-Haube: REF_16CH = "earclip_left").
REF_8CH,  GND_8CH  = "earclip_left", "AFz"
REF_16CH, GND_16CH = "mastoid_left", "AFz"

def make_outlet(name, stype, channels, fmt, montage=False):
    """LSL-Stream mit Kanalnamen + Einheiten in den Metadaten anlegen.
    montage=True: zusätzlich die EEG-Montage-Namen in die Metadaten schreiben."""
    info = StreamInfo(name=name, type=stype, channel_count=len(channels),
                      nominal_srate=IRREGULAR_RATE, channel_format=fmt,
                      source_id=f"{SOURCE_ID}_{name}")
    if montage:
        # Ergibt im XDF-Kopf:
        #   <desc><montage><eeg8>MWL8_v1</eeg8><eeg8_ref>earclip_left</eeg8_ref> ... </montage></desc>
        m = info.desc().append_child("montage")
        m.append_child_value("eeg8", MONTAGE_8CH)
        m.append_child_value("eeg8_ref", REF_8CH)
        m.append_child_value("eeg8_gnd", GND_8CH)
        m.append_child_value("eeg16", MONTAGE_16CH)
        m.append_child_value("eeg16_ref", REF_16CH)
        m.append_child_value("eeg16_gnd", GND_16CH)
    chns = info.desc().append_child("channels")
    for label, unit in channels:
        ch = chns.append_child("channel")
        ch.append_child_value("label", label)
        ch.append_child_value("unit", unit)
    return StreamOutlet(info)


def pcclock_worker(outlet, stop):
    """Schreibt regelmäßig ein Wertepaar: Sample-Zeitstempel = LSL-Zeit,
    Wert = PC-Uhrzeit (Unix-Sekunden) im selben Moment."""
    # erst nach 10 s: LabRecorder ist dann meist schon gestartet
    # stop.wait(x) wartet x Sekunden, bricht aber sofort ab, wenn 'stop' gesetzt wird
    if stop.wait(10):
        return
    while True:
        lsl_t = local_clock()                     # beide Uhren direkt hintereinander ablesen
        unix_s = time.time_ns() / 1e9
        outlet.push_sample([unix_s], lsl_t)
        if stop.wait(PCCLOCK_INTERVAL_S):
            return


def main():
    marker_outlet = make_outlet(STREAM_NAME, "Markers", [("label", "string")], cf_string, montage=True)
    clock_outlet  = make_outlet(f"{STREAM_NAME}_PCClock", "PCClock", [("pc_unix_s", "s")], cf_double64)

    stop = threading.Event()
    threading.Thread(target=pcclock_worker, args=(clock_outlet, stop), daemon=True).start()

    print(f"Marker-Stream '{STREAM_NAME}' läuft.")
    print(f"EEG-Montage laut Skript (passt das zur Haube? sonst oben in lab_markers.py ändern):")
    print(f"   8ch:  {MONTAGE_8CH:10s} REF {REF_8CH}, GND {GND_8CH}")
    print(f"   16ch: {MONTAGE_16CH:10s} REF {REF_16CH}, GND {GND_16CH}")
    print("Marker eintippen + Enter (z.B. 'session_start'), 'q' zum Beenden.\n")
    try:
        while True:
            label = input("> ").strip()
            # Zeitstempel SOFORT nach Enter nehmen (vor allem anderen)
            t = local_clock()
            if label.lower() == "q":
                break
            if not label:
                continue
            marker_outlet.push_sample([label], t)
            print(f"   Marker '{label}' gesendet ({time.strftime('%H:%M:%S')})")
    except (KeyboardInterrupt, EOFError):
        pass
    finally:
        stop.set()
        print("Beendet.")


if __name__ == "__main__":
    main()