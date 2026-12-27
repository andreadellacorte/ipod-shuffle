#!/usr/bin/env python3
"""iPod shuffle applet: a small local web app for a 1st/2nd gen iPod shuffle.

Run:  python3 app.py            (then open http://127.0.0.1:8765)
      python3 app.py --mount "/run/media/$USER/IPOD" --port 8765 --open

Python standard library only; needs ffprobe/ffmpeg on PATH.
"""

import argparse
import glob
import hashlib
import json
import mimetypes
import os
import random
import shutil
import string
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import shuffledb

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")
CACHE = os.path.join(HERE, "cache")
BACKUPS = os.path.join(HERE, "backups")
DEFAULT_MOUNT = os.path.join("/run/media", os.environ.get("USER", ""), "IPOD")
DB_FILES = ("iTunesSD", "iTunesDB", "iTunesShuffle", "iTunesStats", "iTunesPState", "iTunesPrefs")
RESERVE_BYTES = 2 * 1024 * 1024          # keep free for the DB files and FAT overhead
KEEP_EXT = {".mp3": "mp3", ".m4a": "aac"}  # extension -> codec accepted as is
CONVERT_EXT = {".flac", ".ogg", ".oga", ".opus", ".wav", ".aiff", ".aif", ".wma", ".m4a", ".mp4", ".aac", ".mp3"}
USER_AGENT = "ipod-shuffle-applet/1.0 (local personal tool)"

write_lock = threading.Lock()
tag_lock = threading.Lock()


# ---------------------------------------------------------------- the device

def find_mount(explicit=None):
    cands = [explicit] if explicit else []
    cands += [os.environ.get("IPOD_MOUNT"), DEFAULT_MOUNT]
    cands += sorted(glob.glob(f"/run/media/{os.environ.get('USER', '*')}/*"))
    for c in cands:
        if c and os.path.isdir(os.path.join(c, "iPod_Control", "iTunes")):
            return c
    return explicit or DEFAULT_MOUNT


class Device:
    def __init__(self, mount):
        self.mount = mount

    @property
    def present(self):
        return os.path.isdir(os.path.join(self.mount, "iPod_Control", "iTunes"))

    @property
    def itunes(self):
        return os.path.join(self.mount, "iPod_Control", "iTunes")

    @property
    def music(self):
        return os.path.join(self.mount, "iPod_Control", "Music")

    def space(self):
        st = os.statvfs(self.mount)
        return {"total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize}

    def local(self, ipod_path):
        """'/iPod_Control/Music/F00/X.mp3' -> absolute path, refusing anything outside Music."""
        if not ipod_path.startswith("/iPod_Control/Music/"):
            raise ValueError("not a music path")
        full = os.path.realpath(os.path.join(self.mount, ipod_path.lstrip("/")))
        if not full.startswith(os.path.realpath(self.music) + os.sep):
            raise ValueError("path escapes the music folder")
        return full

    def backup_once(self):
        """Copy the original DB files into backups/original/ before the first write,
        and the current ones into backups/last/ before every write."""
        made = []
        for sub in ("original", "last"):
            dest = os.path.join(BACKUPS, sub)
            if sub == "original" and os.path.isdir(dest) and os.listdir(dest):
                continue
            os.makedirs(dest, exist_ok=True)
            for name in DB_FILES:
                src = os.path.join(self.itunes, name)
                if os.path.isfile(src):
                    shutil.copy2(src, os.path.join(dest, name))
            if sub == "original":
                with open(os.path.join(dest, "README.txt"), "w") as f:
                    f.write(f"Original iPod DB files, copied {time.strftime('%Y-%m-%d %H:%M:%S')} "
                            f"from {self.itunes} before the applet's first write.\n"
                            "To restore: copy them back into iPod_Control/iTunes/.\n")
                made.append(dest)
        return made


# ---------------------------------------------------------------- tags

def ffprobe(path):
    out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format",
                          "-show_streams", path], capture_output=True, timeout=30)
    if out.returncode != 0:
        return None
    return json.loads(out.stdout or b"{}")


