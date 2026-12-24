#!/usr/bin/python3 -I
"""Pathways posting helper.

Publishes ONLY queue items that Mohamed approved, at their scheduled time, to Instagram and/or Facebook.
Runs in the cloud every 10 minutes (GitHub Actions, .github/workflows/poster.yml).
Keys come from GitHub encrypted secrets (environment variables); on a Mac it falls back to the Keychain.
Safe to run by hand:
  poster.py            normal run
  poster.py --dry-run  do everything except the final publish calls
Queue:   ~/Projects/pathways-social/queue/<id>.json
Done:    ~/Projects/pathways-social/posted/<id>.json
Log:     ~/Projects/pathways-social/logs/poster.log

Queue item format:
{
  "id": "2026-12-01-intro",
  "publish_at": "2026-12-01 15:00",            # Cairo time
  "approved": true, "approved_at": "...",      # set only after Mohamed's approval
  "platforms": ["instagram", "facebook"],
  "caption": "...",
  "images": ["https://raw.githubusercontent.com/pathwaysegypt/pathways-media/main/..."],
  "video": "https://...mp4", "cover": "https://...jpg",   # Reels: these two instead of "images"
  "status": {}                                 # filled in by this script, per platform
}
"""
import json, os, subprocess, sys, time, fcntl, urllib.request, urllib.parse, urllib.error
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BASE = os.environ.get("PATHWAYS_BASE") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QUEUE, POSTED, LOGS = (os.path.join(BASE, d) for d in ("queue", "posted", "logs"))
CAIRO = ZoneInfo("Africa/Cairo")
GRAPH = "https://graph.facebook.com/v27.0"
LATE_LIMIT = timedelta(hours=12)
DRY = "--dry-run" in sys.argv


def log(msg):
    os.makedirs(LOGS, exist_ok=True)
    with open(os.path.join(LOGS, "poster.log"), "a") as f:
        f.write(f"{datetime.now(CAIRO):%Y-%m-%d %H:%M:%S} {'[DRY] ' if DRY else ''}{msg}\n")


ENV_KEYS = {"meta_page_token": "META_PAGE_TOKEN", "meta_ig_id": "META_IG_ID", "meta_page_id": "META_PAGE_ID",
            "telegram_bot_token": "TELEGRAM_BOT_TOKEN", "telegram_chat_id": "TELEGRAM_CHAT_ID", "inbox_key": "INBOX_KEY"}


def kc(name):
    v = os.environ.get(ENV_KEYS.get(name, ""), "")
    if v:
        return v.strip()
    return subprocess.check_output(
        ["/usr/bin/security", "find-generic-password", "-s", "pathways-social", "-a", name, "-w"]).decode().strip()


def http(url, data=None, tries=None):
    """POSTs (data given) are tried once: the caller checks for duplicates before trying again.
    GETs are safe to repeat, so they get 3 tries."""
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    tries = tries or (1 if data is not None else 3)
    for n in range(tries):
        try:
            with urllib.request.urlopen(url, body, timeout=90) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return json.load(e)
            except Exception:
                return {"error": {"message": f"HTTP {e.code}"}}
        except Exception:
            if n == tries - 1:
                raise
            time.sleep(4 * (n + 1))


def online():
    """True only when both Meta and Telegram answer quickly (skips the Mac's brief sleep wake-ups)."""
    for u in ("https://graph.facebook.com/", "https://api.telegram.org/"):
        try:
            urllib.request.urlopen(u, timeout=8)
        except urllib.error.HTTPError:
            pass  # any HTTP answer means the network works
        except Exception:
            return False
    return True


def telegram(text):
    """Send to Mohamed. If it fails, keep it in the outbox and resend on the next run."""
    try:
        tok, chat = kc("telegram_bot_token"), kc("telegram_chat_id")
        r = http(f"https://api.telegram.org/bot{tok}/sendMessage", {"chat_id": chat, "text": text})
        if not r.get("ok"):
            raise RuntimeError(r.get("description", "not ok"))
        return True
    except Exception as e:
        log(f"telegram failed, kept in outbox: {e}")
        os.makedirs(os.path.join(BASE, "state"), exist_ok=True)
        with open(os.path.join(BASE, "state", "outbox.jsonl"), "a") as f:  # status messages only, nothing private
            f.write(json.dumps({"text": text}, ensure_ascii=False) + "\n")
        return False


