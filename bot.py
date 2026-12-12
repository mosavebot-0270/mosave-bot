import os, re, time, json, threading, tempfile, shutil, glob, uuid, hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
import yt_dlp

TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{TOKEN}"
ALLOWED = {int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()}
MAX_BYTES = 49 * 1024 * 1024
URL_RE = re.compile(r"https?://\S+")
SESS = {}  # id -> (url, chat_id)
COOKIES = os.environ.get("COOKIES_FILE")
SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]
HOOK_PATH = "/tg/" + SECRET


def tg(method, **kw):
    files = kw.pop("files", None)
    for k, v in list(kw.items()):
        if isinstance(v, (dict, list)):
            kw[k] = json.dumps(v)
    try:
        r = requests.post(f"{API}/{method}", data=kw, files=files, timeout=300)
        return r.json()
    except Exception as e:
        print("tg error", method, e, flush=True)
        return {}


def say(chat, text, **kw):
    return tg("sendMessage", chat_id=chat, text=text, **kw)


def ydl_opts(**extra):
    o = {"quiet": True, "noprogress": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30}
    if COOKIES and os.path.exists(COOKIES):
        o["cookiefile"] = COOKIES
    o.update(extra)
    return o


def size_of(f):
    return f.get("filesize") or f.get("filesize_approx") or 0


def handle_link(chat, url):
    m = say(chat, "⏳ بجيب المعلومات...")
    mid = m.get("result", {}).get("message_id")
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as y:
            info = y.extract_info(url, download=False)
    except Exception as e:
        msg = str(e).replace("ERROR: ", "")[:300]
        tg("editMessageText", chat_id=chat, message_id=mid, text="❌ معرفتش أجيب الفيديو ده:\n" + msg)
        return
    fmts = info.get("formats") or []
    audio_sz = max([size_of(f) for f in fmts if f.get("vcodec") == "none"] or [0])
    heights = {}
    for f in fmts:
        h = f.get("height")
        if h and f.get("vcodec") not in (None, "none"):
            s = size_of(f)
            if f.get("acodec") in (None, "none"):
                s = s + audio_sz if s else 0
            heights[h] = max(heights.get(h, 0), s) if s else heights.get(h, 0)
    sid = uuid.uuid4().hex[:8]
    SESS[sid] = (info.get("webpage_url") or url, chat)
    if len(SESS) > 200:
        SESS.pop(next(iter(SESS)))
    rows = []
    dur = int(info.get("duration") or 0)
    for h in sorted(heights, reverse=True)[:6]:
        s = heights[h]
        label = f"{h}p" + (f" (~{s // 1048576}MB)" if s else "")
        if s and s > MAX_BYTES:
            label += " ⚠️كبير"
        rows.append([{"text": "🎬 " + label, "callback_data": f"v:{sid}:{h}"}])
    if not rows:
        rows.append([{"text": "🎬 أفضل جودة", "callback_data": f"v:{sid}:0"}])
    rows.append([{"text": "🎵 صوت بس (MP3)", "callback_data": f"a:{sid}:0"}])
    title = (info.get("title") or "")[:100]
    txt = f"{title}\n⏱ {dur // 60}:{dur % 60:02d}\nاختار:"
    tg("editMessageText", chat_id=chat, message_id=mid, text=txt, reply_markup={"inline_keyboard": rows})


def download(chat, url, kind, h):
    tmp = tempfile.mkdtemp()
    try:
        say(chat, "⬇️ بحمل...")
        out = os.path.join(tmp, "%(id)s.%(ext)s")
        if kind == "a":
            o = ydl_opts(format="bestaudio/best", outtmpl=out, max_filesize=200 * 1024 * 1024,
                         postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}])
        else:
            hh = int(h)
            cap = f"[height<={hh}]" if hh else ""
            # try smaller-than-limit formats first, then merged best
            fmt = (f"b{cap}[filesize<49M]/b{cap}[filesize_approx<49M]/"
                   f"bv*{cap}[filesize<45M]+ba[filesize<4M]/bv*{cap}+ba/b{cap}/b")
            o = ydl_opts(format=fmt, outtmpl=out, merge_output_format="mp4", max_filesize=200 * 1024 * 1024)
        with yt_dlp.YoutubeDL(o) as y:
            info = y.extract_info(url, download=True)
        files = [f for f in glob.glob(os.path.join(tmp, "*")) if not f.endswith(".part")]
        if not files:
            say(chat, "❌ التحميل ماطلعش ملف.")
            return
        f = max(files, key=os.path.getsize)
        if os.path.getsize(f) > MAX_BYTES:
            say(chat, "❌ الملف أكبر من 50 ميجا (حد تليجرام للبوتات). اختار جودة أقل أو صوت بس.")
            return
        title = (info.get("title") or "")[:200]
        with open(f, "rb") as fh:
            if kind == "a":
                r = tg("sendAudio", chat_id=chat, title=title, files={"audio": fh})
            else:
                r = tg("sendVideo", chat_id=chat, caption=title, supports_streaming="true", files={"video": fh})
        if not r.get("ok"):
            say(chat, "❌ فشل الرفع: " + str(r.get("description"))[:200])
    except Exception as e:
        say(chat, "❌ فشل: " + str(e).replace("ERROR: ", "")[:300])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def allowed(uid):
    return uid in ALLOWED


