"""
hrm_lsl_bridge.py
=================

Brücke: BLE-Brustgurt (z.B. Garmin HRM-Dual)  -->  Lab Streaming Layer (LSL)

Basiert auf 03_BLE_HRM_data_logging.py (HCIG @ THI): gleiche BLE-Verbindung und
gleiches Auslesen der Herzfrequenz-Pakete – aber statt in eine CSV werden die
Daten als LSL-Streams gesendet, damit LabRecorder sie zusammen mit EEG, Neon usw.
in EINE XDF-Datei schreibt.

ERZEUGTE LSL-STREAMS
--------------------
  1. "HRM_HeartRate"  – 1 Sample pro BLE-Paket (~1/s):
                        hr_bpm, contact_supported, contact_detected, energy_expended
  2. "HRM_RR"         – 1 Sample pro HERZSCHLAG: rr_ms (Abstand zum vorherigen Schlag)
                        -> die Grundlage für HRV-Features (RMSSD, SDNN, LF/HF ...)
  3. "HRM_PCClock"    – alle 60 s ein Wertepaar LSL-Zeit <-> PC-Uhrzeit (pc_unix_s)
                        -> load_session.py kann damit echte Uhrzeiten anzeigen,
                           auch in Sessions ohne Neon-Bridge
  4. "HRM_MQTT"       – optional (MQTT_ENABLED): Nachrichten der Fahrsimulation
                        (MQTT-Topics) als LSL-Marker "topic | payload"

ZEITSTEMPEL (ehrlich)
---------------------
Der Gurt schickt seine Werte über Bluetooth Low Energy, ohne eigenen Zeitstempel.
Wir stempeln beim EINTREFFEN auf dem PC mit der LSL-Uhr (local_clock()).
  - HR (bpm): ist ohnehin ein gleitender Mittelwert des Gurts -> Ankunftszeit reicht.
  - RR-Intervalle: Ein Paket kann 0–3 Intervalle enthalten. Wir nehmen an, dass der
    LETZTE Schlag ungefähr beim Eintreffen des Pakets war, und rechnen die
    früheren Schläge mit den RR-Werten zurück. Absolute Genauigkeit: grob
    (BLE-Verzögerung, typ. einige 10 ms bis ~1 s, schwankend) – die ABSTÄNDE
    zwischen den Schlägen (= die RR-Werte selbst, Grundlage jeder HRV) sind
    dagegen exakt, weil sie vom Gurt gemessen werden.
  -> Für HRV über Fenster von 30 s+ völlig ausreichend; für schlaggenaue
     Zuordnung zu EEG (z.B. Heartbeat-Evoked Potentials) NICHT geeignet –
     dafür das EKG/PPG des g.tec-Systems nehmen.

Installation:  pip install bleak pylsl          (+ paho-mqtt, falls MQTT_ENABLED)
Start:         python hrm_lsl_bridge.py         Beenden: Strg+C
"""

import asyncio
import math
import threading
import time
from queue import Queue, Empty

from bleak import BleakScanner, BleakClient
from pylsl import (StreamInfo, StreamOutlet, local_clock,
                   IRREGULAR_RATE, cf_float32, cf_double64, cf_string)


# =============================================================================
# 1) KONFIGURATION
# =============================================================================

HRM_NAME_HINT    = "HRM"     # Teil des Gerätenamens (Groß/klein egal), z.B. "HRM-Dual:712900"
HRM_ADDRESS      = None      # feste BLE-Adresse, falls bekannt (schneller, eindeutig); sonst Suche
HRM_CHAR_UUID    = "00002a37-0000-1000-8000-00805f9b34fb"   # Standard "Heart Rate Measurement"
HRM_SERVICE_UUID = "0000180d-0000-1000-8000-00805f9b34fb"   # Standard "Heart Rate Service"

STREAM_PREFIX    = "HRM"
SOURCE_ID        = "hrm_lsl_bridge_v1"
PCCLOCK_INTERVAL_S = 60      # alle X s ein Wertepaar LSL-Zeit <-> PC-Uhrzeit

