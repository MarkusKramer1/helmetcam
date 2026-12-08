#!/usr/bin/env python3
"""Helmkamera-Laptop aufräumen, nachdem die Aufnahmen in der Nextcloud sind.

    ./cleanup.py --dry-run               zeigt nur, was gelöscht würde
    ./cleanup.py                         löscht nach Rückfrage (Eingabe „löschen“)
    ./cleanup.py 2026-12-05 --dry-run    nur Aufnahmen dieses Tages prüfen, alle anderen ungeprüft löschen

1. Prüft jede Aufnahme, bevor sie gelöscht wird (mit Tag JJJJ-MM-TT nur die Aufnahmen dieses Tages –
   Aufnahmen anderer Tage werden dann OHNE Prüfung gelöscht, z. B. Tests vor dem Dataset):
   - Ist der Freigabelink lesbar, direkt auf dem Server: jede lokale Datei muss dort mit gleicher Größe
     liegen, und wo der Server eine SHA1-Prüfsumme hat, muss sie zur lokalen Datei passen.
   - Ist er nur zum Hochladen freigegeben („Dateien ablegen“), gegen das Upload-Journal von
     tools/upload_nextcloud.py (~/.local/state/helmetcam/nextcloud_uploads.json): jede Datei muss mit
     gleicher Größe und Änderungszeit hochgeladen worden sein.
   Gibt es Aufnahmen, die nicht (vollständig) oben sind, bricht das Skript ab, ohne etwas zu löschen –
   erst hochladen, oder mit --behalten diese Aufnahmen liegen lassen und den Rest aufräumen.
2. Löscht die hochgeladenen Aufnahmen und die Hilfsdateien im Datenordner (Chat-Verlauf, Einstellungen).
3. Entfernt die Helmkamera-Software: ./uninstall.sh (Dienst, WLAN-Profile, udev/polkit/sudo-Regeln, Tray),
   Menüeinträge, Freigabelink und Upload-Journal, zuletzt dieses Repo samt .venv.
   Mit --nur-daten bleibt die Software. Apt-Pakete (ffmpeg, chrony, …) bleiben installiert.
4. Fragt, ob die Claude-Anmeldung dieses Laptops (Tab „Claude“ der Webapp) abgemeldet werden soll.
"""
import argparse
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import unquote

REPO = Path(__file__).resolve().parent
HOME = Path.home()
CONFIG_DIR = HOME / ".config/helmetcam"
STATE_DIR = HOME / ".local/state/helmetcam"
JOURNAL = STATE_DIR / "nextcloud_uploads.json"
SESSION_RE = re.compile(r"^(CAM\d+)_(\d{8})_(\d{6})(_teil\d+)?$")
DATA_HELPERS = [".claude_chat.json", ".claude_remote", ".einstellungen.json", ".askpass.sock"]
MENU_FILES = [HOME / ".config/autostart/camrec-tray.desktop",
              HOME / ".local/share/applications/camrec-tray.desktop",
              HOME / ".local/share/applications/camrec-turn-on.desktop",
              HOME / ".local/share/applications/camrec-einschalten.desktop"]


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def data_dir():
    try:
        return Path(json.loads(Path("/etc/camrec.json").read_text())["data_dir"]).expanduser()
    except (OSError, KeyError, json.JSONDecodeError):
        return HOME / "camrec_data"


def load_journal():
    """{(aufnahme, datei): (größe, mtime)} und Prüfsummen der hochgeladenen CSV-Übersichten"""
    try:
        j = json.loads(JOURNAL.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}, set()
    files, sums = {}, set()
    for entries in j.values():
        for path, e in entries.items():
            parts = path.split("/")
            if "sha1" in e:
                sums.add(e["sha1"])
            elif len(parts) >= 2:
                files[(parts[-2], parts[-1])] = (e.get("size"), e.get("mtime"))
    return files, sums


