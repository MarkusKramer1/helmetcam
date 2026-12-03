"""Kompakte Speicherung: ffmpeg-Writer je Bildstream, IMU-CSV, Tiefe als Disparität.

Format einer Aufnahme (ein Ordner):
    color.mkv + color.csv    Farbe, HEVC/H.264 (GPU wenn möglich)
    depth.mkv + depth.csv    Tiefe verlustfrei (FFV1, 16 bit) als Disparitätscode, siehe DisparityCodec
    imu_accel.csv, imu_gyro.csv
    events.csv, meta.json
Zeile i einer Stream-CSV gehört zu Bild i im Video (t_s = globale Gerätezeit in s).
"""
import csv
import glob
import queue
import subprocess
import threading
import time

import numpy as np

LOSSLESS = ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "4", "-slicecrc", "1", "-threads", "4"]


def _ffmpeg_ok(pre, codec_args, w=256, h=160):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", *pre, "-f", "lavfi",
           "-i", f"testsrc2=size={w}x{h}:rate=15", "-frames:v", "5", *codec_args, "-f", "null", "-"]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=20).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def detect_color_encoder(fps, quality=22):
    """Bester verfügbarer Encoder für das Farbvideo: (Name, Optionen vor -i, Codec-Optionen).

    Reihenfolge: HEVC/H.264 über VAAPI (Intel/AMD, jede Render-Node), HEVC über NVENC, libx264 (CPU).
    """
    g = ["-g", str(2 * fps), "-bf", "0"]
    tags = ["-colorspace", "bt470bg", "-color_primaries", "bt470bg", "-color_trc", "smpte170m",
            "-color_range", "tv"]
    for dev in sorted(glob.glob("/dev/dri/renderD*")):
        for codec in ("hevc_vaapi", "h264_vaapi"):
            pre = ["-vaapi_device", dev]
            args = ["-vf", "format=nv12,hwupload", "-c:v", codec, "-rc_mode", "CQP", "-qp", str(quality), *g, *tags]
            if _ffmpeg_ok(pre, args):
                return f"{codec}@{dev}", pre, args
    args = ["-pix_fmt", "yuv420p", "-c:v", "hevc_nvenc", "-preset", "p4", "-rc", "constqp", "-qp", str(quality),
            *g, *tags]
    if _ffmpeg_ok([], args):
        return "hevc_nvenc", [], args
    args = ["-c:v", "libx264", "-preset", "veryfast", "-crf", str(quality), "-pix_fmt", "yuv420p",
            "-threads", "4", *g, *tags]
    return "libx264", [], args


class StreamWriter:
    """Schreibt die Bilder eines Streams über ffmpeg in eine Videodatei, dazu eine Zeitstempel-CSV.

    Zeile i der CSV gehört zu Bild i im Video. Kommt der Encoder nicht hinterher, wird das Bild
    verworfen (und nicht in die CSV geschrieben), damit die Kamera-Callbacks nie blockieren.
    """

    def __init__(self, out, name, w, h, fps, pix_in, pre, codec_args, transform=None):
        self.name, self.w, self.h = name, w, h
        self.transform = transform
        self.video = out / f"{name}.mkv"
        self.q = queue.Queue(maxsize=max(2 * fps, 10))
        self.n = 0
        self.dropped = 0
        self.error = None
        self.log = open(out / f"ffmpeg_{name}.log", "w")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin", *pre,
               "-f", "rawvideo", "-pix_fmt", pix_in, "-s", f"{w}x{h}", "-framerate", str(fps),
               "-i", "pipe:0", *codec_args, "-y", str(self.video)]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log)
        self.csv_file = open(out / f"{name}.csv", "w", newline="")
        self.csv = csv.writer(self.csv_file)
        self.csv.writerow(["index", "frame_number", "t_s", "host_time_s"])
        self.thread = threading.Thread(target=self._run, name=f"writer-{name}", daemon=True)
        self.thread.start()

    def put(self, frame_no, t_ms, data):
        try:
            self.q.put_nowait((frame_no, t_ms, time.time(), data))
        except queue.Full:
            self.dropped += 1

    def _run(self):
        while True:
            item = self.q.get()
            if item is None:
                break
            if self.error:
                continue
            frame_no, t_ms, host, data = item
            try:
                if self.transform is not None:
                    data = self.transform(data)
                self.proc.stdin.write(data)
            except (BrokenPipeError, OSError) as ex:
                self.error = f"ffmpeg ({self.name}) beendet: {ex}"
                continue
            self.csv.writerow([self.n, frame_no, f"{t_ms / 1000.0:.6f}", f"{host:.6f}"])
            self.n += 1
            if self.n % 15 == 0:  # ~1 s: nach einem Absturz fehlen höchstens so viele Zeitstempel
                self.csv_file.flush()

    def close(self):
        self.q.put(None)
        self.thread.join()
        self.csv_file.close()
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


class ImuWriter:
    """Sammelt IMU-Werte im Kamera-Callback und schreibt sie blockweise (flush) in CSV-Dateien."""

    def __init__(self, out):
        self.files = {k: open(out / f"imu_{k}.csv", "w", newline="") for k in ("accel", "gyro")}
        for f in self.files.values():
            f.write("t_s,x,y,z\n")
        self.buf = {"accel": [], "gyro": []}
        self.lock = threading.Lock()

    def add(self, kind, t_ms, x, y, z):
        with self.lock:
            self.buf[kind].append((t_ms, x, y, z))

    def flush(self):
        with self.lock:
            buf, self.buf = self.buf, {"accel": [], "gyro": []}
        for k, rows in buf.items():
            if rows:
                self.files[k].write("".join(f"{t / 1000.0:.6f},{x:.7g},{y:.7g},{z:.7g}\n" for t, x, y, z in rows))
                self.files[k].flush()

    def close(self):
        self.flush()
        for f in self.files.values():
            f.close()


class DisparityCodec:
    """Tiefe Z (depth units) <-> Disparitätscode c = round(k / Z) mit k = q * fx * Basislinie / depth_scale.

    Die D4xx misst eigentlich Disparität; als Disparität in 1/32 Pixel lassen sich die Tiefenwerte
    exakt zurückrechnen (Z = round(k / c)), komprimieren aber ~25 % besser als Millimeter.
    Sonderwerte: Code 0 = ungültig (Z = 0), Code 65535 = Z 65535 (Sättigungswert der Kamera).
    Jedes Bild wird beim Schreiben zurückgerechnet und verglichen (Statistik in meta.json).
    """

    def __init__(self, k):
        self.k = float(k)
        self.n_frames = 0
        self.n_valid = 0
        self.n_mismatch = 0
        self.max_abs_err = 0

    def encode(self, data):
        z = np.frombuffer(data, np.uint16)
        m = z > 0
        zf = z[m].astype(np.float64)
        c = np.clip(np.rint(self.k / zf), 1, 65534)
        sat = zf == 65535
        c[sat] = 65535
        code = np.zeros(z.shape, np.uint16)
        code[m] = c
        zr = np.rint(self.k / c)
        zr[sat] = 65535
        diff = np.abs(zr - zf)
        self.n_frames += 1
        self.n_valid += int(m.sum())
        bad = diff > 0
        if bad.any():
            self.n_mismatch += int(bad.sum())
            self.max_abs_err = max(self.max_abs_err, int(diff.max()))
        return code.tobytes()

    def stats(self):
        return {"frames": self.n_frames, "valid_pixels": self.n_valid, "mismatch_pixels": self.n_mismatch,
                "max_abs_err_units": self.max_abs_err}