def on_update(u):
    if "callback_query" in u:
        cq = u["callback_query"]
        uid = cq["from"]["id"]
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        if not allowed(uid):
            return
        try:
            kind, sid, h = cq["data"].split(":")
        except ValueError:
            return
        s = SESS.get(sid)
        if not s:
            say(cq["message"]["chat"]["id"], "الاختيار قديم، ابعت اللينك تاني.")
            return
        threading.Thread(target=download, args=(s[1], s[0], kind, h), daemon=True).start()
        return
    m = u.get("message") or {}
    chat = m.get("chat", {}).get("id")
    uid = m.get("from", {}).get("id")
    text = m.get("text") or ""
    if not chat:
        return
    if not allowed(uid):
        say(chat, "البوت ده خاص.")
        return
    if text.startswith("/start"):
        say(chat, f"ابعتلي لينك أي فيديو وأنا أحمله لك. وفيه اختيار صوت بس.\n(رقمك: {uid})")
        return
    mm = URL_RE.search(text)
    if mm:
        threading.Thread(target=handle_link, args=(chat, mm.group(0)), daemon=True).start()
    else:
        say(chat, "ابعتلي لينك فيديو.")


class H(BaseHTTPRequestHandler):
    def _plain(self, code, body=b"ok"):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._plain(200, b"ok")

    def do_POST(self):
        if not self.path.startswith(HOOK_PATH):
            self._plain(404, b"no")
            return
        if self.headers.get("X-Telegram-Bot-Api-Secret-Token") != SECRET:
            self._plain(403, b"no")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            u = json.loads(raw)
        except Exception as e:
            print("bad update body", e, flush=True)
            self._plain(200)
            return
        self._plain(200)
        print("update", u.get("update_id"), "message" if "message" in u else "callback", flush=True)
        threading.Thread(target=on_update, args=(u,), daemon=True).start()

    def log_message(self, *a):
        pass


def keepalive():
    url = os.environ.get("RENDER_EXTERNAL_URL")
    while url:
        time.sleep(600)
        try:
            requests.get(url, timeout=20)
        except Exception:
            pass


def selftest():
    for u in os.environ.get("SELFTEST", "").split():
        try:
            with yt_dlp.YoutubeDL(ydl_opts()) as y:
                i = y.extract_info(u, download=False)
            print("SELFTEST OK", u, len(i.get("formats") or []), "formats", flush=True)
            for kind in ("v", "a"):
                tmp = tempfile.mkdtemp()
                try:
                    out = os.path.join(tmp, "%(id)s.%(ext)s")
                    if kind == "a":
                        o = ydl_opts(format="bestaudio/best", outtmpl=out, postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "128"}])
                    else:
                        o = ydl_opts(format="b[filesize<49M]/b[filesize_approx<49M]/bv*+ba/b", outtmpl=out, merge_output_format="mp4")
                    with yt_dlp.YoutubeDL(o) as y:
                        y.extract_info(u, download=True)
                    fs = [os.path.getsize(f) for f in glob.glob(os.path.join(tmp, "*"))]
                    print("SELFTEST DL", kind, u, fs, flush=True)
                except Exception as e:
                    print("SELFTEST DLFAIL", kind, u, str(e).replace("ERROR: ", "")[:160], flush=True)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
        except Exception as e:
            print("SELFTEST FAIL", u, str(e).replace("ERROR: ", "")[:160], flush=True)


def hook_url():
    base = (os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    return base + HOOK_PATH if base else ""


def heartbeat():
    while True:
        time.sleep(1800)
        print("alive", time.strftime("%Y-%m-%d %H:%M:%S"), flush=True)


def watchdog():
    """Re-arm the webhook if Telegram ever loses it (deploy, reset, manual change)."""
    want = hook_url()
    while want:
        time.sleep(300)
        try:
            r = requests.get(f"{API}/getWebhookInfo", timeout=30).json().get("result") or {}
            if r.get("url") != want:
                print("webhook missing, re-arming", flush=True)
                tg("setWebhook", url=want, secret_token=SECRET,
                   allowed_updates=["message", "callback_query"])
        except Exception as e:
            print("watchdog error", e, flush=True)


def poll_loop():
    tg("deleteWebhook")
    offset = 0
    while True:
        try:
            r = requests.get(f"{API}/getUpdates", params={"timeout": 50, "offset": offset,
                             "allowed_updates": json.dumps(["message", "callback_query"])}, timeout=70).json()
            for u in r.get("result", []):
                offset = u["update_id"] + 1
                try:
                    on_update(u)
                except Exception as e:
                    print("update error", e, flush=True)
        except Exception as e:
            print("poll error", e, flush=True)
            time.sleep(5)


def main():
    threading.Thread(target=selftest, daemon=True).start()
    port = int(os.environ.get("PORT", "10000"))
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", port), H).serve_forever(), daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()
    threading.Thread(target=heartbeat, daemon=True).start()
    want = hook_url()
    mode = "poll"
    if want:
        r = tg("setWebhook", url=want, secret_token=SECRET,
               allowed_updates=["message", "callback_query"])
        if r.get("ok"):
            mode = "webhook"
            threading.Thread(target=watchdog, daemon=True).start()
        else:
            print("setWebhook failed:", r.get("description"), flush=True)
    print("START mode=" + mode, flush=True)
    if mode == "poll":
        poll_loop()
    else:
        while True:
            time.sleep(3600)


if __name__ == "__main__":
    main()
