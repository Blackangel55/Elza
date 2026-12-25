import asyncio, hashlib, hmac, json, logging, re, time
from collections import OrderedDict, defaultdict, deque
from os import environ
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl

from aiohttp import web
from pyrogram.errors import PeerIdInvalid, UserIsBlocked, InputUserDeactivated

from info import ADMINS, BOT_TOKEN, FQDN, MULTIPLE_DB, DELETE_TIME, LOG_CHANNEL
from Script import script
from utils import temp, get_size, get_time
from Lucia.Bot import SilentX
from database.ia_filterdb import Media, Media2, get_file_details, SPECIAL_CHARS_PATTERN, loose_patterns
from database.users_chats_db import db
from file_sender import send_file, needs_join, _schedule, _delete_later

logger = logging.getLogger(__name__)
routes = web.RouteTableDef()

# Telegram only opens Mini Apps over HTTPS, so never derive this from an http:// URL.
WEBAPP_URL = environ.get("WEBAPP_URL") or f"https://{FQDN}".rstrip("/") + "/webapp"
APOSTROPHES = "'\u2018\u2019\u02bc`\u00b4"
MAX_AGE = int(environ.get("WEBAPP_AUTH_MAX_AGE", "86400"))
HTML = Path(__file__).with_name("index.html")
SDK = Path(__file__).with_name("telegram-web-app.js")
PAGE_SIZE = 30                 # results per search request; keeps memory flat
BULK_LIMIT = 10                # files per request; the page sends larger selections in batches

_tokens = OrderedDict()        # opaque id -> (user_id, file_id)
_hits = defaultdict(deque)     # (user_id, action) -> timestamps
_busy = set()
_recent = {}                   # (user_id, file_id) -> last delivery time
_usage = {}                    # user_id -> {"name": str, "events": [(ts, field, amount)]}
_USAGE_WINDOW = 24 * 60 * 60   # admin stats cover the last 24 hours; older data is dropped


def _prune_usage(now):
    cutoff = now - _USAGE_WINDOW
    for uid in list(_usage):
        events = [e for e in _usage[uid]["events"] if e[0] >= cutoff]
        if events:
            _usage[uid]["events"] = events
        else:
            del _usage[uid]


def record_usage(user, field, amount=1):
    """Count web app activity in memory for the admin stats view. Nothing is
    stored in MongoDB; entries older than 24 hours are cleared automatically,
    and a restart/redeploy wipes the cache. Best effort: a stats failure must
    never break the request that triggered it."""
    try:
        now = time.time()
        entry = _usage.setdefault(user["id"], {"name": "", "events": []})
        entry["name"] = user.get("first_name", "") or entry["name"]
        cutoff = now - _USAGE_WINDOW
        entry["events"] = [e for e in entry["events"] if e[0] >= cutoff]
        entry["events"].append((now, field, amount))
        if len(_usage) > 5000:  # keep memory bounded even if stats are never viewed
            _prune_usage(now)
    except Exception:
        logger.exception("Recording web app usage failed")


def validate_init_data(init_data):
    """Return the Telegram user dict if initData is genuine and fresh, else None."""
    try:
        data = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=True))
        received = data.pop("hash")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), received.encode()):
            return None
        if not -60 <= time.time() - int(data["auth_date"]) <= MAX_AGE:
            return None
        user = json.loads(data["user"])
        user["id"] = int(user["id"])
        return user
    except (KeyError, ValueError, TypeError):
        return None


def fail(code, status, **extra):
    return web.json_response({"ok": False, "error": code, **extra}, status=status)


def authenticate(request, action, limit):
    scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
    user = validate_init_data(init_data) if scheme == "tma" else None
    if not user:
        return None, fail("auth", 401)
    if user["id"] in temp.BANNED_USERS:
        return None, fail("banned", 403)
    now, hits = time.monotonic(), _hits[(user["id"], action)]
    while hits and now - hits[0] > 60:
        hits.popleft()
    if len(hits) >= limit:
        return None, fail("rate", 429)
    hits.append(now)
    return user, None


