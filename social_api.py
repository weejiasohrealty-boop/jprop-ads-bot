"""
social_api.py — socialmedia.jprop.my backend.

One endpoint, GET /api/social/videos?days=30, returns every video/post across
Facebook, Instagram, Threads and YouTube in one list, with views, engagement,
length and caption.

Environment variables (Render → Environment). Never put tokens in code.
  FB_USER_TOKEN     long-lived Facebook user token (Page tokens are derived from it)
  FB_PAGE_TOKEN     optional: a permanent Page token instead of FB_USER_TOKEN (single page)
  SOCIAL_PAGE_IDS   comma list of FB Page ids to track (default: FB_PAGE_ID)
  FB_PAGE_ID        e.g. 828648797008903
  THREADS_TOKEN     long-lived Threads token (auto-refreshed and kept in the database)
  YT_API_KEY        YouTube Data API key
  YT_CHANNEL_IDS    comma list of YouTube channel ids (UC...)
  GRAPH_VERSION     optional, default v24.0
"""
import os
import re
import time
import asyncio
from datetime import datetime, timedelta, timezone

import aiohttp
from fastapi import APIRouter

GRAPH = f"https://graph.facebook.com/{os.environ.get('GRAPH_VERSION', 'v24.0')}"
THREADS = "https://graph.threads.net/v1.0"
YT = "https://www.googleapis.com/youtube/v3"

router = APIRouter(prefix="/api/social")
_CACHE: dict = {}
_CACHE_TTL = 15 * 60


def _env_list(name, default=""):
    return [x.strip() for x in os.environ.get(name, default).split(",") if x.strip()]


# ── tiny key/value store in the existing Postgres (keeps tokens across restarts) ──
def _kv_get(key):
    try:
        from db import _conn
        c = _conn(); cur = c.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS social_kv (k TEXT PRIMARY KEY, v TEXT, updated_at TIMESTAMPTZ DEFAULT NOW())")
        cur.execute("SELECT v FROM social_kv WHERE k=%s", (key,))
        row = cur.fetchone(); c.commit(); cur.close(); c.close()
        return row[0] if row else None
    except Exception:
        return None


def _kv_set(key, val):
    try:
        from db import _conn
        c = _conn(); cur = c.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS social_kv (k TEXT PRIMARY KEY, v TEXT, updated_at TIMESTAMPTZ DEFAULT NOW())")
        cur.execute("INSERT INTO social_kv (k,v,updated_at) VALUES (%s,%s,NOW()) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v, updated_at=NOW()", (key, val))
        c.commit(); cur.close(); c.close()
    except Exception:
        pass


# ── http ─────────────────────────────────────────────────────────────────────
async def _get(s, url, params):
    async with s.get(url, params=params, timeout=aiohttp.ClientTimeout(total=30)) as r:
        d = await r.json(content_type=None)
        if isinstance(d, dict) and "error" in d:
            e = d["error"]
            raise RuntimeError(e.get("message") if isinstance(e, dict) else str(e))
        return d


async def _try(coro, default=None):
    try:
        return await coro
    except Exception:
        return default


def _ts(s):
    if not s:
        return None
    s = s.replace("Z", "+00:00")
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    return datetime.fromisoformat(s)


def _caption(text):
    text = (text or "").strip()
    first = text.split("\n")[0].strip()
    return first[:120] or "(no caption)", text[:600]


def _video(**kw):
    base = dict(platform="", account="", title="", caption="", format="", published=None, url="",
                thumb=None, views=0, likes=0, comments=0, shares=None, saves=None,
                avg_watch=None, duration=None)
    base.update(kw)
    return base


# ── Facebook + Instagram (one Page token serves both) ───────────────────────
async def _pages(s):
    """[(page_id, page_name, page_token, ig_user_id, ig_username, fb_followers, ig_followers)]"""
    ids = _env_list("SOCIAL_PAGE_IDS", os.environ.get("FB_PAGE_ID", ""))
    user_token = os.environ.get("FB_USER_TOKEN", "")
    single_page_token = os.environ.get("FB_PAGE_TOKEN", "")
    if not ids:
        raise RuntimeError("Set FB_PAGE_ID and FB_USER_TOKEN on Render")
    out = []
    for pid in ids:
        token = single_page_token if (single_page_token and len(ids) == 1) else _kv_get(f"page_token:{pid}")
        if not token:
            if not user_token:
                raise RuntimeError("Set FB_USER_TOKEN on Render")
            d = await _get(s, f"{GRAPH}/{pid}", {"fields": "access_token", "access_token": user_token})
            token = d["access_token"]
            _kv_set(f"page_token:{pid}", token)  # derived from a long-lived user token → does not expire
        p = await _get(s, f"{GRAPH}/{pid}", {
            "fields": "name,followers_count,instagram_business_account{id,username,followers_count}",
            "access_token": token})
        ig = p.get("instagram_business_account") or {}
        out.append((pid, p.get("name", pid), token, ig.get("id"), ig.get("username"),
                    p.get("followers_count"), ig.get("followers_count")))
    return out


