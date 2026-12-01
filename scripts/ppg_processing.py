r"""
ppg_processing.py
=================
Verarbeitung des ROHEN PPG-Signals (Photoplethysmogramm) – unabhängig von den
HR-/SpO2-Ausgaben des Sensors.

ABLAUF (jede Stufe ist eine eigene Funktion, damit man sie einzeln prüfen kann)
------------------------------------------------------------------------------
  1. bandpass()            Filter 0.5–8 Hz: entfernt langsame Drift (Atmung,
                           Druckänderung) und schnelles Rauschen
  2. detect_peaks()        Herzschläge finden (Elgendi-Methode, 2013)
  3. find_feet()           Fußpunkt jeder Pulswelle (Beginn des Anstiegs)
  4. beat_quality()        Qualität JEDES Schlags:
                             a) Intervall plausibel? (300–2000 ms, ±20 % um
                                den gleitenden Median)
                             b) Form ähnlich zur typischen Pulswelle?
                                (Korrelation mit Template ≥ 0.86)
  5. window_features()     Merkmale pro Zeitfenster, NUR aus guten Schlägen
                           (HR, RMSSD, SDNN, Pulsamplitude, Anstiegszeit ...)

GRUNDIDEE ZU ARTEFAKTEN
-----------------------
Bewegungsartefakte liegen im PPG im SELBEN Frequenzbereich wie der Puls
(~0.5–3 Hz). Ein Filter kann sie deshalb nicht sauber entfernen, ohne auch den
Puls zu zerstören. Standard ist daher: Artefakte ERKENNEN und betroffene
Schläge/Fenster AUSSCHLIESSEN, statt sie "wegzufiltern".
(Echte Entfernung bräuchte z.B. einen Beschleunigungssensor direkt am Finger –
der Beschleunigungssensor des EEG-Verstärkers sitzt am Kopf und hilft hier nicht.)

Nutzung:
    python ppg_processing.py "aufnahme.xdf"              -> Übersicht + Plot (ganze Aufnahme)
    python ppg_processing.py "aufnahme.xdf" 30 60        -> Plot nur 30–60 s

    from ppg_processing import analyze_ppg, window_features
    res = analyze_ppg(t, ppg, fs=250)
    feats = window_features(res, t_start, t_end)

Benötigt: numpy, scipy, matplotlib (Plot), load_session.py (nur für die Kommandozeile)
"""

import numpy as np
from scipy.signal import butter, sosfiltfilt

# -----------------------------------------------------------------------------
# Parameter (hier zentral, damit man sie leicht anpassen kann)
# -----------------------------------------------------------------------------
BAND_HZ        = (0.5, 8.0)  # Bandpass: 0.5 Hz = 30 bpm (untere Grenze), 8 Hz behält die Pulsform
FILTER_ORDER   = 3           # Butterworth-Ordnung (vorwärts+rückwärts -> effektiv doppelt, keine Phasenverschiebung)
W_PEAK_S       = 0.111       # Elgendi: Fenster für "Peak-Welle" (~Breite des systolischen Gipfels)
W_BEAT_S       = 0.667       # Elgendi: Fenster für "Schlag-Welle" (~Dauer eines Schlags)
BETA           = 0.02        # Elgendi: Offset der Schwelle
MIN_IBI_MS     = 300         # kürzestes plausibles Intervall (= 200 bpm)
MAX_IBI_MS     = 2000        # längstes plausibles Intervall (= 30 bpm)
IBI_TOL        = 0.20        # erlaubte Abweichung vom gleitenden Median (±20 %)
MEDIAN_BEATS   = 11          # Anzahl Schläge für den gleitenden Median
TEMPLATE_R_MIN = 0.86        # Mindest-Korrelation mit dem Template (Orphanidou et al. 2015)