def make_token(user_id, file_id):
    token = hmac.new(BOT_TOKEN.encode(), f"{user_id}:{file_id}".encode(), hashlib.sha256).hexdigest()[:32]
    _tokens[token] = (user_id, file_id)
    _tokens.move_to_end(token)
    while len(_tokens) > 50000:
        _tokens.popitem(last=False)
    return token


@routes.get("/webapp")
@routes.get("/webapp/")
async def page(request):
    return web.FileResponse(HTML, headers={"Cache-Control": "no-cache"})


@routes.get("/webapp/telegram-web-app.js")
async def sdk(request):
    return web.FileResponse(SDK, headers={"Cache-Control": "public, max-age=3600"})


@routes.post("/api/auth")
async def auth(request):
    user, error = authenticate(request, "auth", 20)
    if error:
        return error
    record_usage(user, "opens")
    keys = ("id", "first_name", "last_name", "username", "photo_url")
    return web.json_response({"ok": True, "admin": user["id"] in ADMINS,
                              "user": {k: user.get(k) for k in keys}})


@routes.get("/api/admin/stats")
async def admin_stats(request):
    user, error = authenticate(request, "admin", 30)
    if error:
        return error
    if user["id"] not in ADMINS:
        return fail("forbidden", 403)
    now = time.time()
    _prune_usage(now)  # drop anything older than 24 hours before counting
    # Start of today in IST (UTC+5:30, no DST) as epoch seconds.
    day_start = (int(now) + 19800) // 86400 * 86400 - 19800
    totals = {"opens": 0, "searches": 0, "files": 0}
    active_today = 0
    per_user = []
    for uid, entry in _usage.items():
        counts = {"opens": 0, "searches": 0, "files": 0}
        for ts, field, amount in entry["events"]:
            counts[field] += amount
            totals[field] += amount
        if entry["events"] and entry["events"][-1][0] >= day_start:
            active_today += 1
        per_user.append((entry["name"] or uid, counts))
    per_user.sort(key=lambda item: item[1]["files"], reverse=True)
    return web.json_response({"ok": True, "stats": {
        "users": len(_usage),
        "active_today": active_today,
        **totals,
        "top_users": [{"name": name, "files": c["files"], "searches": c["searches"]}
                      for name, c in per_user[:5]],
    }})


def search_patterns(query):
    patterns = []
    for word in query.split()[:8]:
        for mark in APOSTROPHES:
            word = word.replace(mark, " ")
        parts = SPECIAL_CHARS_PATTERN.sub(" ", word).split()
        if parts:
            # "Don't" must match "Don t" (how it is saved) and "Dont".
            patterns.append(r"[\W_]*".join(map(re.escape, parts)))
    return patterns


FILTERS = {
    "lang": {
        "english": r"(?<![a-z])(english|eng)(?![a-z])",
        "hindi": r"(?<![a-z])(hindi|hin)(?![a-z])",
        "malayalam": r"(?<![a-z])(malayalam|mal)(?![a-z])",
        "tamil": r"(?<![a-z])(tamil|tam)(?![a-z])",
        "telugu": r"(?<![a-z])(telugu|tel)(?![a-z])",
        "kannada": r"(?<![a-z])kannada(?![a-z])",
        "dual": r"(?<![a-z])dual(?![a-z])",
        "multi": r"(?<![a-z])multi(?![a-z])",
    },
    "quality": {
        "360p": r"(?<![0-9])360p",
        "480p": r"(?<![0-9])480p",
        "720p": r"(?<![0-9])720p",
        "1080p": r"(?<![0-9])1080p",
        "2k": r"(?<![0-9])(1440p|2k)(?![a-z0-9])",
        "4k": r"(?<![a-z0-9])(2160p|4k|uhd)(?![a-z0-9])",
    },
    "season": {
        str(n): rf"(?<![a-z0-9])(s0?{n}(?![0-9])|season[\W_]*0?{n}(?![0-9]))"
        for n in range(1, 11)
    },
}