def tags_from_probe(info):
    fmt = info.get("format", {})
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    audio = next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), {})
    for s in info.get("streams", []):
        for k, v in (s.get("tags") or {}).items():
            tags.setdefault(k.lower(), v)
    has_pic = any(s.get("codec_type") == "video" for s in info.get("streams", []))
    return {
        "title": tags.get("title", "").strip(),
        "artist": (tags.get("artist") or tags.get("album_artist") or "").strip(),
        "album": tags.get("album", "").strip(),
        "track": tags.get("track", "").split("/")[0].strip(),
        "year": (tags.get("date") or tags.get("year") or "")[:4],
        "genre": tags.get("genre", "").strip(),
        "duration": float(fmt.get("duration") or audio.get("duration") or 0),
        "codec": audio.get("codec_name", ""),
        "bitrate": int(fmt.get("bit_rate") or 0),
        "embedded_art": has_pic,
    }


class TagCache:
    def __init__(self):
        self.path = os.path.join(CACHE, "tags.json")
        try:
            with open(self.path) as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}
        self.dirty = False

    def get(self, ipod_path, full):
        st = os.stat(full)
        key = f"{ipod_path}|{st.st_size}|{int(st.st_mtime)}"
        with tag_lock:
            if key in self.data:
                return self.data[key]
        info = ffprobe(full)
        tags = tags_from_probe(info) if info else {"error": "unreadable"}
        tags["size"] = st.st_size
        with tag_lock:
            self.data[key] = tags
            self.dirty = True
        return tags

    def save(self):
        with tag_lock:
            if not self.dirty:
                return
            os.makedirs(CACHE, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.data, f)
            os.replace(tmp, self.path)
            self.dirty = False


# ---------------------------------------------------------------- the app

