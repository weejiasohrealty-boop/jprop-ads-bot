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

import hashlib
import aiohttp
from fastapi import APIRouter

GRAPH = f"https://graph.facebook.com/{os.environ.get('GRAPH_VERSION', 'v24.0')}"
THREADS = "https://graph.threads.net/v1.0"
YT = "https://www.googleapis.com/youtube/v3"

router = APIRouter(prefix="/api/social")
_CACHE: dict = {}
_CACHE_TTL = 15 * 60


def _h(s):
    return hashlib.sha256((s or "").encode()).hexdigest()[:10]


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
        cache_key = f"page_token:{pid}:{_h(user_token)}"
        token = single_page_token if (single_page_token and len(ids) == 1) else _kv_get(cache_key)
        if not token:
            if not user_token:
                raise RuntimeError("Set FB_USER_TOKEN on Render")
            d = await _get(s, f"{GRAPH}/{pid}", {"fields": "access_token", "access_token": user_token})
            token = d["access_token"]
            _kv_set(cache_key, token)  # derived from a long-lived user token → does not expire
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
        return _video(id=m["id"], platform="instagram", account="@" + (username or ig_id), title=title, caption=cap, format=fmt,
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
        return _video(id=v["id"], platform="facebook", account=page_name, title=title, caption=cap, format="Reel" if is_reel else "Video",
                      published=v.get("created_time"), url=v.get("permalink_url") and ("https://www.facebook.com" + v["permalink_url"] if v["permalink_url"].startswith("/") else v["permalink_url"]),
                      thumb=v.get("picture"), views=ins.get("blue_reels_play_count") or ins.get("total_video_views") or 0,
                      likes=likes or 0, comments=actions.get("comment", (v.get("comments") or {}).get("summary", {}).get("total_count", 0)),
                      shares=actions.get("share"), avg_watch=(avg_ms / 1000) if avg_ms else None, duration=v.get("length"))
    return await asyncio.gather(*[one(v, r) for v, r in items])



# ── Instagram account-level insights (audience section) ─────────────────────
def _chunks(days):
    """IG account insights accept at most 30 days per call → split the range."""
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=days)
    out, cur = [], start
    while cur < end:
        nxt = min(cur + timedelta(days=30), end)
        out.append((int(cur.timestamp()), int(nxt.timestamp())))
        cur = nxt
    return out


async def _ig_total(s, token, ig_id, metric, since, until, breakdown=None):
    params = {"metric": metric, "period": "day", "metric_type": "total_value", "since": since, "until": until, "access_token": token}
    if breakdown:
        params["breakdown"] = breakdown
    d = await _get(s, f"{GRAPH}/{ig_id}/insights", params)
    return ((d.get("data") or [{}])[0]).get("total_value") or {}


def _ptype(t):
    return {"REEL": "REELS"}.get(t, t)


def _breakdown_rows(tv):
    for b in tv.get("breakdowns") or []:
        for r in b.get("results") or []:
            yield r.get("dimension_values") or [], r.get("value", 0) or 0


