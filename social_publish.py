"""
social_publish.py — one uploader for Instagram, Threads and Facebook Pages.

admin.jprop.my/post → upload once, pick accounts, post now or schedule.

How it works
  1. The upload is saved in Postgres (social_posts + social_media), so a
     scheduled post survives a Render restart.
  2. Meta's APIs fetch media from a public URL, so each file is served at
     /m/<random key>/<n> until every target has published, then deleted.
  3. A background loop checks every 60 s for scheduled posts that are due.

Targets are strings: "ig:<ig_user_id>", "fb:<page_id>", "threads".
Needs on the app: instagram_content_publish, threads_content_publish,
pages_manage_posts — and tokens generated after those were added.
Env: PUBLIC_BASE_URL (default https://admin.jprop.my)
"""
import os
import io
import json
import asyncio
import secrets
from datetime import datetime, timezone

import aiohttp
from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Response
from fastapi.responses import StreamingResponse

import social_api as sa

PUBLIC_BASE = os.environ.get("PUBLIC_BASE_URL", "https://admin.jprop.my").rstrip("/")
MAX_BYTES = 100 * 1024 * 1024          # 100 MB per file (Render free plan has 512 MB RAM)
CHUNK = 4 * 1024 * 1024               # stored in 4 MB rows — one huge row drops the DB connection
IG_CAPTION_MAX, THREADS_TEXT_MAX = 2200, 500

router = APIRouter(prefix="/api/social/publish")   # admin-only (dependency added in dashboard_api.py)
public_router = APIRouter()                         # /m/... media for Meta to fetch


# ── database ─────────────────────────────────────────────────────────────────
def _db():
    from db import _conn
    return _conn()


def init_publish_db():
    c = _db(); cur = c.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS social_posts (
            id            SERIAL PRIMARY KEY,
            created_at    TIMESTAMPTZ DEFAULT NOW(),
            scheduled_at  TIMESTAMPTZ,
            status        TEXT NOT NULL DEFAULT 'scheduled',
            caption       TEXT DEFAULT '',
            caption_threads TEXT DEFAULT '',
            series        TEXT DEFAULT '',
            targets       JSONB NOT NULL,
            results       JSONB DEFAULT '{}'::jsonb,
            media_key     TEXT NOT NULL,
            media_kind    TEXT DEFAULT 'text'
        )""")
    cur.execute("ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS threads_topic TEXT DEFAULT ''")
    cur.execute("ALTER TABLE social_media ADD COLUMN IF NOT EXISTS chunk INTEGER DEFAULT 0")
    cur.execute("ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS yt_title TEXT DEFAULT ''")
    cur.execute("ALTER TABLE social_posts ADD COLUMN IF NOT EXISTS yt_privacy TEXT DEFAULT 'public'")
    # this runs at startup: anything still 'uploading'/'publishing' was cut off by the restart
    cur.execute("""UPDATE social_posts SET status='failed',
                     results = COALESCE(results,'{}'::jsonb) || jsonb_build_object('_error',
                       CASE WHEN media_kind <> 'text' AND NOT EXISTS (SELECT 1 FROM social_media m WHERE m.post_id=social_posts.id)
                            THEN 'Upload did not finish — please post again'
                            ELSE 'Interrupted by a server restart — press Retry failed' END)
                   WHERE status IN ('uploading','publishing')""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS social_media (
            id        SERIAL PRIMARY KEY,
            post_id   INTEGER REFERENCES social_posts(id) ON DELETE CASCADE,
            idx       INTEGER NOT NULL,
            filename  TEXT,
            mime      TEXT,
            data      BYTEA
        )""")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS social_stories (
            media_id       TEXT PRIMARY KEY,
            account        TEXT,
            media_type     TEXT,
            ts             TIMESTAMPTZ,
            permalink      TEXT,
            thumb          TEXT,
            views          INTEGER,
            reach          INTEGER,
            replies        INTEGER,
            shares         INTEGER,
            profile_visits INTEGER,
            follows        INTEGER,
            updated_at     TIMESTAMPTZ DEFAULT NOW()
        )""")
    c.commit(); cur.close(); c.close()


def _q(sql, args=(), fetch=False):
    c = _db(); cur = c.cursor()
    cur.execute(sql, args)
    rows = cur.fetchall() if fetch else None
    c.commit(); cur.close(); c.close()
    return rows


