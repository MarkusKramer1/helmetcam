"""Abweichung (Drift) der Laptop-Uhr gegenüber dem Zeit-Master messen und für die Aufnahmen festhalten.

Bei jedem Wechsel ins WLAN des Zeit-Masters misst timesync.py zuerst mit eigenen NTP-Anfragen (SNTP, ohne
chrony), wie weit die Laptop-Uhr seit dem letzten Abgleich weggelaufen ist – bevor chrony sie korrigiert. Danach
wird neu abgeglichen und die Rest-Abweichung ebenso gemessen.

Ergebnis:
  <data_dir>/zeitabgleich.csv     eine Zeile pro Abgleich (Abweichung vorher/nachher, Drift, betroffene Aufnahmen)
  <aufnahme>/zeit.json            für jede Aufnahme seit dem letzten Abgleich: Modell zum Umrechnen der Zeitstempel

Vorzeichen überall: abweichung = Laptop-Uhr − Master-Uhr (positiv: Laptop geht vor).
Korrektur der Zeitstempel einer Aufnahme:  t_master = t_s − (a_s + b · (t_s − t0))   (Werte aus zeit.json)
"""
import csv
import json
import socket
import statistics
import struct
import time
from datetime import datetime
from pathlib import Path

NTP_EPOCH = 2208988800          # 1900-01-01 -> 1970-01-01
CSV_NAME = "zeitabgleich.csv"
CSV_FIELDS = ["zeitpunkt", "laptop", "abweichung_vorher_ms", "unsicherheit_ms", "rtt_min_ms",
              "letzter_abgleich", "seit_letztem_abgleich_min", "drift_ppm", "abweichung_nachher_ms",
              "aufnahmen", "hinweis"]


def _ntp_ts(b, off):
    sec, frac = struct.unpack_from("!II", b, off)
    return sec - NTP_EPOCH + frac / 2 ** 32


def sntp_query(sock, server):
    """Eine NTP-Anfrage. -> (abweichung_s = lokal − Master, rtt_s, t_lokal) oder None."""
    pkt = bytearray(48)
    pkt[0] = 0x23                       # LI 0, Version 4, Mode 3 (Client)
    t1 = time.time()
    struct.pack_into("!II", pkt, 40, int(t1) + NTP_EPOCH, int((t1 % 1) * 2 ** 32))
    sock.sendto(pkt, (server, 123))
    while True:
        data, _ = sock.recvfrom(512)
        t4 = time.time()
        if len(data) >= 48 and data[24:32] == pkt[40:48]:   # Antwort auf genau diese Anfrage
            break
    leap, mode, stratum = data[0] >> 6, data[0] & 7, data[1]
    if mode != 4 or stratum == 0 or leap == 3:
        return None                     # kein Server, Kiss-o'-Death oder Master selbst unsynchronisiert
    t2, t3 = _ntp_ts(data, 32), _ntp_ts(data, 40)
    theta = ((t2 - t1) + (t3 - t4)) / 2     # Master − lokal
    rtt = (t4 - t1) - (t3 - t2)
    return -theta, rtt, (t1 + t4) / 2