async def ig_insights(s, token, ig_id, days):
    chunks = _chunks(days)
    out = {"days": days, "views_total": 0, "views_by_type": {}, "follows": 0, "unfollows": 0,
           "accounts_engaged": 0, "total_interactions": 0, "daily": []}

    async def views_chunk(since, until):
        # one call split two ways (content type × follower/non-follower); fall back to two calls
        tv = await _try(_ig_total(s, token, ig_id, "views", since, until, "media_product_type,follow_type"))
        if tv and tv.get("breakdowns"):
            for dims, v in _breakdown_rows(tv):
                if len(dims) == 2 and dims[1] in ("FOLLOWER", "NON_FOLLOWER"):  # UNKNOWN is tiny; it stays in views_total
                    t = out["views_by_type"].setdefault(_ptype(dims[0]), {"follower": 0, "non_follower": 0})
                    t["follower" if dims[1] == "FOLLOWER" else "non_follower"] += v
            return
        tv_type = await _try(_ig_total(s, token, ig_id, "views", since, until, "media_product_type"), {})
        tv_fol = await _try(_ig_total(s, token, ig_id, "views", since, until, "follow_type"), {})
        fol = dict((d[0], v) for d, v in _breakdown_rows(tv_fol or {}) if d)
        tot = sum(fol.values()) or 1
        share = fol.get("FOLLOWER", 0) / tot  # no per-type split available → apply the overall ratio
        for dims, v in _breakdown_rows(tv_type or {}):
            if dims:
                t = out["views_by_type"].setdefault(_ptype(dims[0]), {"follower": 0, "non_follower": 0, "estimated": True})
                t["follower"] += round(v * share); t["non_follower"] += v - round(v * share)

    async def totals_chunk(since, until):
        tv = await _try(_ig_total(s, token, ig_id, "views", since, until), {})
        out["views_total"] += (tv or {}).get("value", 0) or 0
        for m in ("accounts_engaged", "total_interactions"):
            tv = await _try(_ig_total(s, token, ig_id, m, since, until), {})
            out[m] += (tv or {}).get("value", 0) or 0
        tv = await _try(_ig_total(s, token, ig_id, "follows_and_unfollows", since, until, "follow_type"), {})
        for dims, v in _breakdown_rows(tv or {}):
            if dims and dims[0] == "FOLLOWER":
                out["follows"] += v
            elif dims and dims[0] == "NON_FOLLOWER":
                out["unfollows"] += v

    await asyncio.gather(*[views_chunk(a, b) for a, b in chunks], *[totals_chunk(a, b) for a, b in chunks])

    # daily series: last 30 days max (Meta only keeps daily follower counts for 30 days)
    n = min(days, 30)
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    start = end - timedelta(days=n)
    fc = await _try(_get(s, f"{GRAPH}/{ig_id}/insights", {"metric": "follower_count", "period": "day",
                    "since": int(start.timestamp()), "until": int(end.timestamp()), "access_token": token}), {})
    # each value's end_time is the start of the NEXT day → shift back one day
    new_f = {(_ts(v["end_time"]) - timedelta(days=1)).strftime("%Y-%m-%d"): v.get("value", 0)
             for v in ((fc or {}).get("data") or [{}])[0].get("values", [])}

    for i in range(n):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        out["daily"].append({"date": d, "new_followers": new_f.get(d, 0)})
    return out


async def meta_all(days):
    since_dt = datetime.now(timezone.utc) - timedelta(days=days)
    async with aiohttp.ClientSession() as s:
        pages = await _pages(s)
        jobs, accounts, status = [], [], {"facebook": {"connected": True, "followers": 0}, "instagram": {"connected": False, "followers": 0}}
        ins_jobs = {}
        for pid, name, token, ig_id, ig_user, fb_f, ig_f in pages:
            accounts.append({"platform": "facebook", "name": name, "followers": fb_f or 0})
            status["facebook"]["followers"] += fb_f or 0
            jobs.append(_fb_videos(s, token, pid, name, since_dt))
            if ig_id:
                accounts.append({"platform": "instagram", "name": "@" + (ig_user or ig_id), "followers": ig_f or 0})
                status["instagram"]["connected"] = True
                status["instagram"]["followers"] += ig_f or 0
                jobs.append(_ig_media(s, token, ig_id, ig_user, since_dt))
                ins_jobs["@" + (ig_user or ig_id)] = ig_insights(s, token, ig_id, days)
        res = await asyncio.gather(*jobs, return_exceptions=True)
        ins_res = await asyncio.gather(*ins_jobs.values(), return_exceptions=True)
        status["ig_insights"] = {k: v for k, v in zip(ins_jobs.keys(), ins_res) if not isinstance(v, Exception)}
    videos = [v for r in res if isinstance(r, list) for v in r]
    errors = [str(r) for r in res if isinstance(r, Exception)]
    return videos, accounts, status, errors


