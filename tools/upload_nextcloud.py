#!/usr/bin/env python3
"""Aufnahmen der Helmkameras in die Nextcloud laden (MR Dynamic SLAM Dataset).

Ziel ist ein Nextcloud-Freigabelink („Dateien ablegen“ / File Drop) auf den Ordner helmet_cams:

    <JJJJ-MM-TT>/CAMn/CAMn_<datum>_<zeit>[_teilN]/   color.mkv, depth.mkv, *.csv, meta.json, …
    <JJJJ-MM-TT>/CAMn/aufnahmen.csv                    Übersicht dieser Kamera an diesem Tag
    <JJJJ-MM-TT>/CAMn/zeitabgleich.csv                 Drift-Messungen des Laptops (falls vorhanden)

Einmal pro Rechner den Link hinterlegen (er steht NICHT im Repo, nur lokal in
~/.config/helmetcam/nextcloud.json, Rechte 600):

    tools/upload_nextcloud.py --link https://<server>/s/<token>

Dann (auf jedem Helmkamera-Laptop oder auf einem PC, auf den die Ordner kopiert wurden):

    tools/upload_nextcloud.py 2026-12-05 --dry-run      # zeigt nur, was hochgeladen würde
    tools/upload_nextcloud.py 2026-12-05                # hochladen
    tools/upload_nextcloud.py 2026-12-05 --quelle /media/usb/CAM3 --quelle /media/usb/CAM4

Ein Ablage-Link erlaubt nur Hochladen, der Server kann nicht sagen, was schon da ist. Darum merkt sich
das Skript jede fertige Datei in ~/.local/state/helmetcam/nextcloud_uploads.json: erneut ausführen
überspringt sie (ein abgebrochener Lauf macht mit der unfertigen Datei weiter). Ändert sich
aufnahmen.csv oder zeitabgleich.csv später (z. B. Drift erst nach den Aufnahmen gemessen), geht die neue
Fassung mit Zeitstempel im Namen hoch, weil der Link nichts überschreiben darf.
Große Dateien gehen per Nextcloud-Chunked-Upload (v2) in Stücken zu 100 MB, jede Datei mit
SHA1-Prüfsumme. Nur die Python-Standardbibliothek wird benötigt.
"""
import argparse
import base64
import csv
import hashlib
import http.client
import io
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

CONFIG = Path.home() / ".config/helmetcam/nextcloud.json"
JOURNAL = Path.home() / ".local/state/helmetcam/nextcloud_uploads.json"
CHUNK = 100 * 1024 * 1024  # Nextcloud: 5 MB … 5 GB pro Stück
SESSION_RE = re.compile(r"^(CAM\d+)_(\d{8})_(\d{6})(_teil\d+)?$")
LINK_RE = re.compile(r"^(https://[^/]+(?:/[^/]+)*?)/(?:index\.php/)?s/([A-Za-z0-9]+)/?$")