# ── media serving (public, unguessable key) ──────────────────────────────────
@public_router.get("/m/{key}/{idx}")
def serve_media(key: str, idx: int):
    rows = _q("""SELECT m.id, m.mime, LENGTH(m.data) FROM social_media m JOIN social_posts p ON p.id=m.post_id
                 WHERE p.media_key=%s AND m.idx=%s ORDER BY m.chunk""", (key, idx), fetch=True)
    if not rows:
        raise HTTPException(404)
    mime, size = rows[0][1], sum(r[2] or 0 for r in rows)

    def stream():  # one 4 MB piece at a time, so a 100 MB video never sits in memory
        for rid, _, _ in rows:
            yield bytes(_q("SELECT data FROM social_media WHERE id=%s", (rid,), fetch=True)[0][0])
    return StreamingResponse(stream(), media_type=mime, headers={"Content-Length": str(size)})


def _media_urls(key, n):
    return [f"{PUBLIC_BASE}/m/{key}/{i}" for i in range(n)]


# ── helpers ──────────────────────────────────────────────────────────────────
async def _post(s, url, data):
    async with s.post(url, data=data, timeout=aiohttp.ClientTimeout(total=120)) as r:
        d = await r.json(content_type=None)
        if isinstance(d, dict) and "error" in d:
            e = d["error"]
            raise RuntimeError(e.get("error_user_msg") or e.get("message") if isinstance(e, dict) else str(e))
        return d


async def _wait_ready(s, base, container_id, token, field, done=("FINISHED",), fail=("ERROR", "EXPIRED"), tries=60):
    """Poll a media container until it finishes processing (videos can take minutes)."""
    for _ in range(tries):
        d = await sa._get(s, f"{base}/{container_id}", {"fields": field, "access_token": token})
        st = (d.get(field) or "").split(":")[0].strip()
        if st in done:
            return
        if st in fail:
            raise RuntimeError(f"Media processing failed: {d.get(field)}")
        await asyncio.sleep(10)
    raise RuntimeError("Media processing timed out")


def _to_jpeg(data, mime):
    """Instagram's API only accepts JPEG images."""
    if mime in ("image/jpeg", "image/jpg"):
        return data, "image/jpeg"
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(data)).convert("RGB")
        buf = io.BytesIO(); im.save(buf, "JPEG", quality=92)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return data, mime


# ── publishers ───────────────────────────────────────────────────────────────
async def _publish_ig(s, token, ig_id, kind, urls, caption):
    G = sa.GRAPH
    caption = caption[:IG_CAPTION_MAX]
    if kind == "text":
        raise RuntimeError("Instagram needs a photo or video")
    if kind == "video":
        c = await _post(s, f"{G}/{ig_id}/media", {"media_type": "REELS", "video_url": urls[0], "caption": caption,
                                                  "share_to_feed": "true", "access_token": token})
        await _wait_ready(s, G, c["id"], token, "status_code")
    elif len(urls) == 1:
        c = await _post(s, f"{G}/{ig_id}/media", {"image_url": urls[0], "caption": caption, "access_token": token})
        await _wait_ready(s, G, c["id"], token, "status_code", tries=12)
    else:
        kids = []
        for u in urls[:10]:
            k = await _post(s, f"{G}/{ig_id}/media", {"image_url": u, "is_carousel_item": "true", "access_token": token})
            kids.append(k["id"])
        for k in kids:
            await _wait_ready(s, G, k, token, "status_code", tries=12)
        c = await _post(s, f"{G}/{ig_id}/media", {"media_type": "CAROUSEL", "children": ",".join(kids),
                                                  "caption": caption, "access_token": token})
        await _wait_ready(s, G, c["id"], token, "status_code", tries=12)
    pub = await _post(s, f"{G}/{ig_id}/media_publish", {"creation_id": c["id"], "access_token": token})
    info = await sa._try(sa._get(s, f"{G}/{pub['id']}", {"fields": "permalink", "access_token": token}), {})
    return {"ok": True, "id": pub["id"], "permalink": (info or {}).get("permalink")}


def _clean_topic(t):
    # Threads topic tags: 1–50 chars, no periods or ampersands, no leading #
    t = (t or "").strip().lstrip("#").replace(".", "").replace("&", "").strip()
    return t[:50]


