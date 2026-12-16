#!/usr/bin/env python3
"""
Local music server for player.html

Run:   python server.py            -> http://127.0.0.1:8000
Phone: python server.py --host 0.0.0.0   (then open http://<your-pc-ip>:8000)

Optional (for real embedded cover art):  pip install mutagen
Without mutagen you still get folder.jpg / cover.jpg, or an auto-generated cover.
"""
import argparse, csv, datetime, hashlib, html, io, json, mimetypes, os, re, shutil, sqlite3, subprocess, tempfile, threading, time, webbrowser, zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
CFG = HERE / "player_config.json"
DATA = HERE / "player_data.json"   # favorites, playlists, play counts
EXTS = {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav"}
COVER_NAMES = ("cover", "folder", "front", "album", "artwork")
COVER_EXTS = (".jpg", ".jpeg", ".png", ".webp")

state = {"dir": "", "tracks": [], "mtimes": [], "ver": 0}
FFMPEG = shutil.which("ffmpeg")
YTDLP = shutil.which("yt-dlp")
jobs = {}
lock = threading.Lock()


def natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def scan(folder):
    folder = os.path.expanduser(folder.strip().strip("\"'"))
    if not os.path.isdir(folder):
        raise ValueError(f"Folder not found: {folder}")
    files = []
    for root, _, names in os.walk(folder):
        for n in names:
            if os.path.splitext(n)[1].lower() in EXTS:
                files.append(os.path.join(root, n))
    files.sort(key=lambda p: natkey(os.path.relpath(p, folder)))
    mt = []
    for p in files:
        try:
            mt.append(int(os.path.getmtime(p)))
        except OSError:
            mt.append(0)
    with lock:
        state.update(dir=folder, tracks=files, mtimes=mt, ver=state["ver"] + 1)
    CFG.write_text(json.dumps({"dir": folder}))
    return files


def track_list():
    return [{"id": i, "title": os.path.splitext(os.path.basename(p))[0],
             "folder": os.path.basename(os.path.dirname(p)), "mtime": state["mtimes"][i]}
            for i, p in enumerate(state["tracks"])]


def embedded_cover(path):
    try:
        import mutagen
        f = mutagen.File(path)
        if f is None:
            return None
        if getattr(f, "pictures", None):  # flac
            return f.pictures[0].data, f.pictures[0].mime
        tags = f.tags
        if tags:
            for k in tags.keys():
                if str(k).startswith("APIC"):
                    return tags[k].data, tags[k].mime
            if "covr" in tags:  # m4a
                c = tags["covr"][0]
                return bytes(c), ("image/png" if c.imageformat == 14 else "image/jpeg")
    except Exception:
        pass
    return None


def folder_cover(path):
    d = os.path.dirname(path)
    try:
        for n in os.listdir(d):
            stem, ext = os.path.splitext(n)
            if stem.lower() in COVER_NAMES and ext.lower() in COVER_EXTS:
                with open(os.path.join(d, n), "rb") as fh:
                    return fh.read(), mimetypes.guess_type(n)[0] or "image/jpeg"
    except OSError:
        pass
    return None


def fallback_svg(name):
    h = int(hashlib.md5(name.encode()).hexdigest(), 16)
    h1, h2 = h % 360, (h % 360 + 40 + (h >> 8) % 80) % 360
    ch = next((c for c in name if c.isalnum()), "♪").upper()
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="hsl({h1},65%,55%)"/>'
        f'<stop offset="1" stop-color="hsl({h2},70%,32%)"/></linearGradient></defs>'
        '<rect width="512" height="512" fill="url(#g)"/>'
        '<circle cx="390" cy="120" r="160" fill="#fff" fill-opacity=".09"/>'
        '<circle cx="90" cy="450" r="120" fill="#000" fill-opacity=".10"/>'
        '<text x="256" y="325" font-size="230" font-family="sans-serif" font-weight="700" '
        f'fill="#fff" fill-opacity=".88" text-anchor="middle">{html.escape(ch)}</text></svg>'
    )
    return svg.encode(), "image/svg+xml"