# Optional: Marker der Fahrsimulation über MQTT mitschneiden (wie im Original-Skript)
MQTT_ENABLED  = False        # True -> braucht: pip install paho-mqtt + erreichbaren Broker
MQTT_HOST     = "192.168.0.167"
MQTT_PORT     = 1883
MQTT_TOPICS   = ["ble/hrm/markers",
                 "Simulation/UserStudy/SituationAccepted",
                 "Simulation/UserStudy/SimulationState",
                 "Simulation/UserStudy/SituationSelected",
                 "Simulation/UserStudy/SituationRejected",
                 "Simulation/UserStudy/SituationSafe",
                 "Simulation/UserStudy/SituationReset",
                 "Simulation/UserStudy/SEARCH TASK/CircleActivated",
                 "Simulation/UserStudy/SEARCH TASK/CircleClicked"]
MQTT_USERNAME = None
MQTT_PASSWORD = None


# =============================================================================
# 2) LSL-HILFSFUNKTION
# =============================================================================

def make_outlet(name, stype, channels, fmt=cf_float32):
    """LSL-Stream mit Kanalnamen + Einheiten in den Metadaten anlegen.
    IRREGULAR_RATE: Pakete/Herzschläge kommen nicht in festem Takt."""
    info = StreamInfo(name=f"{STREAM_PREFIX}_{name}", type=stype,
                      channel_count=len(channels), nominal_srate=IRREGULAR_RATE,
                      channel_format=fmt, source_id=f"{SOURCE_ID}_{name}")
    chns = info.desc().append_child("channels")
    for label, unit in channels:
        ch = chns.append_child("channel")
        ch.append_child_value("label", label)
        ch.append_child_value("unit", unit)
    info.desc().append_child_value("manufacturer", "BLE HRM (via hrm_lsl_bridge.py)")
    return StreamOutlet(info)


# =============================================================================
# 3) BLE-PAKET AUSLESEN (aus dem Original übernommen, nur RR als Liste)
# =============================================================================

def parse_hr_measurement(p: bytes):
    """
    Zerlegt ein Paket der Standard-Charakteristik 'Heart Rate Measurement'.
    Byte 0 = Flags (welche Felder folgen), danach:
      Bit 0: HR als 8 oder 16 Bit   | Bit 1+2: Hautkontakt unterstützt/erkannt
      Bit 3: Energieverbrauch dabei | Bit 4: RR-Intervalle dabei (Einheit 1/1024 s)
    """
    f = p[0]
    i = 1
    if f & 0x01:                                   # Herzfrequenz 16 Bit
        hr = int.from_bytes(p[i:i + 2], "little"); i += 2
    else:                                          # Herzfrequenz 8 Bit
        hr = p[i]; i += 1
    energy = None
    if f & 0x08:                                   # Energieverbrauch (kJ)
        energy = int.from_bytes(p[i:i + 2], "little"); i += 2
    rr_ms = []
    if f & 0x10:                                   # 0..n RR-Intervalle
        while i + 2 <= len(p):
            rr = int.from_bytes(p[i:i + 2], "little"); i += 2
            rr_ms.append(rr / 1024.0 * 1000.0)     # 1/1024 s -> ms
    return {
        "hr": hr,
        "contact_supported": 1 if f & 0x02 else 0,
        "contact_detected":  1 if f & 0x04 else 0,
        "energy": energy,
        "rr_ms": rr_ms,
    }


# =============================================================================
# 4) GURT FINDEN
# =============================================================================