async def _publish_threads(s, kind, urls, text, topic=""):
    T = sa.THREADS
    token = await sa._threads_token(s)
    text = text[:THREADS_TEXT_MAX]
    topic = _clean_topic(topic)
    extra = {"topic_tag": topic} if topic else {}
    if kind == "text":
        c = await _post(s, f"{T}/me/threads", {"media_type": "TEXT", "text": text, "access_token": token, **extra})
    elif kind == "video":
        c = await _post(s, f"{T}/me/threads", {"media_type": "VIDEO", "video_url": urls[0], "text": text, "access_token": token, **extra})
        await _wait_ready(s, T, c["id"], token, "status")
    elif len(urls) == 1:
        c = await _post(s, f"{T}/me/threads", {"media_type": "IMAGE", "image_url": urls[0], "text": text, "access_token": token, **extra})
        await _wait_ready(s, T, c["id"], token, "status", tries=12)
    else:
        kids = []
        for u in urls[:20]:
            k = await _post(s, f"{T}/me/threads", {"media_type": "IMAGE", "image_url": u, "is_carousel_item": "true", "access_token": token})
            kids.append(k["id"])
        for k in kids:
            await _wait_ready(s, T, k, token, "status", tries=12)
        c = await _post(s, f"{T}/me/threads", {"media_type": "CAROUSEL", "children": ",".join(kids), "text": text, "access_token": token, **extra})
        await _wait_ready(s, T, c["id"], token, "status", tries=12)
    pub = await _post(s, f"{T}/me/threads_publish", {"creation_id": c["id"], "access_token": token})
    info = await sa._try(sa._get(s, f"{T}/{pub['id']}", {"fields": "permalink", "access_token": token}), {})
    return {"ok": True, "id": pub["id"], "permalink": (info or {}).get("permalink")}


async def _publish_fb(s, token, page_id, kind, urls, caption):
    G = sa.GRAPH
    if kind == "video":
        d = await _post(s, f"{G}/{page_id}/videos", {"file_url": urls[0], "description": caption, "access_token": token})
        vid = d.get("id")
        return {"ok": True, "id": vid, "permalink": f"https://www.facebook.com/{page_id}/videos/{vid}"}
    if kind == "image" and len(urls) == 1:
        d = await _post(s, f"{G}/{page_id}/photos", {"url": urls[0], "message": caption, "access_token": token})
        pid = d.get("post_id") or d.get("id")
        return {"ok": True, "id": pid, "permalink": f"https://www.facebook.com/{pid}"}
    data = {"message": caption, "access_token": token}
    if kind == "image":  # multi-photo post: upload unpublished, then attach
        for i, u in enumerate(urls[:10]):
            ph = await _post(s, f"{G}/{page_id}/photos", {"url": u, "published": "false", "access_token": token})
            data[f"attached_media[{i}]"] = json.dumps({"media_fbid": ph["id"]})
    d = await _post(s, f"{G}/{page_id}/feed", data)
    return {"ok": True, "id": d.get("id"), "permalink": f"https://www.facebook.com/{d.get('id')}"}



# ── YouTube (Google OAuth: upload + read analytics) ─────────────────────────
# Env: YT_CLIENT_ID, YT_CLIENT_SECRET (Google Cloud → Credentials → OAuth client, Web application)
#      redirect URI: {PUBLIC_BASE}/api/social/youtube/callback
YT_SCOPES = "https://www.googleapis.com/auth/youtube.upload https://www.googleapis.com/auth/youtube.readonly https://www.googleapis.com/auth/yt-analytics.readonly"
YT_REDIRECT = f"{PUBLIC_BASE}/api/social/youtube/callback"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YT_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"


def _sign(data: str) -> str:
    import hmac, hashlib
    key = os.environ.get("DASHBOARD_SECRET", "change-me-now").encode()
    return hmac.new(key, data.encode(), hashlib.sha256).hexdigest()[:32]


@router.get("/youtube/connect")
def youtube_connect():
    """Returns the Google sign-in URL (admin-only; the page then redirects there)."""
    from urllib.parse import urlencode
    cid = os.environ.get("YT_CLIENT_ID", "")
    if not cid:
        raise HTTPException(503, "Set YT_CLIENT_ID and YT_CLIENT_SECRET on Render first")
    ts = str(int(datetime.now(timezone.utc).timestamp()))
    state = ts + "." + _sign(ts)
    return {"url": "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode({
        "client_id": cid, "redirect_uri": YT_REDIRECT, "response_type": "code", "scope": YT_SCOPES,
        "access_type": "offline", "prompt": "consent", "include_granted_scopes": "true", "state": state})}