def sntp_measure(server, n=24, spacing=0.06, max_wait=15.0):
    """Mehrere Anfragen, Auswertung über die schnellsten Antworten (geringste Laufzeit = am wenigsten verfälscht).

    -> {"offset_ms", "unsicherheit_ms", "rtt_min_ms", "streuung_ms", "n", "t_unix"}; RuntimeError ohne Antwort.
    """
    samples, deadline = [], time.monotonic() + max_wait
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.5)
        while len(samples) < n and time.monotonic() < deadline:
            try:
                r = sntp_query(sock, server)
                if r is not None:
                    samples.append(r)
            except OSError:             # Timeout, Netz noch nicht bereit
                pass
            time.sleep(spacing)
    if len(samples) < 4:
        raise RuntimeError(f"Zeit-Master {server} antwortet nicht auf NTP (läuft ./start-time-server.sh?)")
    samples.sort(key=lambda s: s[1])
    best = samples[:max(3, len(samples) // 4)]
    offs = [s[0] for s in best]
    rtt_min = best[0][1]
    spread = statistics.pstdev(offs)
    return {"offset_ms": round(statistics.median(offs) * 1000, 3),
            # halbe Laufzeit = harte Schranke für asymmetrische Wege; plus Streuung der besten Messungen
            "unsicherheit_ms": round((rtt_min / 2 + spread) * 1000, 3),
            "rtt_min_ms": round(rtt_min * 1000, 3), "streuung_ms": round(spread * 1000, 3),
            "n": len(samples), "t_unix": round(statistics.median(s[2] for s in best), 3)}


def boot_time():
    try:
        return time.time() - float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError):
        return 0.0


def recordings_between(data_dir, t0, t1):
    """Aufnahme-Ordner (auch Teile), die zwischen t0 und t1 (Unix-Zeit) begonnen haben.

    -> [{"dir", "name", "start", "end", "master"}]; end ist None, wenn die Aufnahme nicht sauber abgeschlossen wurde;
    master: der Laptop war bei der Aufnahme selbst der Zeit-Master (seine Uhr ist die Referenz, kein zeit.json nötig).
    """
    out = []
    for d in Path(data_dir).expanduser().iterdir():
        try:
            if not d.is_dir() or d.name.startswith(".") or d.stat().st_mtime < t0 - 5:
                continue
            meta = json.loads((d / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        start = meta.get("t_start_unix")
        if start is None:
            try:
                start = datetime.fromisoformat(meta["created"]).timestamp()
            except (KeyError, ValueError):
                continue
        if not t0 <= start <= t1:
            continue
        s = meta.get("summary") or {}
        end = s.get("t_end_unix") or (start + s["duration_s"] if "duration_s" in s else None)
        master = bool((meta.get("timesync") or {}).get("is_master"))
        out.append({"dir": d, "name": d.name, "start": start, "end": end, "master": master})
    return sorted(out, key=lambda r: r["start"])


def pending_count(data_dir, since, settle_s=0):
    """Abgeschlossene Aufnahmen seit `since`, deren Ende mindestens settle_s zurückliegt."""
    now = time.time()
    return sum(1 for r in recordings_between(data_dir, since, now)
               if r["end"] and not r["master"] and now - r["end"] >= settle_s)


def record(data_dir, cam_id, prev, before, after, note=""):
    """Nach einem Abgleich: zeit.json in jede betroffene Aufnahme, eine Zeile in zeitabgleich.csv.

    prev   letzter Abgleich in diesem Systemstart (dict aus timesync, mit "at", "offset_ms", "unsicherheit_ms")
           oder None
    before Messung vor dem Stellen der Uhr (sntp_measure), after Messung danach (oder None)
    -> dict mit drift_ppm, since_s und Liste der Aufnahmen
    """
    data_dir = Path(data_dir).expanduser()
    t1, o1 = before["t_unix"], before["offset_ms"] / 1000
    if prev:
        t0, o0 = prev["at"], prev["offset_ms"] / 1000
        b = (o1 - o0) / (t1 - t0) if t1 > t0 else 0.0
        kind = "linear zwischen Abgleich davor und Messung danach"
        unc = max(prev.get("unsicherheit_ms") or 0, before["unsicherheit_ms"])
    else:
        # kein Abgleich in diesem Systemstart: nur die Messung danach ist bekannt, die Drift davor nicht
        t0, o0, b = boot_time(), o1, 0.0
        kind = "konstant (kein Abgleich davor in diesem Systemstart – Drift unbekannt, nur grob)"
        unc = None
    drift_ppm = round(b * 1e6, 3) if prev else None
    recs = [r for r in recordings_between(data_dir, t0, t1) if not r["master"]]
    for r in recs:
        def at(t):
            return round((o0 + b * (t - t0)) * 1000, 3) if t is not None else None
        z = {
            "erklaerung": "abweichung = Laptop-Uhr − Uhr des Zeit-Masters (positiv: Laptop geht vor). "
                          "Zeitstempel t_s der Aufnahme auf Master-Zeit umrechnen: "
                          "t_master = t_s − (a_s + b · (t_s − t0))",
            "laptop": cam_id, "aufnahme": r["name"],
            "modell": {"art": kind, "t0": t0, "a_s": o0, "b": b},
            "aufnahme_start_unix": round(r["start"], 3),
            "aufnahme_ende_unix": round(r["end"], 3) if r["end"] else None,
            "abweichung_start_ms": at(r["start"]), "abweichung_ende_ms": at(r["end"]),
            "unsicherheit_ms": unc, "drift_ppm": drift_ppm,
            "abgleich_davor": {k: prev.get(k) for k in ("at", "offset_ms", "unsicherheit_ms", "server")}
            if prev else None,
            "messung_danach": before,
            "abgleich_danach": after,
            "erstellt": datetime.now().isoformat(timespec="seconds"),
        }
        (r["dir"] / "zeit.json").write_text(json.dumps(z, indent=2, ensure_ascii=False))
    path = data_dir / CSV_NAME
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, delimiter=";")
        if new:
            w.writeheader()
        w.writerow({
            "zeitpunkt": datetime.fromtimestamp(t1).isoformat(timespec="seconds"), "laptop": cam_id,
            "abweichung_vorher_ms": before["offset_ms"], "unsicherheit_ms": before["unsicherheit_ms"],
            "rtt_min_ms": before["rtt_min_ms"],
            "letzter_abgleich": datetime.fromtimestamp(prev["at"]).isoformat(timespec="seconds") if prev else "",
            "seit_letztem_abgleich_min": round((t1 - prev["at"]) / 60, 1) if prev else "",
            "drift_ppm": drift_ppm if drift_ppm is not None else "",
            "abweichung_nachher_ms": after["offset_ms"] if after else "",
            "aufnahmen": " ".join(r["name"] for r in recs), "hinweis": note,
        })
    return {"drift_ppm": drift_ppm, "since_s": round(t1 - prev["at"]) if prev else None,
            "recordings": [r["name"] for r in recs]}