async def _ig_media(s, token, ig_id, username, since_dt):
    media, url, params = [], f"{GRAPH}/{ig_id}/media", {
        "fields": "id,caption,media_type,media_product_type,timestamp,permalink,like_count,comments_count,thumbnail_url,media_url",
        "limit": 50, "access_token": token}
    while url and len(media) < 150:
        d = await _get(s, url, params)
        batch = d.get("data", [])
        media += batch
        if not batch or _ts(batch[-1]["timestamp"]) < since_dt:
            break
        url, params = d.get("paging", {}).get("next"), {}
    media = [m for m in media if _ts(m["timestamp"]) >= since_dt]

    async def one(m):
        reel = m.get("media_product_type") == "REELS"
        mets = ["reach", "views", "saved", "shares", "total_interactions"] + (["ig_reels_avg_watch_time", "ig_reels_video_view_total_time"] if reel else [])
        ins = {}
        d = await _try(_get(s, f"{GRAPH}/{m['id']}/insights", {"metric": ",".join(mets), "access_token": token}))
        if d:
            ins = {i["name"]: (i.get("values") or [{}])[0].get("value", 0) for i in d.get("data", [])}
        else:
            for met in mets:
                d = await _try(_get(s, f"{GRAPH}/{m['id']}/insights", {"metric": met, "access_token": token}))
                if d and d.get("data"):
                    ins[met] = (d["data"][0].get("values") or [{}])[0].get("value", 0)
        title, cap = _caption(m.get("caption"))
        fmt = "Reel" if reel else {"CAROUSEL_ALBUM": "Carousel", "IMAGE": "Image", "VIDEO": "Video"}.get(m.get("media_type"), "Post")
        avg = ins.get("ig_reels_avg_watch_time")
        return _video(platform="instagram", account="@" + (username or ig_id), title=title, caption=cap, format=fmt,
                      published=m["timestamp"], url=m.get("permalink"), thumb=m.get("thumbnail_url") or m.get("media_url"),
                      views=ins.get("views", 0), likes=m.get("like_count", 0), comments=m.get("comments_count", 0),
                      shares=ins.get("shares"), saves=ins.get("saved"),
                      avg_watch=(avg / 1000) if avg else None, reach=ins.get("reach"))
    return await asyncio.gather(*[one(m) for m in media])


async def _fb_videos(s, token, page_id, page_name, since_dt):
    since = int(since_dt.timestamp())
    vids = (await _try(_get(s, f"{GRAPH}/{page_id}/videos", {
        "fields": "id,title,description,created_time,permalink_url,length,picture,likes.summary(true).limit(0),comments.summary(true).limit(0)",
        "since": since, "limit": 50, "access_token": token}), {"data": []})).get("data", [])
    reels = (await _try(_get(s, f"{GRAPH}/{page_id}/video_reels", {
        "fields": "id,description,created_time,permalink_url,length,picture",
        "since": since, "limit": 50, "access_token": token}), {"data": []})).get("data", [])
    reel_ids = {r["id"] for r in reels}
    items = [(v, v["id"] in reel_ids) for v in vids] + [(r, True) for r in reels if r["id"] not in {v["id"] for v in vids}]
    items = [(v, r) for v, r in items if _ts(v.get("created_time")) and _ts(v["created_time"]) >= since_dt]

    async def one(v, is_reel):
        ins = {}
        mets = ["blue_reels_play_count", "post_video_avg_time_watched", "post_video_social_actions", "post_video_likes_by_reaction_type"] if is_reel \
            else ["total_video_views", "total_video_avg_time_watched", "total_video_stories_by_action_type"]
        for met in mets:
            d = await _try(_get(s, f"{GRAPH}/{v['id']}/video_insights", {"metric": met, "access_token": token}))
            if d and d.get("data"):
                ins[met] = (d["data"][0].get("values") or [{}])[0].get("value")
        actions = ins.get("total_video_stories_by_action_type") or ins.get("post_video_social_actions") or {}
        actions = actions if isinstance(actions, dict) else {}
        reactions = ins.get("post_video_likes_by_reaction_type")
        likes = sum(reactions.values()) if isinstance(reactions, dict) else actions.get("like", (v.get("likes") or {}).get("summary", {}).get("total_count", 0))
        avg_ms = ins.get("post_video_avg_time_watched") or ins.get("total_video_avg_time_watched")
        title, cap = _caption(v.get("title") or v.get("description"))
        if v.get("title") and v.get("description"):
            cap = (v["title"] + "\n" + v["description"])[:600]
        return _video(platform="facebook", account=page_name, title=title, caption=cap, format="Reel" if is_reel else "Video",
                      published=v.get("created_time"), url=v.get("permalink_url") and ("https://www.facebook.com" + v["permalink_url"] if v["permalink_url"].startswith("/") else v["permalink_url"]),
                      thumb=v.get("picture"), views=ins.get("blue_reels_play_count") or ins.get("total_video_views") or 0,
                      likes=likes or 0, comments=actions.get("comment", (v.get("comments") or {}).get("summary", {}).get("total_count", 0)),
                      shares=actions.get("share"), avg_watch=(avg_ms / 1000) if avg_ms else None, duration=v.get("length"))
    return await asyncio.gather(*[one(v, r) for v, r in items])