# ------------------------------------------------------------------------------- WebDAV (Freigabe)
class ShareDav:
    """WebDAV auf einen öffentlichen Nextcloud-Freigabelink (public.php/dav, Nextcloud ≥ 29)"""

    def __init__(self, link):
        m = LINK_RE.match(link.strip())
        if not m:
            sys.exit(f"Kein Nextcloud-Freigabelink: {link}")
        u = urlsplit(m.group(1))
        self.host, self.prefix, self.token = u.netloc, u.path.rstrip("/"), m.group(2)
        auth = base64.b64encode(f"{self.token}:".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}", "X-Requested-With": "XMLHttpRequest"}
        self.conn = None

    def url(self, kind, path=""):
        """kind = files | uploads"""
        return f"{self.prefix}/public.php/dav/{kind}/{self.token}/{quote(path.strip('/'))}"

    def request(self, method, url, body=None, headers=None, ok=(200, 201, 204), tries=4):
        err = ""
        for i in range(tries):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPSConnection(self.host, timeout=900)
                if hasattr(body, "seek"):
                    body.seek(0)
                self.conn.request(method, url, body=body, headers={**self.headers, **(headers or {})})
                r = self.conn.getresponse()
                data = r.read()
                if r.status in ok:
                    return r.status
                if r.status in (401, 404) and url.endswith(f"/{self.token}/"):
                    sys.exit("Freigabelink ungültig oder abgelaufen – neuen Link mit --link hinterlegen")
                if r.status < 500 and r.status not in (408, 423, 429):
                    raise RuntimeError(f"{method} {unquote(url)} → {r.status} {data[:300]!r}")
                err = f"{r.status} {r.reason}"
            except (OSError, http.client.HTTPException) as e:
                err = repr(e)
                self.conn = None
            if i + 1 < tries:
                wait = 5 * 2 ** i
                print(f"\n    {method} fehlgeschlagen ({err}), neuer Versuch in {wait} s", flush=True)
                time.sleep(wait)
        raise RuntimeError(f"{method} {unquote(url)} fehlgeschlagen: {err}")

    def check(self):
        """Link gültig? (MKCOL auf die Wurzel: 405 = gibt es schon)"""
        self.request("MKCOL", self.url("files"), ok=(201, 405))

    def mkdirs(self, path, known):
        parts = path.strip("/").split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in known:
                self.request("MKCOL", self.url("files", p), ok=(201, 405))  # 405 = gibt es schon
                known.add(p)

    def put_bytes(self, data, remote, mtime=None):
        h = {"Content-Length": str(len(data)), "OC-Checksum": f"SHA1:{hashlib.sha1(data).hexdigest()}"}
        if mtime:
            h["X-OC-Mtime"] = str(int(mtime))
        self.request("PUT", self.url("files", remote), io.BytesIO(data), h)

    def put_file(self, local, remote, progress):
        st = local.stat()
        if st.st_size <= CHUNK:
            self.put_bytes(local.read_bytes(), remote, st.st_mtime)
            progress(st.st_size)
            return
        hdr = {"Destination": f"https://{self.host}{self.url('files', remote)}"}
        up = self.url("uploads", f"helmetcam-{uuid.uuid4().hex}")
        self.request("MKCOL", up, headers=hdr)
        sha1 = hashlib.sha1()
        with local.open("rb") as f:
            n = 0
            while chunk := f.read(CHUNK):
                n += 1
                sha1.update(chunk)
                self.request("PUT", f"{up}/{n:05d}", io.BytesIO(chunk),
                             {**hdr, "Content-Length": str(len(chunk)), "OC-Total-Length": str(st.st_size)})
                progress(len(chunk))
        move = {**hdr, "OC-Total-Length": str(st.st_size), "X-OC-Mtime": str(int(st.st_mtime)),
                "OC-Checksum": f"SHA1:{sha1.hexdigest()}"}
        try:
            self.request("MOVE", f"{up}/.file", headers=move, tries=1)
        except RuntimeError as e:
            # Bei großen Dateien gibt der Proxy beim Zusammensetzen gern 504, der Server macht trotzdem weiter.
            # Erneutes MOVE: 404 heißt, die Stücke sind schon verbraucht = Datei fertig.
            print(f"\n    Zusammensetzen: {e} – warte auf den Server …", flush=True)
            for _ in range(60):
                time.sleep(15)
                try:
                    if self.request("MOVE", f"{up}/.file", headers=move, ok=(201, 204, 404), tries=1):
                        return
                except RuntimeError:
                    pass
            raise


# ------------------------------------------------------------------------------------- Aufnahmen
def find_sessions(quellen, tag):
    """[(cam, ordner)] aller Aufnahmen des Tages tag (JJJJMMTT) in den Quellordnern"""
    found = []
    for q in quellen:
        q = Path(q).expanduser()
        if not q.is_dir():
            sys.exit(f"Quellordner gibt es nicht: {q}")
        kandidaten = [q] if (q / "meta.json").exists() else sorted(p for p in q.iterdir() if p.is_dir())
        for d in kandidaten:
            m = SESSION_RE.match(d.name)
            if not m or not (d / "meta.json").exists() or (tag and m.group(2) != tag):
                continue
            try:
                cam = json.loads((d / "meta.json").read_text()).get("cam_id") or m.group(1)
            except json.JSONDecodeError:
                cam = m.group(1)
            found.append((cam, d))
    return found