def flush_outbox():
    path = os.path.join(BASE, "state", "outbox.jsonl")
    if not os.path.exists(path):
        return
    with open(path) as f:
        msgs = [json.loads(l)["text"] for l in f if l.strip()]
    os.remove(path)
    for m in msgs:
        telegram(m)  # failures go straight back into the outbox


def must(r, what):
    if not isinstance(r, dict) or "error" in r or not (r.get("id") or r.get("success")):
        raise RuntimeError(f"{what}: {r.get('error', r) if isinstance(r, dict) else r}")
    return r


def wait_ready(cid, tok, tries=30):
    for _ in range(tries):
        s = http(f"{GRAPH}/{cid}?" + urllib.parse.urlencode({"fields": "status_code", "access_token": tok}))
        code = s.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Instagram media {code}")
        time.sleep(5)
    raise RuntimeError("Instagram media not ready in time")


def _key(text):
    return " ".join((text or "").split())[:120]


def already_on_instagram(item, tok, ig):
    r = http(f"{GRAPH}/{ig}/media?" + urllib.parse.urlencode({"fields": "id,caption,timestamp", "limit": 15, "access_token": tok}))
    for m in r.get("data", []):
        if _key(m.get("caption")) == _key(item["caption"]):
            return m["id"]
    return None


def already_on_facebook(item, tok, page):
    r = http(f"{GRAPH}/{page}/posts?" + urllib.parse.urlencode({"fields": "id,message", "limit": 15, "access_token": tok}))
    for m in r.get("data", []):
        if _key(m.get("message")) == _key(item["caption"]):
            return m["id"]
    if item.get("video"):  # a new video can take a while to show up among the posts
        r = http(f"{GRAPH}/{page}/videos?" + urllib.parse.urlencode({"fields": "id,description", "limit": 15, "access_token": tok}))
        for m in r.get("data", []):
            if _key(m.get("description")) == _key(item["caption"]):
                return m["id"]
    return None


def post_instagram(item, tok, ig, save):
    """Resumable: every finished step is saved in item['status']['instagram'], so a post can be
    completed across several short runs. Containers older than 20 h are rebuilt (Instagram expires them)."""
    st = item["status"].setdefault("instagram", {})
    found = already_on_instagram(item, tok, ig)
    if found:
        return found
    imgs, cap = item.get("images") or [], item["caption"]
    born = st.get("containers_at")
    if born and datetime.now(CAIRO) - datetime.fromisoformat(born) > timedelta(hours=20):
        st.pop("kids", None); st.pop("container", None); st.pop("containers_at", None)
    if not st.get("container"):
        st.setdefault("containers_at", datetime.now(CAIRO).isoformat())
        if item.get("video"):
            data = {"media_type": "REELS", "video_url": item["video"], "caption": cap, "share_to_feed": "true", "access_token": tok}
            if item.get("cover"):
                data["cover_url"] = item["cover"]
            st["container"] = must(http(f"{GRAPH}/{ig}/media", data), "IG reel")["id"]
            save()
        elif len(imgs) == 1:
            st["container"] = must(http(f"{GRAPH}/{ig}/media", {"image_url": imgs[0], "caption": cap, "access_token": tok}), "IG media")["id"]
            save()
        else:
            kids = st.setdefault("kids", [])
            for u in imgs[len(kids):]:
                k = must(http(f"{GRAPH}/{ig}/media", {"image_url": u, "is_carousel_item": "true", "access_token": tok}), "IG slide")
                kids.append(k["id"]); save()
            for k in kids:
                wait_ready(k, tok)
            st["container"] = must(http(f"{GRAPH}/{ig}/media", {"media_type": "CAROUSEL", "children": ",".join(kids),
                                                               "caption": cap, "access_token": tok}), "IG carousel")["id"]
            save()
    try:
        wait_ready(st["container"], tok, tries=90 if item.get("video") else 30)
    except RuntimeError as e:
        if "Instagram media E" in str(e):  # ERROR / EXPIRED: build it again next time
            st.pop("container", None); st.pop("kids", None); st.pop("containers_at", None); save()
        raise
    if DRY:
        return "dry-run (container ready, not published)"
    st["publish_tried"] = datetime.now(CAIRO).isoformat(); save()
    try:
        return must(http(f"{GRAPH}/{ig}/media_publish", {"creation_id": st["container"], "access_token": tok}), "IG publish")["id"]
    except Exception:
        time.sleep(10)
        found = already_on_instagram(item, tok, ig)  # the publish may have worked even if the answer was lost
        if found:
            return found
        raise


