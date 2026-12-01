r"""
load_session.py
===============
Lädt eine LabRecorder-Aufnahme (.xdf) IMMER auf dieselbe Weise, gibt eine
Übersicht aus und zeigt einen ersten Plot.

Nutzung (im Terminal, im Ordner dieses Skripts):
    pip install pyxdf numpy matplotlib
    python load_session.py "C:\Pfad\zur\aufnahme.xdf"

Oder aus einem eigenen Skript / Jupyter:
    from load_session import load_session
    data = load_session("aufnahme.xdf")
    eeg = data["16ch_EEG_Multimodal_data_stream"]
    eeg["data"]   # numpy-Array: Zeilen = Samples, Spalten = Kanäle
    eeg["t"]      # Zeitstempel in Sekunden (gemeinsame LSL-Zeitachse aller Streams)

WARUM ZWEIMAL LADEN?
--------------------
pyxdf kann Zeitstempel "dejittern" (glätten): Es nimmt an, dass ein Stream mit
fester Rate WIRKLICH gleichmäßig abgetastet wurde, und legt eine saubere Gerade
durch die Zeitstempel. Das ist richtig für Verstärker (EEG läuft quarzgenau mit
250 Hz, nur die Übertragung schwankt), aber FALSCH für die Neon, deren Rate
tatsächlich schwankt und die Samples auslässt. pyxdf kann das nur für alle
Streams gemeinsam an- oder ausschalten – also laden wir zweimal und nehmen
pro Stream die passende Variante.
"""

import sys
import numpy as np
import pyxdf

# Streams, deren Zeitstempel NICHT geglättet werden dürfen (Teil des Namens genügt)
NO_DEJITTER = ["Neon", "NeonBridge", "HRM"]   # HRM: Pakete/Herzschläge kommen unregelmäßig

# =============================================================================
# EEG-MONTAGEN (Elektrodenpositionen pro Kabel-/Kanalnummer)
# =============================================================================
# Der g.tec LSL-Send-Block schickt KEINE Kanalnamen mit. Welche Elektrode an
# welchem Kanal steckte, muss deshalb separat festgehalten werden:
#
#   1. Jede Montage bekommt hier einen NAMEN MIT VERSION (z.B. "MWL16_v1").
#      Wird eine Montage geändert -> NEUEN Namen anlegen (v2), den alten NIE
#      überschreiben. Sonst bekommen alte Aufnahmen plötzlich falsche Namen.
#   2. lab_markers.py schreibt die aktuell verwendeten Montage-Namen in die
#      Metadaten seines Streams "LabMarkers". LabRecorder speichert diese
#      Metadaten im Dateikopf jeder XDF -> die Info steckt in der Aufnahme.
#   3. load_session.py liest sie dort aus und benennt die EEG-Kanäle passend.
#
# Liste = Positionen in Kanalreihenfolge (Eintrag 1 = Ch1, Eintrag 2 = Ch2 ...).
MONTAGES = {
    # --- Aktuelle Montagen (ab November 2026) --------------------------------
    # Ziel: Mental Workload (frontales Theta, parietales Alpha), dazu Affekt (F3/F4,
    # AF3/AF4) und Gangstart (Cz). Begründung + Umsteckpläne: Doc "EEG-Montagen –
    # finales Setup" bzw. docs/Lab_Session_Setup.md.
    # Kanalreihenfolge wie im 10-20-System üblich: von vorne nach hinten, je Reihe
    # von links nach rechts. Die Crossing-Varianten tauschen nur einzelne Elektroden
    # (gleiche Kabelnummer, andere Position) -> schnell umsteckbar.
    # REF/GND stehen NICHT hier, sondern in lab_markers.py (ändern sich mit der Haube,
    # nicht mit den Positionen) und landen ebenfalls in der XDF.

    # 16ch Standard (sitzend, Labor): frontal 8 Kanäle, parietal 7, dazu Cz
    "MWL16_v1":  ["AF3", "AF4",
                  "F3", "Fz", "F4",
                  "FC3", "FCz", "FC4",
                  "Cz",
                  "P7", "P3", "Pz", "P4", "P8",
                  "PO3", "PO4"],
    # 16ch Crossing (Gangstart): Ch6 FC3 -> C3, Ch8 FC4 -> C4 (Kontrast zu Cz)
    "MWL16C_v1": ["AF3", "AF4",
                  "F3", "Fz", "F4",
                  "C3", "FCz", "C4",
                  "Cz",
                  "P7", "P3", "Pz", "P4", "P8",
                  "PO3", "PO4"],
    # 8ch Standard: echte TEILMENGE von MWL16_v1 -> das 8ch-System lässt sich aus
    # jeder 16ch-Aufnahme nachbilden (gleiche Kanäle herausnehmen)
    "MWL8_v1":   ["F3", "Fz", "F4", "FCz", "Cz", "P3", "Pz", "P4"],
    # 8ch Crossing: Ch1 F3 -> C3, Ch3 F4 -> C4; Teilmenge von MWL16C_v1
    "MWL8C_v1":  ["C3", "Fz", "C4", "FCz", "Cz", "P3", "Pz", "P4"],

    # --- Alte Montagen (Aufnahmen bis Ende Oktober 2026) ---------------------
    "LEGACY8_v0":  ["FC5", "FC6", "C3", "C4", "P3", "P4", "O1", "O2"],   # REF Ohrläppchen, GND AFz
    "LEGACY16_v0": ["Fp1", "Fp2", "F3", "Fz", "F4", "T7", "C3", "Cz",
                    "C4", "T8", "P3", "Pz", "P4", "PO7", "PO8", "Oz"],    # REF li. Mastoid, GND AFz/Stirn
}

