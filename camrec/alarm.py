"""Akustische Meldungen über die Laptop-Lautsprecher (Ton + deutsche Sprachausgabe).

Der Laptop steckt zugeklappt im Rucksack: Probleme bei der Aufnahme sollen hörbar sein, nicht erst
hinterher in den Daten. Für Warnungen und Alarme wird der Lautsprecher kurz entstummt und auf
`sound_volume` gestellt, danach wird der vorherige Zustand wiederhergestellt.

Ausgabe, in dieser Reihenfolge:
  1. PipeWire/PulseAudio der angemeldeten Sitzung dieses Benutzers (/run/user/<uid>)
  2. direkt ALSA auf der eingebauten Soundkarte (wenn niemand angemeldet ist; braucht Gruppe "audio")
Sprache: espeak-ng (Paket espeak-ng); fehlt es, gibt es nur Töne.
"""
import io
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave

import numpy as np

from .camera import log

RATE = 22050


def _tone(freqs, dur, gap=0.06, amp=0.6):
    """Folge von Sinustönen (mit kurzen Rampen gegen Knacken) als int16."""
    out = []
    for f in freqs:
        n = int(RATE * dur)
        t = np.arange(n) / RATE
        x = np.sin(2 * np.pi * f * t) + 0.25 * np.sin(4 * np.pi * f * t)  # Oberton: auch auf kleinen Lautsprechern laut
        ramp = np.minimum(1, np.minimum(np.arange(n), n - 1 - np.arange(n)) / (0.01 * RATE))
        out += [x * ramp / 1.25 * amp, np.zeros(int(RATE * gap))]
    return (np.concatenate(out) * 32767).astype(np.int16)


TONES = {
    "chime": lambda: _tone([880], 0.12),
    "info": lambda: _tone([660, 880], 0.14),
    "warn": lambda: _tone([880, 880, 880], 0.16, gap=0.1),
    "crit": lambda: _tone([1100, 750] * 4, 0.18, gap=0.02, amp=0.8),
}


def _wav_bytes(pcm):
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm.tobytes())
    return b.getvalue()