class App:
    def __init__(self, mount):
        self.dev = Device(mount)
        self.tags = TagCache()
        self.last_report = None

    def tracks(self):
        if not self.dev.present:
            return []
        _, _, _, order = shuffledb.read_sd(os.path.join(self.dev.itunes, "iTunesSD"))
        index = {p: i for i, p in enumerate(order)}
        out = []
        for p in shuffledb.scan_music(self.dev.mount):
            full = self.dev.local(p)
            t = dict(self.tags.get(p, full))
            t["path"] = p
            t["file"] = p.split("/Music/", 1)[1]
            t["in_db"] = p in index
            t["db_index"] = index.get(p)
            out.append(t)
        self.tags.save()
        return out

    def status(self):
        st = {"mount": self.dev.mount, "present": self.dev.present}
        if not self.dev.present:
            return st
        sd = os.path.join(self.dev.itunes, "iTunesSD")
        _, _, _, order = shuffledb.read_sd(sd)
        files = shuffledb.scan_music(self.dev.mount)
        st.update(self.dev.space())
        st["files"] = len(files)
        st["db_entries"] = len(order)
        st["db_missing"] = len(set(files) - set(order))
        st["db_stale"] = len(set(order) - set(files))
        st["format_problems"] = shuffledb.check_format(sd) if os.path.isfile(sd) else ["no iTunesSD"]
        st["backup"] = os.path.isdir(os.path.join(BACKUPS, "original"))
        st["last_report"] = self.last_report
        return st

    def group_key(self, ipod_path):
        try:
            t = self.tags.get(ipod_path, self.dev.local(ipod_path))
        except (OSError, ValueError):
            return ipod_path
        return (t.get("album") or t.get("artist") or ipod_path).lower()

    def rebuild(self):
        """Caller holds write_lock."""
        backups = self.dev.backup_once()
        rep = shuffledb.rebuild(self.dev.mount, groups_for=self.group_key)
        sd = os.path.join(self.dev.itunes, "iTunesSD")
        problems = shuffledb.check_format(sd)
        self.last_report = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "tracks": rep["tracks"],
            "reused_entries": rep["reused_entries"],
            "format_matches_rebuild_db": not problems,
            "format_problems": problems[:10],
            "backups_made": backups,
        }
        self.tags.save()
        return self.last_report

    # --- upload
    def upload(self, src_name, tmp_path):
        """Validate/convert tmp_path and copy it onto the iPod. Returns a dict."""
        ext = os.path.splitext(src_name)[1].lower()
        info = ffprobe(tmp_path)
        audio = info and next((s for s in info.get("streams", []) if s.get("codec_type") == "audio"), None)
        if not audio:
            raise UserError(f"{src_name}: not an audio file ffmpeg can read.")
        codec = audio.get("codec_name")
        converted = False
        if ext in KEEP_EXT and codec == KEEP_EXT[ext]:
            final, out_ext = tmp_path, ext
        elif ext in CONVERT_EXT:
            final = tmp_path + ".conv.mp3"
            cmd = ["ffmpeg", "-v", "error", "-y", "-i", tmp_path, "-map", "0:a:0", "-map_metadata", "0",
                   "-c:a", "libmp3lame", "-b:a", "192k", "-id3v2_version", "3", final]
            r = subprocess.run(cmd, capture_output=True, timeout=600)
            if r.returncode != 0 or not os.path.isfile(final):
                raise UserError(f"{src_name}: conversion to MP3 failed: {r.stderr.decode(errors='replace')[-300:]}")
            out_ext, converted = ".mp3", True
        else:
            raise UserError(f"{src_name}: {ext or 'no extension'} files are not supported "
                            "(use MP3, AAC .m4a, or FLAC/OGG/Opus/WAV to convert).")
        size = os.path.getsize(final)
        free = self.dev.space()["free"]
        if size > free - RESERVE_BYTES:
            raise UserError(f"{src_name}: needs {size / 1e6:.1f} MB but only "
                            f"{max(0, free - RESERVE_BYTES) / 1e6:.1f} MB is free on the iPod.", status=413)
        folder = self.pick_folder()
        name = self.new_name(folder, out_ext)
        dest = os.path.join(folder, name)
        with open(final, "rb") as fi, open(dest, "wb") as fo:
            shutil.copyfileobj(fi, fo, 1 << 20)
            fo.flush()
            os.fsync(fo.fileno())
        ipod_path = "/iPod_Control/Music/" + os.path.basename(folder) + "/" + name
        return {"path": ipod_path, "size": size, "converted": converted, "source": src_name}

    def pick_folder(self):
        dirs = [d for d in sorted(os.listdir(self.dev.music))
                if os.path.isdir(os.path.join(self.dev.music, d)) and d.startswith("F")]
        if not dirs:
            os.makedirs(os.path.join(self.dev.music, "F00"), exist_ok=True)
            dirs = ["F00"]
        return os.path.join(self.dev.music, min(dirs, key=lambda d: len(os.listdir(os.path.join(self.dev.music, d)))))

    @staticmethod
    def new_name(folder, ext):
        existing = {n.upper() for n in os.listdir(folder)}
        while True:
            n = "".join(random.choice(string.ascii_uppercase) for _ in range(4)) + ext
            if n.upper() not in existing:
                return n

    def delete(self, ipod_path):
        full = self.dev.local(ipod_path)
        if not os.path.isfile(full):
            raise UserError("No such file on the iPod.", status=404)
        os.remove(full)
        os.sync()


class UserError(Exception):
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- artwork

