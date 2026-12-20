"""Album art for the interface: from the files first, then Plex, then the matched source.

  1. a picture file in the album folder (cover.jpg, folder.jpg, front.png, AlbumArt*.jpg…),
     or in the parent folder of a disc folder (CD 1, Disc 2…)
  2. a picture inside the first audio file (MP3 APIC, FLAC/OGG picture, M4A covr)
  3. the album poster Plex shows (fetched by Isaiarr, so the Plex token never reaches the browser)
  4. the cover of the release it was matched to (iTunes, Deezer…)

Pictures are scaled once into /config/art and served from there. Each album also gets a colour taken
from its cover, dark enough for white text, for the album page's header. Steps 1–2 are quick and run
when a page asks; 3–4 need the network and run in the background, so the next visit shows them.
"""
import base64
import colorsys
import json
import hashlib
import io
import os
import re
import threading
import time

from . import db
from .config import Config

SIZES = (64, 300, 640)
PICTURE_EXT = (".jpg", ".jpeg", ".png", ".webp")
NAMES = ("cover", "folder", "front", "album", "albumart", "albumartlarge", "thumb")
DISC = re.compile(r"^(cd|disc|disk)\s*[-_. ]?\s*\d+$", re.I)
RETRY_REMOTE = 24 * 3600         # an album with no art anywhere is looked up again after a day

_queue, _queued = [], set()
_qlock = threading.Lock()
_worker = None


def art_dir():
    d = os.path.join(Config.DATA_DIR, "art")
    os.makedirs(d, exist_ok=True)
    return d


def _key(folder):
    return hashlib.sha1(os.path.normpath(folder).encode("utf-8", "surrogateescape")).hexdigest()[:20]


def _file(folder, size):
    return os.path.join(art_dir(), f"{_key(folder)}-{size}.jpg")


# ------------------------------------------------------------------ finding a picture

def _picture_file(folder):
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    pics = {n.lower(): n for n in names if n.lower().endswith(PICTURE_EXT)}
    for stem in NAMES:
        for ext in PICTURE_EXT:
            if stem + ext in pics:
                return os.path.join(folder, pics[stem + ext])
    for low, n in sorted(pics.items()):
        if low.startswith("albumart") or low.startswith("cover") or low.startswith("front"):
            return os.path.join(folder, n)
    return None


def _embedded(path):
    """Picture bytes inside an audio file, preferring the front cover; None if it has none."""
    try:
        import mutagen
        f = mutagen.File(path)
    except Exception:  # noqa: BLE001
        return None
    if f is None:
        return None
    pics = getattr(f, "pictures", None)              # FLAC
    if pics:
        front = [p for p in pics if p.type == 3]
        return (front or pics)[0].data
    tags = f.tags
    if tags is None:
        return None
    if hasattr(tags, "getall"):                       # ID3
        apic = tags.getall("APIC")
        if apic:
            front = [a for a in apic if a.type == 3]
            return (front or apic)[0].data
    try:
        covr = tags.get("covr") if hasattr(tags, "get") else None   # MP4
        if covr:
            return bytes(covr[0])
        block = tags.get("metadata_block_picture") if hasattr(tags, "get") else None   # OGG / Opus
        if block:
            from mutagen.flac import Picture
            return Picture(base64.b64decode(block[0])).data
    except Exception:  # noqa: BLE001
        return None
    return None


def _audio_files(folder):
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    return [os.path.join(folder, n) for n in names if n.lower().endswith(Config.AUDIO_EXTS)]


def find_local(folder):
    """(bytes, source label, signature) from the folder itself, or (None, None, None)."""
    places = [folder]
    if DISC.match(os.path.basename(folder.rstrip(os.sep))):
        places.append(os.path.dirname(folder.rstrip(os.sep)))
    for place in places:
        p = _picture_file(place)
        if p:
            try:
                with open(p, "rb") as fh:
                    return fh.read(), os.path.basename(p) + (" in the folder" if place == folder else " one folder up"), \
                        json.dumps(["local", p, os.path.getmtime(p)])
            except OSError:
                pass
    for a in _audio_files(folder)[:3]:
        data = _embedded(a)
        if data:
            return data, "inside the files", json.dumps(["local", a, os.path.getmtime(a)])
    return None, None, None


def _from_plex(folder):
    if not (Config.ART_FROM_PLEX and Config.PLEX_URL and Config.PLEX_TOKEN):
        return None
    import requests
    row = db.q("SELECT plex_key FROM songs WHERE folder=? AND plex_key IS NOT NULL LIMIT 1", (folder,), one=True)
    if not row:
        return None
    try:
        import xml.etree.ElementTree as ET
        r = requests.get(f"{Config.PLEX_URL}/library/metadata/{row['plex_key']}",
                         params={"X-Plex-Token": Config.PLEX_TOKEN}, timeout=15, headers={"Accept": "application/xml"})
        r.raise_for_status()
        t = ET.fromstring(r.content).find("Track")
        thumb = t.get("parentThumb") if t is not None else None
        if not thumb:
            return None
        img = requests.get(Config.PLEX_URL + thumb, params={"X-Plex-Token": Config.PLEX_TOKEN}, timeout=20)
        img.raise_for_status()
        return img.content if img.headers.get("Content-Type", "").startswith("image/") else None
    except Exception:  # noqa: BLE001
        return None


def _from_source(folder):
    if not Config.ART_FROM_SOURCE:
        return None
    from . import views
    a = db.q("SELECT id FROM albums WHERE path=?", (folder,), one=True)
    if not a:
        return None
    url = views.cover_url((db.album_get(a["id"]) or {}).get("proposal"))
    if not url or not url.startswith("https://"):
        return None
    import requests
    try:
        r = requests.get(url, timeout=20)
        r.raise_for_status()
        return r.content if r.headers.get("Content-Type", "").startswith("image/") else None
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ scaling and colour