# =============================================================================
# 1. Filter
# =============================================================================
def bandpass(x, fs, band=BAND_HZ, order=FILTER_ORDER):
    """
    Butterworth-Bandpass, vorwärts UND rückwärts angewendet (sosfiltfilt).
    Vorteil: keine Zeitverschiebung – Peaks bleiben an der richtigen Stelle.
    Das ist wichtig, weil wir später Zeitpunkte (Intervalle, Anstiegszeiten) messen.
    NaN (z.B. Lücken) werden vorher linear überbrückt, sonst wird alles NaN.
    """
    x = np.asarray(x, dtype=float).copy()
    bad = ~np.isfinite(x)
    if bad.all():
        return x
    if bad.any():                                   # Lücken linear auffüllen
        idx = np.arange(len(x))
        x[bad] = np.interp(idx[bad], idx[~bad], x[~bad])
    sos = butter(order, band, btype="bandpass", fs=fs, output="sos")
    return sosfiltfilt(sos, x)


def _moving_average(y, n):
    """Gleitender Mittelwert über n Samples (zentriert, gleiche Länge wie y)."""
    n = max(int(round(n)), 1)
    return np.convolve(y, np.ones(n) / n, mode="same")


# =============================================================================
# 2. Peak-Erkennung (Elgendi et al. 2013)
# =============================================================================
def detect_peaks(xf, fs, w_peak=W_PEAK_S, w_beat=W_BEAT_S, beta=BETA):
    """
    Findet die systolischen Gipfel (= ein Gipfel pro Herzschlag).

    Einfach erklärt: Man glättet das Signal zweimal unterschiedlich stark.
    Die schwach geglättete Kurve ("Peak-Welle") ragt bei jedem Gipfel kurz
    über die stark geglättete Kurve ("Schlag-Welle"). Jeder solche Bereich
    = ein Schlag; darin ist der höchste Punkt der Peak.

    Schritt für Schritt:
      1. y = max(x, 0)²          nur positive Teile, quadriert -> Gipfel betont,
                                 Täler ignoriert
      2. MA_peak = Mittel von y über w_peak (111 ms)  -> folgt einzelnen Gipfeln
         MA_beat = Mittel von y über w_beat (667 ms)  -> "Grundniveau" eines Schlags
      3. Schwelle = MA_beat + beta · mean(y)          (kleiner Offset gegen Rauschen)
      4. Blöcke, in denen MA_peak > Schwelle UND die mindestens w_peak lang sind
         -> in jedem Block der höchste Wert von x = Peak
      5. Peaks näher als MIN_IBI_MS -> nur den höheren behalten
    """
    y = np.clip(xf, 0, None) ** 2
    ma_peak = _moving_average(y, w_peak * fs)
    ma_beat = _moving_average(y, w_beat * fs)
    thr = ma_beat + beta * np.mean(y)

    above = ma_peak > thr
    # Anfang/Ende jedes zusammenhängenden "über der Schwelle"-Blocks finden
    edges = np.diff(above.astype(int))
    starts = np.where(edges == 1)[0] + 1
    ends = np.where(edges == -1)[0] + 1
    if above[0]:
        starts = np.r_[0, starts]
    if above[-1]:
        ends = np.r_[ends, len(xf)]

    peaks = []
    min_width = int(round(w_peak * fs))
    for a, b in zip(starts, ends):
        if b - a >= min_width:                      # zu kurze Blöcke = Rauschen
            peaks.append(a + int(np.argmax(xf[a:b])))
    peaks = np.array(peaks, dtype=int)

    # Zu dicht beieinander -> den höheren behalten
    min_dist = int(MIN_IBI_MS / 1000 * fs)
    keep = []
    for p in peaks:
        if keep and p - keep[-1] < min_dist:
            if xf[p] > xf[keep[-1]]:
                keep[-1] = p
        else:
            keep.append(p)
    return np.array(keep, dtype=int)


