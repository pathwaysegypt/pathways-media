#!/usr/bin/python3 -I
"""Stage a week's posts in the cloud queue (NOT approved), then send previews to Mohamed on Telegram.

Usage: send_preview.py "<week folder>" <week-code> [--stage-only] [--only 9,11]
  The week folder holds post-N/ subfolders, each with slides/*.jpg, caption.txt and sources.csv.
  A Reel has video/*.mp4 and video/*-cover.jpg instead of slides/.
  week-code is like w02. Queue ids and button data read "w02-p5".

What it does, in order:
  1. git pull this repo.
  2. Copies slides + sources.csv to posts/<code>/p<N>/ and writes queue/<code>-p<N>.json
     with approved=false (the cloud helper never publishes unapproved items).
     An item that already exists and is approved or already posted is left alone.
  3. Commits and pushes, so the photos are online before Instagram needs them.
  4. Sends each post's album + caption with Approve / Change buttons to Mohamed's own chat.
Runs on the Mac: the Telegram key comes from the Keychain. Publishes nothing.
"""
import json, os, re, shutil, subprocess, sys, uuid, urllib.request
from datetime import datetime

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RAW = "https://raw.githubusercontent.com/pathwaysegypt/pathways-media/main/"
MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                       "August", "September", "October", "November", "December"], 1)}

def kc(a):
    return subprocess.check_output(["/usr/bin/security", "find-generic-password", "-s", "pathways-social", "-a", a, "-w"]).decode().strip()

def git(*args):
    subprocess.run(["git", "-C", REPO, *args], check=True)

def multipart(fields, files):
    b = uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for k, path in files.items():
        out += f'--{b}\r\nContent-Disposition: form-data; name="{k}"; filename="{os.path.basename(path)}"\r\nContent-Type: image/jpeg\r\n\r\n'.encode()
        out += open(path, "rb").read() + b"\r\n"
    out += f"--{b}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={b}"

def call(api, method, fields, files=None):
    body, ctype = multipart(fields, files or {})
    req = urllib.request.Request(api + method, data=body, headers={"Content-Type": ctype})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=120))
    except urllib.error.HTTPError as e:
        r = json.load(e)
    if not r.get("ok"):
        raise RuntimeError(f"{method}: {r.get('description')}")
    return r

def section(text, name):
    m = re.search(rf"^{name}\n(.*?)(?=^\s*[A-Z][A-Z ]+\n|\Z)", text, re.S | re.M)
    return m.group(1).strip() if m else ""

def publish_time(header):
    m = re.search(r"(\d{1,2}) (\w+) (\d{4}) · (\d{1,2}):(\d{2})", header)
    if not m:
        raise SystemExit(f"Can't read date/time in header: {header!r}")
    d, mon, y, hh, mm = m.groups()
    return datetime(int(y), MONTHS[mon], int(d), int(hh), int(mm)).strftime("%Y-%m-%d %H:%M")

def title_of(header, cap):
    if section(cap, "TITLE"):
        return section(cap, "TITLE").splitlines()[0].strip()
    first = section(cap, "CAPTION").splitlines()[0].strip()
    return first if len(first) <= 60 else first[:57].rsplit(" ", 1)[0] + "…"

def load_posts(folder, code, only=None):
    out = []
    for d in sorted((d for d in os.listdir(folder) if re.fullmatch(r"post-\d+", d)), key=lambda d: int(d[5:])):
        n = d.split("-")[1]
        if only and n not in only:
            continue
        sd = os.path.join(folder, d, "slides")
        vd = os.path.join(folder, d, "video")
        video = next((f for f in sorted(os.listdir(vd)) if f.endswith(".mp4")), None) if os.path.isdir(vd) else None
        cover = next((f for f in sorted(os.listdir(vd)) if f.endswith("-cover.jpg")), None) if video else None
        slides = [] if video else sorted((f for f in os.listdir(sd) if f.endswith(".jpg")),
                        key=lambda f: int(re.findall(r"slide(\d+)", f)[0]))
        cap = open(os.path.join(folder, d, "caption.txt")).read()
        header = cap.splitlines()[0]
        out.append(dict(n=n, id=f"{code}-p{n}", dir=os.path.join(folder, d), slides=slides, video=video, cover=cover, cap=cap, header=header,
                        caption=section(cap, "CAPTION"), tags=section(cap, "HASHTAGS"),
                        publish_at=publish_time(header), title=title_of(header, cap)))
    return out