# Welche Montage gilt, wenn eine Aufnahme KEINE Montage-Info enthält?
# (= alle Aufnahmen, bevor lab_markers.py die Info mitgeschickt hat, oder wenn
#  lab_markers.py nicht lief). Schlüssel = Präfix des Streamnamens.
DEFAULT_MONTAGE = {"8ch": "LEGACY8_v0", "16ch": "LEGACY16_v0"}


def multimodal_map(eeg_pos):
    """
    Kanalliste der Multimodal-Simulink-Modelle (Mux-Reihenfolge), für N EEG-Kanäle:
        N   x OSCAR      | 1 Artifact Level | N x Notch+HP | N x Raw
        3   x Acc (Nautilus)  | Trigger | GSR | SpO2 | HR | PPG
    Gesamt = 3N + 9  ->  16 Kanäle: 57,  8 Kanäle: 33.
    """
    return ([f"{p}_oscar" for p in eeg_pos] + ["oscar_artifact"]
            + [f"{p}_notchhp" for p in eeg_pos] + [f"{p}_raw" for p in eeg_pos]
            + ["acc_x", "acc_y", "acc_z", "trigger", "gsr", "spo2", "hr", "ppg"])


def eeg_only_map(eeg_pos):
    """
    Kanalliste der reinen EEG-Modelle (ohne Physio), für N EEG-Kanäle:
        N x OSCAR | 1 Artifact Level | N x Notch+HP | N x Raw | 3 x Acc | Trigger
    Gesamt = 3N + 5  ->  8 Kanäle: 29,  16 Kanäle: 53.
    """
    return ([f"{p}_oscar" for p in eeg_pos] + ["oscar_artifact"]
            + [f"{p}_notchhp" for p in eeg_pos] + [f"{p}_raw" for p in eeg_pos]
            + ["acc_x", "acc_y", "acc_z", "trigger"])


def _montage_info(info):
    """
    Liest Montage, Referenz und GND aus den Metadaten eines Streams (lab_markers.py
    legt sie dort ab). Ergebnis z.B.
        ({"8ch": "MWL8_v1", "16ch": "MWL16_v1"},
         {"8ch": {"ref": "earclip_left", "gnd": "AFz"}, "16ch": {...}})
    oder ({}, {}), wenn der Stream nichts davon enthält.

    So sieht das in der XDF aus (pyxdf packt jede Ebene in eine Liste):
        info["desc"][0]["montage"][0]["eeg16"][0]      ->  "MWL16_v1"
        info["desc"][0]["montage"][0]["eeg16_ref"][0]  ->  "mastoid_left"
    """
    try:
        m = info["desc"][0]["montage"][0]
    except (KeyError, IndexError, TypeError):
        return {}, {}

    def field(key):
        """Ein Feld lesen, None wenn es fehlt."""
        try:
            return m[key][0]
        except (KeyError, IndexError, TypeError):
            return None

    montage, electrodes = {}, {}
    for system in ("8ch", "16ch"):
        key = f"eeg{system[:-2]}"                       # "8ch" -> Feld "eeg8"
        if field(key):
            montage[system] = field(key)
            electrodes[system] = {"ref": field(f"{key}_ref"), "gnd": field(f"{key}_gnd")}
    return montage, electrodes