class Server:
    """Lesezugriff über den Freigabelink, falls der Link das erlaubt (sonst readable = False)"""

    def __init__(self):
        self.readable, self.dav = False, None
        sys.path.insert(0, str(REPO / "tools"))
        try:
            from upload_nextcloud import ShareDav, get_link
            self.dav = ShareDav(get_link())
            self.readable = self.propfind("", 0) is not None
        except (SystemExit, ImportError, OSError, http.client.HTTPException, RuntimeError):
            pass

    def propfind(self, path, depth=1):
        """{name: (größe, sha1 oder None)}; None wenn der Link nicht lesbar ist"""
        body = (b'<?xml version="1.0"?><d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop>'
                b'<d:getcontentlength/><d:resourcetype/><oc:checksums/></d:prop></d:propfind>')
        url = self.dav.url("files", path)
        c = http.client.HTTPSConnection(self.dav.host, timeout=60)
        c.request("PROPFIND", url, body, {**self.dav.headers, "Depth": str(depth),
                                          "Content-Type": "application/xml"})
        r = c.getresponse()
        data = r.read()
        if r.status == 404:
            return {}
        if r.status != 207:
            return None
        ns = {"d": "DAV:", "oc": "http://owncloud.org/ns"}
        try:
            tree = ET.fromstring(data)
        except ET.ParseError:
            return {}  # z. B. NotFound: der Server schickt dann 207 mit kaputtem XML -> nichts bestätigt
        base, out = unquote(url).rstrip("/"), {}
        for resp in tree.findall("d:response", ns):
            href = unquote(resp.find("d:href", ns).text).rstrip("/")
            if href == base or resp.find(".//d:collection", ns) is not None:
                continue
            cs = resp.find(".//oc:checksum", ns)
            sha1 = None
            if cs is not None and cs.text:
                sha1 = next((x.split(":", 1)[1].lower() for x in cs.text.split() if x.upper().startswith("SHA1:")),
                            None)
            out[href[len(base) + 1:]] = (int(resp.find(".//d:getcontentlength", ns).text or 0), sha1)
        return out


def sha1_of(path):
    h = hashlib.sha1()
    with path.open("rb") as f:
        while b := f.read(1 << 24):
            h.update(b)
    return h.hexdigest()


def remote_dir(d):
    """Zielordner der Aufnahme d auf der Freigabe, wie tools/upload_nextcloud.py ihn anlegt"""
    m = SESSION_RE.match(d.name)
    try:
        cam = json.loads((d / "meta.json").read_text()).get("cam_id") or m.group(1)
    except (OSError, json.JSONDecodeError):
        cam = m.group(1)
    day = m.group(2)
    return f"{day[:4]}-{day[4:6]}-{day[6:]}/{cam}/{d.name}"


_cache = {}


def check(d, uploaded, server):
    """[] wenn alle Dateien der Aufnahme d oben sind, sonst die Probleme"""
    if d in _cache:
        return _cache[d]
    remote = server.propfind(remote_dir(d)) if server.readable else None
    problems = []
    for f in sorted(p for p in d.iterdir() if not p.name.startswith(".")):
        if not f.is_file():
            problems.append(f.name + "/")
            continue
        st = f.stat()
        if remote is None:
            if uploaded.get((d.name, f.name)) != (st.st_size, int(st.st_mtime)):
                problems.append(f.name)
        elif f.name not in remote:
            problems.append(f"{f.name} fehlt oben")
        elif remote[f.name][0] != st.st_size:
            problems.append(f"{f.name} Größe oben {remote[f.name][0]} statt {st.st_size}")
        elif remote[f.name][1] and remote[f.name][1] != sha1_of(f):
            problems.append(f"{f.name} Inhalt oben anders (SHA1)")
    _cache[d] = problems
    return problems


def size_of(d):
    return sum(p.stat().st_size for p in d.rglob("*") if p.is_file())