def stage(posts, code):
    git("pull", "-q", "--rebase")
    staged = []
    for p in posts:
        qf = os.path.join(REPO, "queue", f"{p['id']}.json")
        if os.path.exists(os.path.join(REPO, "posted", f"{p['id']}.json")):
            print("skip (already posted)", p["id"]); continue
        if os.path.exists(qf) and json.load(open(qf)).get("approved"):
            print("skip (already approved)", p["id"]); continue
        dest = os.path.join(REPO, "posts", code, f"p{p['n']}")
        os.makedirs(dest, exist_ok=True)
        for f in p["slides"]:
            shutil.copy2(os.path.join(p["dir"], "slides", f), dest)
        for f in filter(None, (p["video"], p["cover"])):
            shutil.copyfile(os.path.join(p["dir"], "video", f), os.path.join(dest, f))
        src = os.path.join(p["dir"], "sources.csv")
        if os.path.exists(src):
            shutil.copy2(src, dest)
        item = {"id": p["id"], "publish_at": p["publish_at"], "approved": False, "approved_at": None,
                "platforms": ["instagram", "facebook"],
                "caption": p["caption"] + ("\n\n" + p["tags"] if p["tags"] else ""),
                "images": [f"{RAW}posts/{code}/p{p['n']}/{f}" for f in p["slides"]],
                "status": {}, "title": p["title"]}
        if p["video"]:
            del item["images"]
            item["video"] = f"{RAW}posts/{code}/p{p['n']}/{p['video']}"
            if p["cover"]:
                item["cover"] = f"{RAW}posts/{code}/p{p['n']}/{p['cover']}"
        os.makedirs(os.path.dirname(qf), exist_ok=True)
        with open(qf, "w") as f:
            json.dump(item, f, indent=2, ensure_ascii=False)
        staged.append(p["id"])
        print("staged", p["id"], p["publish_at"], len(p["slides"]), "slides")
    if staged:
        git("add", "posts", "queue")
        if subprocess.run(["git", "-C", REPO, "diff", "--cached", "--quiet"]).returncode:  # nothing new = already online
            git("commit", "-q", "-m", f"stage {code} posts for approval: {', '.join(staged)}")
            git("pull", "-q", "--rebase")
            git("push", "-q")
    return staged

def send(posts, code, only):
    tok, chat = kc("telegram_bot_token"), kc("telegram_chat_id")
    api = f"https://api.telegram.org/bot{tok}/"
    posts = [p for p in posts if p["id"] in only]
    if not posts:
        print("nothing to send"); return
    call(api, "sendMessage", {"chat_id": chat, "text":
        f"📅 Pathways, {code.upper()}: {len(posts)} post{'s' if len(posts) > 1 else ''} for your approval.\n\n"
        "Each post arrives as a photo album or video, then its caption and posting time.\n"
        "Tap ✅ Approve or ✏️ Change under each one. To change something, tap ✏️ and type what to change.\n\n"
        "Your tap is picked up automatically within about 10 minutes and you'll get a confirmation. Nothing is published without your ✅."})
    for p in posts:
        if p["video"]:
            call(api, "sendVideo", {"chat_id": chat, "caption": "🎬 " + p["header"], "width": 1080, "height": 1920, "supports_streaming": "true"},
                 {"video": os.path.join(p["dir"], "video", p["video"])})
        media = [{"type": "photo", "media": f"attach://s{i}"} for i in range(len(p["slides"]))]
        if media:
            media[0]["caption"] = p["header"]
            call(api, "sendMediaGroup", {"chat_id": chat, "media": json.dumps(media)},
                 {f"s{i}": os.path.join(p["dir"], "slides", f) for i, f in enumerate(p["slides"])})
        text = f"{p['header']}\n\n{p['caption']}\n\n{p['tags']}"
        kb = {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": f"approve:{p['id']}"},
                                   {"text": "✏️ Change", "callback_data": f"change:{p['id']}"}]]}
        call(api, "sendMessage", {"chat_id": chat, "text": text[:4000], "reply_markup": json.dumps(kb)})
        print("sent", p["id"], len(p["slides"]), "slides")

if __name__ == "__main__":
    folder, code = sys.argv[1], sys.argv[2]
    only = set(sys.argv[sys.argv.index("--only") + 1].split(",")) if "--only" in sys.argv else None
    posts = load_posts(folder, code, only)
    staged = stage(posts, code)
    if "--stage-only" not in sys.argv:
        send(posts, code, set(staged))