def summary(d):
    try:
        return json.loads((d / "meta.json").read_text()).get("summary") or {}
    except json.JSONDecodeError:
        return {}


def overview(dirs):
    """aufnahmen.csv: eine Zeile pro Aufnahme(teil)"""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["aufnahme", "teil", "start", "dauer_s", "groesse_mb", "bilder_farbe", "bilder_tiefe",
                "kamera_verworfen", "marken", "stopp_grund", "zeitabgleich_vorher", "zeit_json",
                "kamera_seriennummer"])
    for d in dirs:
        m = json.loads((d / "meta.json").read_text())
        s = m.get("summary") or {}
        fr = s.get("frames") or {}
        ts = m.get("timesync") or {}
        w.writerow([d.name, m.get("part", 1), m.get("created", ""), s.get("duration_s", ""),
                    round(s["size_bytes"] / 1e6, 1) if "size_bytes" in s else "",
                    fr.get("color", ""), fr.get("depth", ""), s.get("camera_dropped", ""),
                    s.get("events", ""), s.get("reason", "unvollständig (kein summary)"),
                    "ja" if ts.get("synced") or ts.get("is_master") else "nein",
                    "ja" if (d / "zeit.json").exists() else "nein",
                    (m.get("device") or {}).get("serial_number", "")])
    return buf.getvalue().encode()


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


# ------------------------------------------------------------------------- Link und Journal (lokal)
def load_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    tmp.replace(path)


def get_link():
    link = os.environ.get("HELMETCAM_NC_LINK") or load_json(CONFIG).get("link")
    if not link:
        sys.exit(f"Kein Freigabelink hinterlegt. Einmal: {sys.argv[0]} --link https://…/s/<token>")
    return link


