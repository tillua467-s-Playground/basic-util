#!/usr/bin/env python3
"""
Local gallery server (SQLite index + cached thumbnails).

Run:    python gallery_server.py            -> http://127.0.0.1:8100
Phone:  python gallery_server.py --host 0.0.0.0
Needs:  pip install pillow        (photo thumbnails + EXIF "date taken")
Optional: ffmpeg on PATH          (video thumbnails)

First scan indexes everything into gallery_data/gallery.db. Later scans only look at
new/changed files, so opening the site is instant even with huge libraries.
"""
import argparse, json, mimetypes, os, re, shutil, sqlite3, subprocess, threading, time, webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

try:
    from PIL import Image, ImageOps
    Image.MAX_IMAGE_PIXELS = None
    PIL = True
except ImportError:
    PIL = False
FFMPEG = shutil.which("ffmpeg")
YTDLP = shutil.which("yt-dlp")
jobs = {}

HERE = Path(__file__).resolve().parent
DATA = HERE / "gallery_data"
THUMBS = DATA / "thumbs"
DBFILE = DATA / "gallery.db"
RECYCLE = HERE / "RecycleBin"   # "deleted" files are moved here; empty it yourself from a terminal
IMG = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
VID = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".3gp", ".m4v"}
SORTS = {"taken": "taken", "modified": "mtime", "name": "name COLLATE NOCASE", "size": "size", "added": "id"}
FN = re.compile(r"(?<!\d)((?:19|20)\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
                r"(?:[-_. T]?([01]\d|2[0-3])[-_.:]?([0-5]\d)[-_.:]?([0-5]\d))?(?!\d)")
COLS = "id,type,taken,CAST(mtime AS INTEGER),size,name,folder_id"
status = {"scanning": False, "files": 0, "folders": 0}
scan_lock = threading.Lock()
thumb_sem = threading.Semaphore(4)