# =============================================================================
# 3. Fußpunkte
# =============================================================================
def find_feet(xf, peaks, fs):
    """
    Fußpunkt = tiefster Punkt VOR jedem Peak (Beginn des systolischen Anstiegs).
    Gesucht wird zwischen vorherigem Peak und aktuellem Peak, maximal 0.6 s zurück.
    Daraus: Pulsamplitude = x[Peak] − x[Fuß], Anstiegszeit = t[Peak] − t[Fuß].
    """
    feet = np.full(len(peaks), -1, dtype=int)
    max_back = int(0.6 * fs)
    for i, p in enumerate(peaks):
        lo = peaks[i - 1] if i > 0 else 0
        lo = max(lo, p - max_back)
        if p - lo >= 2:
            feet[i] = lo + int(np.argmin(xf[lo:p]))
    return feet


# =============================================================================
# 4. Qualität pro Schlag
# =============================================================================
def _rolling_median(v, n):
    """Gleitender Median (zentriert); NaN werden ignoriert."""
    half = n // 2
    out = np.full(len(v), np.nan)
    for i in range(len(v)):
        win = v[max(0, i - half): i + half + 1]
        win = win[np.isfinite(win)]
        if len(win):
            out[i] = np.median(win)
    return out


def beat_quality(xf, peaks, fs):
    """
    Bewertet jeden Schlag mit zwei unabhängigen Tests.

    a) INTERVALL-TEST (IBI = Inter-Beat-Interval = Zeit zum vorherigen Peak)
       - 300 ms ≤ IBI ≤ 2000 ms
       - IBI weicht höchstens ±20 % vom gleitenden Median (11 Schläge) ab
       -> fängt verpasste Schläge (IBI doppelt so lang) und Fehl-Peaks (halb so lang)

    b) FORM-TEST (Template-Korrelation, nach Orphanidou et al. 2015)
       - Jeder Schlag wird ausgeschnitten (vom Fuß bis kurz vor dem nächsten Fuß
         – vereinfacht: Fenster um den Peak, Länge = typisches Intervall)
       - auf eine feste Länge gebracht (Interpolation auf 100 Punkte)
       - Template = Mittelwert aller Schläge (die "typische Pulswelle")
       - Korrelation r jedes Schlags mit dem Template:
             r = Σ (a_i − ā)(b_i − b̄) / sqrt( Σ (a_i − ā)² · Σ (b_i − b̄)² )
         Schritt für Schritt: beide Kurven um ihren Mittelwert verschieben,
         Punkt für Punkt multiplizieren und aufsummieren (gleiche Richtung ->
         positiv), dann durch die "Größe" beider Kurven teilen -> r liegt
         zwischen −1 und 1, unabhängig von der Amplitude. r = 1: gleiche Form.
       - gut, wenn r ≥ 0.86
       -> fängt verformte Schläge durch Bewegung, auch wenn das Intervall passt

    Rückgabe: dict mit ibi_ms, ibi_ok, corr, shape_ok, valid (= beide Tests ok)
    """
    n = len(peaks)
    ibi = np.full(n, np.nan)
    if n > 1:
        ibi[1:] = np.diff(peaks) / fs * 1000.0
    med = _rolling_median(ibi, MEDIAN_BEATS)
    ibi_ok = ((ibi >= MIN_IBI_MS) & (ibi <= MAX_IBI_MS)
              & (np.abs(ibi - med) <= IBI_TOL * med))

    # Form-Test: Fenster um jeden Peak, -40 % bis +60 % des typischen Intervalls
    corr = np.full(n, np.nan)
    typ = np.nanmedian(ibi[ibi_ok]) if ibi_ok.any() else np.nanmedian(ibi)
    if n >= 3 and np.isfinite(typ):
        L = typ / 1000 * fs
        pre, post = int(0.4 * L), int(0.6 * L)
        segs, idx = [], []
        for i, p in enumerate(peaks):
            if p - pre >= 0 and p + post < len(xf):
                s = xf[p - pre: p + post]
                segs.append(np.interp(np.linspace(0, len(s) - 1, 100), np.arange(len(s)), s))
                idx.append(i)
        if len(segs) >= 3:
            segs = np.array(segs)
            # Template nur aus Schlägen mit plausiblem Intervall (sonst verfälschen Artefakte es)
            good = [k for k, i in enumerate(idx) if ibi_ok[i]]
            template = segs[good].mean(axis=0) if len(good) >= 3 else segs.mean(axis=0)
            for k, i in enumerate(idx):
                corr[i] = np.corrcoef(segs[k], template)[0, 1]
    shape_ok = corr >= TEMPLATE_R_MIN
    return {"ibi_ms": ibi, "ibi_ok": ibi_ok, "corr": corr,
            "shape_ok": shape_ok, "valid": ibi_ok & shape_ok}


