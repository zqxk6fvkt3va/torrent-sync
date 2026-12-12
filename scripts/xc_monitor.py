#!/usr/bin/env python3
"""
xxxclub.to torrent watcher.

Flow (plain HTTP):
  browse : /torrents/browse/all/            -> /torrents/details/~-<id>
  detail : /torrents/details/~-<id>         -> poster + screenshot thumbnails
  shot   : imgtraffic.com/1s/<date>/<hash>.jpeg   (160x90 thumbnail)
           imgtraffic.com/z-1/<date>/<hash>.jpeg.html   (viewer)
           imgtraffic.com/1/<date>/<hash>.jpeg          (the real file, 1920x1080)

Photos are delivered as DOCUMENTS: the site's best copy is 1920x1080 and around
90 KB, so sending it untouched costs nothing and keeps it bit-identical. A
"photo" message would be recompressed for no benefit.

One torrent per run, resumable: progress is checkpointed every 10 photos.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

from _gh_state import h as hid, load_state, save_state, acquire_lock, release_lock
from _gh_state import load_state as _load, save_state as _save
import _tg
from _tg import tg

BASE = "https://xxxclub.to"
BROWSE = f"{BASE}/torrents/browse/all/"
STATE_NAME = "torrents.json"
CHAT = os.environ.get("XC_CHAT_ID", "") or os.environ.get("TORR_OWNER_ID", "")
API = _tg.API

MAX_ITEMS = int(os.environ.get("XC_MAX_ITEMS", "1"))
RUN_BUDGET = float(os.environ.get("XC_RUN_BUDGET", "1200"))
HARD_STOP = float(os.environ.get("XC_HARD_STOP", "1650"))
GROUP = 10
# every detail id is PREFIX + a small sequential counter
PREFIX = os.environ.get("XC_ID_PREFIX", "84573315420138")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
H = {"User-Agent": UA,
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "en-US,en;q=0.9"}

from html import escape as esc

DETAIL_RE = re.compile(r'href="(/torrents/details/[^"]+)"[^>]*>([^<]{3,200})</a>')
# the screenshot block: thumbnails on imgtraffic, each wrapped in its viewer link
# two image hosts are in use; both follow "thumb -> strip a marker -> original"
_IMG_RE = re.compile(
    r'https://(?:imgtraffic\.com/1s/(\d{4}/\d{2}/\d{2})/([A-Za-z0-9]+)\.jpeg'
    r'|rintor\.space/images/(\d{4}/\d{2}/\d{2})/([^"\' ]+?)\.th\.jpg)')


def _get(s, url, tries=3, timeout=60, headers=None, **kw):
    last = None
    for attempt in range(tries):
        try:
            r = s.get(url, headers=headers or H, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = type(e).__name__
        if attempt < tries - 1:
            time.sleep(2 * (attempt + 1))
    print(f"  GET failed after {tries} ({last}): {url[:70]}", file=sys.stderr)
    return None


# ------------------------------------------------------------------ scraping
def browse(s):
    """Browse page -> [(details_path, title), ...] newest first."""
    r = _get(s, BROWSE, timeout=60)
    if r is None:
        return []
    out, seen = [], set()
    for path, title in DETAIL_RE.findall(r.text):
        title = re.sub(r"<[^>]+>", "", title).strip()
        if path in seen or not title:
            continue
        seen.add(path)
        out.append((path, esc(title)))
    return out


def detail(s, path):
    """Detail page -> (title, [(date, hash), ...], poster_url|None)."""
    r = _get(s, BASE + path, timeout=60)
    if r is None:
        return "", [], None, ""
    t = r.text
    title = ""
    m = re.search(r"<title>(.*?)</title>", t, re.S)
    if m:
        title = re.sub(r"\s*[-|]\s*XXXClub.*$", "", m.group(1)).strip()

    shots, seen = [], set()
    for a, b, c, d in _IMG_RE.findall(t):
        if a:                      # imgtraffic
            k = ("traffic", a, b)
        else:                      # rintor
            k = ("rintor", c, d)
        if k not in seen:
            seen.add(k)
            shots.append(k)

    poster = None
    pm = re.search(r'class="detailsposter"[^>]*src="([^"]+)"', t)
    if pm:
        poster = pm.group(1)

    magnet = ""
    mm = re.search(r'href="(magnet:\?xt=urn:btih:[^"]+)"', t)
    if mm:
        magnet = mm.group(1).replace("&amp;", "&")
    return esc(title), shots, poster, magnet


def original_url(shot):
    host, date, name = shot
    if host == "traffic":
        return f"https://imgtraffic.com/1/{date}/{name}.jpeg"
    return f"https://rintor.space/images/{date}/{name}.jpg"


# ------------------------------------------------------- resumable progress
def prog_name(path):
    return "torrent_" + re.sub(r"[^0-9A-Za-z]", "", path)[-24:] + ".json"


def get_progress(path):
    try:
        d = _load(prog_name(path))
        return d if d.get("shots") else None
    except Exception:
        return None


def put_progress(path, shots, sent, head_sent=False, magnet=""):
    _save(prog_name(path), {"shots": shots, "sent": sent, "total": len(shots),
                            "head_sent": bool(head_sent), "magnet": magnet})


def drop_progress(path):
    from _gh_state import _rq, _gh_headers
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    api = _tg.API.split("/bot")[0]
    url = f"{api}/repos/{repo}/contents/state/{prog_name(path)}"
    r = _rq.get(url, headers=_gh_headers(), timeout=30)
    if r.status_code == 200:
        _rq.delete(url, headers=_gh_headers(),
                   json={"message": "done", "sha": r.json()["sha"],
                         "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main"},
                   timeout=30)



def parse_tail(path):
    """The detail URL carries a composite id: a constant prefix plus a small
    sequential counter. Only the tail advances, so that is what we track."""
    m = re.search(r"~(?P<id>\d+)", path)
    if not m:
        return None
    raw = m.group("id")
    return int(raw[-5:]) if len(raw) > 8 else int(raw)


def build_path(tail):
    """Rebuild a detail path for a tail we have never seen."""
    return f"/torrents/details/~{PREFIX}{tail}"


def detail_exists(s, tail):
    """A wrong id still returns 200, so presence is decided by the poster block."""
    try:
        r = s.get(f"{BASE}{build_path(tail)}", headers=H, timeout=25)
    except Exception:
        return False
    return r.status_code == 200 and "detailsposter" in r.text


def probe_new(s, seen):
    """Walk the counter past our tip and collect every torrent that exists.

    The browse list is a cursor that loops back on itself, so it only ever
    exposes a couple of hundred items. The counter is sequential, which makes
    probing the only way to see everything uploaded since the last run.
    """
    listed = [parse_tail(p) for p, _ in browse(s)]
    listed = [t for t in listed if t]
    if not listed:
        return []
    tip = _load_tip(seen) or max(listed)

    budget = int(os.environ.get("XC_PROBE_MAX", "200"))
    gap = int(os.environ.get("XC_PROBE_MISSES", "40"))
    wait = float(os.environ.get("XC_PROBE_GAP", "0.35"))

    found, misses, tail = [], 0, tip + 1
    probed = 0
    while misses < gap and probed < budget:
        if detail_exists(s, tail):
            p = build_path(tail)
            if hid(p) not in seen:
                found.append((p, ""))
            misses = 0
            _save_tip(tail)
        else:
            misses += 1
        tail += 1
        probed += 1
        time.sleep(wait)
    print(f"  probe: tip {tip} -> {tip + probed}, {len(found)} new, "
          f"{misses} misses", file=sys.stderr)
    return found


def _state_url():
    """The Contents API lives on api.github.com, not on the telegram API host."""
    from _gh_state import _gh_headers
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    return f"https://api.github.com/repos/{repo}/contents/state/{STATE_NAME}", _gh_headers()


def _load_tip(seen):
    try:
        import base64 as b64, json as js
        from _gh_state import _rq
        url, hdr = _state_url()
        r = _rq.get(url, headers=hdr, timeout=30)
        if r.status_code == 200:
            return int(js.loads(b64.b64decode(r.json()["content"])).get("tail") or 0) or None
    except Exception:
        pass
    return None


def _save_tip(tail):
    """Remember the highest counter we have confirmed, so the next run resumes."""
    try:
        import base64 as b64, json as js
        from _gh_state import _rq
        url, hdr = _state_url()
        r = _rq.get(url, headers=hdr, timeout=30)
        if r.status_code != 200:
            return
        cur = js.loads(b64.b64decode(r.json()["content"]))
        if int(cur.get("tail") or 0) >= tail:
            return
        cur["tail"] = tail
        body = {"message": "probe tip [skip ci]",
                "content": b64.b64encode(js.dumps(cur).encode()).decode(),
                "branch": os.environ.get("GITHUB_REF_NAME", "main") or "main",
                "sha": r.json()["sha"]}
        _rq.put(url, headers=hdr, json=body, timeout=30)
    except Exception:
        pass


# ------------------------------------------------------------------ delivery
def deliver(s, path, list_title, now, seen):
    prog = get_progress(path)
    if prog:
        shots = [tuple(x) for x in prog["shots"]]
        sent_count = int(prog.get("sent", 0))
        title = list_title
        head_sent = bool(prog.get("head_sent", sent_count > 0))
        magnet = prog.get("magnet", "")
        print(f"  resuming at {sent_count}/{len(shots)}", file=sys.stderr)
    else:
        t2, shots, poster, magnet = detail(s, path)
        title = t2 or list_title
        sent_count = 0
        head_sent = False
        if not shots:
            # Some torrents carry no screenshots at all. Skipping them silently
            # meant the user never learned they existed, so send a text-only
            # notice with the title and the magnet instead.
            print("  no screenshots, sending a text notice", file=sys.stderr)
            cap = f'🎬 <b>{title}</b>'
            if magnet:
                cap += f'\n<code>{esc(magnet)}</code>'
            else:
                cap += f'\n<a href="{BASE + path}">صفحه‌ی تورنت</a>'
            cap += '\n<i>این تورنت تصویری ندارد</i>'
            tg("sendMessage", chat_id=CHAT, text=cap, parse_mode="HTML",
               disable_web_page_preview="true")
            seen[hid(path)] = now
            save_state(STATE_NAME, seen)
            return True
        put_progress(path, shots, 0, False, magnet)
        print(f"  {len(shots)} screenshots", file=sys.stderr)

    page = BASE + path
    if not head_sent:
        # Telegram refuses magnet: as a link target, so it cannot be an <a href>.
        # A <code> block is the one thing that works: tapping it copies the text
        # verbatim, which is exactly what a magnet needs.
        cap = f'🎬 <b>{title}</b>'
        if magnet:
            cap += f'\n<code>{esc(magnet)}</code>'
        else:
            cap += f'\n<a href="{page}">صفحه‌ی تورنت</a>'
        cap += f'\n{len(shots)} تصویر — فایل اصلی'
        if not magnet:
            print("  no magnet on the page, linking the page instead", file=sys.stderr)
        
        if tg("sendMessage", chat_id=CHAT, text=cap, parse_mode="HTML",
              disable_web_page_preview="true"):
            head_sent = True
            put_progress(path, shots, sent_count, True, magnet)
            time.sleep(2)

    t0 = time.time()
    while sent_count < len(shots):
        if time.time() - t0 > HARD_STOP:
            print(f"  hard stop at {sent_count}/{len(shots)}", file=sys.stderr)
            return False

        chunk = shots[sent_count:sent_count + GROUP]
        urls = [original_url(k) for k in chunk]
        blobs = _tg.prepare_photos(urls, log=False)
        if not blobs:
            print(f"  group {sent_count} unusable, skipping", file=sys.stderr)
            sent_count += len(chunk)
            put_progress(path, shots, sent_count, head_sent, magnet)
            continue

        caption = f'<a href="{page}">{title}</a>' if sent_count == 0 else None
        ok = _tg.send_album_count(blobs, caption)
        if ok == len(blobs):
            sent_count += len(chunk)
        elif ok > 0:
            sent_count += ok
            put_progress(path, shots, sent_count, head_sent, magnet)
            return False
        else:
            print(f"  group {sent_count} failed, retrying later", file=sys.stderr)
            return False

        put_progress(path, shots, sent_count, head_sent, magnet)
        time.sleep(1.5)

    print(f"  complete: {len(shots)} images", file=sys.stderr)
    seen[hid(path)] = now
    save_state(STATE_NAME, seen)
    drop_progress(path)
    return True


# ------------------------------------------------------------------ main
def main():
    lock = acquire_lock("xc.lock")
    if lock is None:
        print("another run holds the lock, skipping", file=sys.stderr)
        return 0
    try:
        return _run()
    finally:
        release_lock("xc.lock")


def _run():
    s = requests.Session()
    s.headers.update(H)

    seen = load_state(STATE_NAME)
    items = browse(s)
    if not items:
        return 0

    pending = [(p, t) for p, t in items if hid(p) not in seen]

    # The list is capped by a looping cursor; ids are sequential, so probe them.
    try:
        for p, _t in probe_new(s, seen):
            if p not in {x for x, _ in pending}:
                pending.append((p, ""))
    except Exception as e:
        print(f"id probe failed: {e}", file=sys.stderr)

    if not pending:
        return 0

    resumable = [x for x in pending if get_progress(x[0])]
    fresh = [x for x in pending if not get_progress(x[0])]
    queue = (resumable + fresh)[:MAX_ITEMS]

    if len(pending) > len(queue):
        print(f"{len(pending) - len(queue)} torrents deferred", file=sys.stderr)

    now = datetime.now(timezone.utc).date().isoformat()
    done = 0
    started = time.time()

    for path, title in queue:
        if time.time() - started > RUN_BUDGET:
            print("run budget hit", file=sys.stderr)
            break
        print(f"torrent {path}", file=sys.stderr)
        for attempt in range(3):
            try:
                if deliver(s, path, title, now, seen):
                    done += 1
                break
            except Exception as e:
                print(f"failed (try {attempt+1}/3): {e}", file=sys.stderr)
                time.sleep(5 * (attempt + 1))

    print(f"delivered {done}/{len(queue)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