def db():
    c = sqlite3.connect(DBFILE, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    return c


def init():
    THUMBS.mkdir(parents=True, exist_ok=True)
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS folders(id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, parent TEXT,
        count INTEGER DEFAULT 0, cover_id INTEGER, sort_key TEXT, sort_dir TEXT);
    CREATE TABLE IF NOT EXISTS media(id INTEGER PRIMARY KEY, folder_id INTEGER, path TEXT UNIQUE, name TEXT,
        type INTEGER, size INTEGER, mtime REAL, taken INTEGER);
    CREATE INDEX IF NOT EXISTS m_taken ON media(taken, id);
    CREATE INDEX IF NOT EXISTS m_folder ON media(folder_id);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);""")
    for sql in ("ALTER TABLE folders ADD COLUMN special INTEGER DEFAULT 0",
                "ALTER TABLE media ADD COLUMN orig TEXT", "ALTER TABLE media ADD COLUMN orig_fid INTEGER"):
        try:
            c.execute(sql)
        except sqlite3.OperationalError:
            pass
    c.execute("INSERT OR IGNORE INTO folders(path,name,parent,special) VALUES(?,?,?,1)", (str(RECYCLE), "Recycle Bin", ""))
    c.commit(); c.close()


def unique(path):
    if not os.path.exists(path):
        return path
    b, e = os.path.splitext(path)
    n = 1
    while os.path.exists(f"{b} ({n}){e}"):
        n += 1
    return f"{b} ({n}){e}"


def recount(c, ids):
    for f in ids:
        c.execute("UPDATE folders SET count=(SELECT COUNT(*) FROM media WHERE folder_id=?) WHERE id=?", (f, f))


def move_items(c, ids, to_bin):
    rb = c.execute("SELECT id FROM folders WHERE special=1").fetchone()[0]
    RECYCLE.mkdir(exist_ok=True)
    touched, n = {rb}, 0
    for i in ids:
        r = c.execute("SELECT path,folder_id,name,orig,orig_fid FROM media WHERE id=?", (int(i),)).fetchone()
        if not r or not os.path.isfile(r[0]):
            continue
        path, fid, name, orig, ofid = r
        if to_bin:
            if fid == rb:
                continue
            dest, nf, o, of = unique(str(RECYCLE / name)), rb, path, fid
        else:
            if fid != rb or not orig:
                continue
            os.makedirs(os.path.dirname(orig), exist_ok=True)
            dest, o, of = unique(orig), None, None
            nf = ofid if c.execute("SELECT 1 FROM folders WHERE id=?", (ofid,)).fetchone() else None
            if nf is None:
                d = os.path.dirname(orig)
                c.execute("INSERT OR IGNORE INTO folders(path,name,parent) VALUES(?,?,?)", (d, os.path.basename(d), os.path.basename(os.path.dirname(d))))
                nf = c.execute("SELECT id FROM folders WHERE path=?", (d,)).fetchone()[0]
        shutil.move(path, dest)
        c.execute("UPDATE media SET path=?,folder_id=?,orig=?,orig_fid=?,name=? WHERE id=?", (dest, nf, o, of, os.path.basename(dest), int(i)))
        touched |= {fid, nf}
        n += 1
    recount(c, touched)
    c.commit()
    return n


def get_setting(c, k, d=None):
    r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return json.loads(r[0]) if r else d


def put_setting(c, k, v):
    c.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, json.dumps(v)))
    c.commit()


# ---------------- scanning ----------------
def taken_of(path, name, ext, mtime):
    if ext in IMG and PIL:
        try:
            with Image.open(path) as im:
                ex = im.getexif()
                v = ex.get_ifd(0x8769).get(36867) or ex.get_ifd(0x8769).get(36868) or ex.get(306)
            if v:
                return int(time.mktime(datetime.strptime(str(v)[:19], "%Y:%m:%d %H:%M:%S").timetuple()))
        except Exception:
            pass
    m = FN.search(name)
    if m:
        try:
            g = [int(x or 0) for x in m.groups()]
            return int(time.mktime(datetime(*g).timetuple()))
        except (ValueError, OverflowError):
            pass
    return int(mtime)


def scan():
    if not scan_lock.acquire(blocking=False):
        return
    status.update(scanning=True, files=0, folders=0)
    try:
        c = db()
        seen = set()
        for root in get_setting(c, "roots", []):
            if not os.path.isdir(root):
                continue
            for dp, dns, fns in os.walk(root):
                dns[:] = [d for d in dns if not d.startswith(".")]
                files = [f for f in fns if not f.startswith(".") and os.path.splitext(f)[1].lower() in IMG | VID]
                if not files:
                    continue
                seen.add(dp)
                name = os.path.basename(dp.rstrip("/\\")) or dp
                parent = os.path.basename(os.path.dirname(dp.rstrip("/\\")))
                c.execute("INSERT OR IGNORE INTO folders(path,name,parent) VALUES(?,?,?)", (dp, name, parent))
                fid = c.execute("SELECT id FROM folders WHERE path=?", (dp,)).fetchone()[0]
                have = {r[0]: r[1:] for r in c.execute("SELECT name,id,size,mtime FROM media WHERE folder_id=?", (fid,))}
                names = set(files)
                gone = [(v[0],) for n, v in have.items() if n not in names]
                for f in files:
                    p = os.path.join(dp, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    h = have.get(f)
                    if h and h[1] == st.st_size and abs(h[2] - st.st_mtime) < 1:
                        continue
                    ext = os.path.splitext(f)[1].lower()
                    c.execute("""INSERT INTO media(folder_id,path,name,type,size,mtime,taken) VALUES(?,?,?,?,?,?,?)
                        ON CONFLICT(path) DO UPDATE SET size=excluded.size,mtime=excluded.mtime,taken=excluded.taken""",
                              (fid, p, f, 1 if ext in VID else 0, st.st_size, st.st_mtime, taken_of(p, f, ext, st.st_mtime)))
                if gone:
                    c.executemany("DELETE FROM media WHERE id=?", gone)
                cnt = c.execute("SELECT COUNT(*) FROM media WHERE folder_id=?", (fid,)).fetchone()[0]
                c.execute("UPDATE folders SET count=?,name=?,parent=? WHERE id=?", (cnt, name, parent, fid))
                c.commit()
                status["files"] += len(files)
                status["folders"] += 1
        for fid, path in c.execute("SELECT id,path FROM folders WHERE special=0").fetchall():
            if path not in seen:
                c.execute("DELETE FROM media WHERE folder_id=?", (fid,))
                c.execute("DELETE FROM folders WHERE id=?", (fid,))
        rb = c.execute("SELECT id FROM folders WHERE special=1").fetchone()[0]
        for i, p in c.execute("SELECT id,path FROM media WHERE folder_id=?", (rb,)).fetchall():
            if not os.path.exists(p):   # you emptied the bin from the terminal
                c.execute("DELETE FROM media WHERE id=?", (i,))
        recount(c, [rb])
        c.execute("UPDATE folders SET cover_id=NULL WHERE cover_id IS NOT NULL AND cover_id NOT IN (SELECT id FROM media)")
        c.commit(); c.close()
    finally:
        status["scanning"] = False
        scan_lock.release()


def start_scan():
    threading.Thread(target=scan, daemon=True).start()


# ---------------- thumbnails ----------------
def placeholder(video):
    glyph = '<path d="M150 120v120l100-60z" fill="#fff" fill-opacity=".8"/>' if video else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="360" height="360" viewBox="0 0 400 360">'
            f'<rect width="400" height="360" fill="#3a3a4a"/>{glyph}</svg>').encode()


def make_thumb(i, path, typ, mtime):
    out = THUMBS / f"{i}_{int(mtime)}.jpg"
    if out.exists():
        return out
    tmp = out.with_suffix(".tmp.jpg")
    with thumb_sem:
        if out.exists():
            return out
        try:
            if typ == 0 and PIL:
                im = Image.open(path)
                if im.format == "JPEG":
                    im.draft("RGB", (720, 720))
                im = ImageOps.fit(ImageOps.exif_transpose(im).convert("RGB"), (360, 360), Image.LANCZOS)
                im.save(tmp, "JPEG", quality=78)
            elif typ == 1 and FFMPEG:
                for ss in ("1", "0"):
                    subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-ss", ss, "-i", path, "-frames:v", "1", "-vf",
                                    "scale=360:360:force_original_aspect_ratio=increase,crop=360:360", str(tmp)],
                                   timeout=40, stdin=subprocess.DEVNULL)
                    if tmp.exists():
                        break
            if tmp.exists():
                os.replace(tmp, out)
                return out
        except Exception:
            pass
        tmp.unlink(missing_ok=True)
    return None


# ---------------- yt-dlp ----------------
def yt_info(url):
    if not YTDLP:
        raise ValueError("yt-dlp is not installed on the server")
    o = subprocess.run([YTDLP, "-J", "--no-playlist", "--color", "never", url], capture_output=True, text=True, timeout=120)
    if o.returncode:
        raise ValueError((o.stderr.strip().splitlines() or ["yt-dlp failed"])[-1][:200])
    j = json.loads(o.stdout)
    dur, fm = j.get("duration") or 0, j.get("formats") or []
    size = lambda f: f.get("filesize") or f.get("filesize_approx") or (int(f["tbr"] * 125 * dur) if f.get("tbr") and dur else 0)
    opts = []
    for ext, aext in (("mp4", "m4a"), ("webm", "webm")):
        aud = max([size(f) for f in fm if f.get("vcodec") == "none" and f.get("acodec") not in (None, "none") and f.get("ext") == aext] or [0])
        best = {}
        for f in fm:
            h = f.get("height")
            if f.get("vcodec") in (None, "none") or not h or f.get("ext") != ext:
                continue
            s = size(f) + (0 if f.get("acodec") not in (None, "none") else aud)
            best[h] = max(best.get(h, 0), s)
        opts += [{"height": h, "ext": ext, "size": best[h]} for h in sorted(best, reverse=True)]
    return {"title": j.get("title", ""), "duration": dur, "options": opts}


def yt_download(job, url, dest, ext, h):
    aext = "m4a" if ext == "mp4" else "webm"
    sel = f"bv*[height<={h}][ext={ext}]+ba[ext={aext}]/b[height<={h}][ext={ext}]/b[height<={h}]"
    cmd = [YTDLP, "--no-playlist", "--newline", "--color", "never", "--progress-template",
           "download:%(progress._percent_str)s|%(progress._speed_str)s|%(progress._eta_str)s",
           "-f", sel, "--merge-output-format", ext, "-o", os.path.join(dest, "%(title).120B [%(id)s].%(ext)s"), url]
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, stdin=subprocess.DEVNULL)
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
    if job["state"] == "done":
        while status["scanning"]:
            time.sleep(1)
        start_scan()


# ---------------- HTTP ----------------
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, code, body=b"", ctype="text/plain; charset=utf-8", cache=0):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", f"public, max-age={cache}" if cache else "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, obj, code=200):
        self.reply(code, json.dumps(obj).encode(), "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        parts = u.path.strip("/").split("/")
        try:
            if u.path in ("/", "/index.html"):
                return self.reply(200, (HERE / "gallery.html").read_bytes(), "text/html; charset=utf-8")
            if parts[0] != "api" or len(parts) < 2:
                return self.reply(404, b"Not found")
            c = db()
            try:
                self.route_get(c, parts[1], parts[2:], q)
            finally:
                c.close()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def paging(self, q):
        return min(int(q.get("limit", 500)), 2000), max(int(q.get("offset", 0)), 0)

    def order(self, key, d):
        return f"{SORTS.get(key, 'taken')} {'ASC' if d == 'asc' else 'DESC'}, id {'ASC' if d == 'asc' else 'DESC'}"

    def route_get(self, c, name, rest, q):
        if name == "status":
            return self.json(status)
        if name == "state":
            g = get_setting(c, "sort", {"key": "taken", "dir": "desc"})
            return self.json({"roots": get_setting(c, "roots", []), "sort": g, "status": status, "pil": PIL, "ytdlp": bool(YTDLP), "ffmpeg": bool(FFMPEG),
                              "total": c.execute("SELECT COUNT(*) FROM media WHERE folder_id NOT IN (SELECT id FROM folders WHERE special=1)").fetchone()[0]})
        if name == "ytjob":
            return self.json(jobs.get(rest[0], {"state": "error", "log": "Unknown job"}))
        if name == "all":
            lim, off = self.paging(q)
            where, args = "WHERE folder_id NOT IN (SELECT id FROM folders WHERE special=1)", []
            if q.get("type") in ("0", "1"):
                where, args = where + " AND type=?", [int(q["type"])]
            if q.get("q"):
                where, args = where + " AND name LIKE ? ESCAPE '\\'", args + ["%" + q["q"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"]
            rows = c.execute(f"SELECT {COLS} FROM media {where} ORDER BY taken DESC, id DESC LIMIT ? OFFSET ?", args + [lim, off]).fetchall()
            total = c.execute(f"SELECT COUNT(*) FROM media {where}", args).fetchone()[0]
            return self.json({"total": total, "items": rows})
        if name == "folders":
            rows = c.execute("""SELECT f.id,f.name,f.parent,f.count,f.sort_key,f.sort_dir,f.cover_id IS NOT NULL,
                COALESCE(f.cover_id,(SELECT id FROM media WHERE folder_id=f.id ORDER BY taken DESC,id DESC LIMIT 1)),
                (SELECT MAX(taken) FROM media WHERE folder_id=f.id),f.special FROM folders f""").fetchall()
            return self.json([dict(zip("id name parent count sk sd custom cover latest special".split(), r)) for r in rows])
        if name == "folder":
            f = c.execute("SELECT id,name,count,sort_key,sort_dir FROM folders WHERE id=?", (int(rest[0]),)).fetchone()
            if not f:
                return self.json({"error": "No such folder"}, 404)
            g = get_setting(c, "sort", {"key": "taken", "dir": "desc"})
            key, d = f[3] or g["key"], f[4] or g["dir"]
            lim, off = self.paging(q)
            like = "%" + q.get("q", "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            rows = c.execute(f"SELECT {COLS} FROM media WHERE folder_id=? AND name LIKE ? ESCAPE '\\' ORDER BY {self.order(key, d)} LIMIT ? OFFSET ?", (f[0], like, lim, off)).fetchall()
            total = c.execute("SELECT COUNT(*) FROM media WHERE folder_id=? AND name LIKE ? ESCAPE '\\'", (f[0], like)).fetchone()[0]
            return self.json({"total": total, "items": rows, "folder": {"id": f[0], "name": f[1], "key": key, "dir": d}})
        if name in ("thumb", "file", "info"):
            r = c.execute("SELECT m.id,m.path,m.type,m.mtime,m.size,m.taken,m.name,f.name FROM media m JOIN folders f ON f.id=m.folder_id WHERE m.id=?",
                          (int(rest[0]),)).fetchone()
            if not r or not os.path.isfile(r[1]):
                return self.reply(404, b"Missing")
            if name == "info":
                return self.json({"name": r[6], "path": r[1], "size": r[4], "taken": r[5], "mtime": int(r[3]), "folder": r[7], "type": r[2]})
            if name == "file":
                return self.send_file(r[1])
            t = make_thumb(r[0], r[1], r[2], r[3])
            if t:
                return self.reply(200, t.read_bytes(), "image/jpeg", 86400)
            if r[2] == 0:
                return self.send_file(r[1])
            return self.reply(200, placeholder(True), "image/svg+xml", 3600)
        self.reply(404, b"Not found")

    def do_POST(self):
        p = urlparse(self.path).path.strip("/").split("/")
        try:
            if p[1] == "upload":
                return self.upload({k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()})
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            c = db()
            try:
                if p[1] == "roots":
                    paths, bad = [], []
                    for x in body.get("paths", []):
                        x = os.path.expanduser(str(x).strip().strip("\"'"))
                        if x:
                            (paths if os.path.isdir(x) else bad).append(x)
                    put_setting(c, "roots", paths)
                    start_scan()
                    return self.json({"roots": paths, "missing": bad})
                if p[1] in ("trash", "restore"):
                    return self.json({"moved": move_items(c, body.get("ids", []), p[1] == "trash")})
                if p[1] == "ytinfo":
                    return self.json(yt_info(str(body.get("url", "")).strip()))
                if p[1] == "ytdl":
                    f = c.execute("SELECT path,special FROM folders WHERE id=?", (int(body["folder"]),)).fetchone()
                    if not YTDLP or not f or f[1] or body.get("ext") not in ("mp4", "webm"):
                        return self.json({"error": "yt-dlp missing or bad folder/format"}, 400)
                    jid = str(int(time.time() * 1000))
                    jobs[jid] = {"state": "running", "pct": "0%", "speed": "", "eta": "", "log": ""}
                    threading.Thread(target=yt_download, args=(jobs[jid], str(body["url"]), f[0], body["ext"], int(body["height"])), daemon=True).start()
                    return self.json({"id": jid})
                if p[1] == "scan":
                    start_scan()
                    return self.json({"ok": True})
                if p[1] == "settings":
                    s = body.get("sort") or {}
                    if s.get("key") in SORTS and s.get("dir") in ("asc", "desc"):
                        put_setting(c, "sort", {"key": s["key"], "dir": s["dir"]})
                    return self.json({"ok": True})
                if p[1] == "folder" and p[3] == "settings":
                    fid = int(p[2])
                    if "sort" in body:
                        s = body["sort"]
                        k, d = (s["key"], s["dir"]) if s and s.get("key") in SORTS and s.get("dir") in ("asc", "desc") else (None, None)
                        c.execute("UPDATE folders SET sort_key=?,sort_dir=? WHERE id=?", (k, d, fid))
                    if "cover" in body:
                        cv = body["cover"]
                        if cv is not None and not c.execute("SELECT 1 FROM media WHERE id=? AND folder_id=?", (int(cv), fid)).fetchone():
                            return self.json({"error": "Image is not in that folder"}, 400)
                        c.execute("UPDATE folders SET cover_id=? WHERE id=?", (cv, fid))
                    c.commit()
                    return self.json({"ok": True})
                self.reply(404, b"Not found")
            finally:
                c.close()
        except (ValueError, KeyError, IndexError) as e:
            self.json({"error": str(e)}, 400)

    def upload(self, q):
        n = int(self.headers.get("Content-Length", 0))
        c = db()
        try:
            r = c.execute("SELECT path,special FROM folders WHERE id=?", (int(q.get("folder", 0)),)).fetchone()
            name = os.path.basename(q.get("name", "file").replace("\\", "/"))
            ext = os.path.splitext(name)[1].lower()
            if not r or r[1] or ext not in IMG | VID:
                while n > 0:
                    n -= len(self.rfile.read(min(1 << 20, n)) or b"\0" * n)
                return self.json({"error": "Open a normal folder and use a photo/video file"}, 400)
            dest = unique(os.path.join(r[0], name))
            with open(dest, "wb") as fh:
                while n > 0:
                    chunk = self.rfile.read(min(1 << 20, n))
                    if not chunk:
                        break
                    fh.write(chunk)
                    n -= len(chunk)
            st = os.stat(dest)
            fid = int(q["folder"])
            c.execute("INSERT INTO media(folder_id,path,name,type,size,mtime,taken) VALUES(?,?,?,?,?,?,?)",
                      (fid, dest, os.path.basename(dest), 1 if ext in VID else 0, st.st_size, st.st_mtime, taken_of(dest, os.path.basename(dest), ext, st.st_mtime)))
            recount(c, [fid])
            c.commit()
            return self.json({"ok": True})
        finally:
            c.close()

    def send_file(self, path):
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
                self.send_response(416); self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0"); return self.end_headers()
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(path)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "public, max-age=3600")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(262144, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--root", action="append", help="add a root directory (repeatable)")
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    init()
    c = db()
    if a.root:
        put_setting(c, "roots", sorted(set(get_setting(c, "roots", []) + [os.path.abspath(r) for r in a.root])))
    has_roots = bool(get_setting(c, "roots", []))
    c.close()
    if not PIL:
        print("Tip: pip install pillow  (needed for photo thumbnails and EXIF dates)")
    if not FFMPEG:
        print("Tip: install ffmpeg to get video thumbnails")
    if has_roots:
        start_scan()
    url = f"http://{'127.0.0.1' if a.host == '0.0.0.0' else a.host}:{a.port}"
    print(f"Gallery running at {url}  (Ctrl+C to stop)")
    if not a.no_browser:
        webbrowser.open(url)
    try:
        ThreadingHTTPServer((a.host, a.port), H).serve_forever()
    except KeyboardInterrupt:
        print("\nBye")


if __name__ == "__main__":
    main()