@public_router.get("/api/social/youtube/callback")
async def youtube_callback(code: str = "", state: str = "", error: str = ""):
    from fastapi.responses import RedirectResponse
    if error:
        return RedirectResponse("/post?yt=denied")
    try:
        ts, sig = state.split(".")
        ok = sig == _sign(ts) and (datetime.now(timezone.utc).timestamp() - int(ts)) < 900
    except Exception:
        ok = False
    if not ok or not code:
        return RedirectResponse("/post?yt=badstate")
    async with aiohttp.ClientSession() as s:
        async with s.post(GOOGLE_TOKEN_URL, data={
            "code": code, "client_id": os.environ.get("YT_CLIENT_ID", ""), "client_secret": os.environ.get("YT_CLIENT_SECRET", ""),
            "redirect_uri": YT_REDIRECT, "grant_type": "authorization_code"}) as r:
            d = await r.json(content_type=None)
    if not d.get("refresh_token"):
        return RedirectResponse("/post?yt=failed")
    sa._kv_set("yt_refresh_token", d["refresh_token"])
    return RedirectResponse("/post?yt=connected")


async def yt_access_token(s):
    rt = sa._kv_get("yt_refresh_token")
    if not rt:
        raise RuntimeError("YouTube not connected — click Connect YouTube on the Post page")
    async with s.post(GOOGLE_TOKEN_URL, data={
        "refresh_token": rt, "client_id": os.environ.get("YT_CLIENT_ID", ""),
        "client_secret": os.environ.get("YT_CLIENT_SECRET", ""), "grant_type": "refresh_token"}) as r:
        d = await r.json(content_type=None)
    if "access_token" not in d:
        raise RuntimeError("YouTube login expired — click Connect YouTube again (" + str(d.get("error_description") or d.get("error")) + ")")
    return d["access_token"]


async def yt_channel(s, token):
    async with s.get(f"{sa.YT}/channels", params={"part": "snippet", "mine": "true"},
                     headers={"Authorization": f"Bearer {token}"}) as r:
        d = await r.json(content_type=None)
    item = (d.get("items") or [{}])[0]
    return item.get("id"), (item.get("snippet") or {}).get("title")


async def _publish_youtube(s, post_id, title, description, privacy, tags):
    token = await yt_access_token(s)
    rows = _q("SELECT id, mime, LENGTH(data) FROM social_media WHERE post_id=%s AND idx=0 ORDER BY chunk", (post_id,), fetch=True)
    if not rows or not rows[0][1].startswith("video/"):
        raise RuntimeError("YouTube needs a video")
    size = sum(r[2] or 0 for r in rows)
    meta = {"snippet": {"title": (title or "Untitled")[:100], "description": (description or "")[:5000],
                        "tags": tags[:30], "categoryId": "22"},
            "status": {"privacyStatus": privacy if privacy in ("public", "unlisted", "private") else "public",
                       "selfDeclaredMadeForKids": False}}
    async with s.post(YT_UPLOAD_URL + "?uploadType=resumable&part=snippet,status",
                      json=meta, headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": rows[0][1],
                                          "X-Upload-Content-Length": str(size)}) as r:
        if r.status >= 300:
            raise RuntimeError("YouTube rejected the upload: " + (await r.text())[:250])
        upload_url = r.headers["Location"]

    # resumable upload, one 4 MB piece per request (Content-Range), so a big video never sits in memory
    start, d = 0, {}
    for rid, _, n in rows:
        piece = bytes(_q("SELECT data FROM social_media WHERE id=%s", (rid,), fetch=True)[0][0])
        end = start + len(piece) - 1
        async with s.put(upload_url, data=piece, headers={"Content-Range": f"bytes {start}-{end}/{size}"},
                         timeout=aiohttp.ClientTimeout(total=600)) as r:
            if r.status == 308:          # piece accepted, send the next one
                start = end + 1
                continue
            txt = await r.text()
            try:
                d = json.loads(txt)
            except Exception:
                d = {}
            if r.status >= 300 or "id" not in d:
                err = d.get("error") if isinstance(d, dict) else None
                raise RuntimeError("YouTube upload failed: " + str((err or {}).get("message") if isinstance(err, dict) else txt)[:250])
            start = end + 1
    if "id" not in d:
        raise RuntimeError("YouTube upload did not finish")
    st = (d.get("status") or {}).get("privacyStatus")
    out = {"ok": True, "id": d["id"], "permalink": f"https://youtu.be/{d['id']}"}
    if privacy == "public" and st and st != "public":
        out["note"] = f"YouTube set it to {st} — your Google project may need YouTube's API audit to publish publicly"
    return out