def gtec_labels(name, n_channels, montage):
    """
    Kanalnamen für einen g.tec-Stream (die Streams selbst schicken keine Namen).

    name       : Streamname, z.B. "16ch_EEG_Multimodal_data_stream"
    n_channels : tatsächliche Kanalzahl in der XDF
    montage    : {"8ch": Montage-Name, "16ch": Montage-Name}
    Gibt None zurück, wenn es kein g.tec-Stream ist.

    Ablauf:
      1. Aufbau aus dem Namen:  "EEG_Multimodal" -> 3N + 9,  "Nautilus_EEG" -> 3N + 5
      2. N (EEG-Kanalzahl) aus der Gesamtzahl zurückrechnen
      3. Positionen aus der Montage holen (System = Namenspräfix "8ch"/"16ch");
         passt die Montage nicht zu N -> Ersatznamen ch1..chN + Warnung
    """
    if "EEG_Multimodal" in name:
        layout, extra = multimodal_map, 9
    elif "Nautilus_EEG" in name:
        layout, extra = eeg_only_map, 5
    else:
        return None                                       # kein g.tec-Stream
    if (n_channels - extra) % 3 != 0:
        print(f"WARNUNG: {name} hat {n_channels} Kanäle – passt nicht zu 3N+{extra}. "
              f"Simulink-Mux geändert? Behalte Ersatznamen.")
        return None
    n = (n_channels - extra) // 3                         # z.B. (57 - 9) / 3 = 16
    system = name.split("_")[0]                           # "16ch_EEG_..." -> "16ch"
    mont_name = montage.get(system)
    positions = MONTAGES.get(mont_name)
    if positions is None or len(positions) != n:
        print(f"WARNUNG: Für {name} ({n} EEG-Kanäle) passt keine Montage "
              f"(gefunden: {mont_name}). Nutze ch1..ch{n}.")
        positions = [f"ch{i}" for i in range(1, n + 1)]
    return layout(positions)


# Was im Schnellplot gezeigt wird: pro Stream eine Liste von PANELS, jedes Panel
# eine Liste von Kanalnamen. Getrennte Panels, weil Kanäle völlig verschiedene
# Größenordnungen haben (Gaze ~1000 px vs. Pupille ~4 mm -> in einem Panel wäre
# die Pupille eine flache Linie bei 0).
PLOT_PANELS = {
    "Nautilus_EEG_data_stream": [["EEG*"]],   # reine EEG-Modelle (8ch/16ch): erster Notch+HP-Kanal
    # Für beide Multimodal-Modelle (16ch und 8ch): "EEG*" = erster Notch+HP-Kanal,
    # egal ob er ch1_notchhp oder FC5_notchhp heißt
    "EEG_Multimodal": [["EEG*"], ["gsr"], ["spo2"], ["hr"], ["ppg"], ["trigger"]],
    "Neon Gaze": [["x", "y"],
                  ["PupilDiameter_left", "PupilDiameter_right"],
                  ["EyelidApertureLeft_left", "EyelidApertureRight_right"]],
    "NeonBridge_IMU": [["accel_x", "accel_y", "accel_z"]],
    "HRM_HeartRate": [["hr_bpm"]],
    "HRM_RR": [["rr_ms"]],
}

# Streams, die im Schnellplot NICHT gezeigt werden (Teil des Namens genügt):
#   ClockOffset = nur Technik (Uhren-Abgleich), EyeEvents = Ereignisliste, keine Kurve
PLOT_SKIP = ["ClockOffset", "EyeEvents", "PCClock", "MQTT"]

# Spaltenaufteilung im Plot: Streams, deren Name einen dieser Teile enthält,
# kommen in die RECHTE Spalte (Eye-Tracking), alle anderen in die linke (EEG/Physio).
PLOT_RIGHT_COLUMN = ["Neon"]
# Einzelne KANÄLE, die unabhängig vom Stream in die rechte Spalte sollen
# (z.B. der Trigger, damit beide Spalten gleich lang sind). Landen dort ganz unten.
PLOT_RIGHT_CHANNELS = ["trigger"]

