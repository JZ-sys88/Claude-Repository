"""Local review studio: watch candidates, trim start/end, render the picks.

The contact sheet only shows a still, so it cannot tell you whether a cut starts
late or ends early. This serves a page that plays each moment: YouTube through its
embedded player, Twitch from a small local copy (its embed demands a login for
mature-rated streams) and saves your trims to picks.json.

Standard library only. Binds to localhost unless --lan is given.
"""
import datetime as dt
import ipaddress
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import media, model

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = pathlib.Path(__file__).with_name("studio.html")
PACKAGES = ROOT / "packages"

_job = {"running": False, "log": None, "out": None, "code": None}
_lock = threading.Lock()
_previews = {}   # key -> "loading" | "ready" | error text


def preview_state(key):
    """Start fetching the local copy of a Twitch stream if there is none."""
    d = _stream_dirs()[key]
    out = d / "preview.mp4"
    if out.exists():
        return "ready"
    with _lock:
        if _previews.get(key) == "loading":
            return "loading"
        previous = _previews.pop(key, None)
        if previous and previous != "ready":
            return previous           # report a failure once, retry next time
        _previews[key] = "loading"

    def work():
        tmp = d / "preview.dl.mp4"
        url = "https://www.twitch.tv/videos/" + key.split("-", 1)[1]
        r = media._run(media.YTDLP + ["-f", "best[height<=360]/worst",
                                      "-o", str(tmp), url])
        if r.returncode == 0 and tmp.exists():
            os.replace(tmp, out)
            _previews[key] = "ready"
        else:
            _previews[key] = "download failed: " + r.stderr[-200:]

    threading.Thread(target=work, daemon=True).start()
    return "loading"


def _stream_dirs():
    """key -> folder, newest first. Keys are youtube-<id> or twitch-<id>."""
    if not PACKAGES.is_dir():
        return {}
    dirs = [d for d in PACKAGES.iterdir()
            if d.name.startswith(("youtube-", "twitch-")) and (d / "candidates.json").exists()]
    dirs.sort(key=lambda d: (d / "candidates.json").stat().st_mtime, reverse=True)
    return {d.name: d for d in dirs}


def list_streams():
    out = []
    for key, d in _stream_dirs().items():
        cands = model.load(d / "candidates.json")
        first = cands[0] if cands else {}
        kept = 0
        if (d / "picks.json").exists():
            kept = sum(c["keep"] for c in model.load(d / "picks.json"))
        out.append({"key": key, "title": first.get("stream_title") or key,
                    "count": len(cands), "kept": kept,
                    "site": key.split("-", 1)[0]})
    return out


def load_stream(key):
    d = _stream_dirs()[key]
    cands = model.load(d / "candidates.json")
    if (d / "picks.json").exists():
        clips = model.load(d / "picks.json")
    else:
        clips = [{
            "n": i,
            "start": round(c["start"], 1),
            "end": round(c["start"] + c["duration"], 1),
            "orig": [round(c["start"], 1), round(c["start"] + c["duration"], 1)],
            "keep": False,
            "quote": (c.get("detail") or {}).get("quote") or "",
            "sources": c.get("sources") or [c["source"]],
        } for i, c in enumerate(cands)]
    segs = []
    if (d / "transcript.json").exists():
        segs = model.load(d / "transcript.json")
    title = (cands[0].get("stream_title") if cands else None) or key
    site, video = key.split("-", 1)
    return {"key": key, "site": site, "video": video, "title": title,
            "clips": clips, "transcript": segs}


def save_picks(key, clips):
    d = _stream_dirs()[key]
    for c in clips:
        c["start"], c["end"] = float(c["start"]), float(c["end"])
        if not 0 <= c["start"] < c["end"]:
            raise ValueError("clip end must be after its start")
    tmp = d / "picks.tmp"
    model.save(clips, tmp)
    os.replace(tmp, d / "picks.json")


