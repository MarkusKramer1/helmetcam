"""Claude Code auf dem Laptop einrichten (Tab "Claude" der Webapp): Anmeldung vom Handy aus.

Claude Code bringt das Claude Agent SDK (requirements.txt) schon mit; eine eigene Installation ist nur nötig,
falls das fehlt. `claude auth login` läuft in einem Pseudo-Terminal: Der Link geht an die Webapp, der Code von
der Anmeldeseite kommt von dort zurück. Der eigentliche Chat steckt in camrec/chat.py.
"""
import fcntl
import glob
import json
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from collections import deque
from pathlib import Path

from .camera import log

REPO = Path(__file__).resolve().parent.parent
INSTALL_CMD = "curl -fsSL https://claude.ai/install.sh | bash"
_ANSI = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;?<>=]*[ -/]*[@-~]|\x1b[()][0-9A-Za-z]|\x1b[=>78]|[\x00-\x08\x0b-\x1f\x7f]")
_OSC8 = re.compile(r"\x1b\]8;[^;]*;(https?://[^\x07\x1b]+)(?:\x07|\x1b\\)")
_URL = re.compile(r"https?://[^\s\x07\x1b\"'<>]+")


_VERSIONS = {}  # (Pfad, mtime) -> Versions-Tupel


def _version_of(path):
    try:
        key = (path, os.stat(path).st_mtime)
    except OSError:
        return None
    if key not in _VERSIONS:
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20).stdout
            m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
            _VERSIONS[key] = tuple(map(int, m.groups())) if m else None
        except Exception:
            _VERSIONS[key] = None
    return _VERSIONS[key]


def find_claude():
    """Neueste installierte Claude-Code-Version (alte npm-Installationen kennen z. B. `auth status` nicht)."""
    home = Path.home()
    bundled = None
    try:
        import claude_agent_sdk
        bundled = str(Path(claude_agent_sdk.__file__).parent / "_bundled/claude")
    except ImportError:
        pass
    cands = [shutil.which("claude"), str(home / ".local/bin/claude"), str(home / ".claude/local/claude"), bundled,
             *glob.glob(str(home / ".nvm/versions/node/*/bin/claude")), "/usr/local/bin/claude", "/usr/bin/claude"]
    found = {}
    for c in cands:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            found.setdefault(os.path.realpath(c), c)
    best = max(found.values(), key=lambda c: _version_of(c) or (0,), default=None)
    return best