def recording_active(ddir):
    if (ddir / ".aktive_aufnahme.json").exists():
        return True
    try:
        out = subprocess.run(["camrec", "status"], capture_output=True, text=True, timeout=10).stdout
        return bool(json.loads(out).get("recording"))
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return False


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("tag", nargs="?", help="Aufnahmetag JJJJ-MM-TT: nur diesen prüfen, andere Tage ungeprüft löschen")
    ap.add_argument("--dry-run", action="store_true", help="nur anzeigen")
    ap.add_argument("--behalten", action="store_true",
                    help="nicht hochgeladene Aufnahmen liegen lassen statt abzubrechen")
    ap.add_argument("--nur-daten", action="store_true", help="Software und Repo nicht entfernen")
    a = ap.parse_args()
    tag = a.tag.replace("-", "") if a.tag else None
    if tag and not re.fullmatch(r"\d{8}", tag):
        sys.exit("Tag als JJJJ-MM-TT angeben, z. B. 2026-12-05")

    if not a.nur_daten:
        dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain"],
                               capture_output=True, text=True).stdout.strip()
        ahead = subprocess.run(["git", "-C", str(REPO), "log", "--oneline", "@{u}..HEAD"],
                               capture_output=True, text=True).stdout.strip()
        if dirty or ahead:
            sys.exit(f"{REPO} hat nicht committete oder nicht gepushte Änderungen – das Repo wird nicht gelöscht.\n"
                     "Nur die Aufnahmen aufräumen:  ./cleanup.py --nur-daten")
    ddir = data_dir()
    if recording_active(ddir):
        sys.exit("Es läuft gerade eine Aufnahme – erst stoppen.")
    uploaded, sums = load_journal()
    server = Server()
    sessions = sorted(p for p in ddir.iterdir() if p.is_dir() and SESSION_RE.match(p.name)) \
        if ddir.is_dir() else []

    print(f"Datenordner: {ddir}")
    if server.readable:
        print("Prüfung: direkt auf dem Server (Freigabelink lesbar) – Größe und SHA1 jeder Datei …", flush=True)
    else:
        print(f"Prüfung: Server nicht lesbar (Link nur zum Hochladen oder keiner) → Upload-Journal {JOURNAL}"
              f" ({len(uploaded)} Dateien)" if uploaded else
              f"Prüfung: Server nicht lesbar und kein Upload-Journal ({JOURNAL})")
    weg, bleibt, ungeprueft = [], [], []
    for d in sessions:
        if tag and SESSION_RE.match(d.name).group(2) != tag:
            ungeprueft.append(d)
        else:
            (bleibt if check(d, uploaded, server) else weg).append(d)
    zeit = ddir / "zeitabgleich.csv"
    zeit_ok = zeit.exists() and hashlib.sha1(zeit.read_bytes()).hexdigest() in sums

    if weg:
        print(f"\nVollständig oben, wird gelöscht ({len(weg)}, {human(sum(map(size_of, weg)))}):")
        for d in weg:
            print(f"  {d.name}")
    if ungeprueft:
        print(f"\nAndere Tage als {a.tag}, wird OHNE Prüfung gelöscht ({len(ungeprueft)}, "
              f"{human(sum(map(size_of, ungeprueft)))}):")
        for d in ungeprueft:
            print(f"  {d.name}")
    if bleibt:
        print(f"\nNICHT (vollständig) hochgeladen ({len(bleibt)}, {human(sum(map(size_of, bleibt)))}):")
        for d in bleibt:
            fehlt = check(d, uploaded, server)
            print(f"  {d.name:28s} {'; '.join(fehlt[:3])}{' …' if len(fehlt) > 3 else ''}")
        if not a.behalten:
            print("\nNichts gelöscht. Erst hochladen:  tools/upload_nextcloud.py <JJJJ-MM-TT>\n"
                  "oder diese Aufnahmen behalten und den Rest aufräumen:  ./cleanup.py --behalten")
            sys.exit(1)
        print("  → bleiben liegen (--behalten)")
    if zeit.exists():
        print(f"\nzeitabgleich.csv: {'hochgeladen, wird gelöscht' if zeit_ok else 'NICHT in dieser Fassung hochgeladen, bleibt'}")

    others = [p for p in ddir.iterdir() if p not in sessions and p.name not in DATA_HELPERS
              and p.name != "zeitabgleich.csv"] if ddir.is_dir() else []
    if others:
        print("\nAndere Dateien im Datenordner (bleiben):", ", ".join(p.name for p in others))

    if not a.nur_daten:
        print("\nSoftware entfernen:")
        print("  ./uninstall.sh         Dienst camrec, WLAN-Profile camrec-*, udev/polkit/sudo/chrony-Regeln, Tray (sudo)")
        print(f"  Menüeinträge, {CONFIG_DIR} (Freigabelink), {STATE_DIR} (Upload-Journal)")
        print(f"  {REPO}  (Repo samt .venv)")

    if a.dry_run:
        print("\n--dry-run: nichts gelöscht.")
        return
    if not weg and not ungeprueft and a.nur_daten and not zeit_ok:
        print("\nNichts zu tun.")
        return
    if input("\nZum Ausführen „löschen“ eingeben: ").strip().lower() != "löschen":
        sys.exit("Abgebrochen, nichts gelöscht.")

    claude_used = any((ddir / n).exists() for n in (".claude_chat.json", ".claude_remote"))

    # 1. Daten
    for d in weg + ungeprueft:
        shutil.rmtree(d)
        print(f"gelöscht: {d.name}")
    if zeit_ok:
        zeit.unlink()
    if not bleibt:
        for name in DATA_HELPERS:
            p = ddir / name
            if p.exists() or p.is_socket():
                p.unlink()
        try:
            ddir.rmdir()  # nur wenn leer
            print(f"gelöscht: {ddir}")
        except OSError:
            pass
    if a.nur_daten:
        print("Fertig (Software bleibt).")
        return

    # 2. Software
    r = subprocess.run([str(REPO / "uninstall.sh")])
    if r.returncode != 0:
        sys.exit(f"uninstall.sh ist fehlgeschlagen ({r.returncode}) – Repo bleibt, bitte erneut ausführen.")
    for p in MENU_FILES:
        p.unlink(missing_ok=True)
    shutil.rmtree(CONFIG_DIR, ignore_errors=True)
    if not bleibt:
        shutil.rmtree(STATE_DIR, ignore_errors=True)
    else:
        print(f"Upload-Journal bleibt ({JOURNAL}), weil noch Aufnahmen liegen.")

    # 3. Claude-Anmeldung (Tab „Claude“ der Webapp nutzt die normale Claude-Code-Anmeldung dieses Benutzers)
    if claude_used:
        print("Der Tab „Claude“ der Webapp wurde auf diesem Laptop benutzt (Anmeldung = Claude Code dieses Benutzers).")
        if input("Claude Code hier abmelden? [j/N] ").strip().lower() in ("j", "ja", "y"):
            claude = subprocess.run(
                [str(REPO / ".venv/bin/python"), "-c",
                 f"import sys; sys.path.insert(0, {str(REPO)!r}); from camrec.claude import find_claude; "
                 "print(find_claude() or '')"], capture_output=True, text=True).stdout.strip() \
                or shutil.which("claude")
            ok = bool(claude) and subprocess.run([claude, "auth", "logout"]).returncode == 0
            print("Claude abgemeldet." if ok else "Abmelden fehlgeschlagen – von Hand: claude auth logout")

    # 4. Repo zuletzt (dieses Skript ist schon geladen)
    os.chdir(HOME)
    shutil.rmtree(REPO)
    print(f"gelöscht: {REPO}\nFertig. Apt-Pakete (ffmpeg, chrony, …) sind noch installiert.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nAbgebrochen.")