def post_facebook(item, tok, page, save=None):
    imgs, cap = item.get("images") or [], item["caption"]
    found = already_on_facebook(item, tok, page)
    if found:
        return found
    if DRY:
        return "dry-run (not published)"
    if item.get("video"):
        try:
            return must(http(f"{GRAPH}/{page}/videos", {"file_url": item["video"], "description": cap, "access_token": tok}), "FB video")["id"]
        except Exception:
            time.sleep(20)
            found = already_on_facebook(item, tok, page)
            if found:
                return found
            raise
    if len(imgs) == 1:
        return must(http(f"{GRAPH}/{page}/photos", {"url": imgs[0], "caption": cap, "access_token": tok}), "FB photo")["id"]
    ids = [must(http(f"{GRAPH}/{page}/photos", {"url": u, "published": "false", "access_token": tok}), "FB photo upload")["id"]
           for u in imgs]
    data = {"message": cap, "access_token": tok}
    for i, pid in enumerate(ids):
        data[f"attached_media[{i}]"] = json.dumps({"media_fbid": pid})
    try:
        return must(http(f"{GRAPH}/{page}/feed", data), "FB post")["id"]
    except Exception:
        time.sleep(10)
        found = already_on_facebook(item, tok, page)
        if found:
            return found
        raise


