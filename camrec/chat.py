"""Chat mit Claude Code direkt in der Webapp (Tab "Claude").

Claude läuft über das Claude Agent SDK (bringt Claude Code mit) im Repo-Ordner dieses Laptops, mit der
Anmeldung aus `claude auth login`. Alles, was Claude tun will und nicht nur liest (Befehle, Dateien ändern),
erscheint in der Webapp zur Freigabe. sudo-Befehle fragen zusätzlich für jeden einzelnen Befehl nach dem
Passwort – ebenfalls in der Webapp (tools/claude-bin/sudo + tools/askpass über einen Unix-Socket).
Das Gespräch (Verlauf + Sitzungs-ID) übersteht einen Neustart des Dienstes.
"""
import asyncio
import getpass
import warnings
import itertools
import json
import os
import socket
import threading
import time
from pathlib import Path

from .camera import log

REPO = Path(__file__).resolve().parent.parent
READ_ONLY_TOOLS = ["Read", "Glob", "Grep", "LS", "TodoWrite", "NotebookRead",
                   # reine Lesebefehle ohne Rückfrage
                   "Bash(camrec status:*)", "Bash(camrec list:*)", "Bash(camrec check:*)", "Bash(journalctl:*)",
                   "Bash(systemctl status:*)", "Bash(lsusb:*)", "Bash(df:*)", "Bash(free:*)", "Bash(uptime:*)"]
MAX_EVENTS = 400
APPEND_PROMPT = """\
Du hilfst über eine Handy-Webapp bei Fehlersuche und Reparaturen an einem Helmkamera-Laptop ({cam_id}):
Intel RealSense D455 am Helm, Laptop zugeklappt im Rucksack, Aufnahmedienst `camrec` (systemd, dieses Repo).
- Antworte auf Deutsch, kurz und handytauglich (wenige Sätze, kurze Listen, keine langen Codeblöcke).
- Nützlich: `camrec status`, `camrec log` (journalctl -u camrec), `camrec list`, `camrec check <ordner>`,
  `nmcli`, `lsusb`, `journalctl -b`. Aufnahmen liegen in {data_dir}.
- Im Zustand "idle" ist die Kamera absichtlich aus (niemand schaut zu, keine Aufnahme); ob sie angesteckt
  ist, zeigt `camera_usb_mbps` in `camrec status` (5000 = USB 3, 480 = USB 2, null = nicht angesteckt).
- `camrec restart` startet den Dienst ohne Passwort neu; dabei wird auch diese Sitzung kurz unterbrochen
  und danach fortgesetzt. Läuft gerade eine Aufnahme (`camrec status`), vorher fragen.
- sudo funktioniert: Der Nutzer bestätigt jeden sudo-Befehl mit seinem Passwort in der Webapp.
  Nutze sudo nur, wenn es wirklich nötig ist, und sag vorher kurz, wofür.
"""


def _short(v, n=300):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    return s if len(s) <= n else s[:n] + " …"


def _tool_summary(name, inp):
    if name == "Bash":
        return inp.get("command", "")
    if name in ("Read", "Write", "Edit", "MultiEdit", "NotebookEdit"):
        return inp.get("file_path") or inp.get("notebook_path") or ""
    if name in ("Glob", "Grep"):
        return inp.get("pattern", "")
    if name in ("WebFetch",):
        return inp.get("url", "")
    if name == "WebSearch":
        return inp.get("query", "")
    return _short(inp, 200)