class Art:
    """Album covers (embedded art, else MusicBrainz + Cover Art Archive) and artist photos
    (MusicBrainz -> Wikidata -> Wikimedia Commons), cached in cache/art/."""

    def __init__(self):
        self.dir = os.path.join(CACHE, "art")
        os.makedirs(self.dir, exist_ok=True)
        self.mb_lock = threading.Lock()
        self.mb_last = 0.0
        self.key_locks = {}
        self.klock = threading.Lock()

    def _lock_for(self, key):
        with self.klock:
            return self.key_locks.setdefault(key, threading.Lock())

    def _fetch(self, url, accept="application/json"):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": accept})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.read(), r.headers.get_content_type()

    def _mb(self, path, **params):
        params["fmt"] = "json"
        url = "https://musicbrainz.org/ws/2/" + path + "?" + urllib.parse.urlencode(params)
        for attempt in range(4):
            with self.mb_lock:                   # MusicBrainz asks for <= 1 request/second
                wait = self.mb_last + 1.1 - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.mb_last = time.time()
            try:
                data, _ = self._fetch(url)
                return json.loads(data)
            except urllib.error.HTTPError as e:
                if e.code != 503 or attempt == 3:    # 503 = busy / rate limited: back off, retry
                    raise
                time.sleep(1.5 * (attempt + 1))

    def _cached(self, key, producer):
        """Return (bytes, mime) or (None, reason). Caches hits and confirmed misses."""
        h = hashlib.sha1(key.encode()).hexdigest()
        img, miss = os.path.join(self.dir, h + ".img"), os.path.join(self.dir, h + ".none")
        with self._lock_for(h):
            if os.path.isfile(img):
                with open(img, "rb") as f:
                    data = f.read()
                return data, sniff(data)
            if os.path.isfile(miss):
                with open(miss) as f:
                    return None, f.read()
            try:
                data = producer()
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
                return None, f"offline or lookup failed: {e}"     # not cached: retry later
            if data:
                with open(img, "wb") as f:
                    f.write(data)
                return data, sniff(data)
            with open(miss, "w") as f:
                f.write("not found in MusicBrainz / Cover Art Archive / Wikidata")
            return None, "not found"

    @staticmethod
    def embedded(full):
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", full, "-an", "-map", "0:v:0", "-c", "copy",
                            "-frames:v", "1", "-f", "image2pipe", "-"], capture_output=True, timeout=30)
        return r.stdout if r.returncode == 0 and sniff(r.stdout) else None

    def album(self, artist, album):
        def produce():
            q = f'releasegroup:"{q_esc(album)}" AND artist:"{q_esc(artist)}"'
            res = self._mb("release-group/", query=q, limit=3)
            for rg in res.get("release-groups", []):
                if int(rg.get("score", 0)) < 80:
                    continue
                try:
                    data, _ = self._fetch(f"https://coverartarchive.org/release-group/{rg['id']}/front-250",
                                          accept="image/*")
                    if sniff(data):
                        return data
                except urllib.error.HTTPError as e:
                    if e.code != 404:
                        raise
            return None
        return self._cached(f"album|{artist.lower()}|{album.lower()}", produce)

    def artist(self, name):
        def produce():
            res = self._mb("artist/", query=f'artist:"{q_esc(name)}"', limit=1)
            arts = [a for a in res.get("artists", []) if int(a.get("score", 0)) >= 90]
            if not arts:
                return None
            full = self._mb(f"artist/{arts[0]['id']}", inc="url-rels")
            qid = None
            for rel in full.get("relations", []):
                if rel.get("type") == "wikidata":
                    qid = rel["url"]["resource"].rstrip("/").rsplit("/", 1)[-1]
            if not qid:
                return None
            data, _ = self._fetch(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")
            ent = json.loads(data)["entities"][qid]
            claims = ent.get("claims", {}).get("P18") or []
            if not claims:
                return None
            fname = claims[0]["mainsnak"]["datavalue"]["value"]
            url = ("https://commons.wikimedia.org/wiki/Special:FilePath/"
                   + urllib.parse.quote(fname.replace(" ", "_")) + "?width=300")
            img, _ = self._fetch(url, accept="image/*")
            return img if sniff(img) else None
        return self._cached(f"artist|{name.lower()}", produce)


def q_esc(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def sniff(data):
    if not data:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    app: App = None
    art: Art = None
    server_version = "ipod-shuffle-applet/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("IPOD_APPLET_DEBUG"):
            super().log_message(fmt, *args)

    # --- helpers
    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, data, mime, cache=True):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(data)

    def error(self, status, msg):
        self.send_json({"error": msg}, status)

    def same_origin(self):
        """Refuse cross-site writes: only accept requests from our own page."""
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        return origin is None or urllib.parse.urlparse(origin).netloc == host

    def query(self):
        return dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))

    # --- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.static("index.html")
            if path.startswith("/static/"):
                return self.static(path[len("/static/"):])
            if path == "/api/status":
                return self.send_json(self.app.status())
            if path == "/api/tracks":
                return self.send_json({"tracks": self.app.tracks()})
            if path == "/api/audio":
                return self.audio(self.query().get("path", ""))
            if path == "/api/art/track":
                return self.track_art(self.query().get("path", ""))
            if path == "/api/art/artist":
                name = self.query().get("name", "").strip()
                if not name:
                    return self.error(404, "no artist")
                data, info = self.art.artist(name)
                return self.send_bytes(data, info) if data else self.error(404, info)
            self.error(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except ValueError as e:
            self.error(400, str(e))

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.same_origin():
            return self.error(403, "cross-origin request refused")
        if not self.app.dev.present:
            return self.error(503, f"iPod not mounted at {self.app.dev.mount}")
        try:
            if path == "/api/rebuild":
                with write_lock:
                    return self.send_json(self.app.rebuild())
            if path == "/api/upload":
                return self.upload()
            if path == "/api/delete":
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                with write_lock:
                    self.app.delete(body.get("path", ""))
                    rep = self.app.rebuild()
                return self.send_json({"deleted": body.get("path"), "rebuild": rep})
            self.error(404, "not found")
        except UserError as e:
            self.error(e.status, str(e))
        except ValueError as e:
            self.error(400, str(e))
        except OSError as e:
            self.error(500, f"{type(e).__name__}: {e}")

    def static(self, rel):
        full = os.path.realpath(os.path.join(STATIC, rel))
        if not full.startswith(STATIC + os.sep) or not os.path.isfile(full):
            return self.error(404, "not found")
        with open(full, "rb") as f:
            data = f.read()
        self.send_bytes(data, mimetypes.guess_type(full)[0] or "application/octet-stream", cache=False)

    def audio(self, ipod_path):
        full = self.app.dev.local(ipod_path)
        if not os.path.isfile(full):
            return self.error(404, "no such file")
        size = os.path.getsize(full)
        mime = "audio/mpeg" if full.lower().endswith(".mp3") else "audio/mp4"
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].split(",")[0].partition("-")
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            else:
                start = max(0, size - int(b))
            end = min(end, size - 1)
            if start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        else:
            self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        with open(full, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def track_art(self, ipod_path):
        full = self.app.dev.local(ipod_path)
        t = self.app.tags.get(ipod_path, full)
        if t.get("embedded_art"):
            data = Art.embedded(full)
            if data:
                return self.send_bytes(data, sniff(data))
        if not (t.get("artist") and t.get("album")):
            return self.error(404, "no artist/album tags")
        data, info = self.art.album(t["artist"], t["album"])
        return self.send_bytes(data, info) if data else self.error(404, info)

    def upload(self):
        name = urllib.parse.unquote(self.headers.get("X-Filename", "")).strip() or "upload"
        name = os.path.basename(name)
        length = int(self.headers.get("Content-Length", 0))
        if length <= 0:
            return self.error(400, "empty upload")
        ext = os.path.splitext(name)[1].lower()
        free = self.app.dev.space()["free"] - RESERVE_BYTES
        if ext in KEEP_EXT and length > free:
            self.rfile.read(length)   # drain so the browser sees the answer
            return self.error(413, f"{name}: needs {length / 1e6:.1f} MB but only "
                                   f"{max(0, free) / 1e6:.1f} MB is free on the iPod.")
        os.makedirs(os.path.join(CACHE, "uploads"), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.join(CACHE, "uploads"), suffix=ext)
        try:
            with os.fdopen(fd, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        raise UserError("upload interrupted")
                    f.write(chunk)
                    left -= len(chunk)
            with write_lock:
                res = self.app.upload(name, tmp)
                res["rebuild"] = self.app.rebuild()
            self.send_json(res)
        finally:
            for p in (tmp, tmp + ".conv.mp3"):
                if os.path.exists(p):
                    os.remove(p)


def main():
    ap = argparse.ArgumentParser(description="Local web applet for a 1st/2nd gen iPod shuffle.")
    ap.add_argument("--mount", help=f"iPod mount point (default: auto-detect, else {DEFAULT_MOUNT})")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the page in the browser")
    args = ap.parse_args()
    for tool in ("ffprobe", "ffmpeg"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found on PATH; install ffmpeg.")
    mount = find_mount(args.mount)
    Handler.app = App(mount)
    Handler.art = Art()
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{args.port}/"
    print(f"iPod shuffle applet: {url}  (iPod: {mount}{'' if Handler.app.dev.present else ', NOT FOUND'})")
    if args.open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")


if __name__ == "__main__":
    main()