# Kurze, lesbare Panel-Titel pro Kanal (sonst wird der Kanalname angezeigt)
PLOT_TITLES = {
    # EEG-Kanäle (z.B. "Fz_notchhp") bekommen ihren Titel automatisch, siehe quick_plot
    "gsr": "GSR", "spo2": "SpO2 [%]", "hr": "Herzrate [bpm]", "ppg": "PPG", "trigger": "Trigger",
    "x": "Gaze x/y [px]", "PupilDiameter_left": "Pupille L/R [mm]",
    "EyelidApertureLeft_left": "Lidöffnung L/R [mm]", "accel_x": "Kopf-Beschleunigung (Neon IMU) [g]",
    "hr_bpm": "Herzrate Brustgurt [bpm]", "rr_ms": "RR-Intervalle Brustgurt [ms]",
}


def _labels(info):
    """Kanalnamen aus den Stream-Metadaten lesen (falls vorhanden)."""
    try:
        chans = info["desc"][0]["channels"][0]["channel"]
        labels = []
        for c in chans:
            lab = c["label"][0]
            # Neon: "PupilDiameter" gibt es für links UND rechts -> Auge anhängen
            if "eye" in c and c["eye"][0] in ("left", "right"):
                lab = f"{lab}_{c['eye'][0]}"
            labels.append(lab)
        return labels
    except (KeyError, IndexError, TypeError):
        n = int(info["channel_count"][0])
        return [f"ch{i+1}" for i in range(n)]   # Ersatznamen, wenn keine Metadaten da sind


def _marker_source(stream_name):
    """Kurzname der Marker-Quelle für die 'source'-Spalte."""
    if "Neon Events" in stream_name:
        return "Neon"        # Events der Neon (eigene + per send_event kopierte Marker)
    if stream_name == "LabMarkers" or "NeonBridge_Markers" in stream_name:
        return "PC"          # lab_markers.py (bzw. ältere Aufnahmen: Bridge-Terminal)
    if "HRM_MQTT" in stream_name:
        return "MQTT"        # Nachrichten der Fahrsimulation (über hrm_lsl_bridge.py)
    return stream_name       # andere Quellen (später z.B. PsychoPy/Unity) mit vollem Namen


def merge_markers(session, tolerance_s=0.02):
    """
    Führt ALLE Marker-Streams zu EINER Liste zusammen.

    Warum? Derselbe Marker steckt oft doppelt in der Aufnahme: einmal im
    PC-Marker-Stream und einmal als Kopie in den Neon-Events. Die Redundanz ist
    in der XDF gewollt (fehlt die Neon-Aufnahme, sind die PC-Marker trotzdem da),
    soll aber in der Auswertung nicht verwirren.

    Regel: Gleicher Text innerhalb von tolerance_s (Standard 20 ms) = derselbe
    Marker -> nur EINMAL behalten. Zeitstempel kommt dann von der nicht-Neon-
    Quelle (PC/Paradigma = Referenz), 'source' zeigt alle Quellen, z.B. "PC+Neon".
    Marker, die es nur in einer Quelle gibt (z.B. 'recording.begin'), bleiben.
    """
    # 1) Alle Marker aller Marker-Streams in eine flache Liste: (Zeit, Text, Quelle)
    items = []
    for name, s in session.items():
        if s["markers"]:
            src = _marker_source(name)
            items += [(float(t), label, src) for t, label in zip(s["t"], s["data"])]
    items.sort(key=lambda x: x[0])                          # zeitlich sortieren

    # 2) Duplikate zusammenfassen
    merged = []                                             # Einträge: [Zeit, Text, {Quellen}]
    for t, label, src in items:
        dup = next((m for m in reversed(merged)             # rückwärts: nur die letzten sind nah
                    if m[1] == label and abs(m[0] - t) <= tolerance_s), None)
        if dup is None:
            merged.append([t, label, {src}])
        else:
            dup[2].add(src)
            if src != "Neon":                               # Nicht-Neon-Zeitstempel bevorzugen
                dup[0] = t

    order = {"PC": 0, "Neon": 2}                            # Anzeige-Reihenfolge in 'source'
    return {
        "t":       np.array([m[0] for m in merged]),
        "data":    [m[1] for m in merged],
        "source":  ["+".join(sorted(m[2], key=lambda x: order.get(x, 1))) for m in merged],
        "labels":  ["label"],
        "type":    "Markers",
        "srate":   0.0,
        "markers": True,
    }


