#!/usr/bin/env python3
"""Prüft eine Aufnahme: Bildanzahl Video vs. CSV, Zeitlücken, IMU-Raten, Tiefen-Plausibilität.

    python3 tools/check_recording.py ~/camrec_data/CAM1_20261203_101500 [--full]

Ohne --full werden nur die ersten/letzten Bilder dekodiert (schnell), mit --full alle.
"""
import argparse
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from camrec.reader import Recording  # noqa: E402


def n_video_frames(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
                        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return int(r.stdout.strip() or 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("rec")
    ap.add_argument("--full", action="store_true")
    a = ap.parse_args()
    r = Recording(a.rec)
    m = r.meta
    print(f"{r.dir.name}: {m.get('cam_id')} | {m['device'].get('name')} SN {m['device'].get('serial_number')}")
    s = m.get("summary")
    if s:
        print(f"  Dauer {s['duration_s']} s, {s['size_bytes'] / 1e9:.2f} GB, Ende: {s['reason']}, "
              f"Marken: {s['events']}, Encoder verworfen: {s['encoder_dropped']}")
        rt = s.get("depth_roundtrip_check", {})
        print(f"  Tiefe verlustfrei: {'ja' if rt.get('mismatch_pixels') == 0 else 'NEIN'} "
              f"({rt.get('valid_pixels', 0)} Pixel geprüft)")
    else:
        print("  WARNUNG: keine Zusammenfassung – Aufnahme wurde nicht sauber beendet (Videos trotzdem lesbar)")
    ok = True
    for key in ("color", "depth"):
        t = r.timestamps(key)
        nv = n_video_frames(r.dir / r.files[key]["video"])
        dt = np.diff(t)
        gaps = int((dt > 1.5 * np.median(dt)).sum()) if len(dt) else 0
        print(f"  {key:5s}: {len(t)} Zeitstempel, {nv} Videobilder, {len(t) / (t[-1] - t[0]):.2f} fps, "
              f"Lücken {gaps} (max {dt.max() * 1000:.0f} ms)")
        if nv != len(t):
            if s:
                ok = False
            else:  # abgebrochene Aufnahme: Ende von CSV/Video nicht synchron, gelesen wird der gemeinsame Anfang
                print(f"         Ende abgeschnitten: nutzbar sind die ersten {min(nv, len(t))} Bilder")
    for kind in ("gyro", "accel"):
        t, v = r.imu(kind)
        print(f"  {kind:5s}: {len(t)} Werte, {1 / np.median(np.diff(t)):.0f} Hz, max Lücke {np.diff(t).max() * 1000:.0f} ms")
    step = 1 if a.full else max(1, len(r.timestamps("depth")) // 5)
    n = 0
    for _, z in r.images("depth", step=step):
        n += 1
    print(f"  Tiefe dekodiert: {n} Bilder ok, letztes gültig {100 * (z > 0).mean():.0f} %, "
          f"Median {np.median(z[z > 0]) / 1000:.2f} m")
    ev = r.events()
    if ev:
        print(f"  Marken: " + ", ".join(e[2] for e in ev))
    print("OK" if ok else "FEHLER: Bildanzahl Video und CSV verschieden")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