@routes.get("/api/search")
async def search(request):
    user, error = authenticate(request, "search", 40)
    if error:
        return error
    query = request.query.get("q", "").strip()[:64]
    if len(query) < 2:
        return web.json_response({"ok": True, "results": []})

    conditions = [{"file_name": re.compile(p, re.IGNORECASE)} for p in search_patterns(query)]
    if not conditions:
        return web.json_response({"ok": True, "results": []})
    typed = list(conditions)
    for group, options in FILTERS.items():
        chosen = [options[key] for key in request.query.get(group, "").split(",")
                  if key in options]
        if chosen:
            conditions.append({"file_name": re.compile("|".join(chosen), re.IGNORECASE)})
    record_usage(user, "searches")
    try:
        models = [Media, Media2] if MULTIPLE_DB else [Media]
        # Pass 1: words as typed. Pass 2: the same words split differently, minus pass 1.
        passes = [(model, {"$and": conditions}) for model in models]
        loose = loose_patterns(query)
        if loose:
            extra = [{"file_name": re.compile(p, re.IGNORECASE)} for p in loose]
            extra += conditions[len(typed):]  # keep the language/quality/season filters
            other = {"$and": extra, "$nor": [{"$and": conditions}]}
            passes += [(model, other) for model in models]
        # offset is "n" per pass, e.g. "30,0,0,0"
        offsets = [max(int(x), 0) for x in request.query.get("offset", "").split(",") if x]
        offsets += [0] * (len(passes) - len(offsets))
        files, more = [], False
        for n, (model, where) in enumerate(passes):
            room = PAGE_SIZE - len(files)
            cursor = model.find(where).sort("$natural", -1).skip(offsets[n]).limit(room + 1)
            batch = await cursor.to_list(length=room + 1)  # one extra shows if there is more
            files += batch[:room]
            offsets[n] += len(batch[:room])
            more = more or len(batch) > room
    except ValueError:
        return fail("invalid", 400)
    except Exception:
        logger.exception("Web app search failed")
        return fail("server", 500)
    results = [{"id": make_token(user["id"], f.file_id), "name": f.file_name,
                "size": get_size(f.file_size)} for f in files]
    return web.json_response({"ok": True, "results": results,
                              "next": ",".join(map(str, offsets[:len(passes)])) if more else ""})


@routes.post("/api/get-file")
async def get_file(request):
    user, error = authenticate(request, "get", 10)
    if error:
        return error
    uid = user["id"]
    try:
        owner, file_id = _tokens[(await request.json())["id"]]
    except (KeyError, TypeError, ValueError):
        return fail("expired", 404)
    if owner != uid:
        return fail("expired", 404)

    key = (uid, file_id)
    if key in _busy:
        return fail("busy", 409)
    if time.monotonic() - _recent.get(key, -100) < 10:
        return web.json_response({"ok": True})
    _busy.add(key)
    bot_link = f"https://t.me/{temp.U_NAME}?start=webapp"
    try:
        if await needs_join(SilentX, SimpleNamespace(from_user=SimpleNamespace(id=uid)), uid):
            return fail("join", 403, link=bot_link)
        details = await get_file_details(file_id)
        if not details:
            return fail("missing", 404)
        message = await send_file(SilentX, uid, uid, details[0])
        if not message:
            return fail("send", 502)
    except (PeerIdInvalid, UserIsBlocked, InputUserDeactivated):
        return fail("start", 403, link=bot_link)
    except Exception:
        logger.exception("Web app delivery to %s failed", uid)
        return fail("send", 502)
    else:
        _recent[key] = time.monotonic()
        record_usage(user, "files")
        _schedule(after_send(user, message))
        return web.json_response({"ok": True})
    finally:
        _busy.discard(key)