class Session(dict):
    """Ein normales Dict {Streamname: {...}} – plus das Startdatum der Aufnahme
    aus dem XDF-Dateikopf (Attribut .header_datetime, Auflösung 1 s).
    Wird nur als grobe Rückfall-Lösung für die Uhrzeit gebraucht."""
    header_datetime = None
    montage = None          # {"8ch": ..., "16ch": ...} – welche Montage verwendet wurde
    electrodes = None       # {"8ch": {"ref": ..., "gnd": ...}, ...} – Referenz/Masse laut Aufnahme


def load_session(path, merge=True, montage=None):
    """Gibt ein Dict {Streamname: {...}} zurück, alle Zeitstempel auf EINER Zeitachse.

    merge=True (Standard): alle Marker-Streams werden zu EINEM Eintrag "Markers"
    zusammengeführt (siehe merge_markers). merge=False: Marker-Streams einzeln
    so, wie sie in der XDF stehen (z.B. zur Kontrolle der Redundanz).

    montage: optional, erzwingt eine Montage, z.B. {"16ch": "MWL16_v1"} – für den
    Fall, dass die Info in der Aufnahme fehlt oder falsch ist.
    Reihenfolge: 1. dieses Argument  2. Info in der XDF (von lab_markers.py)
                 3. DEFAULT_MONTAGE (alte Montagen)
    """
    # synchronize_clocks=True: die von LabRecorder gemessenen Uhren-Offsets anwenden
    # -> alle Geräte (PC, Handy ...) landen auf derselben Zeitachse
    with_dj, header = pyxdf.load_xdf(path, synchronize_clocks=True, dejitter_timestamps=True)
    no_dj, _   = pyxdf.load_xdf(path, synchronize_clocks=True, dejitter_timestamps=False)
    raw_by_name = {s["info"]["name"][0]: s for s in no_dj}

    # --- Montage bestimmen (vor der Kanalbenennung) ---------------------------
    used = dict(DEFAULT_MONTAGE)                       # 3. Rückfall: alte Montagen
    from_file, electrodes = {}, {}
    for s in with_dj:                                  # 2. Info aus der Aufnahme
        m, e = _montage_info(s["info"])
        from_file.update(m)
        electrodes.update(e)
    used.update(from_file)
    used.update(montage or {})                         # 1. Argument hat Vorrang
    if not from_file and not montage:
        print(f"HINWEIS: Keine Montage-Info in der Aufnahme -> nehme alte Montagen {DEFAULT_MONTAGE}.")

    session = Session()
    session.montage = used
    session.electrodes = electrodes                    # REF/GND je System (leer bei alten Aufnahmen)
    for s in with_dj:
        info = s["info"]
        name = info["name"][0]
        # Für unregelmäßige Streams die NICHT geglättete Variante nehmen
        if any(key in name for key in NO_DEJITTER):
            s = raw_by_name[name]
        is_string = info["channel_format"][0] == "string"
        labels = _labels(info)
        # g.tec-Streams haben keine Kanalnamen -> aus Montage + Mux-Aufbau erzeugen
        g_labels = None if is_string else gtec_labels(name, len(labels), used)
        if g_labels is not None:
            labels = g_labels
        session[name] = {
            "t":       np.asarray(s["time_stamps"]),
            # Marker-Streams bleiben eine Liste von Texten, Daten werden ein Zahlen-Array
            "data":    [v[0] for v in s["time_series"]] if is_string else np.asarray(s["time_series"]),
            "labels":  labels,
            "type":    info["type"][0],
            "srate":   float(info["nominal_srate"][0]),   # 0 = unregelmäßig
            "markers": is_string,
        }

    if merge and any(s["markers"] for s in session.values()):
        combined = merge_markers(session)
        # einzelne Marker-Streams entfernen, kombinierten Eintrag hinzufügen
        kept = Session({n: s for n, s in session.items() if not s["markers"]})
        kept["Markers"] = combined
        kept.montage = session.montage
        kept.electrodes = session.electrodes
        session = kept
    # Startzeit der Aufnahme aus dem Dateikopf (z.B. '2026-10-26T08:52:43+0100')
    try:
        from datetime import datetime
        session.header_datetime = datetime.strptime(header["info"]["datetime"][0], "%Y-%m-%dT%H:%M:%S%z")
    except (KeyError, IndexError, ValueError):
        session.header_datetime = None
    return session