async def find_hrm():
    """Sucht 8 s nach BLE-Geräten: erst per Namensteil, dann per Herzfrequenz-Service."""
    print("Suche Brustgurt (8 s) ...")
    devices = await BleakScanner.discover(timeout=8.0)
    for d in devices:                               # 1) Name enthält HRM_NAME_HINT
        if d.name and HRM_NAME_HINT.lower() in d.name.lower():
            print(f"Gefunden: {d.name} [{d.address}]")
            return d.address
    for d in devices:                               # 2) bietet den Heart-Rate-Service an
        for src in (getattr(d, "metadata", None), getattr(d, "details", None)):
            if isinstance(src, dict) and any((u or "").lower() == HRM_SERVICE_UUID
                                             for u in src.get("uuids") or []):
                print(f"Gefunden (per Service): {d.name} [{d.address}]")
                return d.address
    return None


# =============================================================================
# 5) OPTIONAL: MQTT -> Queue (läuft in eigenem Thread, wie im Original)
# =============================================================================

def start_mqtt(queue: Queue):
    """Startet den MQTT-Client im Hintergrund; jede Nachricht landet in 'queue'."""
    import paho.mqtt.client as mqtt                # nur importieren, wenn gebraucht
    client = mqtt.Client()
    if MQTT_USERNAME and MQTT_PASSWORD:
        client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

    def on_connect(c, userdata, flags, rc):
        print(f"MQTT verbunden (Code {rc})")
        for t in MQTT_TOPICS:
            c.subscribe(t)

    def on_message(c, userdata, msg):
        # Zeitstempel SOFORT beim Empfang nehmen, nicht erst beim Weiterreichen
        payload = msg.payload.decode("utf-8", errors="replace")
        queue.put((local_clock(), msg.topic, payload))

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
    client.loop_start()                             # eigener Hintergrund-Thread von paho
    return client


def make_client(address):
    """
    BleakClient anlegen – unter Windows OHNE zwischengespeicherte Dienstliste.

    Hintergrund: Windows merkt sich die Dienste (GATT) eines BLE-Geräts. Ist dieser
    Zwischenspeicher veraltet oder unvollständig (z.B. nach Kopplung mit einem
    anderen Programm/Gerät oder einem abgebrochenen Verbindungsversuch), meldet
    bleak "Characteristic ... was not found", obwohl der Gurt sie hat.
    use_cached_services=False zwingt Windows, die Dienste neu vom Gurt zu lesen.

    Falls es trotzdem nicht klappt:
      1. Gurt in den Windows-Bluetooth-Einstellungen ENTFERNEN, falls er dort
         gekoppelt ist (bleak braucht KEINE Kopplung).
      2. Andere Verbindungen trennen: anderes Skript, Garmin-Uhr, Handy-App ...
      3. Batterie des Gurts prüfen (CR2032).
    """
    try:
        return BleakClient(address, timeout=20.0, winrt={"use_cached_services": False})
    except TypeError:
        # ältere/neuere bleak-Version oder kein Windows: Option nicht vorhanden
        return BleakClient(address, timeout=20.0)


# =============================================================================
# 6) HAUPTPROGRAMM (asyncio, weil bleak asynchron arbeitet)
# =============================================================================