# ── runner ───────────────────────────────────────────────────────────────────
_RUNNING: set = set()


async def run_post(post_id: int, only_failed=False):
    if post_id in _RUNNING:
        return
    _RUNNING.add(post_id)
    try:
        rows = _q("""SELECT targets, results, caption, caption_threads, media_key, media_kind, COALESCE(threads_topic,''),
                            COALESCE(yt_title,''), COALESCE(yt_privacy,'public'), COALESCE(series,'') FROM social_posts WHERE id=%s""", (post_id,), fetch=True)
        if not rows:
            return
        targets, results, caption, caption_threads, key, kind, topic, yt_title, yt_privacy, series = rows[0]
        results = results or {}
        n = _q("SELECT COUNT(DISTINCT idx) FROM social_media WHERE post_id=%s", (post_id,), fetch=True)[0][0]
        if n == 0 and kind != "text":
            raise RuntimeError("The uploaded file is missing — please post again")
        urls = _media_urls(key, n)
        async with aiohttp.ClientSession() as s:
            pages = {}
            if any(t.startswith(("ig:", "fb:")) for t in targets):
                for pid, name, token, ig_id, ig_user, *_ in await sa._pages(s):
                    pages[f"fb:{pid}"] = token
                    if ig_id:
                        pages[f"ig:{ig_id}"] = token
            for t in targets:
                if only_failed and (results.get(t) or {}).get("ok"):
                    continue
                try:
                    if t == "threads":
                        r = await _publish_threads(s, kind, urls, caption_threads or caption, topic)
                    elif t.startswith("ig:"):
                        if t not in pages:
                            raise RuntimeError("Instagram account not found — check SOCIAL_PAGE_IDS")
                        r = await _publish_ig(s, pages[t], t[3:], kind, urls, caption)
                    elif t == "youtube":
                        tags = [x.lstrip("#") for x in caption.split() if x.startswith("#")][:15] + ([series] if series else [])
                        r = await _publish_youtube(s, post_id, yt_title or caption.split("\n")[0], caption, yt_privacy, tags)
                    elif t.startswith("fb:"):
                        if t not in pages:
                            raise RuntimeError("Facebook Page not found — check SOCIAL_PAGE_IDS")
                        r = await _publish_fb(s, pages[t], t[3:], kind, urls, caption)
                    else:
                        r = {"ok": False, "error": "Unknown target"}
                except Exception as e:
                    r = {"ok": False, "error": str(e)[:300]}
                results[t] = r
                _q("UPDATE social_posts SET results=%s WHERE id=%s", (json.dumps(results), post_id))
        results.pop("_error", None)
        oks = [results.get(t, {}).get("ok") for t in targets]
        status = "done" if all(oks) else ("partial" if any(oks) else "failed")
        _q("UPDATE social_posts SET status=%s, results=%s WHERE id=%s", (status, json.dumps(results), post_id))
        if status == "done":
            _q("DELETE FROM social_media WHERE post_id=%s", (post_id,))  # free the space once everything is live
        sa._CACHE.clear()
    except Exception as e:
        _q("UPDATE social_posts SET status='failed', results=%s WHERE id=%s", (json.dumps({"_error": str(e)[:300]}), post_id))
    finally:
        _RUNNING.discard(post_id)


# ── story collector: Meta only exposes stories for 24 h, so snapshot them ───
STORY_METRICS = ["views", "reach", "replies", "shares", "profile_visits", "follows"]