def load_data():
    try:
        return json.loads(DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def title_of(p):
    return os.path.splitext(os.path.basename(p.strip().replace("\\", "/")))[0]


def merge_into(out, j):
    out["favs"] += [str(k) for k in j.get("favs") or []]
    for k, v in (j.get("plists") or {}).items():
        out["plists"].setdefault(str(k), []).extend(map(str, v))
    for k, v in (j.get("stats") or {}).items():
        out["stats"][str(k)] = {"plays": int(v.get("plays", 0)), "last": int(v.get("last", 0))}


def parse_file(name, raw, out):
    stem, ext = os.path.splitext(os.path.basename(name))
    ext = ext.lower()
    try:
        text = raw.decode("utf-8-sig", errors="replace")
        if ext == ".json":
            j = json.loads(text)
            if not (isinstance(j, dict) and {"favs", "plists", "stats"} & j.keys()):
                return False
            merge_into(out, j)
        elif ext in (".m3u", ".m3u8"):
            out["plists"].setdefault(stem, []).extend(
                title_of(l) for l in text.splitlines() if l.strip() and not l.startswith("#"))
        elif ext == ".csv":
            n = 0
            for r in csv.DictReader(io.StringIO(text)):
                r = {(k or "").strip().lower(): v for k, v in r.items()}
                if r.get("title"):
                    out["stats"][r["title"]] = {"plays": int(float(r.get("plays") or 0)), "last": 0}
                    n += 1
            if not n:
                return False
        else:
            return False
        return True
    except Exception:
        return False


MKEY = b"JSTMUSIC_2"   # Musicolet encrypts every backup file with this fixed Blowfish key


def _mdec(raw):
    try:
        from Crypto.Cipher import Blowfish
    except ImportError:
        raise ValueError("Musicolet backups need one extra package: pip install pycryptodome")
    d = Blowfish.new(MKEY, Blowfish.MODE_ECB).decrypt(raw)
    n = d[-1] if d else 0
    return d[:-n] if 1 <= n <= 8 else d


def _mtitle(uri):
    name = parse_qs(urlparse(uri).query).get("p_dn", [None])[0] or os.path.basename(uri.replace("\\", "/"))
    return os.path.splitext(name)[0].lower()


def musicolet_convert(files):
    """files: {basename: bytes} from a Musicolet backup zip -> this player's data format."""
    uniq = lambda seq: list(dict.fromkeys(seq))
    out = {"favs": [], "plists": {}, "stats": {}}
    if "0.favs" in files:
        out["favs"] = uniq(_mtitle(u) for u in json.loads(_mdec(files["0.favs"]))["S_P"])
    for name, raw in files.items():
        if name.endswith(".mpl"):
            out["plists"][name[:-4]] = uniq(_mtitle(u) for u in json.loads(_mdec(raw))["S_P"])
    if "0.qstk" in files:
        for n, qd in enumerate(json.loads(_mdec(files["0.qstk"])).get("S0_PQ", [])):
            songs = uniq(_mtitle(u) for u in (qd.get("S0_PQ_OQS") or {}).get("S_P", []))
            if songs:
                out["plists"][f"Queue - {qd.get('S0_PQ_T') or n + 1}"] = songs
    if "DB_SONGS_LOG" in files:
        fd, tmp = tempfile.mkstemp(suffix=".db")
        os.write(fd, _mdec(files["DB_SONGS_LOG"]))
        os.close(fd)
        db = sqlite3.connect(tmp)
        try:
            for p, plays, last in db.execute("SELECT COL_PATH,COL_NUM_PLAYED,COL_LAST_PLAYED FROM TABLE_SONGS WHERE COL_NUM_PLAYED>0"):
                k = _mtitle(p)
                o = out["stats"].get(k, {"plays": 0, "last": 0})
                out["stats"][k] = {"plays": o["plays"] + plays, "last": max(o["last"], int(last or 0))}
        finally:
            db.close()
            os.unlink(tmp)
    return out


def import_blob(name, raw):
    out = {"favs": [], "plists": {}, "stats": {}}
    ok = skipped = 0
    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            infos = [i for i in z.infolist() if not i.is_dir() and i.file_size < 50_000_000]
            names = {os.path.basename(i.filename) for i in infos}
            if names & {"0.favs", "0.qstk", "DB_SONGS_LOG"} or any(n.endswith(".mpl") for n in names):   # Musicolet backup
                data = musicolet_convert({os.path.basename(i.filename): z.read(i) for i in infos})
                return {"data": data, "files": 1, "skipped": 0, "source": "musicolet"}
            if any(os.path.basename(i.filename) == "data.json" for i in infos):  # our own backup
                infos = [i for i in infos if os.path.basename(i.filename) == "data.json"]
            for i in infos:
                if parse_file(i.filename, z.read(i), out):
                    ok += 1
                else:
                    skipped += 1
    elif parse_file(name, raw, out):
        ok = 1
    else:
        skipped = 1
    return {"data": out, "files": ok, "skipped": skipped}


def build_zip(d):
    paths = {os.path.splitext(os.path.basename(p))[0].lower(): p for p in reversed(state["tracks"])}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("data.json", json.dumps(d, indent=1, ensure_ascii=False))
        rows = sorted((d.get("stats") or {}).items(), key=lambda kv: -kv[1].get("plays", 0))
        csv_out = io.StringIO()
        w = csv.writer(csv_out)
        w.writerow(["title", "plays", "last_played"])
        for k, v in rows:
            last = v.get("last")
            w.writerow([k, v.get("plays", 0), datetime.datetime.fromtimestamp(last / 1000).isoformat(timespec="seconds") if last else ""])
        z.writestr("most_played.csv", csv_out.getvalue())
        for name, items in (d.get("plists") or {}).items():
            safe = re.sub(r'[\\/:*?"<>|]+', "_", name) or "playlist"
            z.writestr(f"playlists/{safe}.m3u8", "#EXTM3U\n" + "\n".join(paths.get(k, k) for k in items) + "\n")
    return buf.getvalue()


def yt_info(url):
    if not YTDLP:
        raise ValueError("yt-dlp is not installed on the server")
    o = subprocess.run([YTDLP, "-J", "--no-playlist", "--color", "never", url], capture_output=True, text=True, timeout=120)
    if o.returncode:
        raise ValueError((o.stderr.strip().splitlines() or ["yt-dlp failed"])[-1][:200])
    j = json.loads(o.stdout)
    dur, fm = j.get("duration") or 0, j.get("formats") or []
    sz = lambda f: f.get("filesize") or f.get("filesize_approx") or (int((f.get("abr") or f.get("tbr")) * 125 * dur) if (f.get("abr") or f.get("tbr")) and dur else 0)
    aud = [f for f in fm if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none")]
    best = lambda ext: max([sz(f) for f in aud if f.get("ext") == ext] or [0])
    return {"title": j.get("title", ""), "duration": dur, "m4a": best("m4a"), "opus": best("webm")}


def yt_download(job, url, dest, fmt, q):
    cmd = [YTDLP, "--no-playlist", "--newline", "--color", "never", "--progress-template",
           "download:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
           "-o", os.path.join(dest, "%(title).120B.%(ext)s")]
    if fmt == "mp3":
        cmd += ["-f", "bestaudio/best", "-x", "--audio-format", "mp3", "--audio-quality", f"{q}K"]
    elif FFMPEG:
        cmd += ["-f", "bestaudio[ext=%s]/bestaudio" % ("m4a" if fmt == "m4a" else "webm"), "-x", "--audio-format", fmt]
    else:  # no ffmpeg: keep the original stream
        cmd += ["-f", "bestaudio[ext=%s]/bestaudio" % ("m4a" if fmt == "m4a" else "webm")]
    if FFMPEG and fmt in ("mp3", "m4a"):
        cmd += ["--embed-thumbnail", "--convert-thumbnails", "jpg", "--add-metadata"]
    try:
        p = subprocess.Popen(cmd + [url], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL)
        for line in p.stdout:
            if line.startswith("download:"):
                a = (line[9:].strip().split("|") + ["", ""])[:3]
                job.update(pct=a[0].strip(), speed=a[1].strip(), eta=a[2].strip())
            elif line.strip():
                job["log"] = line.strip()[:200]
        p.wait()
        job["state"] = "done" if p.returncode == 0 else "error"
    except Exception as e:
        job.update(state="error", log=str(e))


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", cache=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600" if cache else "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.reply(code, json.dumps(obj).encode(), "application/json")

    def track(self, raw):
        try:
            return state["tracks"][int(raw)]
        except (ValueError, IndexError):
            return None

    do_HEAD = lambda self: self.do_GET()

    def do_GET(self):
        p = urlparse(self.path).path
        try:
            if p in ("/", "/index.html"):
                self.reply(200, (HERE / "player.html").read_bytes(), "text/html; charset=utf-8")
            elif p == "/api/config":
                dirs = sorted({os.path.dirname(p) for p in state["tracks"]} | ({state["dir"]} if state["dir"] else set()))[:300]
                self.json({"dir": state["dir"], "ver": state["ver"], "tracks": track_list(), "data": load_data(),
                           "ytdlp": bool(YTDLP), "ffmpeg": bool(FFMPEG), "dirs": dirs})
            elif p.startswith("/api/ytjob/"):
                self.json(jobs.get(p.rsplit("/", 1)[1], {"state": "error", "log": "Unknown job"}))
            elif p.startswith("/api/audio/"):
                self.audio(self.track(p.rsplit("/", 1)[1]))
            elif p.startswith("/api/cover/"):
                self.cover(self.track(p.rsplit("/", 1)[1]))
            else:
                self.reply(404, b"Not found")
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def do_POST(self):
        p = urlparse(self.path).path
        try:
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            if p == "/api/scan":
                scan(json.loads(raw or b"{}").get("dir", ""))
                self.json({"dir": state["dir"], "ver": state["ver"], "tracks": track_list()})
            elif p == "/api/data":
                json.loads(raw)
                DATA.write_bytes(raw)
                self.json({"ok": True})
            elif p == "/api/ytinfo":
                self.json(yt_info(str(json.loads(raw).get("url", "")).strip()))
            elif p == "/api/ytdl":
                b = json.loads(raw)
                dest = os.path.realpath(b.get("dir", ""))
                root = os.path.realpath(state["dir"] or "\0")
                if not YTDLP or not os.path.isdir(dest) or not (dest == root or dest.startswith(root + os.sep)) or b.get("fmt") not in ("mp3", "m4a", "opus"):
                    return self.json({"error": "yt-dlp missing, or bad folder/format"}, 400)
                if b["fmt"] == "mp3" and not FFMPEG:
                    return self.json({"error": "MP3 needs ffmpeg installed. Pick M4A or Opus instead."}, 400)
                jid = str(int(time.time() * 1000))
                jobs[jid] = {"state": "running", "pct": "0%", "speed": "", "eta": "", "log": ""}
                threading.Thread(target=yt_download, args=(jobs[jid], str(b["url"]), dest, b["fmt"], int(b.get("q") or 192)), daemon=True).start()
                self.json({"id": jid})
            elif p == "/api/export":
                self.reply(200, build_zip(json.loads(raw)), "application/zip")
            elif p == "/api/import":
                name = parse_qs(urlparse(self.path).query).get("name", ["file"])[0]
                self.json(import_blob(name, raw))
            else:
                self.reply(404, b"Not found")
        except ValueError as e:  # includes bad JSON
            self.json({"error": str(e)}, 400)

    def cover(self, path):
        if not path:
            return self.reply(404)
        body, ctype = (embedded_cover(path) or folder_cover(path)
                       or fallback_svg(os.path.splitext(os.path.basename(path))[0]))
        self.reply(200, body, ctype, cache=True)

    def audio(self, path):
        if not path or not os.path.isfile(path):
            return self.reply(404)
        size = os.path.getsize(path)
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m:
            a, b = m.groups()
            if a == "" and b:
                start = max(0, size - int(b))
            else:
                start = int(a or 0)
                end = min(int(b), size - 1) if b else end
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                return self.end_headers()
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--dir", help="music folder (otherwise the last saved one is used)")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    folder = a.dir
    if not folder and CFG.exists():
        try:
            folder = json.loads(CFG.read_text()).get("dir")
        except ValueError:
            pass
    if folder:
        try:
            print(f"Loaded {len(scan(folder))} tracks from {state['dir']}")
        except ValueError as e:
            print(e)

    url = f"http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}"
    print(f"Player running at {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nBye")


if __name__ == "__main__":
    main()