async def find_files(file_ids):
    """Fetch many files with one query per database, keyed by file_id."""
    models = [Media2, Media] if MULTIPLE_DB else [Media]  # primary wins, as in get_file_details
    batches = await asyncio.gather(*(
        m.find({"file_id": {"$in": file_ids}}).to_list(length=None) for m in models))
    return {f.file_id: f for batch in batches for f in batch}


@routes.post("/api/send-selected")
async def send_selected(request):
    user, error = authenticate(request, "bulk", 30)
    if error:
        return error
    uid = user["id"]
    try:
        ids = (await request.json())["ids"]
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return fail("invalid", 400)
    except (KeyError, TypeError, ValueError):
        return fail("invalid", 400)
    ids = list(dict.fromkeys(ids))  # drop duplicates, keep order
    if not 1 <= len(ids) <= BULK_LIMIT:
        return fail("invalid", 400)

    lock = (uid, "bulk")
    if lock in _busy:
        return fail("busy", 409)
    _busy.add(lock)
    bot_link = f"https://t.me/{temp.U_NAME}?start=webapp"
    sent, failed, expired, messages = [], [], [], []
    try:
        if await needs_join(SilentX, SimpleNamespace(from_user=SimpleNamespace(id=uid)), uid):
            return fail("join", 403, link=bot_link)
        # Only ids issued to this user by /api/search resolve to a file.
        wanted = {}
        for i in ids:
            owner, file_id = _tokens.get(i, (None, None))
            if owner == uid:
                wanted[i] = file_id
            else:
                expired.append(i)
        found = await find_files(list(wanted.values())) if wanted else {}

        for i, file_id in wanted.items():
            key = (uid, file_id)
            if file_id not in found or key in _busy:
                failed.append(i)
                continue
            if time.monotonic() - _recent.get(key, -100) < 10:
                sent.append(i)  # delivered moments ago; don't send it twice
                continue
            _busy.add(key)
            try:
                message = await send_file(SilentX, uid, uid, found[file_id])
                if message:
                    messages.append(message)
                    sent.append(i)
                    _recent[key] = time.monotonic()
                else:
                    failed.append(i)
            except (PeerIdInvalid, UserIsBlocked, InputUserDeactivated):
                if not sent:
                    return fail("start", 403, link=bot_link)
                failed.extend(x for x in wanted if x not in sent and x not in failed)
                break
            except Exception:
                logger.exception("Bulk delivery of one file to %s failed", uid)
                failed.append(i)
            finally:
                _busy.discard(key)
            await asyncio.sleep(1)  
        return web.json_response({"ok": True, "sent": sent, "failed": failed, "expired": expired})
    except Exception:
        logger.exception("Bulk delivery to %s failed", uid)
        return fail("server", 500)
    finally:
        _busy.discard(lock)
        if messages:
            record_usage(user, "files", len(messages))
            _schedule(after_send(user, *messages))


async def after_send(user, *messages):
    """Same bookkeeping and auto-delete as the bot's button delivery."""
    uid, name = user["id"], user.get("first_name", "User")
    try:
        if not await db.is_user_exist(uid):
            await db.add_user(uid, name)
            await SilentX.send_message(LOG_CHANNEL, script.LOG_TEXT_P.format(uid, name.replace("<", "")))
    except Exception as e:
        logger.error("Saving user failed: %s", e)
    try:
        one = len(messages) == 1
        notice = await messages[-1].reply_text(
            f"<b>♻️ {'This file' if one else 'These files'} will auto delete after {get_time(DELETE_TIME)}.\n\nPlease forward {'it' if one else 'them'} somewhere else.</b>",
            quote=True)
        await _delete_later(list(messages), notice,
                            f"<b>Your {'file has' if one else 'files have'} been deleted.</b>")
    except Exception as e:
        logger.error("Auto delete setup failed: %s", e)