def _tone(img):
    """A colour from the cover for the header behind white text: the commonest lively colour,
    darkened until white text on it reads well."""
    small = img.convert("RGB").resize((40, 40))
    q = small.quantize(colors=8, method=2).convert("RGB")
    counts = q.getcolors(maxcolors=4096) or []
    best, score = (60, 56, 52), -1
    for n, (r, g, b) in counts:
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        sc = n * (0.35 + s) * (0.3 if l < 0.08 or l > 0.92 else 1)
        if sc > score:
            best, score = (r, g, b), sc
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in best))
    l = min(l, 0.36)
    s = min(s, 0.75)
    r, g, b = colorsys.hls_to_rgb(h, max(l, 0.14), s)
    return "#{:02X}{:02X}{:02X}".format(round(r * 255), round(g * 255), round(b * 255))


def _store(folder, data, src, sig):
    from PIL import Image, ImageOps
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img).convert("RGB")
    except Exception:  # noqa: BLE001
        return False
    w, h = img.size
    side = min(w, h)
    img = img.crop(((w - side) // 2, (h - side) // 2, (w - side) // 2 + side, (h - side) // 2 + side))
    for size in SIZES:
        out = img.resize((size, size), Image.LANCZOS) if side > size else img
        tmp = _file(folder, size) + ".tmp"
        out.save(tmp, "JPEG", quality=86 if size > 64 else 80)
        os.replace(tmp, _file(folder, size))
    db.x("INSERT OR REPLACE INTO art(folder, src, color, sig, w, at) VALUES(?,?,?,?,?,?)",
         (folder, src, _tone(img), sig, side, time.time()))
    return True


# ------------------------------------------------------------------ public

def info(folder):
    """{src, color, w} for a folder that has art, else None (no lookups)."""
    r = db.q("SELECT src, color, w FROM art WHERE folder=? AND src!=''", (folder,), one=True)
    return dict(r) if r else None


def colors(folders):
    """folder -> header colour, for the folders that have one (one query)."""
    folders = list(folders)
    if not folders:
        return {}
    out = {}
    for i in range(0, len(folders), 500):
        part = folders[i:i + 500]
        for r in db.q(f"SELECT folder, color FROM art WHERE src!='' AND folder IN ({','.join('?' * len(part))})", tuple(part)):
            out[r["folder"]] = r["color"]
    return out


def path_for(folder, size):
    """The scaled picture's path, finding the art first if needed; None when there is none yet.
    Local art is found right away; Plex and the source are looked up in the background."""
    size = min(SIZES, key=lambda s: (s < size, abs(s - size)))
    row = db.q("SELECT src, sig, at FROM art WHERE folder=?", (folder,), one=True)
    f = _file(folder, size)
    sig = _sig(row)
    if row and row["src"] and os.path.exists(f):
        if sig[0] == "remote":
            if not _picture_file(folder):        # a picture added to the folder since wins over Plex's
                return f
        else:
            try:
                from_tag = not sig[1].lower().endswith(PICTURE_EXT)
                if os.path.getmtime(sig[1]) == sig[2] and not (from_tag and _picture_file(folder)):
                    return f
            except (OSError, TypeError, IndexError):
                pass
    data, src, s = find_local(folder)
    if data and _store(folder, data, src, s):
        return f
    if row and not row["src"] and time.time() - (row["at"] or 0) < RETRY_REMOTE:
        return None
    if row and row["src"] and sig[0] == "remote" and os.path.exists(f):
        return f
    _enqueue(folder)
    return None


def _sig(row):
    try:
        v = json.loads(row["sig"]) if row and row["sig"] else []
        return v if isinstance(v, list) and v else [""]
    except ValueError:
        return [""]


def forget(folder):
    db.x("DELETE FROM art WHERE folder=?", (folder,))
    for s in SIZES:
        try:
            os.remove(_file(folder, s))
        except OSError:
            pass


def _enqueue(folder):
    global _worker
    with _qlock:
        if folder in _queued:
            return
        _queued.add(folder)
        _queue.append(folder)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_work, name="art", daemon=True)
            _worker.start()


def _work():
    while True:
        with _qlock:
            if not _queue:
                return
            folder = _queue.pop(0)
        try:
            data = _from_plex(folder)
            src = "Plex"
            if not data:
                data, src = _from_source(folder), "the matched release"
            if not (data and _store(folder, data, src, json.dumps(["remote", src]))):
                db.x("INSERT OR REPLACE INTO art(folder, src, color, sig, w, at) VALUES(?,?,?,?,?,?)",
                     (folder, "", None, None, 0, time.time()))
        except Exception as e:  # noqa: BLE001
            db.log(f"Album art for {os.path.basename(folder)} failed: {e}", "warn")
        finally:
            with _qlock:
                _queued.discard(folder)


def save_cover(folder, data):
    """Save an uploaded picture as cover.jpg in the album folder (Plex reads it too). An existing
    cover.jpg is kept as cover.isaiarr-old.jpg. Returns the note to show."""
    from PIL import Image, ImageOps
    img = Image.open(io.BytesIO(data))
    img = ImageOps.exif_transpose(img).convert("RGB")
    if max(img.size) > 1600:
        img.thumbnail((1600, 1600), Image.LANCZOS)
    dest = os.path.join(folder, "cover.jpg")
    if os.path.exists(dest):
        os.replace(dest, os.path.join(folder, "cover.isaiarr-old.jpg"))
    img.save(dest + ".tmp", "JPEG", quality=92)
    os.replace(dest + ".tmp", dest)
    forget(folder)
    return f"Saved cover.jpg in {os.path.basename(folder)} ({img.size[0]} × {img.size[1]})"