def wallclock_unix(session, lsl_times):
    """
    Rechnet LSL-Zeitpunkte in echte Uhrzeit (PC-Wanduhr) um – als Unix-Sekunden.
    Gibt (unix_array, exakt) zurück, oder (None, False), wenn es gar keine
    Uhrzeit-Information gibt.

    1. GENAU (exakt=True): Der Stream 'NeonBridge_ClockOffset' enthält alle ~60 s
       ein WERTEPAAR – LSL-Zeit (Zeitstempel des Samples) und PC-Uhrzeit im selben
       Moment (Kanal 'pc_unix_s'). Für jeden Zeitpunkt nehmen wir das zeitlich
       nächste Paar:   Uhrzeit = pc_unix_s_Paar + (LSL-Zeit - LSL-Zeit_Paar)
       (Nächstes statt erstes Paar: fängt ab, falls die PC-Uhr während der
       Aufnahme per Internet-Zeitabgleich nachgestellt wurde.)
    2. UNGEFÄHR (exakt=False): Ohne Bridge gibt es keine Wertepaare. Dann nehmen
       wir die Startzeit aus dem XDF-Dateikopf (Klick auf "Start" in LabRecorder,
       nur auf 1 s genau) und setzen sie mit dem frühesten Zeitstempel gleich.
       Genauigkeit: ca. ±1–2 s – reicht zur Orientierung, nicht für Synchronisation.
    """
    lsl_times = np.atleast_1d(np.asarray(lsl_times, dtype=float))
    # Wertepaare aus ALLEN Streams sammeln, die einen Kanal 'pc_unix_s' haben
    # (NeonBridge_ClockOffset, HRM_PCClock, später ggf. Paradigma-Skript). Alle
    # beziehen sich auf dieselbe PC-Uhr -> können gemeinsam genutzt werden.
    pl, pu = [], []
    for n, st in session.items():
        if not st["markers"] and "pc_unix_s" in st["labels"] and len(st["t"]):
            pl.append(np.asarray(st["t"]))
            pu.append(st["data"][:, st["labels"].index("pc_unix_s")])
    if pl:
        pair_lsl = np.concatenate(pl)
        order = np.argsort(pair_lsl)                       # zeitlich sortieren
        pair_lsl, pair_unix = pair_lsl[order], np.concatenate(pu)[order]
        # Index des nächsten Paares für ALLE Zeitpunkte auf einmal (schnell, auch für 100k Samples):
        # searchsorted liefert das Paar direkt danach, dann prüfen, ob das davor näher ist
        k = np.clip(np.searchsorted(pair_lsl, lsl_times), 1, len(pair_lsl) - 1) if len(pair_lsl) > 1 \
            else np.zeros(len(lsl_times), dtype=int)
        if len(pair_lsl) > 1:
            before_closer = (lsl_times - pair_lsl[k - 1]) < (pair_lsl[k] - lsl_times)
            k = k - before_closer.astype(int)
        return pair_unix[k] + (lsl_times - pair_lsl[k]), True

    hdr = getattr(session, "header_datetime", None)
    if hdr is not None:
        t0 = min(s["t"][0] for s in session.values() if len(s["t"]))   # frühester Zeitstempel
        return hdr.timestamp() + (lsl_times - t0), False
    return None, False


def lsl_to_wallclock(session, lsl_times):
    """Wie wallclock_unix, aber als Liste von datetime-Objekten (lokale Zeitzone).
    Gibt None zurück, wenn keine Uhrzeit-Information vorhanden ist."""
    from datetime import datetime
    unix, _ = wallclock_unix(session, lsl_times)
    if unix is None:
        return None
    return [datetime.fromtimestamp(u).astimezone() for u in unix]


def format_wallclock(unix_array):
    """Unix-Sekunden -> lesbarer Text 'JJJJ-MM-TT hh:mm:ss.mmm' (lokale Zeit)."""
    from datetime import datetime
    return [datetime.fromtimestamp(u).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] for u in unix_array]