class ClaudeChat:
    def __init__(self, cam_id, data_dir):
        self.cam_id = cam_id
        self.data_dir = str(data_dir)
        self.file = Path(data_dir) / ".claude_chat.json"
        self.sock_path = str(Path(data_dir) / ".askpass.sock")
        self.lock = threading.RLock()
        self.events, self.session_id = [], None
        self._ids = itertools.count(1)
        self.pending = {}        # id -> {"kind": "permission"|"sudo", ..., "_resolve": fn}
        self.always = set()      # Werkzeuge, die für diese Sitzung immer erlaubt sind
        self.busy = False
        self.client = None
        self._load()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="claude-chat").start()
        threading.Thread(target=self._askpass_server, daemon=True, name="askpass").start()

    # ------------------------------------------------------------------ Verlauf
    def _load(self):
        try:
            d = json.loads(self.file.read_text())
            self.events, self.session_id = d.get("events", []), d.get("session_id")
            self._ids = itertools.count(max((e["i"] for e in self.events), default=0) + 1)
            if self.events and self.session_id:
                self._add("info", text="Dienst neu gestartet – das Gespräch geht weiter.", save=False)
        except (OSError, ValueError, KeyError):
            pass

    def _save(self):
        try:
            tmp = self.file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"session_id": self.session_id, "events": self.events[-MAX_EVENTS:]},
                                      ensure_ascii=False))
            os.chmod(tmp, 0o600)
            tmp.replace(self.file)
        except OSError as ex:
            log("Chat speichern:", ex)

    def _add(self, kind, save=True, **kw):
        with self.lock:
            ev = {"i": next(self._ids), "t": time.time(), "kind": kind, **kw}
            self.events.append(ev)
            del self.events[:-MAX_EVENTS]
            if save:
                self._save()
            return ev

    def _update(self, ev, **kw):
        with self.lock:
            ev.update(kw)
            ev["u"] = next(self._ids)   # geändert -> Webapp holt es erneut
            self._save()

    # ------------------------------------------------------------------ Claude
    def _options(self):
        from claude_agent_sdk import ClaudeAgentOptions
        warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")  # Lesewerkzeuge: gewollt
        path = f"{REPO / 'tools/claude-bin'}:{Path.home() / '.local/bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}"
        return ClaudeAgentOptions(
            cwd=str(REPO),
            system_prompt={"type": "preset", "preset": "claude_code",
                           "append": APPEND_PROMPT.format(cam_id=self.cam_id, data_dir=self.data_dir)},
            allowed_tools=READ_ONLY_TOOLS,
            permission_mode="default",
            can_use_tool=self._can_use_tool,
            resume=self.session_id,
            env={"PATH": path, "SUDO_ASKPASS": str(REPO / "tools/askpass"), "CAMREC_ASKPASS_SOCK": self.sock_path,
                 "NOTIFY_SOCKET": "", "WATCHDOG_USEC": ""},
            stderr=lambda line: log("claude:", line.rstrip()[:300]),
        )

    async def _ensure_client(self):
        if self.client is None:
            from claude_agent_sdk import ClaudeSDKClient
            c = ClaudeSDKClient(self._options())
            await c.connect()
            self.client = c

    async def _drop_client(self):
        c, self.client = self.client, None
        if c is not None:
            try:
                await c.disconnect()
            except Exception:
                pass

    async def _turn(self, text):
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, UserMessage
        from claude_agent_sdk import TextBlock, ToolResultBlock, ToolUseBlock
        tools = {}
        t0 = time.time()
        try:
            await self._ensure_client()
            await self.client.query(text)
            async for msg in self.client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for b in msg.content:
                        if isinstance(b, TextBlock) and b.text.strip():
                            self._add("assistant", text=b.text, sub=bool(msg.parent_tool_use_id))
                        elif isinstance(b, ToolUseBlock):
                            tools[b.id] = self._add("tool", name=b.name, summary=_tool_summary(b.name, b.input),
                                                    sub=bool(msg.parent_tool_use_id))
                    if msg.error:
                        self._add("error", text=f"Fehler: {msg.error}")
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for b in msg.content:
                        if isinstance(b, ToolResultBlock) and b.tool_use_id in tools:
                            c = b.content
                            if isinstance(c, list):
                                c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                            self._update(tools[b.tool_use_id], result=_short(c or "", 3000), error=bool(b.is_error))
                elif isinstance(msg, SystemMessage) and msg.subtype == "init":
                    sid = msg.data.get("session_id")
                    if sid:
                        self.session_id = sid
                elif isinstance(msg, ResultMessage):
                    self.session_id = msg.session_id or self.session_id
                    if msg.is_error:
                        self._add("error", text="; ".join(msg.errors or []) or f"Abbruch ({msg.subtype})")
                    self._add("done", secs=round(time.time() - t0), cost=msg.total_cost_usd)
        except Exception as ex:
            log("Claude-Chat:", repr(ex))
            self._add("error", text=f"{type(ex).__name__}: {ex}")
            await self._drop_client()
        finally:
            self.busy = False
            self._save()

    async def _can_use_tool(self, name, inp, ctx):
        from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny
        if name in self.always:
            return PermissionResultAllow()
        fut = self.loop.create_future()
        pid = next(self._ids)
        detail = _tool_summary(name, inp)
        if name in ("Edit", "MultiEdit") and inp.get("new_string") is not None:
            detail += "\n− " + _short(inp.get("old_string", ""), 600) + "\n+ " + _short(inp.get("new_string", ""), 600)
        elif name == "Write":
            detail += "\n" + _short(inp.get("content", ""), 800)
        with self.lock:
            self.pending[pid] = {"id": pid, "kind": "permission", "tool": name, "detail": detail,
                                 "reason": ctx.decision_reason,
                                 "_resolve": lambda v: self.loop.call_soon_threadsafe(
                                     lambda: fut.done() or fut.set_result(v))}
        try:
            decision = await asyncio.wait_for(fut, timeout=1800)
        except asyncio.TimeoutError:
            decision = "deny"
        finally:
            self.pending.pop(pid, None)
        if decision in ("allow", "always"):
            if decision == "always":
                self.always.add(name)
            return PermissionResultAllow()
        self._add("info", text=f"{name} abgelehnt")
        return PermissionResultDeny(message="Der Nutzer hat das in der Webapp abgelehnt.")

    # ------------------------------------------------------------------ sudo über die Webapp
    def _askpass_server(self):
        try:
            os.unlink(self.sock_path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)          # Socket nur für diesen Benutzer
        try:
            srv.bind(self.sock_path)
        finally:
            os.umask(old)
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            threading.Thread(target=self._askpass_conn, args=(conn,), daemon=True).start()

    def _askpass_conn(self, conn):
        with conn:
            try:
                conn.settimeout(5)
                req = json.loads(conn.makefile().readline() or "{}")
                done, box = threading.Event(), {}
                pid = next(self._ids)
                cmd = req.get("command") or "?"
                with self.lock:
                    self.pending[pid] = {"id": pid, "kind": "sudo", "tool": "sudo", "detail": cmd,
                                         "_resolve": lambda v: (box.update(pw=v), done.set())}
                log(f"sudo angefragt: {cmd[:200]}")
                done.wait(300)
                self.pending.pop(pid, None)
                pw = box.get("pw")
                conn.settimeout(5)
                conn.sendall(json.dumps({"password": pw}).encode() + b"\n")
                self._add("info", text=("sudo freigegeben: " if pw is not None else "sudo abgelehnt: ") + _short(cmd, 200))
            except Exception as ex:
                log("askpass:", ex)

    # ------------------------------------------------------------------ Webapp
    def send(self, text):
        text = (text or "").strip()
        if not text:
            raise RuntimeError("Leere Nachricht")
        with self.lock:
            if self.busy:
                raise RuntimeError("Claude arbeitet noch – warten oder „Stopp“")
            self.busy = True
        self._add("user", text=text)
        asyncio.run_coroutine_threadsafe(self._turn(text), self.loop)

    def answer(self, pid, decision, password=None):
        with self.lock:
            p = self.pending.get(int(pid))
        if p is None:
            raise RuntimeError("Anfrage nicht mehr offen")
        if p["kind"] == "sudo":
            p["_resolve"](password if decision == "allow" and password else None)
        else:
            p["_resolve"](decision if decision in ("allow", "always") else "deny")

    def interrupt(self):
        for p in list(self.pending.values()):
            p["_resolve"](None if p["kind"] == "sudo" else "deny")
        if self.client is not None and self.busy:
            asyncio.run_coroutine_threadsafe(self.client.interrupt(), self.loop)
            self._add("info", text="Gestoppt")

    def reset(self):
        self.interrupt()
        asyncio.run_coroutine_threadsafe(self._drop_client(), self.loop).result(15)
        with self.lock:
            self.events, self.session_id, self.always, self.busy = [], None, set(), False
            self._save()

    def status(self, since=0):
        with self.lock:
            evs = [e for e in self.events if max(e["i"], e.get("u", 0)) > since]
            last = max((max(e["i"], e.get("u", 0)) for e in self.events), default=0)
            pend = [{k: v for k, v in p.items() if not k.startswith("_")} for p in self.pending.values()]
        return {"busy": self.busy, "events": evs, "last": last, "pending": pend, "session": bool(self.session_id),
                "always": sorted(self.always), "user": getpass.getuser()}

    def shutdown(self):
        try:
            asyncio.run_coroutine_threadsafe(self._drop_client(), self.loop).result(5)
        except Exception:
            pass