# =============================================================================
# Gesamt-Analyse
# =============================================================================
def analyze_ppg(t, x, fs=250.0):
    """
    Komplette Verarbeitung eines PPG-Signals.

    t  : Zeitstempel in s (LSL-Zeit aus load_session)
    x  : rohes PPG
    fs : Abtastrate (g.tec: 250 Hz)

    Rückgabe (dict):
      t, raw, filtered     Zeitachse, Rohsignal, gefiltertes Signal
      peaks, feet          Sample-Indizes der Peaks / Fußpunkte
      beats                dict von Arrays, ein Eintrag pro Schlag:
         t_peak            Zeitpunkt des Peaks (s, gleiche Zeitachse wie t)
         ibi_ms            Intervall zum vorherigen Schlag
         amp               Pulsamplitude (Peak − Fuß), Sensor-Einheiten
         rise_ms           Anstiegszeit (Fuß -> Peak)
         corr              Form-Korrelation mit dem Template
         ibi_ok, shape_ok, valid
      amp_ref              Median-Amplitude aller guten Schläge der Aufnahme
                           (Bezugswert für relative Amplituden, s. window_features)
    """
    t = np.asarray(t, dtype=float)
    xf = bandpass(x, fs)
    peaks = detect_peaks(xf, fs)
    feet = find_feet(xf, peaks, fs)
    q = beat_quality(xf, peaks, fs)

    amp = np.where(feet >= 0, xf[peaks] - xf[np.clip(feet, 0, None)], np.nan)
    rise = np.where(feet >= 0, (peaks - feet) / fs * 1000.0, np.nan)
    beats = {"t_peak": t[peaks], "amp": amp, "rise_ms": rise, **q}
    valid = beats["valid"]
    amp_ref = float(np.nanmedian(amp[valid])) if valid.any() else np.nan
    return {"t": t, "raw": np.asarray(x, float), "filtered": xf, "fs": fs,
            "peaks": peaks, "feet": feet, "beats": beats, "amp_ref": amp_ref}