def overview(session):
    """Kurze Übersicht pro Stream: Samples, Dauer, Rate, Lücken, ggf. Marker."""
    if getattr(session, "montage", None):
        print(f"EEG-Montage: {session.montage}")
        if getattr(session, "electrodes", None):
            print(f"REF/GND:     {session.electrodes}")
    for name, s in session.items():
        t = s["t"]
        print(f"\n=== {name}  (Typ {s['type']}, nominal {s['srate']:g} Hz) ===")
        print(f"  Kanäle: {len(s['labels'])}  ->  {s['labels'][:6]}{' ...' if len(s['labels']) > 6 else ''}")
        print(f"  Samples: {len(t)}")
        if s["markers"]:
            # Wenn Wertepaare vorhanden sind: zusätzlich die echte Uhrzeit anzeigen
            unix, exact = wallclock_unix(session, t) if len(t) else (None, False)
            walls = format_wallclock(unix) if unix is not None else None
            for i, (ti, label) in enumerate(zip(t, s["data"])):
                # "~" vor der Uhrzeit = nur ungefähr (aus Dateikopf, ±1–2 s)
                wall = f"   ({'' if exact else '~'}{walls[i]})" if walls else ""
                src = f"   [{s['source'][i]}]" if "source" in s else ""   # nur bei zusammengeführten Markern
                print(f"    {ti:10.3f} s{wall}   {label}{src}")
        elif len(t) > 1:
            dt = np.diff(t)
            print(f"  Dauer: {t[-1]-t[0]:.1f} s,  effektive Rate: {(len(t)-1)/(t[-1]-t[0]):.2f} Hz,"
                  f"  größte Lücke: {dt.max()*1000:.1f} ms")


def export_csv(session, out_dir, german_excel=True):
    """
    Schreibt jeden Stream als eigene CSV-Datei (zum Anschauen in Excel o.ä.).
    Spalte 1 = echte Uhrzeit (PC-Wanduhr, 'JJJJ-MM-TT hh:mm:ss.mmm') – heißt
               'wallclock' (genau, aus Bridge-Wertepaaren) oder 'wallclock_approx'
               (nur ±1–2 s, aus dem XDF-Dateikopf, wenn keine Bridge lief),
    Spalte 2 = Zeit in Sekunden ab Aufnahmebeginn (gemeinsamer Nullpunkt aller Streams),
    Spalte 3 = originaler LSL-Zeitstempel, danach die Kanäle mit Namen.
    Ein Stream pro Datei, weil jeder Stream seine eigene Rate und eigene Zeitpunkte
    hat – in EINER Tabelle müsste man sie künstlich auf ein Raster zwingen.
    """
    import os, csv
    os.makedirs(out_dir, exist_ok=True)
    # Deutsches Excel erwartet ";" als Trenner und "," als Dezimalzeichen.
    # Mit german_excel=False entsteht eine "internationale" CSV ("," und ".")
    # – die ist besser, wenn die Datei in Python/MATLAB weiterverarbeitet wird.
    sep = ";" if german_excel else ","

    def fmt(v):
        """Zahl -> Text, ggf. mit Dezimalkomma. Texte (Marker) bleiben unverändert."""
        if isinstance(v, str):
            return v
        txt = repr(float(v))                    # volle Genauigkeit, kein Runden
        return txt.replace(".", ",") if german_excel else txt

    t0 = min(s["t"][0] for s in session.values() if len(s["t"]))
    for name, s in session.items():
        # Dateiname: Streamname ohne Zeichen, die Windows nicht mag
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in name)
        path = os.path.join(out_dir, f"{safe}.csv")
        with open(path, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, delimiter=sep)
            has_src = "source" in s                     # zusammengeführte Marker: Quelle mitschreiben
            # Uhrzeit für ALLE Zeilen auf einmal berechnen (schnell)
            unix, exact = wallclock_unix(session, s["t"]) if len(s["t"]) else (None, False)
            walls = format_wallclock(unix) if unix is not None else [""] * len(s["t"])
            wall_col = "wallclock" if exact else "wallclock_approx"
            w.writerow([wall_col, "time_s", "lsl_timestamp"] + s["labels"]
                       + (["source"] if has_src else []))
            for i, t in enumerate(s["t"]):
                values = [s["data"][i]] if s["markers"] else list(s["data"][i])
                extra = [s["source"][i]] if has_src else []
                w.writerow([walls[i], fmt(t - t0), fmt(t)] + [fmt(v) for v in values] + extra)
        print(f"  -> {path}  ({len(s['t'])} Zeilen)")