async def meta_all(days):
    since_dt = datetime.now(timezone.utc) - timedelta(days=days)
    async with aiohttp.ClientSession() as s:
        pages = await _pages(s)
        jobs, accounts, status = [], [], {"facebook": {"connected": True, "followers": 0}, "instagram": {"connected": False, "followers": 0}}
        for pid, name, token, ig_id, ig_user, fb_f, ig_f in pages:
            accounts.append({"platform": "facebook", "name": name})
            status["facebook"]["followers"] += fb_f or 0
            jobs.append(_fb_videos(s, token, pid, name, since_dt))
            if ig_id:
                accounts.append({"platform": "instagram", "name": "@" + (ig_user or ig_id)})
                status["instagram"]["connected"] = True
                status["instagram"]["followers"] += ig_f or 0
                jobs.append(_ig_media(s, token, ig_id, ig_user, since_dt))
        res = await asyncio.gather(*jobs, return_exceptions=True)
    videos = [v for r in res if isinstance(r, list) for v in r]
    errors = [str(r) for r in res if isinstance(r, Exception)]
    return videos, accounts, status, errors


# ── Threads ──────────────────────────────────────────────────────────────────
async def _threads_token(s):
    token = _kv_get("threads_token") or os.environ.get("THREADS_TOKEN", "")
    if not token:
        raise RuntimeError("Set THREADS_TOKEN on Render")
    last = _kv_get("threads_token_refreshed")
    if not last or time.time() - float(last) > 7 * 86400:  # refresh weekly; tokens last 60 days
        d = await _try(_get(s, f"{THREADS}/refresh_access_token", {"grant_type": "th_refresh_token", "access_token": token}))
        if d and d.get("access_token"):
            token = d["access_token"]
            _kv_set("threads_token", token)
        _kv_set("threads_token_refreshed", str(time.time()))
    return token


async def threads_all(days):
    since_dt = datetime.now(timezone.utc) - timedelta(days=days)
    async with aiohttp.ClientSession() as s:
        token = await _threads_token(s)
        me = await _get(s, f"{THREADS}/me", {"fields": "id,username", "access_token": token})
        fol = await _try(_get(s, f"{THREADS}/me/threads_insights", {"metric": "followers_count", "access_token": token}), {})
        followers = ((fol.get("data") or [{}])[0].get("total_value") or {}).get("value")
        posts = (await _get(s, f"{THREADS}/me/threads", {
            "fields": "id,text,media_type,permalink,timestamp,thumbnail_url,media_url,is_quote_post",
            "since": int(since_dt.timestamp()), "limit": 100, "access_token": token})).get("data", [])
        posts = [p for p in posts if p.get("media_type") != "REPOST_FACADE"]

        async def one(p):
            d = await _try(_get(s, f"{THREADS}/{p['id']}/insights", {"metric": "views,likes,replies,reposts,quotes,shares", "access_token": token}), {})
            ins = {i["name"]: (i.get("values") or [{}])[0].get("value", 0) for i in (d or {}).get("data", [])}
            title, cap = _caption(p.get("text"))
            fmt = {"TEXT_POST": "Text", "IMAGE": "Image", "VIDEO": "Video", "CAROUSEL_ALBUM": "Carousel"}.get(p.get("media_type"), "Post")
            return _video(platform="threads", account="@" + me.get("username", ""), title=title, caption=cap, format=fmt,
                          published=p.get("timestamp"), url=p.get("permalink"), thumb=p.get("thumbnail_url") or (p.get("media_url") if fmt == "Image" else None),
                          views=ins.get("views", 0), likes=ins.get("likes", 0), comments=ins.get("replies", 0),
                          shares=(ins.get("reposts", 0) or 0) + (ins.get("quotes", 0) or 0) + (ins.get("shares", 0) or 0))
        videos = await asyncio.gather(*[one(p) for p in posts])
    return list(videos), [{"platform": "threads", "name": "@" + me.get("username", "")}], {"connected": True, "followers": followers}