# ------------------------------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("tag", nargs="?", help="Aufnahmetag JJJJ-MM-TT (ohne: alle Aufnahmen in den Quellen)")
    ap.add_argument("--quelle", action="append", help="Ordner mit Aufnahmen (mehrfach; Standard ~/camrec_data)")
    ap.add_argument("--nur", action="append", metavar="CAMn", help="nur diese Kamera(s)")
    ap.add_argument("--min-dauer", type=float, default=0, metavar="S",
                    help="kürzere Aufnahmen (Tests) auslassen, in Sekunden")
    ap.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts hochladen")
    ap.add_argument("--link", metavar="URL", help="Freigabelink lokal hinterlegen (~/.config/helmetcam/)")
    a = ap.parse_args()

    if a.link:
        dav = ShareDav(a.link)
        dav.check()
        save_json(CONFIG, {**load_json(CONFIG), "link": a.link.strip()})
        print(f"Link ok, gespeichert in {CONFIG} (nur für diesen Benutzer lesbar)")
        if not a.tag:
            return

    tag = a.tag.replace("-", "") if a.tag else None
    if tag and not re.fullmatch(r"\d{8}", tag):
        sys.exit("Tag als JJJJ-MM-TT angeben, z. B. 2026-12-05")
    quellen = a.quelle or [Path.home() / "camrec_data"]
    sessions = find_sessions(quellen, tag)
    if a.nur:
        sessions = [(c, d) for c, d in sessions if c in a.nur]
    if a.min_dauer:
        weg = [d.name for _, d in sessions if (summary(d).get("duration_s") or 0) < a.min_dauer]
        sessions = [(c, d) for c, d in sessions if d.name not in weg]
        if weg:
            print(f"ausgelassen (< {a.min_dauer:g} s): {', '.join(weg)}")
    if not sessions:
        sys.exit(f"Keine Aufnahmen{' vom ' + a.tag if a.tag else ''} in {', '.join(map(str, quellen))}")

    link = get_link()
    dav = ShareDav(link)
    journal_all = load_json(JOURNAL)
    journal = journal_all.setdefault(dav.token, {})

    # Plan: (lokale Datei oder Bytes, Zielpfad)
    plan, gruppen = [], {}
    for cam, d in sessions:
        day = SESSION_RE.match(d.name).group(2)
        gruppen.setdefault((f"{day[:4]}-{day[4:6]}-{day[6:]}", cam), []).append(d)
    for (day, cam), dirs in sorted(gruppen.items()):
        ziel = f"{day}/{cam}"
        for d in dirs:
            for f in sorted(p for p in d.iterdir() if p.is_file() and not p.name.startswith(".")):
                plan.append((f, f"{ziel}/{d.name}/{f.name}"))
        for z in sorted({p.parent / "zeitabgleich.csv" for p in dirs}):
            if z.exists():
                plan.append((z.read_bytes(), f"{ziel}/zeitabgleich.csv"))
        plan.append((overview(dirs), f"{ziel}/aufnahmen.csv"))

    # Was ist laut Journal schon oben?
    todo, gesamt, fertig = [], 0, 0
    for src, dst in plan:
        if isinstance(src, bytes):
            sha1 = hashlib.sha1(src).hexdigest()
            alt = journal.get(dst)
            if alt and alt.get("sha1") == sha1:
                fertig += 1
                continue
            if alt:  # geänderte Fassung: Link darf nicht überschreiben -> neuer Name
                stem, ext = dst.rsplit(".", 1)
                if any(v.get("sha1") == sha1 for k, v in journal.items() if k.startswith(stem + "_")):
                    fertig += 1
                    continue
                todo.append((src, f"{stem}_{time.strftime('%Y%m%d-%H%M%S')}.{ext}", len(src), dst, sha1))
            else:
                todo.append((src, dst, len(src), dst, sha1))
            gesamt += len(src)
        else:
            st = src.stat()
            alt = journal.get(dst)
            if alt and alt.get("size") == st.st_size and alt.get("mtime") == int(st.st_mtime):
                fertig += 1
                continue
            todo.append((src, dst, st.st_size, dst, None))
            gesamt += st.st_size

    print(f"Ziel: Freigabe {dav.host} …/s/{dav.token[:4]}…  (Ordner helmet_cams)")
    for (day, cam), dirs in sorted(gruppen.items()):
        print(f"  {day}/{cam}: {len(dirs)} Aufnahme(n)")
        for d in dirs:
            g = sum(p.stat().st_size for p in d.iterdir() if p.is_file())
            print(f"     {d.name:28s} {summary(d).get('duration_s', '?'):>7} s  {human(g):>9}")
    print(f"Hochzuladen: {len(todo)} Datei(en), {human(gesamt)} ({fertig} laut {JOURNAL.name} schon oben)")
    if a.dry_run or not todo:
        return

    dav.check()
    known = set()
    t0, done = time.time(), 0

    def progress(n):
        nonlocal done
        done += n
        rate = done / max(time.time() - t0, 1e-3)
        print(f"\r    {human(done)} / {human(gesamt)}  {human(rate)}/s  "
              f"noch ~{(gesamt - done) / max(rate, 1) / 60:.0f} min   ", end="", flush=True)

    for src, dst, size, key, sha1 in todo:
        dav.mkdirs(dst.rsplit("/", 1)[0], known)
        print(f"\n  {dst}  ({human(size)})", flush=True)
        if isinstance(src, bytes):
            dav.put_bytes(src, dst)
            progress(size)
            journal[dst] = {"sha1": sha1, "t": int(time.time())}
        else:
            dav.put_file(src, dst, progress)
            journal[dst] = {"size": size, "mtime": int(src.stat().st_mtime), "t": int(time.time())}
        save_json(JOURNAL, journal_all)  # nach jeder Datei, damit ein Abbruch nichts doppelt hochlädt

    print(f"\nFertig: {len(todo)} Datei(en), {human(gesamt)} in {(time.time() - t0) / 60:.1f} min.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nAbgebrochen – erneut ausführen setzt fort.")