# =============================================================================
# 5. Merkmale pro Zeitfenster
# =============================================================================
def window_features(res, t_start, t_end, min_valid_frac=0.7):
    """
    Merkmale für ein Zeitfenster [t_start, t_end] – nur aus GUTEN Schlägen.

    Qualität:
      ppg_n_beats        Schläge im Fenster
      ppg_valid_frac     Anteil guter Schläge (< min_valid_frac -> alle anderen
                         Merkmale NaN, weil das Fenster zu gestört ist)
    Herz-Rhythmus (eigentlich "Pulsratenvariabilität", PRV – in Ruhe sehr nah an
    HRV aus dem EKG, bei Bewegung/Stress etwas abweichend):
      ppg_hr_bpm         Herzrate = 60000 / mittleres IBI
      ppg_rmssd_ms       sqrt( Mittelwert der quadrierten Differenzen
                         AUFEINANDERFOLGENDER IBIs ) – kurzfristige Variabilität
                         (Parasympathikus). Nur Paare, bei denen BEIDE Schläge gut sind.
      ppg_sdnn_ms        Standardabweichung der IBIs – Gesamtvariabilität
                         (für Fenster < 60 s nur eingeschränkt aussagekräftig)
    Pulswelle:
      ppg_amp_rel        Median-Amplitude / Median der ganzen Aufnahme.
                         Absolutwerte haben keine Einheit (hängen von Sensorsitz,
                         Druck, Hautdurchblutung ab) -> nur RELATIV vergleichen.
                         Sinkt bei Sympathikus-Aktivierung (Gefäßverengung).
      ppg_amp_cv         Variationskoeffizient der Amplitude (Streuung / Mittel)
      ppg_rise_ms        Median-Anstiegszeit Fuß -> Peak
    """
    b = res["beats"]
    m = (b["t_peak"] >= t_start) & (b["t_peak"] < t_end)
    n = int(m.sum())
    out = {"ppg_n_beats": n, "ppg_valid_frac": np.nan, "ppg_hr_bpm": np.nan,
           "ppg_rmssd_ms": np.nan, "ppg_sdnn_ms": np.nan, "ppg_amp_rel": np.nan,
           "ppg_amp_cv": np.nan, "ppg_rise_ms": np.nan}
    if n < 3:
        return out
    v = b["valid"][m]
    out["ppg_valid_frac"] = float(v.mean())
    if v.mean() < min_valid_frac or v.sum() < 3:
        return out

    ibi = b["ibi_ms"][m]
    good_ibi = ibi[v]
    out["ppg_hr_bpm"] = 60000.0 / np.mean(good_ibi)
    out["ppg_sdnn_ms"] = float(np.std(good_ibi, ddof=1))
    # RMSSD: nur Differenzen zwischen zwei direkt aufeinanderfolgenden GUTEN Schlägen
    pair = v[1:] & v[:-1]
    d = np.diff(ibi)[pair]
    if len(d) >= 2:
        out["ppg_rmssd_ms"] = float(np.sqrt(np.mean(d ** 2)))
    amp = b["amp"][m][v]
    if np.isfinite(res["amp_ref"]) and res["amp_ref"] > 0:
        out["ppg_amp_rel"] = float(np.median(amp) / res["amp_ref"])
    out["ppg_amp_cv"] = float(np.std(amp) / np.mean(amp)) if np.mean(amp) > 0 else np.nan
    out["ppg_rise_ms"] = float(np.nanmedian(b["rise_ms"][m][v]))
    return out


def sliding_features(res, win_s=30.0, step_s=5.0):
    """Merkmale in gleitenden Fenstern über die ganze Aufnahme (z.B. für Verlaufsplots)."""
    t0, t1 = res["t"][0], res["t"][-1]
    rows = []
    s = t0
    while s + win_s <= t1:
        rows.append({"t_center": s + win_s / 2, **window_features(res, s, s + win_s)})
        s += step_s
    return rows