async def collect_stories():
    async with aiohttp.ClientSession() as s:
        for pid, name, token, ig_id, ig_user, *_ in await sa._pages(s):
            if not ig_id:
                continue
            d = await sa._try(sa._get(s, f"{sa.GRAPH}/{ig_id}/stories", {
                "fields": "id,media_type,timestamp,permalink,thumbnail_url,media_url", "access_token": token}), {})
            for st in (d or {}).get("data", []):
                ins = {}
                r = await sa._try(sa._get(s, f"{sa.GRAPH}/{st['id']}/insights", {"metric": ",".join(STORY_METRICS), "access_token": token}))
                if r:
                    ins = {i["name"]: (i.get("values") or [{}])[0].get("value") for i in r.get("data", [])}
                else:
                    for m in STORY_METRICS:
                        r = await sa._try(sa._get(s, f"{sa.GRAPH}/{st['id']}/insights", {"metric": m, "access_token": token}))
                        if r and r.get("data"):
                            ins[m] = (r["data"][0].get("values") or [{}])[0].get("value")
                thumb = st.get("thumbnail_url") or (st.get("media_url") if st.get("media_type") == "IMAGE" else None)
                _q("""INSERT INTO social_stories (media_id, account, media_type, ts, permalink, thumb, views, reach, replies, shares, profile_visits, follows, updated_at)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())
                      ON CONFLICT (media_id) DO UPDATE SET views=EXCLUDED.views, reach=EXCLUDED.reach, replies=EXCLUDED.replies,
                        shares=EXCLUDED.shares, profile_visits=EXCLUDED.profile_visits, follows=EXCLUDED.follows,
                        thumb=COALESCE(EXCLUDED.thumb, social_stories.thumb), updated_at=NOW()""",
                   (st["id"], "@" + (ig_user or ig_id), st.get("media_type"), st.get("timestamp"), st.get("permalink"), thumb,
                    ins.get("views"), ins.get("reach"), ins.get("replies"), ins.get("shares"), ins.get("profile_visits"), ins.get("follows")))


async def scheduler_loop():
    tick = 0
    while True:
        if tick % 30 == 0:  # every 30 minutes
            try:
                await collect_stories()
            except Exception:
                pass
        tick += 1
        try:
            due = _q("""UPDATE social_posts SET status='publishing'
                        WHERE status='scheduled' AND scheduled_at <= NOW() RETURNING id""", fetch=True)
            for (pid,) in due or []:
                asyncio.create_task(run_post(pid))
        except Exception:
            pass
        await asyncio.sleep(60)


# ── API ──────────────────────────────────────────────────────────────────────
@router.get("/targets")
async def publish_targets():
    out = []
    async with aiohttp.ClientSession() as s:
        try:
            for pid, name, token, ig_id, ig_user, *_ in await sa._pages(s):
                if ig_id:
                    out.append({"id": f"ig:{ig_id}", "platform": "instagram", "name": "@" + (ig_user or ig_id)})
                out.append({"id": f"fb:{pid}", "platform": "facebook", "name": name})
        except Exception as e:
            out.append({"id": "", "platform": "facebook", "name": "Facebook/Instagram not connected", "error": str(e)})
        try:
            tok = await sa._threads_token(s)
            me = await sa._get(s, f"{sa.THREADS}/me", {"fields": "username", "access_token": tok})
            out.append({"id": "threads", "platform": "threads", "name": "@" + me.get("username", "")})
        except Exception as e:
            out.append({"id": "", "platform": "threads", "name": "Threads not connected", "error": str(e)})
    yt = {"id": "", "platform": "youtube", "name": "YouTube", "error": "Not connected", "connect": True}
    if sa._kv_get("yt_refresh_token"):
        try:
            async with aiohttp.ClientSession() as s:
                cid, title = await yt_channel(s, await yt_access_token(s))
            yt = {"id": "youtube", "platform": "youtube", "name": title or "YouTube", "channel": cid}
        except Exception as e:
            yt["error"] = str(e)
    if not os.environ.get("YT_CLIENT_ID"):
        yt["connect"] = False
        yt["error"] = "Set YT_CLIENT_ID / YT_CLIENT_SECRET on Render"
    out.append(yt)
    return out