class Speaker:
    def __init__(self, cfg):
        self.enabled = bool(cfg.get("sound", True))
        self.volume = int(cfg.get("sound_volume", 100))  # 0 = Lautstärke nicht anfassen
        self.info = bool(cfg.get("sound_info", True))    # False: nur Warnungen/Alarme ansagen
        # MBROLA-Stimme (Paket mbrola-de6) klingt deutlich natürlicher als die Standardstimme von espeak-ng
        self.voice = cfg.get("sound_voice") or ("mb-de6" if os.path.exists("/usr/share/mbrola/de6") else "de")
        self.speed = int(cfg.get("sound_speed", 140))  # Wörter/min (espeak-Standard 175)
        self.q = queue.Queue(maxsize=20)
        self.state = {"ok": None, "via": None, "error": None, "speech": shutil.which("espeak-ng") is not None}
        self._env = None
        self._alsa_dev = None
        if not self.state["speech"]:
            log("espeak-ng fehlt – Meldungen nur als Ton (sudo apt install espeak-ng)")
        threading.Thread(target=self._loop, daemon=True, name="speaker").start()

    # ------------------------------------------------------------------ öffentlich
    def say(self, level, text=None):
        """level: chime | info | warn | crit. Nicht blockierend."""
        if not self.enabled or (level in ("info", "chime") and not self.info):
            return
        try:
            self.q.put_nowait((level, text))
        except queue.Full:
            pass

    # ------------------------------------------------------------------ intern
    def _speech(self, text):
        if not text or not self.state["speech"]:
            return None
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            r = subprocess.run(["espeak-ng", "-v", self.voice, "-s", str(self.speed), "-g", "6", "-a", "200",
                                "-w", f.name, text],
                               capture_output=True, timeout=20)
            if r.returncode != 0:
                return None
            with wave.open(f.name) as w:
                sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
                x = np.frombuffer(w.readframes(n), np.int16)
        if ch > 1:
            x = x[::ch]
        if sr != RATE:
            x = np.interp(np.arange(0, len(x), sr / RATE), np.arange(len(x)), x).astype(np.int16)
        return x

    def _session_env(self):
        rd = f"/run/user/{os.getuid()}"
        if os.path.exists(f"{rd}/pipewire-0") or os.path.exists(f"{rd}/pulse/native"):
            return dict(os.environ, XDG_RUNTIME_DIR=rd)
        return None

    def _find_alsa(self):
        """Eingebaute Soundkarte (nicht HDMI) für die direkte ALSA-Ausgabe."""
        try:
            out = subprocess.run(["aplay", "-l"], capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.TimeoutExpired):
            return None
        for m in re.finditer(r"^card (\d+): (\S+) \[.*?\], device (\d+): (.*)$", out, re.M):
            if "hdmi" not in m.group(4).lower() and "hdmi" not in m.group(2).lower():
                return m.group(1), f"plughw:{m.group(1)},{m.group(3)}"
        return None

    def _volume_pw(self, env):
        """Lautsprecher entstummen + Lautstärke setzen; liefert Funktion zum Zurücksetzen."""
        if not self.volume:
            return lambda: None
        if not shutil.which("wpctl"):
            return self._volume_pactl(env)
        sink = "@DEFAULT_AUDIO_SINK@"
        r = subprocess.run(["wpctl", "get-volume", sink], capture_output=True, text=True, env=env, timeout=5)
        m = re.search(r"Volume: ([\d.]+)", r.stdout)
        if not m:
            return lambda: None
        old_vol, old_mute = m.group(1), "[MUTED]" in r.stdout
        subprocess.run(["wpctl", "set-mute", sink, "0"], env=env, timeout=5)
        subprocess.run(["wpctl", "set-volume", sink, f"{self.volume / 100:.2f}"], env=env, timeout=5)

        def restore():
            subprocess.run(["wpctl", "set-volume", sink, old_vol], env=env, timeout=5)
            if old_mute:
                subprocess.run(["wpctl", "set-mute", sink, "1"], env=env, timeout=5)
        return restore

    def _volume_pactl(self, env):
        """Wie _volume_pw, für PulseAudio (Ubuntu 22.04)."""
        if not shutil.which("pactl"):
            return lambda: None
        sink = "@DEFAULT_SINK@"
        run = lambda *a: subprocess.run(["pactl", *a], capture_output=True, text=True, env=env, timeout=5)
        m = re.search(r"(\d+)%", run("get-sink-volume", sink).stdout)
        if not m:
            return lambda: None
        old_vol, old_mute = m.group(1), "yes" in run("get-sink-mute", sink).stdout
        run("set-sink-mute", sink, "0")
        run("set-sink-volume", sink, f"{self.volume}%")

        def restore():
            run("set-sink-volume", sink, f"{old_vol}%")
            if old_mute:
                run("set-sink-mute", sink, "1")
        return restore

    def _volume_alsa(self, card):
        if not self.volume or not shutil.which("amixer"):
            return lambda: None
        saved = []
        for ctl in ("Master", "Speaker", "PCM"):
            r = subprocess.run(["amixer", "-c", card, "sget", ctl], capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                continue
            m = re.search(r"\[(\d+)%\](?:.*?\[(on|off)\])?", r.stdout)
            if m:
                saved.append((ctl, m.group(1), m.group(2)))
                subprocess.run(["amixer", "-q", "-c", card, "sset", ctl, f"{self.volume}%", "unmute"], timeout=5)

        def restore():
            for ctl, vol, sw in saved:
                sw_arg = [] if sw is None else ["mute" if sw == "off" else "unmute"]
                subprocess.run(["amixer", "-q", "-c", card, "sset", ctl, f"{vol}%", *sw_arg], timeout=5)
        return restore

    def _play(self, wav, loud):
        # als Datei übergeben: pw-play liest von stdin rohe 48-kHz-Daten und ignoriert den WAV-Kopf (-> doppelt so schnell)
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(wav)
            f.flush()
            return self._play_file(f.name, loud)

    def _play_file(self, path, loud):
        errors = []
        env = self._session_env()
        if env is not None:
            player = "pw-play" if shutil.which("pw-play") else "paplay" if shutil.which("paplay") else None
            if player:
                restore = self._volume_pw(env) if loud else (lambda: None)
                try:
                    r = subprocess.run([player, path], capture_output=True, env=env, timeout=60)
                    if r.returncode == 0:
                        return "pipewire"
                    errors.append(f"{player}: {r.stderr.decode(errors='replace').strip()[:120]}")
                finally:
                    restore()
        if self._alsa_dev is None:
            self._alsa_dev = self._find_alsa() or False
        if self._alsa_dev:
            card, dev = self._alsa_dev
            restore = self._volume_alsa(card) if loud else (lambda: None)
            try:
                r = subprocess.run(["aplay", "-q", "-D", dev, path], capture_output=True, timeout=60)
                if r.returncode == 0:
                    return "alsa " + dev
                errors.append(f"aplay {dev}: {r.stderr.decode(errors='replace').strip()[:120]}")
            finally:
                restore()
        raise RuntimeError("; ".join(errors) or "keine Audioausgabe gefunden")

    def _loop(self):
        while True:
            level, text = self.q.get()
            try:
                parts = [TONES.get(level, TONES["info"])()]
                sp = self._speech(text)
                if sp is not None:
                    parts.append(sp)
                    if level == "crit":  # Alarm: Ton + Text zweimal
                        parts += [np.zeros(int(RATE * 0.3), np.int16), TONES["crit"](), sp]
                via = self._play(_wav_bytes(np.concatenate(parts)), loud=level in ("warn", "crit"))
                if self.state["via"] != via or not self.state["ok"]:
                    log(f"Ton: Ausgabe über {via}")
                self.state.update(ok=True, via=via, error=None)
            except Exception as ex:
                if self.state["error"] != str(ex):
                    log("Ton fehlgeschlagen:", ex)
                self.state.update(ok=False, error=str(ex))


class Alarms:
    """Aktive Probleme: werden beim Auftreten angesagt und wiederholt, bis sie behoben oder quittiert sind."""

    def __init__(self, speaker):
        self.speaker = speaker
        self.active = {}  # key -> {level, text, since, next, ack, repeat}
        self.lock = threading.Lock()

    def raise_(self, key, level, text, repeat=30):
        now = time.monotonic()
        with self.lock:
            a = self.active.get(key)
            if a is not None and a["text"] == text:
                return
            self.active[key] = {"level": level, "text": text, "since": time.time(), "next": now + repeat,
                                "ack": False, "repeat": repeat}
        log(f"ALARM [{level}] {text}")
        self.speaker.say(level, text)

    def clear(self, key, say=None):
        with self.lock:
            a = self.active.pop(key, None)
        if a is not None:
            log(f"behoben: {a['text']}")
            if say:
                self.speaker.say("info", say)

    def is_active(self, key):
        return key in self.active

    def ack(self):
        with self.lock:
            for a in self.active.values():
                a["ack"] = True
            # nur einmalige Meldungen verschwinden beim Quittieren
            for k in [k for k, a in self.active.items() if not a["repeat"]]:
                del self.active[k]

    def tick(self):
        now = time.monotonic()
        with self.lock:
            due = [a for a in self.active.values() if a["repeat"] and not a["ack"] and now >= a["next"]]
            for a in due:
                a["next"] = now + a["repeat"]
        for a in due:
            self.speaker.say(a["level"], a["text"])

    def list(self):
        with self.lock:
            return [{"key": k, "level": a["level"], "text": a["text"], "since": a["since"], "ack": a["ack"]}
                    for k, a in sorted(self.active.items(), key=lambda kv: kv[1]["since"])]