# ── YouTube (public stats via API key) ───────────────────────────────────────
def _iso_dur(d):
    m = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d or "")
    if not m:
        return None
    dd, h, mi, se = (int(x or 0) for x in m.groups())
    return dd * 86400 + h * 3600 + mi * 60 + se


async def youtube_all(days):
    key, channels = os.environ.get("YT_API_KEY", ""), _env_list("YT_CHANNEL_IDS")
    if not key or not channels:
        raise RuntimeError("Set YT_API_KEY and YT_CHANNEL_IDS on Render")
    since_dt = datetime.now(timezone.utc) - timedelta(days=days)
    videos, accounts, subs = [], [], 0
    async with aiohttp.ClientSession() as s:
        ch = await _get(s, f"{YT}/channels", {"part": "snippet,contentDetails,statistics", "id": ",".join(channels), "key": key})
        for c in ch.get("items", []):
            name = c["snippet"]["title"]
            accounts.append({"platform": "youtube", "name": name})
            subs += int(c["statistics"].get("subscriberCount", 0) or 0)
            uploads = c["contentDetails"]["relatedPlaylists"]["uploads"]
            pl = await _get(s, f"{YT}/playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": 50, "key": key})
            ids = [i["contentDetails"]["videoId"] for i in pl.get("items", []) if _ts(i["contentDetails"].get("videoPublishedAt")) and _ts(i["contentDetails"]["videoPublishedAt"]) >= since_dt]
            if not ids:
                continue
            vs = await _get(s, f"{YT}/videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids), "key": key})
            for v in vs.get("items", []):
                dur = _iso_dur(v["contentDetails"].get("duration"))
                short = dur is not None and dur <= 180
                st = v.get("statistics", {})
                sn = v["snippet"]
                videos.append(_video(
                    platform="youtube", account=name, title=sn.get("title", "")[:120], caption=(sn.get("title", "") + "\n" + sn.get("description", ""))[:600],
                    format="Short" if short else "Video", published=sn.get("publishedAt"),
                    url=f"https://www.youtube.com/{'shorts/' if short else 'watch?v='}{v['id']}",
                    thumb=(sn.get("thumbnails", {}).get("medium") or {}).get("url"),
                    views=int(st.get("viewCount", 0)), likes=int(st.get("likeCount", 0)), comments=int(st.get("commentCount", 0)),
                    duration=dur))
    return videos, accounts, {"connected": True, "followers": subs}


# ── route ────────────────────────────────────────────────────────────────────
@router.get("/videos")
async def social_videos(days: int = 30, refresh: bool = False):
    days = max(1, min(int(days), 365))
    key = f"videos:{days}"
    hit = _CACHE.get(key)
    if hit and not refresh and time.time() - hit[0] < _CACHE_TTL:
        return hit[1]

    meta, th, yt = await asyncio.gather(meta_all(days), threads_all(days), youtube_all(days), return_exceptions=True)
    videos, accounts = [], []
    platforms = {}
    if isinstance(meta, Exception):
        platforms["facebook"] = platforms["instagram"] = {"connected": False, "error": str(meta)}
    else:
        v, a, st, errs = meta
        videos += v; accounts += a; platforms.update(st)
        if errs:
            platforms["facebook"]["warnings"] = errs[:3]
    for name, res in (("threads", th), ("youtube", yt)):
        if isinstance(res, Exception):
            platforms[name] = {"connected": False, "error": str(res)}
        else:
            videos += res[0]; accounts += res[1]; platforms[name] = res[2]

    out = {"generated_at": datetime.now(timezone.utc).isoformat(), "days": days,
           "platforms": platforms, "accounts": accounts,
           "videos": sorted(videos, key=lambda x: x["published"] or "", reverse=True)}
    _CACHE[key] = (time.time(), out)
    return out