# =============================================================================
# Kontroll-Plot
# =============================================================================
def plot_ppg(res, t_from=None, t_to=None, t0=None):
    """
    Oben: Rohsignal. Mitte: gefiltert mit Peaks (grün = gut, rot = verworfen) und Fußpunkten.
    Unten: Herzrate pro Schlag (60000 / IBI), gute Schläge verbunden.
    t0: Nullpunkt der Zeitachse (Standard: erster Zeitstempel).
    """
    import matplotlib.pyplot as plt
    t0 = res["t"][0] if t0 is None else t0
    tt = res["t"] - t0
    a = tt[0] if t_from is None else t_from
    z = tt[-1] if t_to is None else t_to
    m = (tt >= a) & (tt <= z)
    b = res["beats"]
    tb = b["t_peak"] - t0
    mb = (tb >= a) & (tb <= z)
    v = b["valid"]

    fig, ax = plt.subplots(3, 1, figsize=(12, 7), sharex=True, constrained_layout=True)
    ax[0].plot(tt[m], res["raw"][m], lw=0.6, color="0.4")
    ax[0].set_title("PPG roh", loc="left", fontsize=9)
    ax[1].plot(tt[m], res["filtered"][m], lw=0.7)
    pk, ft = res["peaks"], res["feet"]
    ax[1].plot(tb[mb & v], res["filtered"][pk][mb & v], "o", ms=4, color="tab:green", label="gut")
    ax[1].plot(tb[mb & ~v], res["filtered"][pk][mb & ~v], "x", ms=6, color="tab:red", label="verworfen")
    fok = (ft >= 0) & mb
    ax[1].plot(tt[ft[fok]], res["filtered"][ft[fok]], "^", ms=3, color="0.5", label="Fuß")
    ax[1].set_title(f"PPG gefiltert {BAND_HZ[0]}–{BAND_HZ[1]} Hz", loc="left", fontsize=9)
    ax[1].legend(fontsize=7, loc="upper right", ncol=3, frameon=False)
    hr = 60000.0 / b["ibi_ms"]
    # Linie bei Lücken > 3 s unterbrechen (NaN einfügen), sonst würde die Kurve
    # über verworfene Abschnitte hinweg "durchgezogen" und Daten vortäuschen
    tg, hg = tb[mb & v], hr[mb & v]
    gap = np.where(np.diff(tg) > 3.0)[0] + 1
    tg, hg = np.insert(tg, gap, np.nan), np.insert(hg, gap, np.nan)
    ax[2].plot(tg, hg, ".-", ms=3, lw=0.6, color="tab:green")
    ax[2].plot(tb[mb & ~v], hr[mb & ~v], "x", ms=5, color="tab:red")
    ax[2].set_ylim(30, 200)
    ax[2].set_title("Herzrate pro Schlag [bpm] (aus PPG)", loc="left", fontsize=9)
    ax[2].set_xlabel("Zeit seit Aufnahmebeginn [s]", fontsize=8)
    for x in ax:
        x.tick_params(labelsize=7)
    return fig


# =============================================================================
# Kommandozeile
# =============================================================================
if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        raise SystemExit('Nutzung: python ppg_processing.py "aufnahme.xdf" [von_s bis_s]')
    from load_session import load_session
    import matplotlib.pyplot as plt

    sess = load_session(sys.argv[1])
    name = next((n for n, s in sess.items() if not s["markers"] and "ppg" in s["labels"]), None)
    if name is None:
        raise SystemExit("Kein Stream mit Kanal 'ppg' gefunden.")
    st = sess[name]
    t0_all = min(s["t"][0] for s in sess.values() if len(s["t"]))
    res = analyze_ppg(st["t"], st["data"][:, st["labels"].index("ppg")], fs=st["srate"] or 250.0)

    b = res["beats"]
    dur = st["t"][-1] - st["t"][0]
    print(f"\nPPG aus '{name}': {dur:.0f} s, {len(res['peaks'])} Schläge erkannt")
    print(f"  gut: {b['valid'].mean()*100:.0f} %   (Intervall ok: {np.nanmean(b['ibi_ok'])*100:.0f} %, "
          f"Form ok: {np.nanmean(b['shape_ok'])*100:.0f} %)")
    f = window_features(res, st["t"][0], st["t"][-1], min_valid_frac=0.0)
    print(f"  ganze Aufnahme (nur gute Schläge): HR {f['ppg_hr_bpm']:.0f} bpm, "
          f"RMSSD {f['ppg_rmssd_ms']:.0f} ms, Anstiegszeit {f['ppg_rise_ms']:.0f} ms")
    print("\n  30-s-Fenster (Anteil gute Schläge -> HR):")
    for r in sliding_features(res, 30, 15):
        hr = f"{r['ppg_hr_bpm']:.0f} bpm" if np.isfinite(r["ppg_hr_bpm"]) else "zu gestört"
        print(f"    {r['t_center'] - t0_all:6.0f} s: {r['ppg_valid_frac']*100:4.0f} % gut -> {hr}")

    a = float(sys.argv[2]) if len(sys.argv) > 3 else None
    z = float(sys.argv[3]) if len(sys.argv) > 3 else None
    plot_ppg(res, a, z, t0=t0_all)
    plt.show()