@router.post("")
async def create_post(
    caption: str = Form(""),
    caption_threads: str = Form(""),
    series: str = Form(""),
    threads_topic: str = Form(""),
    yt_title: str = Form(""),
    yt_privacy: str = Form("public"),
    targets: str = Form(...),               # JSON list
    scheduled_at: str = Form(""),           # ISO with timezone, empty = now
    files: list[UploadFile] = File(default=[]),
):
    try:
        tlist = [t for t in json.loads(targets) if t]
    except Exception:
        raise HTTPException(400, "Bad targets")
    if not tlist:
        raise HTTPException(400, "Pick at least one account")
    files = [f for f in files if f and f.filename]
    blobs = []
    for f in files:
        data = await f.read()
        if len(data) > MAX_BYTES:
            raise HTTPException(400, f"{f.filename} is over 100 MB")
        mime = f.content_type or "application/octet-stream"
        if mime.startswith("image/"):
            data, mime = _to_jpeg(data, mime)
        blobs.append((f.filename, mime, data))
    videos = [b for b in blobs if b[1].startswith("video/")]
    if videos and len(blobs) > 1:
        raise HTTPException(400, "Upload one video, or up to 10 photos — not both")
    kind = "video" if videos else ("image" if blobs else "text")
    if kind == "text" and any(t.startswith("ig:") for t in tlist):
        raise HTTPException(400, "Instagram needs a photo or video")
    if "youtube" in tlist and kind != "video":
        raise HTTPException(400, "YouTube needs a video")
    if not (caption or caption_threads) and kind == "text":
        raise HTTPException(400, "Write something to post")

    when = None
    if scheduled_at:
        try:
            when = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))
        except Exception:
            raise HTTPException(400, "Bad schedule time")
    status = "scheduled" if when and when > datetime.now(timezone.utc) else "publishing"

    key = secrets.token_urlsafe(18)
    row = _q("""INSERT INTO social_posts (scheduled_at, status, caption, caption_threads, series, targets, media_key, media_kind, threads_topic, yt_title, yt_privacy)
                VALUES (%s,'uploading',%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
             (when, caption, caption_threads, series, json.dumps(tlist), key, kind, _clean_topic(threads_topic),
              yt_title[:100], yt_privacy if yt_privacy in ("public", "unlisted", "private") else "public"), fetch=True)
    post_id = row[0][0]
    import psycopg2
    try:
        for i, (fn, mime, data) in enumerate(blobs):
            for c, start in enumerate(range(0, max(len(data), 1), CHUNK)):
                _q("INSERT INTO social_media (post_id, idx, chunk, filename, mime, data) VALUES (%s,%s,%s,%s,%s,%s)",
                   (post_id, i, c, fn, mime, psycopg2.Binary(data[start:start + CHUNK])))
    except Exception as e:
        _q("UPDATE social_posts SET status='failed', results=%s WHERE id=%s",
           (json.dumps({"_error": "Saving the file failed: " + str(e)[:200]}), post_id))
        raise HTTPException(500, "Saving the file failed — please try again")
    _q("UPDATE social_posts SET status=%s WHERE id=%s", (status, post_id))
    if status == "publishing":
        asyncio.create_task(run_post(post_id))
    return {"ok": True, "id": post_id, "status": status}


@router.get("/posts")
def list_posts(limit: int = 50):
    rows = _q("""SELECT id, created_at, scheduled_at, status, caption, caption_threads, series, targets, results, media_kind,
                        (SELECT COUNT(DISTINCT idx) FROM social_media m WHERE m.post_id=p.id), COALESCE(threads_topic,'')
                 FROM social_posts p ORDER BY COALESCE(scheduled_at, created_at) DESC LIMIT %s""", (limit,), fetch=True)
    return [{
        "id": r[0], "created_at": r[1].isoformat() if r[1] else None, "scheduled_at": r[2].isoformat() if r[2] else None,
        "status": r[3], "caption": r[4], "caption_threads": r[5], "series": r[6], "targets": r[7],
        "results": r[8] or {}, "kind": r[9], "files": r[10], "threads_topic": r[11],
    } for r in rows]


@router.post("/posts/{post_id}/retry")
async def retry_post(post_id: int):
    _q("UPDATE social_posts SET status='publishing' WHERE id=%s", (post_id,))
    asyncio.create_task(run_post(post_id, only_failed=True))
    return {"ok": True}


@router.delete("/posts/{post_id}")
def cancel_post(post_id: int):
    rows = _q("DELETE FROM social_posts WHERE id=%s AND status='scheduled' RETURNING id", (post_id,), fetch=True)
    if not rows:
        raise HTTPException(400, "Only scheduled posts can be cancelled")
    return {"ok": True}