def process(path):
    with open(path) as f:
        item = json.load(f)
    iid = item.get("id", os.path.basename(path))
    if not (item.get("approved") is True and item.get("approved_at")):
        return  # never publish anything Mohamed has not approved
    when = datetime.strptime(item["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=CAIRO)
    now = datetime.now(CAIRO)
    if now < when:
        return
    status = item.setdefault("status", {})
    started = any(v.get("done") for v in status.values() if isinstance(v, dict))
    if now - when > LATE_LIMIT and not item.get("late_ok") and not started:
        if not item.get("late_notified"):
            item["late_notified"] = now.isoformat()
            telegram(f"⏸ \"{item.get('title') or iid}\" was due {item['publish_at']} (Cairo), but the posting helper could not run in time. "
                     f"It was NOT posted. Tell Claude whether to post it now or reschedule it.")
            log(f"{iid}: too late, held and notified")
            with open(path, "w") as f:
                json.dump(item, f, ensure_ascii=False, indent=2)
        return
    tok, ig, page = kc("meta_page_token"), kc("meta_ig_id"), kc("meta_page_id")

    def save():
        with open(path, "w") as f:
            json.dump(item, f, ensure_ascii=False, indent=2)

    for plat in item.get("platforms", []):
        st = status.setdefault(plat, {})
        if st.get("done"):
            continue
        try:
            rid = post_instagram(item, tok, ig, save) if plat == "instagram" else post_facebook(item, tok, page, save)
            st.update({"done": not DRY, "id": rid, "at": now.isoformat()})
            st.pop("error", None)
            log(f"{iid}: {plat} OK {rid}")
        except Exception as e:
            st.update({"error": str(e)[:300], "at": now.isoformat(), "fails": st.get("fails", 0) + 1})
            log(f"{iid}: {plat} FAILED ({st['fails']}) {e}")
            if not DRY and st["fails"] == 3:  # tell Mohamed once, not on every retry
                telegram(f"⚠️ \"{item.get('title') or iid}\" is having trouble posting to {plat} "
                         f"(internet problems). The helper keeps trying, and Claude will check.")
        save()
    if not DRY and all(status.get(p, {}).get("done") for p in item.get("platforms", [])):
        os.makedirs(POSTED, exist_ok=True)
        os.replace(path, os.path.join(POSTED, os.path.basename(path)))
        telegram(f"✅ Posted \"{item.get('title') or iid}\" on {' and '.join(item['platforms'])}.")


# ---------------------------------------------------------------- Telegram approvals
STATE = os.path.join(BASE, "state")
SLOTS = ["10:00", "15:30", "20:30"]  # standard posting windows, Cairo time


def tg(method, data):
    tok = kc("telegram_bot_token")
    return http(f"https://api.telegram.org/bot{tok}/{method}", data)


def _crypt(data, decrypt):
    args = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256", "-pass", "env:INBOX_PASS"]
    args += ["-d"] if decrypt else ["-salt"]
    env = dict(os.environ, INBOX_PASS=kc("inbox_key"))
    return subprocess.run(args, input=data, capture_output=True, check=True, env=env).stdout


def record(entry):
    """Mohamed's taps and notes. Stored ENCRYPTED (state/inbox.enc) because the repository is public."""
    os.makedirs(STATE, exist_ok=True)
    path = os.path.join(STATE, "inbox.enc")
    old = _crypt(open(path, "rb").read(), True) if os.path.exists(path) else b""
    new = old + (json.dumps(entry, ensure_ascii=False) + "\n").encode()
    with open(path, "wb") as f:
        f.write(_crypt(new, False))


def load_queue():
    items = {}
    for name in os.listdir(QUEUE):
        if name.endswith(".json"):
            p = os.path.join(QUEUE, name)
            with open(p) as f:
                it = json.load(f)
            items[p] = it
    return items


def next_free_slot(taken, now):
    day = now.date()
    for _ in range(30):
        for s in SLOTS:
            t = datetime.strptime(f"{day} {s}", "%Y-%m-%d %H:%M").replace(tzinfo=CAIRO)
            key = t.strftime("%Y-%m-%d %H:%M")
            if t > now + timedelta(minutes=10) and key not in taken:
                return key
        day += timedelta(days=1)
    return (now + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")


def nice(when):
    return datetime.strptime(when, "%Y-%m-%d %H:%M").strftime("%a %-d %b, %H:%M")


# ---------------------------------------------------------------- Comments: watch, ask Mohamed, reply
COMMENTS = os.path.join(STATE, "comments.enc")  # ENCRYPTED: holds commenters' names and texts
THANKS = ["Thank you! 🙏", "Shukran! So glad you enjoyed it 🌿", "Thank you so much ✨", "Shukran gazilan! 🙏"]
OWN_REPLY_WINDOW = timedelta(minutes=60)


def load_comments():
    if os.path.exists(COMMENTS):
        return json.loads(_crypt(open(COMMENTS, "rb").read(), True) or b"{}")
    return {}


def save_comments(st):
    os.makedirs(STATE, exist_ok=True)
    with open(COMMENTS, "wb") as f:
        f.write(_crypt(json.dumps(st, ensure_ascii=False).encode(), False))


def _short(text, n=40):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n - 1] + "…"


def fetch_comments(tok, ig, page):
    """All comments (and replies) on our recent posts, except our own. Read-only."""
    out = []
    sub = "id,text,username,timestamp"
    r = http(f"{GRAPH}/{ig}/media?" + urllib.parse.urlencode(
        {"fields": f"id,caption,comments{{{sub},replies{{{sub}}}}}", "limit": 15, "access_token": tok}))
    me = (http(f"{GRAPH}/{ig}?" + urllib.parse.urlencode({"fields": "username", "access_token": tok})) or {}).get("username")
    for m in r.get("data", []):
        for c in (m.get("comments") or {}).get("data", []):
            for x in [c] + (c.get("replies") or {}).get("data", []):
                if x.get("username") and x.get("username") != me:
                    out.append({"platform": "Instagram", "id": x["id"], "reply_to": c["id"], "who": "@" + x["username"],
                                "text": x.get("text", ""), "post": _short(m.get("caption"))})
    sub = "id,message,from,created_time"
    r = http(f"{GRAPH}/{page}/posts?" + urllib.parse.urlencode(
        {"fields": f"id,message,comments{{{sub},comments{{{sub}}}}}", "limit": 15, "access_token": tok}))
    for m in r.get("data", []):
        for c in (m.get("comments") or {}).get("data", []):
            for x in [c] + (c.get("comments") or {}).get("data", []):
                frm = x.get("from") or {}
                if frm.get("id") != page:
                    out.append({"platform": "Facebook", "id": x["id"], "reply_to": c["id"],
                                "who": frm.get("name") or "Someone", "text": x.get("message", ""),
                                "post": _short(m.get("message"))})
    return out


def check_comments():
    """Send each NEW comment to Mohamed with reply buttons. Never replies by itself."""
    tok, ig, page, chat = kc("meta_page_token"), kc("meta_ig_id"), kc("meta_page_id"), kc("telegram_chat_id")
    st = load_comments()
    seen, pending = set(st.get("seen", [])), st.setdefault("pending", {})
    for c in fetch_comments(tok, ig, page):
        if c["id"] in seen:
            continue
        k = str(st.get("next", 1))
        kb = {"inline_keyboard": [[{"text": "🙏 Thank you!", "callback_data": f"cthx:{k}"},
                                   {"text": "✍️ Write my own", "callback_data": f"cown:{k}"},
                                   {"text": "🚫 Skip", "callback_data": f"cskip:{k}"}]]}
        r = tg("sendMessage", {"chat_id": chat, "reply_markup": json.dumps(kb), "text":
               f"💬 New {c['platform']} comment\nOn: \"{c['post']}\"\n\n{c['who']}: {c['text'][:1500]}"})
        if not r.get("ok"):
            break  # try again next run
        pending[k] = c
        seen.add(c["id"])
        st["next"] = int(k) + 1
        log(f"comment {k} ({c['platform']}) sent to Mohamed")
    st["seen"] = sorted(seen)
    save_comments(st)


def post_reply(c, text):
    tok = kc("meta_page_token")
    edge = "replies" if c["platform"] == "Instagram" else "comments"
    return must(http(f"{GRAPH}/{c['reply_to']}/{edge}", {"message": text, "access_token": tok}), "reply")


def comment_tap(action, k, now):
    st = load_comments()
    c = st.get("pending", {}).get(k)
    if not c:
        return "ℹ️ That comment was already handled. Nothing changed."
    if action == "cskip":
        st["pending"].pop(k)
        reply = "🚫 Skipped. No reply posted."
    elif action == "cown":
        st["awaiting"] = {"k": k, "at": now.isoformat()}
        reply = f"✍️ Type your reply to {c['who']} as your next message here (within 1 hour). Send /cancel to stop."
    else:
        text = THANKS[int(k) % len(THANKS)]
        try:
            post_reply(c, text)
        except Exception as e:
            log(f"comment {k}: reply failed {e}")
            return f"⚠️ Couldn't post the reply on {c['platform']} ({_short(str(e), 80)}). Nothing was posted."
        st["pending"].pop(k)
        reply = f"✅ Replied to {c['who']} on {c['platform']}: \"{text}\""
        log(f"comment {k}: thank-you reply posted")
    save_comments(st)
    return reply


def own_reply(text, now):
    """Mohamed's typed text after tapping ✍️. Returns a reply message, or None if no reply is awaited."""
    st = load_comments()
    aw = st.get("awaiting")
    if not aw or now - datetime.fromisoformat(aw["at"]) > OWN_REPLY_WINDOW:
        return None
    st.pop("awaiting")
    c = st.get("pending", {}).get(aw["k"])
    if text.strip().lower() == "/cancel" or not c:
        save_comments(st)
        return "👍 Cancelled. No reply posted."
    try:
        post_reply(c, text.strip())
    except Exception as e:
        save_comments(st)
        log(f"comment {aw['k']}: own reply failed {e}")
        return f"⚠️ Couldn't post your reply ({_short(str(e), 80)}). Nothing was posted."
    st["pending"].pop(aw["k"])
    save_comments(st)
    log(f"comment {aw['k']}: Mohamed's own reply posted")
    return f"✅ Your reply to {c['who']} is posted on {c['platform']}."


def clear_awaiting():
    st = load_comments()
    if st.pop("awaiting", None):
        save_comments(st)


def sync_telegram():
    """Read Mohamed's taps and notes. Approve or hold matching queue items; handle comment replies."""
    chat = kc("telegram_chat_id")
    os.makedirs(STATE, exist_ok=True)
    off_file = os.path.join(STATE, "telegram_offset")
    offset = int(open(off_file).read().strip() or 0) if os.path.exists(off_file) else 0
    r = tg("getUpdates", {"offset": offset, "timeout": 0})
    updates = r.get("result", []) if r.get("ok") else []
    now = datetime.now(CAIRO)
    for u in updates:
        offset = max(offset, u["update_id"] + 1)
        q, m = u.get("callback_query"), u.get("message")
        sender = str(((q or m or {}).get("from") or {}).get("id", ""))
        if sender != chat:
            continue  # only Mohamed's own taps count
        if m:
            text = m.get("text", "")
            answer = own_reply(text, now) if text else None
            if answer:
                record({"at": now.isoformat(), "type": "comment-reply", "text": text})
                tg("sendMessage", {"chat_id": chat, "text": answer})
                continue
            record({"at": now.isoformat(), "type": "note", "text": text})
            log(f"telegram note: {text[:120]}")
            tg("sendMessage", {"chat_id": chat, "text": "📝 Noted. Claude will read this at the next session."})
            continue
        data = q.get("data", "")
        action, _, pid = data.partition(":")
        record({"at": now.isoformat(), "type": "tap", "data": data})
        if action in ("cthx", "cown", "cskip"):
            reply = comment_tap(action, pid, now)
            tg("answerCallbackQuery", {"callback_query_id": q["id"], "text": reply[:190]})
            tg("sendMessage", {"chat_id": chat, "text": reply})
            continue
        if action == "change":
            clear_awaiting()  # his next typed message is about the post, not a comment reply
        items = load_queue()
        match = [(p, it) for p, it in items.items() if pid in (it.get("id"), it.get("preview_id"))]
        reply = None
        name = lambda it: it.get("title") or it["id"]
        if not match:
            reply = "ℹ️ That preview is no longer waiting (already posted or replaced). Nothing changed."
        else:
            p, it = match[0]
            if action == "approve":
                if it.get("approved"):
                    reply = f"✅ Already approved. \"{name(it)}\" goes out {nice(it['publish_at'])} (Cairo)."
                else:
                    taken = {x.get("publish_at") for x in items.values() if x is not it}
                    when = datetime.strptime(it["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=CAIRO)
                    moved = ""
                    if when <= now + timedelta(minutes=5) or it["publish_at"] in taken:
                        it["publish_at"] = next_free_slot(taken, now)
                        moved = " (its original time had passed, so it moved to the next free slot)"
                    it.update({"approved": True, "approved_at": now.isoformat() + " via Telegram",
                               "late_ok": False})
                    it.pop("hold_reason", None)
                    it.pop("late_notified", None)
                    reply = f"✅ Saved. \"{name(it)}\" will go out {nice(it['publish_at'])} (Cairo){moved}."
                    log(f"{it['id']}: approved via Telegram for {it['publish_at']}")
            elif action == "change":
                it.update({"approved": False, "approved_at": None,
                           "hold_reason": f"Change requested via Telegram {now:%Y-%m-%d %H:%M}"})
                reply = (f"✏️ \"{name(it)}\" is on hold. Type what you'd like changed in this chat. "
                         "Claude will fix it and send it back to you.")
                log(f"{it['id']}: change requested via Telegram")
            with open(p, "w") as f:
                json.dump(it, f, ensure_ascii=False, indent=2)
        tg("answerCallbackQuery", {"callback_query_id": q["id"], "text": (reply or "")[:190]})
        if reply:
            tg("sendMessage", {"chat_id": chat, "text": reply})
    with open(off_file, "w") as f:
        f.write(str(offset))


def schedule_reminder(now=None):
    """Tell Mohamed (daytime, at most every 3 days) when less than 3 days of approved posts are left."""
    now = now or datetime.now(CAIRO)
    if not 10 <= now.hour < 20:
        return
    mark = os.path.join(STATE, "low_schedule_reminded")
    if os.path.exists(mark) and now - datetime.fromisoformat(open(mark).read().strip()) < timedelta(days=3):
        return
    items = list(load_queue().values())
    when = lambda it: datetime.strptime(it["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=CAIRO)
    ready = [when(it) for it in items if it.get("approved") and when(it) > now]
    waiting = sum(1 for it in items if not it.get("approved"))
    if ready and max(ready) - now >= timedelta(days=3):
        return
    left = f"The last approved post goes out {max(ready):%a %-d %b, %H:%M}." if ready else "No approved posts are scheduled."
    todo = (f"{waiting} post(s) are waiting for your ✅ in this chat." if waiting
            else "Open Claude and say \"prepare the next posts\".")
    if telegram(f"🗓 Pathways schedule is running low. {left}\n{todo}"):
        with open(mark, "w") as f:
            f.write(now.isoformat())
        log("low-schedule reminder sent")


def approval_reminder(now=None):
    """Once per post, between 08:00 and 22:00 Cairo: warn Mohamed when a post due within 26 hours is still not approved."""
    now = now or datetime.now(CAIRO)
    if not 8 <= now.hour < 22:
        return
    mark = os.path.join(STATE, "approval_reminded.json")
    done = json.load(open(mark)) if os.path.exists(mark) else {}
    when = lambda it: datetime.strptime(it["publish_at"], "%Y-%m-%d %H:%M").replace(tzinfo=CAIRO)
    for it in load_queue().values():
        key = f"{it['id']} {it['publish_at']}"
        if it.get("approved") or key in done or not now < when(it) <= now + timedelta(hours=26):
            continue
        title = it.get("title") or it["id"]
        if telegram(f"⏰ \"{title}\" is due {nice(it['publish_at'])} (Cairo) but is not approved yet. "
                    "Find its preview in this chat and tap ✅, or it will not go out."):
            done[key] = now.isoformat()
            with open(mark, "w") as f:
                json.dump(done, f, indent=1)
            log(f"{it['id']}: approval reminder sent")


def self_test():
    """Read-only check that the keys work from wherever this runs. Publishes and sends nothing."""
    tok, ig, page = kc("meta_page_token"), kc("meta_ig_id"), kc("meta_page_id")
    pg = http(f"{GRAPH}/{page}?" + urllib.parse.urlencode({"fields": "name", "access_token": tok}))
    acc = http(f"{GRAPH}/{ig}?" + urllib.parse.urlencode({"fields": "username,media_count", "access_token": tok}))
    me = http(f"https://api.telegram.org/bot{kc('telegram_bot_token')}/getMe")
    inbox = os.path.join(STATE, "inbox.enc")
    readable = bool(_crypt(open(inbox, "rb").read(), True)) if os.path.exists(inbox) else "no inbox yet"
    print("Facebook page:", pg.get("name") or pg.get("error"))
    print("Instagram:", acc.get("username") or acc.get("error"), "| posts:", acc.get("media_count"))
    print("Telegram bot:", (me.get("result") or {}).get("username") or me)
    print("Encrypted inbox readable:", readable)
    print("Queue:", sorted(os.listdir(QUEUE)))


def main():
    if "--self-test" in sys.argv:
        return self_test()
    for d in (QUEUE, POSTED, LOGS):
        os.makedirs(d, exist_ok=True)
    lock = open(os.path.join(BASE, ".poster.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another run is still working
    if not online():
        return  # asleep or no internet: try again on the next run, quietly
    if not DRY:
        flush_outbox()
        try:
            sync_telegram()
        except Exception as e:
            log(f"telegram sync error: {e}")
        try:
            check_comments()
        except Exception as e:
            log(f"comment check error: {e}")
        try:
            schedule_reminder()
        except Exception as e:
            log(f"schedule reminder error: {e}")
        try:
            approval_reminder()
        except Exception as e:
            log(f"approval reminder error: {e}")
    for name in sorted(os.listdir(QUEUE)):
        if name.endswith(".json"):
            try:
                process(os.path.join(QUEUE, name))
            except Exception as e:
                log(f"{name}: unexpected error {e}")


if __name__ == "__main__":
    main()