class ClaudeManager:
    def __init__(self, cam_id):
        self.cam_id = cam_id
        self.lock = threading.Lock()
        self.job = None            # {"kind", "pid", "fd", "started", "exit"}
        self.out = deque(maxlen=400)   # Zeilen ohne Steuerzeichen
        self._partial = ""
        self.urls = []             # erkannte Links (neueste zuletzt)
        self._auth = (0.0, None)
        self._version = (0.0, None)

    # ------------------------------------------------------------------ Hilfen
    def _env(self, claude=None):
        env = {k: v for k, v in os.environ.items()
               if k not in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID", "INVOCATION_ID", "DISPLAY",
                            "WAYLAND_DISPLAY", "CLAUDECODE", "JOURNAL_STREAM")}
        home = str(Path.home())
        extra = [f"{home}/.local/bin"] + ([os.path.dirname(claude)] if claude else [])
        env.update(HOME=home, TERM="xterm-256color", LANG=env.get("LANG", "C.UTF-8"), BROWSER="/bin/false",
                   PATH=":".join(extra + [env.get("PATH", "/usr/local/bin:/usr/bin:/bin")]))
        return env

    def auth(self, max_age=10):
        t, v = self._auth
        if time.monotonic() - t < max_age:
            return v
        c = find_claude()
        v = None
        if c:
            try:
                r = subprocess.run([c, "auth", "status", "--json"], capture_output=True, text=True, timeout=20,
                                   env=self._env(c), cwd=str(REPO))
                v = json.loads(r.stdout)
            except Exception:
                v = None
        self._auth = (time.monotonic(), v)
        return v

    def version(self):
        t, v = self._version
        c = find_claude()
        if c and (v is None or time.monotonic() - t > 300):
            try:
                v = subprocess.run([c, "--version"], capture_output=True, text=True, timeout=20,
                                   env=self._env(c)).stdout.strip()
            except Exception:
                v = None
            self._version = (time.monotonic(), v)
        return v if c else None

    def running(self):
        j = self.job
        return j is not None and j["exit"] is None

    # ------------------------------------------------------------------ Prozesse im Pseudo-Terminal
    def _spawn(self, kind, argv, cwd):
        with self.lock:
            if self.running():
                raise RuntimeError(f"Es läuft schon: {self.job['kind']}")
            self.out.clear()
            self._partial = ""
            self.urls = []
            pid, fd = pty.fork()
            if pid == 0:  # Kind
                try:
                    os.chdir(cwd)
                    os.execvpe(argv[0], argv, self._env(find_claude()))
                finally:
                    os._exit(127)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 110, 0, 0))
            self.job = {"kind": kind, "pid": pid, "fd": fd, "started": time.time(), "exit": None}
            log(f"Claude: {kind} gestartet")
        threading.Thread(target=self._reader, args=(self.job,), daemon=True).start()

    def _reader(self, job):
        fd = job["fd"]
        while True:
            try:
                r, _, _ = select.select([fd], [], [], 1.0)
                if not r:
                    if os.waitpid(job["pid"], os.WNOHANG)[0]:
                        break
                    continue
                data = os.read(fd, 65536)
                if not data:
                    break
            except OSError:
                break
            self._feed(data.decode(errors="replace"))
        try:
            _, status = os.waitpid(job["pid"], 0)
            job["exit"] = os.waitstatus_to_exitcode(status)
        except ChildProcessError:
            job["exit"] = job["exit"] if job["exit"] is not None else -1
        try:
            os.close(fd)
        except OSError:
            pass
        self._auth = (0.0, None)
        self._version = (0.0, None)
        log(f"Claude: {job['kind']} beendet (Code {job['exit']})")

    def _feed(self, text):
        for u in _OSC8.findall(text) + _URL.findall(_ANSI.sub("", text)):
            u = u.rstrip(".,)")
            if u in self.urls:
                self.urls.remove(u)
            self.urls = (self.urls + [u])[-8:]
        clean = _ANSI.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        lines = (self._partial + clean).split("\n")
        self._partial = lines.pop()
        for ln in lines:
            if ln.strip() and (not self.out or self.out[-1] != ln):
                self.out.append(ln.rstrip())

    # ------------------------------------------------------------------ Aktionen der Webapp
    def install(self):
        self._spawn("install", ["bash", "-c", INSTALL_CMD], str(Path.home()))

    def login(self):
        c = find_claude()
        if not c:
            raise RuntimeError("Claude Code ist noch nicht installiert")
        self._spawn("login", [c, "auth", "login"], str(REPO))

    def stop(self):
        j = self.job
        if j is None or j["exit"] is not None:
            return
        for sig, wait in ((signal.SIGINT, 3), (signal.SIGTERM, 3), (signal.SIGKILL, 0)):
            try:
                os.kill(j["pid"], sig)
            except ProcessLookupError:
                return
            t_end = time.time() + wait
            while time.time() < t_end and j["exit"] is None:
                time.sleep(0.1)
            if j["exit"] is not None:
                return

    def send(self, text, enter=True):
        j = self.job
        if j is None or j["exit"] is not None:
            raise RuntimeError("Kein laufender Vorgang")
        os.write(j["fd"], text.encode() + (b"\r" if enter else b""))

    # ------------------------------------------------------------------ Status für die Webapp
    def status(self):
        a = self.auth()
        j = self.job
        lines = list(self.out)[-60:]
        if self._partial.strip():
            lines.append(self._partial.rstrip())
        tail = "\n".join(lines[-6:])
        prompt = None
        m = re.search(r"([^\n]*\[y/N\][^\n]*)\s*$", tail) or re.search(r"([^\n]*\[Y/n\][^\n]*)\s*$", tail)
        if m:
            prompt = {"type": "yesno", "text": m.group(1).strip()}
        elif re.search(r"(?i)paste code[^\n]*>\s*$", tail):
            prompt = {"type": "code", "text": "Code von der Anmeldeseite einfügen"}
        login_url = next((u for u in reversed(self.urls) if "oauth" in u or "/login" in u), None)
        return {
            "installed": find_claude() is not None,
            "version": self.version(),
            "logged_in": bool(a and a.get("loggedIn")),
            "account": (a or {}).get("email"),
            "plan": (a or {}).get("subscriptionType"),
            "job": None if j is None else {"kind": j["kind"], "running": j["exit"] is None, "exit": j["exit"],
                                           "started": j["started"]},
            "output": lines,
            "urls": self.urls,
            "login_url": login_url if j and j["kind"] == "login" else None,
            "prompt": prompt if self.running() else None,
            "install_cmd": INSTALL_CMD,
        }

    def shutdown(self):
        """Dienst endet: laufenden Vorgang (Installation/Anmeldung) beenden."""
        j = self.job
        if j is not None and j["exit"] is None:
            try:
                os.kill(j["pid"], signal.SIGTERM)
            except ProcessLookupError:
                pass