def start_render(key, kind, layout, captions):
    """Run the normal shorts/render command on the kept clips, in the background."""
    d = _stream_dirs()[key]
    kept = [c for c in load_stream(key)["clips"] if c["keep"]]
    if not kept:
        raise ValueError("no clips are ticked")
    video = key.split("-", 1)[1]
    picked = d / "picked.json"
    model.save([model.candidate("manual", c["start"], c["end"] - c["start"], 1.0,
                                vod_id=video) for c in kept], picked)

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    cmd = [sys.executable, "-u", "-X", "utf8", str(ROOT / "highlights.py")]
    # Trims are deliberate, so both length caps have to be out of the way.
    if kind == "shorts":
        out = ROOT / "outbox" / "tiktok" / f"{video}_{stamp}"
        cmd += ["shorts", str(picked), "--top", str(len(kept)),
                "--max-clip", "3600", "--layout", layout,
                "--transcript", str(d / "transcript.json"), "--outdir", str(out)]
        if not captions:
            cmd.append("--no-captions")
    elif kind == "reel":
        out = ROOT / "outbox" / "youtube" / f"{video}_{stamp}.mp4"
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd += ["render", str(picked), "--top", str(len(kept)),
                "--max-clip", "0", "-o", str(out)]
    else:
        raise ValueError("unknown render kind")

    with _lock:
        if _job["running"]:
            raise ValueError("a render is already running")
        log = d / "render.log"
        _job.update(running=True, log=log, out=str(out), code=None)

    def work():
        try:
            with open(log, "w", encoding="utf-8") as f:
                code = subprocess.run(cmd, cwd=ROOT, stdout=f,
                                      stderr=subprocess.STDOUT).returncode
        except OSError:
            code = 1
        _job.update(running=False, code=code)

    threading.Thread(target=work, daemon=True).start()


def job_status():
    tail = ""
    if _job["log"] and os.path.exists(_job["log"]):
        with open(_job["log"], encoding="utf-8", errors="replace") as f:
            tail = "".join(f.read().replace("\r", "\n").splitlines(True)[-12:])
    return {"running": _job["running"], "code": _job["code"],
            "out": _job["out"], "log": tail}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, body, status=200, ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        # A DNS-rebinding page would arrive under its own hostname.
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        if host == "localhost":
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def _send_video(self, path):
        """Serve a file with byte ranges, which is what makes seeking work."""
        size = path.stat().st_size
        m = re.match(r"bytes=(\d+)-(\d*)$", self.headers.get("Range") or "")
        first, last = 0, size - 1
        if m:
            first = int(m[1])
            last = min(int(m[2] or size - 1), size - 1)
        if first > last:
            return self._send({"error": "bad range"}, 416)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        if m:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(first)
                left = last - first + 1
                while left:
                    chunk = f.read(min(left, 1 << 18))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except ConnectionError:
            pass                      # the browser drops requests when seeking

    def do_GET(self):
        if not self._host_ok():
            return self._send({"error": "bad host"}, 403)
        try:
            if self.path == "/":
                return self._send(PAGE.read_bytes(),
                                  ctype="text/html; charset=utf-8")
            if self.path == "/api/streams":
                return self._send(list_streams())
            if self.path.startswith("/api/stream/"):
                return self._send(load_stream(self.path.rsplit("/", 1)[1]))
            if self.path.startswith("/api/preview/"):
                key = self.path.rsplit("/", 1)[1]
                return self._send({"state": preview_state(key)})
            if self.path.startswith("/media/"):
                d = _stream_dirs()[self.path.rsplit("/", 1)[1]]
                if (d / "preview.mp4").exists():
                    return self._send_video(d / "preview.mp4")
            if self.path == "/api/job":
                return self._send(job_status())
        except KeyError:
            pass
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        # The custom header forces a CORS preflight, which this server never
        # grants, so other websites cannot post to it.
        if not self._host_ok() or self.headers.get("X-Studio") != "1":
            return self._send({"error": "forbidden"}, 403)
        try:
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/save":
                save_picks(data["key"], data["clips"])
            elif self.path == "/api/render":
                start_render(data["key"], data["kind"], data["layout"],
                             bool(data.get("captions")))
            elif self.path == "/api/open":
                out = pathlib.Path(_job["out"] or ROOT / "outbox")
                os.startfile(out if out.is_dir() else out.parent)
            else:
                return self._send({"error": "not found"}, 404)
        except (KeyError, ValueError, OSError) as e:
            return self._send({"error": str(e)}, 400)
        self._send({"ok": True})


def serve(port=8377, lan=False, open_browser=True):
    server = ThreadingHTTPServer(("0.0.0.0" if lan else "127.0.0.1", port), Handler)
    url = f"http://localhost:{port}/"
    print(f"review studio -> {url}")
    if lan:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            try:
                s.connect(("192.0.2.1", 9))   # picks the interface, sends nothing
                print(f"on your phone  -> http://{s.getsockname()[0]}:{port}/")
            except OSError:
                pass
    print("close this window (or Ctrl+C) to stop")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0