async def main():
    # --- Streams anlegen ---
    hr_outlet = make_outlet("HeartRate", "HeartRate",
                            [("hr_bpm", "bpm"), ("contact_supported", "bool"),
                             ("contact_detected", "bool"), ("energy_expended", "kJ")])
    rr_outlet = make_outlet("RR", "RR", [("rr_ms", "ms")])
    clock_outlet = make_outlet("PCClock", "PCClock", [("pc_unix_s", "s")], cf_double64)

    mqtt_q, mqtt_client, mqtt_outlet = None, None, None
    if MQTT_ENABLED:
        mqtt_q = Queue()
        mqtt_outlet = make_outlet("MQTT", "Markers", [("label", "string")], cf_string)
        try:
            mqtt_client = start_mqtt(mqtt_q)
        except Exception as e:
            print(f"MQTT nicht verfügbar ({e}) – läuft ohne MQTT weiter.")

    # --- Callback: wird von bleak bei JEDEM eintreffenden Paket aufgerufen ---
    def on_notify(_, data: bytes):
        t_arrival = local_clock()                   # Ankunftszeit in LSL-Zeit
        d = parse_hr_measurement(data)
        energy = float(d["energy"]) if d["energy"] is not None else math.nan
        hr_outlet.push_sample([float(d["hr"]), float(d["contact_supported"]),
                               float(d["contact_detected"]), energy], t_arrival)

        # RR-Intervalle: letzter Schlag ≈ Ankunftszeit, frühere zurückrechnen.
        # Beispiel: rr = [810, 790] ms -> Schläge bei t-0,79 s und t
        beat_t = t_arrival
        beat_times = []
        for rr in reversed(d["rr_ms"]):
            beat_times.append(beat_t)
            beat_t -= rr / 1000.0
        for rr, bt in zip(d["rr_ms"], reversed(beat_times)):   # wieder chronologisch
            rr_outlet.push_sample([rr], bt)

        contact = "ok" if d["contact_detected"] else "KEIN KONTAKT"
        print(f"HR {d['hr']:3d} bpm | RR {['%.0f' % r for r in d['rr_ms']]} ms | Kontakt: {contact}")

    # --- Nebenaufgaben, die parallel zur BLE-Verbindung laufen ---
    async def pcclock_loop():
        """Alle PCCLOCK_INTERVAL_S ein Wertepaar LSL-Zeit <-> PC-Uhrzeit senden."""
        await asyncio.sleep(10)                     # erst nach 10 s: LabRecorder läuft dann meist
        while True:
            lsl_t = local_clock()                   # beide Uhren direkt hintereinander ablesen
            unix_s = time.time_ns() / 1e9
            clock_outlet.push_sample([unix_s], lsl_t)
            await asyncio.sleep(PCCLOCK_INTERVAL_S)

    async def mqtt_loop():
        """MQTT-Nachrichten aus der Queue als LSL-Marker weitergeben."""
        while True:
            try:
                t, topic, payload = mqtt_q.get_nowait()
                mqtt_outlet.push_sample([f"{topic} | {payload}"], t)
                print(f"MQTT-Marker: {topic} | {payload}")
            except Empty:
                await asyncio.sleep(0.05)

    side_tasks = [asyncio.create_task(pcclock_loop())]
    if mqtt_outlet is not None:
        side_tasks.append(asyncio.create_task(mqtt_loop()))

    # --- Verbinden, bei Abbruch automatisch neu verbinden ---
    address = HRM_ADDRESS
    print("HRM-LSL-Bridge läuft. Beenden mit Strg+C.\n")
    try:
        while True:
            if not address:
                address = await find_hrm()
                if not address:
                    print("Kein Gurt gefunden (angelegt? Elektroden feucht?) – neuer Versuch ...")
                    continue
            try:
                print(f"Verbinde mit {address} ...")
                async with make_client(address) as client:
                    # Prüfen, ob die Herzfrequenz-Charakteristik in der (frisch gelesenen)
                    # Dienstliste steht – sonst Liste ausgeben, damit man sieht, was da ist
                    chars = {c.uuid.lower() for svc in client.services for c in svc.characteristics}
                    if HRM_CHAR_UUID not in chars:
                        print("Herzfrequenz-Charakteristik fehlt. Gefundene Dienste:")
                        for svc in client.services:
                            print(f"   {svc.uuid}  {svc.description}")
                        raise RuntimeError("HR-Charakteristik nicht in der Dienstliste "
                                           "(siehe Hinweise in make_client)")
                    await client.start_notify(HRM_CHAR_UUID, on_notify)
                    print("Verbunden – empfange Daten.\n")
                    while client.is_connected:      # solange verbunden: einfach warten
                        await asyncio.sleep(0.5)
                print("Verbindung verloren – verbinde neu ...")
            except Exception as e:
                print(f"BLE-Fehler: {e} – neuer Versuch in 2 s ...")
                await asyncio.sleep(2.0)
    finally:
        for t in side_tasks:
            t.cancel()
        if mqtt_client is not None:
            mqtt_client.loop_stop()
            mqtt_client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nBeendet.")