# ── Threads ──────────────────────────────────────────────────────────────────
async def _threads_token(s):
    env_token = os.environ.get("THREADS_TOKEN", "")
    if env_token and _kv_get("threads_token_src") != _h(env_token):
        _kv_set("threads_token", env_token)
        _kv_set("threads_token_src", _h(env_token))
        _kv_set("threads_token_refreshed", str(time.time()))
    token = _kv_get("threads_token") or env_token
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
            return _video(id=p["id"], platform="threads", account="@" + me.get("username", ""), title=title, caption=cap, format=fmt,
                          published=p.get("timestamp"), url=p.get("permalink"), thumb=p.get("thumbnail_url") or (p.get("media_url") if fmt == "Image" else None),
                          views=ins.get("views", 0), likes=ins.get("likes", 0), comments=ins.get("replies", 0),
                          shares=(ins.get("reposts", 0) or 0) + (ins.get("quotes", 0) or 0) + (ins.get("shares", 0) or 0))
        videos = await asyncio.gather(*[one(p) for p in posts])
    return list(videos), [{"platform": "threads", "name": "@" + me.get("username", ""), "followers": followers}], {"connected": True, "followers": followers}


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
            n_subs = int(c["statistics"].get("subscriberCount", 0) or 0)
            accounts.append({"platform": "youtube", "name": name, "followers": n_subs})
            subs += n_subs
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
                    id=v["id"], platform="youtube", account=name, title=sn.get("title", "")[:120], caption=(sn.get("title", "") + "\n" + sn.get("description", ""))[:600],
                    format="Short" if short else "Video", published=sn.get("publishedAt"),
                    url=f"https://www.youtube.com/{'shorts/' if short else 'watch?v='}{v['id']}",
                    thumb=(sn.get("thumbnails", {}).get("medium") or {}).get("url"),
                    views=int(st.get("viewCount", 0)), likes=int(st.get("likeCount", 0)), comments=int(st.get("commentCount", 0)),
                    duration=dur))
    return videos, accounts, {"connected": True, "followers": subs}


def _stories_from_db(days):
    try:
        from db import _conn
        c = _conn(); cur = c.cursor()
        cur.execute("SELECT to_regclass('social_stories')")
        if not cur.fetchone()[0]:
            cur.close(); c.close(); return []
        cur.execute("""SELECT account, media_id, media_type, ts, permalink, thumb, views, reach, replies, shares, profile_visits, follows, updated_at
                       FROM social_stories WHERE ts >= NOW() - (%s || ' days')::interval ORDER BY ts DESC""", (str(days),))
        now = datetime.now(timezone.utc)
        rows = [{"account": r[0], "id": r[1], "media_type": r[2], "timestamp": r[3].isoformat(), "permalink": r[4], "thumb": r[5],
                 "views": r[6], "reach": r[7], "replies": r[8], "shares": r[9], "profile_visits": r[10], "follows": r[11],
                 "live": (now - r[3]).total_seconds() < 86400} for r in cur.fetchall()]
        cur.close(); c.close()
        return rows
    except Exception:
        return []


def _series_map():
    """media id -> series tag, for posts published through the uploader"""
    try:
        from db import _conn
        c = _conn(); cur = c.cursor()
        cur.execute("SELECT to_regclass('social_posts')")
        if not cur.fetchone()[0]:
            cur.close(); c.close(); return {}
        cur.execute("SELECT series, results FROM social_posts WHERE series <> '' AND results IS NOT NULL")
        out = {}
        for series, results in cur.fetchall():
            for r in (results or {}).values():
                if isinstance(r, dict) and r.get("id"):
                    out[str(r["id"])] = series
        cur.close(); c.close()
        return out
    except Exception:
        return {}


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
        ig_ins = st.pop("ig_insights", {})
        videos += v; accounts += a; platforms.update(st)
        if errs:
            platforms["facebook"]["warnings"] = errs[:3]
    for name, res in (("threads", th), ("youtube", yt)):
        if isinstance(res, Exception):
            platforms[name] = {"connected": False, "error": str(res)}
        else:
            videos += res[0]; accounts += res[1]; platforms[name] = res[2]

    tags = _series_map()
    for v in videos:
        v["series"] = tags.get(str(v.get("id")), "")
    out = {"generated_at": datetime.now(timezone.utc).isoformat(), "days": days,
           "ig_stories": _stories_from_db(days),
           "ig_insights": ig_ins if not isinstance(meta, Exception) else {},
           "platforms": platforms, "accounts": accounts,
           "videos": sorted(videos, key=lambda x: x["published"] or "", reverse=True)}
    _CACHE[key] = (time.time(), out)
    return out