def quick_plot(session):
    """
    Schnellplot in ZWEI Spalten: links EEG/Physio, rechts Eye-Tracking (siehe
    PLOT_RIGHT_COLUMN). Welche Kanäle pro Stream gezeigt werden: PLOT_PANELS.
    Technische Streams (PLOT_SKIP) werden ausgelassen. Marker = graue Linien.
    """
    import matplotlib.pyplot as plt

    marker_streams = [s for s in session.values() if s["markers"]]
    data_streams = {n: s for n, s in session.items()
                    if not s["markers"] and len(s["t"]) and not any(k in n for k in PLOT_SKIP)}
    # gemeinsamer Nullpunkt = frühester Zeitstempel aller Streams -> "Sekunden ab Start"
    t0 = min(s["t"][0] for s in session.values() if len(s["t"]))

    # Panels sammeln und auf zwei Spalten verteilen: (Stream, [Kanalnamen])
    columns = {0: [], 1: []}
    for name, s in data_streams.items():
        groups = next((g for key, g in PLOT_PANELS.items() if key in name), None)
        if groups is None:                                  # unbekannter Stream: erste 3 Kanäle
            groups = [s["labels"][:3]]
        # Platzhalter "EEG*" -> erster Kanal, der auf "_notchhp" endet (8ch oder 16ch)
        first_eeg = next((c for c in s["labels"] if c.endswith("_notchhp")), None)
        groups = [[first_eeg if c == "EEG*" else c for c in g] for g in groups]
        stream_col = 1 if any(k in name for k in PLOT_RIGHT_COLUMN) else 0
        for g in groups:
            missing = [c for c in g if c not in s["labels"]]
            if missing:                                     # Tippfehler/Umbenennung sichtbar machen
                print(f"HINWEIS Plot: {missing} gibt es im Stream '{name}' nicht -> "
                      f"Namen in PLOT_PANELS an die Kanalnamen anpassen.")
            g = [c for c in g if c in s["labels"]]          # nur vorhandene Kanäle
            if g:
                # Kanal-Ausnahme (PLOT_RIGHT_CHANNELS) hat Vorrang vor der Stream-Zuordnung
                col = 1 if any(c in PLOT_RIGHT_CHANNELS for c in g) else stream_col
                columns[col].append((s, g))
    # Rechte Spalte sortieren: Gaze-Panels zuerst, dann IMU, verschobene Einzelkanäle
    # (z.B. Trigger) ganz unten. Stabile Sortierung -> sonst bleibt die Reihenfolge.
    def right_order(panel):
        chans = panel[1]
        if any(c in PLOT_RIGHT_CHANNELS for c in chans):
            return 2
        if "x" in chans or chans[0].startswith(("Pupil", "Eyelid")):
            return 0
        return 1
    columns[1].sort(key=right_order)
    if not columns[1]:                                      # nur eine Gerätegruppe -> 1 Spalte
        columns = {0: columns[0]}
    n_cols = len(columns)
    n_rows = max(len(p) for p in columns.values())

    fig, axes = plt.subplots(n_rows, n_cols, figsize=(8 * n_cols, 1.7 * n_rows + 1),
                             sharex=True, squeeze=False, constrained_layout=True)
    for col, panels in columns.items():
        for row in range(n_rows):
            ax = axes[row, col]
            if row >= len(panels):                          # leere Plätze ausblenden
                ax.axis("off")
                continue
            s, chans = panels[row]
            for c in chans:
                k = s["labels"].index(c)
                ax.plot(s["t"] - t0, s["data"][:, k], lw=0.5, label=c)
            for m in marker_streams:                        # Marker dezent als graue Linien
                for ti in m["t"]:
                    ax.axvline(ti - t0, color="0.6", ls="--", lw=0.6, zorder=0)
            title = PLOT_TITLES.get(chans[0], ", ".join(chans))
            if chans[0].endswith("_notchhp"):              # EEG: Position aus dem Namen
                title = f"EEG {chans[0][:-8]} (Notch+HP) [µV]"
            ax.set_title(title, fontsize=9, loc="left")
            ax.tick_params(labelsize=7)
            if len(chans) > 1:                              # Legende nur bei mehreren Kurven
                ax.legend(fontsize=6, loc="upper right", ncol=len(chans), frameon=False)
            if row == len(panels) - 1:                      # unterstes Panel der Spalte: x-Achse beschriften
                ax.tick_params(labelbottom=True)
                ax.set_xlabel("Zeit seit Aufnahmebeginn [s]", fontsize=8)
    plt.show()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit('Nutzung: python load_session.py "pfad\\zur\\datei.xdf"')
    sess = load_session(sys.argv[1])
    overview(sess)
    # Optional: zweites Argument "csv" -> CSVs in einen Ordner neben der XDF-Datei
    #   python load_session.py "aufnahme.xdf" csv
    if len(sys.argv) > 2 and sys.argv[2].lower() == "csv":
        import os
        out = os.path.splitext(sys.argv[1])[0] + "_csv"
        print(f"\nExportiere CSVs nach {out}:")
        export_csv(sess, out)
    quick_plot(sess)