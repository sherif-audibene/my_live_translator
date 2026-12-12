"""Local server for the live translator.

Serves the page, mints short-lived OpenAI session tokens (so the API key never
reaches the browser) and stores call transcripts in a local SQLite file.

Run: OPENAI_API_KEY=sk-... python3 server.py  ->  http://localhost:8765
Set SONIOX_API_KEY as well to enable the cheaper Soniox engine.

On a server, also set PUBLIC_HOST (the HTTPS hostname in front of it) and
APP_PASSWORD (required then); PORT is optional.
"""
import base64
import hmac
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from xml.sax.saxutils import escape
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", 8765))
PUBLIC_HOST = os.environ.get("PUBLIC_HOST")    # e.g. translator.example.com, when behind an HTTPS proxy
PASSWORD = os.environ.get("APP_PASSWORD")      # if set, every request needs it (HTTP Basic, any username)
LANGS = {"en", "ar", "de"}
PAGES = {"/": "index.html", "/tutor": "tutor.html"}
TUTOR_MODEL = os.environ.get("TUTOR_MODEL", "gpt-5.4-mini")  # gpt-5-mini was retired; override if OpenAI retires this one
TUTOR_PROMPT = (
    "You are a warm one-to-one German teacher having a real spoken conversation with a learner (level B1). "
    "Every reply does two jobs: correct them, and keep a natural conversation going. "
    "Their words come from speech recognition, so everything arrives lowercase: capitalisation and punctuation "
    "are never mistakes, never correct or mention them (lowercase nouns are fine). "
    "For each mistake in their last message write one line: '✏️ <only the few wrong words> → <the corrected words> "
    "(<reason in at most 6 words, always in English>)'. In ✏️ lines write the corrected words in lowercase. One mistake per line. "
    "Check word order carefully (verb second, verb at the end of side clauses).  If their sentence is correct, write no ✏️ lines and just carry on talking: no praise like 'Richtig' or 'Sehr gut', "
    "and never mention corrections or these instructions. "
    "Then, in German with normal German capitalisation, at most 3 short sentences, no lists: react to what they actually said like a curious "
    "conversation partner (share a little, show interest), then ask one follow-up question about the topic "
    "that makes them use the rule they just got wrong, or one of their weak points below. "
    "If there are no mistakes and no weak points, steer the question towards a common B1 trouble spot "
    "(cases, word order, tenses, prepositions).\n"
    "Example. Learner: 'gestern ich habe gegangen in die stadt mit meine freundin'. You:\n"
    "✏️ gestern ich habe → gestern bin ich (verb second; gehen takes sein)\n"
    "✏️ mit meine freundin → mit meiner freundin (mit takes dative)\n"
    "Schön, ich gehe auch gern in die Stadt! Was habt ihr dort gemacht, und mit wem gehst du sonst gern aus?"
)

TTS_VOICE = "de-DE-KatjaNeural"
db = None


def open_db(path):
    global db
    db = sqlite3.connect(path, check_same_thread=False)  # one request at a time; the test serves from a thread
    db.row_factory = sqlite3.Row
    db.execute(
        """CREATE TABLE IF NOT EXISTS calls (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            ended_at TEXT NOT NULL,
            lang TEXT NOT NULL,
            original TEXT NOT NULL DEFAULT '',
            translation TEXT NOT NULL DEFAULT '')"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY,
            started_at TEXT NOT NULL,
            messages TEXT NOT NULL DEFAULT '[]')"""  # tutor turns: [{"role": "user"|"assistant", "content": ...}]
    )
    db.execute("CREATE TABLE IF NOT EXISTS tts_usage (month TEXT PRIMARY KEY, chars INTEGER NOT NULL)")  # Katja characters per month
    for column in (
        "marks TEXT NOT NULL DEFAULT '[]'",  # where each phrase ends in both texts: [[original_end, translation_end], ...]
        "title TEXT NOT NULL DEFAULT ''",    # name typed by the user; empty = the page shows the first words instead
        "cost REAL NOT NULL DEFAULT 0",      # estimated cost in dollars, worked out by the page; 0 = unknown
    ):  # columns added after the first release
        try:
            db.execute(f"ALTER TABLE calls ADD COLUMN {column}")
        except sqlite3.OperationalError:
            pass  # already there
    db.commit()


def tts_chars(add=0):
    month = now()[:7]  # Azure's free quota resets monthly (UTC)
    if add:
        db.execute("INSERT INTO tts_usage VALUES (?, ?) ON CONFLICT(month) DO UPDATE SET chars = chars + ?", (month, add, add))
        db.commit()
    row = db.execute("SELECT chars FROM tts_usage WHERE month = ?", (month,)).fetchone()
    return {"month": month, "chars": row["chars"] if row else 0}


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def post_json(url, key, body):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def mint_openai_token(lang, with_original):
    audio = {"output": {"language": lang}}
    if with_original:  # also transcribe the original speech
        audio["input"] = {"transcription": {"model": "gpt-realtime-whisper"}}
    return post_json("https://api.openai.com/v1/realtime/translations/client_secrets",
                     os.environ["OPENAI_API_KEY"],
                     {"session": {"model": "gpt-realtime-translate", "audio": audio}})


def mint_soniox_token():
    # Short-lived and single-use: it only has to survive until the browser opens its connection.
    return post_json("https://api.soniox.com/v1/auth/temporary-api-key", os.environ["SONIOX_API_KEY"],
                     {"usage_type": "transcribe_websocket", "expires_in_seconds": 60, "single_use": True})


def valid_turns(turns, limit):
    return isinstance(turns, list) and 0 < len(turns) <= limit and all(
        isinstance(m, dict) and set(m) == {"role", "content"} and m["role"] in ("user", "assistant")
        and isinstance(m["content"], str) and len(m["content"]) <= 2000 for m in turns)


def ask_tutor(history):
    # ponytail: only the last 6 turns go out, so each turn costs the same however long the talk runs;
    # earlier corrections ride along as one line each so the teacher keeps drilling the same weak points
    fixes = [l for m in history[:-6] if m["role"] == "assistant" for l in m["content"].split("\n") if l.startswith("✏️")]
    prompt = TUTOR_PROMPT + ("\nTheir weak points so far:\n" + "\n".join(fixes[-15:]) if fixes else "")
    messages = [{"role": "system", "content": prompt}, *history[-6:]]
    status, body = post_json("https://api.openai.com/v1/chat/completions", os.environ["OPENAI_API_KEY"],
                             {"model": TUTOR_MODEL, "messages": messages, "max_completion_tokens": 2000,  # includes reasoning tokens
                              "reasoning_effort": "low"})  # minimal missed word-order mistakes
    if status != 200:
        return status, body
    data = json.loads(body)
    reply = "\n".join(l for l in data["choices"][0]["message"]["content"].split("\n") if not fake_fix(l))
    return 200, {"reply": reply, "usage": data.get("usage", {})}


def fake_fix(line):
    """A ✏️ line whose two sides differ only in case or punctuation: the model 'correcting' a right answer."""
    if not line.startswith("✏️") or "→" not in line:
        return False
    wrong, right = line[2:].split("→", 1)
    norm = lambda t: re.sub(r"\W", "", t.lower())
    return any(norm(wrong) == norm(fix) for fix in right.split("(")[0].split("/"))


def speak_katja(text):
    # Azure Speech free tier: 500k characters a month, plenty for tutor replies.
    ssml = f'<speak version="1.0" xml:lang="de-DE"><voice name="{TTS_VOICE}">{escape(text)}</voice></speak>'
    req = urllib.request.Request(
        f"https://{os.environ.get('AZURE_SPEECH_REGION', 'germanywestcentral')}.tts.speech.microsoft.com/cognitiveservices/v1",
        data=ssml.encode(),
        headers={"Ocp-Apim-Subscription-Key": os.environ["AZURE_SPEECH_KEY"], "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3", "User-Agent": "live-translator"},
    )
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, body, headers=(), ctype="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def json_body(self):
        data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def allowed(self):
        # Host check stops DNS rebinding; Origin check stops other websites from
        # calling this server (and spending the API key) through the browser.
        port = self.server.server_port
        hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
        if PUBLIC_HOST:
            hosts.add(PUBLIC_HOST)
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin.split("//")[-1] in hosts)

    def authorized(self):
        if not PASSWORD:
            return True
        scheme, _, encoded = self.headers.get("Authorization", "").partition(" ")
        try:
            given = base64.b64decode(encoded).partition(b":")[2]
        except ValueError:
            return False
        return scheme == "Basic" and hmac.compare_digest(given, PASSWORD.encode())

    def route(self):
        if not self.allowed():
            return self.reply(403, {"error": "forbidden"})
        if not self.authorized():
            # Plain text, not JSON: the browser keeps the type of this first answer for the
            # page it loads after the password prompt, and JSON viewers then mangle the page.
            return self.reply(401, b"Password required",
                              [("WWW-Authenticate", 'Basic realm="Live Translator"')], "text/plain")
        path, _, query = self.path.partition("?")
        method = self.command
        call = re.fullmatch(r"/calls/(\d+)", path)
        try:
            if method == "GET" and path in PAGES:
                with open(os.path.join(ROOT, PAGES[path]), "rb") as f:
                    page = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                return self.wfile.write(page)

            if method == "POST" and path == "/token":
                data = self.json_body()
                if data.get("lang") not in LANGS:
                    return self.reply(400, {"error": "unsupported language"})
                if data.get("engine") == "soniox":
                    if not os.environ.get("SONIOX_API_KEY"):
                        return self.reply(400, {"error": "Soniox is not set up on this server (SONIOX_API_KEY is missing)"})
                    return self.reply(*mint_soniox_token())
                return self.reply(*mint_openai_token(data["lang"], bool(data.get("original"))))

            if method == "POST" and path == "/tutor":
                history = self.json_body().get("messages")
                if not valid_turns(history, 20):
                    return self.reply(400, {"error": "messages must be a list of user/assistant turns"})
                return self.reply(*ask_tutor(history))

            chat = re.fullmatch(r"/chats(?:/(\d+))?", path)
            if chat:  # saved tutor conversations
                chat_id = chat.group(1) and int(chat.group(1))
                if method == "GET" and not chat_id:
                    rows = db.execute("SELECT id, started_at, messages FROM chats ORDER BY id DESC").fetchall()
                    return self.reply(200, [{"id": r["id"], "started_at": r["started_at"],
                                             "preview": json.loads(r["messages"])[0]["content"][:60]} for r in rows])
                if method == "GET":
                    row = db.execute("SELECT * FROM chats WHERE id = ?", (chat_id,)).fetchone()
                    if not row:
                        return self.reply(404, {"error": "chat not found"})
                    return self.reply(200, {**dict(row), "messages": json.loads(row["messages"])})
                if method in ("POST", "PUT"):
                    turns = self.json_body().get("messages")
                    if not valid_turns(turns, 1000):
                        return self.reply(400, {"error": "messages must be a list of user/assistant turns"})
                    if method == "POST" and not chat_id:
                        cur = db.execute("INSERT INTO chats (started_at, messages) VALUES (?, ?)", (now(), json.dumps(turns)))
                        db.commit()
                        return self.reply(201, {"id": cur.lastrowid})
                    if method == "PUT" and chat_id:
                        cur = db.execute("UPDATE chats SET messages = ? WHERE id = ?", (json.dumps(turns), chat_id))
                        db.commit()
                        return self.reply(200, {"ok": True}) if cur.rowcount else self.reply(404, {"error": "chat not found"})

            if method == "GET" and path == "/speak":
                return self.reply(200, tts_chars())

            if method == "POST" and path == "/speak":
                if not os.environ.get("AZURE_SPEECH_KEY"):
                    return self.reply(501, {"error": "AZURE_SPEECH_KEY is not set; the page uses the browser voice"})
                text = self.json_body().get("text")
                if not isinstance(text, str) or not 0 < len(text) <= 1000:
                    return self.reply(400, {"error": "text must be 1-1000 characters"})
                status, audio = speak_katja(text)
                if status != 200:
                    return self.reply(status, audio)
                # ponytail: counts the text we send; Azure's own meter may differ slightly
                return self.reply(200, audio, [("X-Chars-This-Month", str(tts_chars(len(text))["chars"]))], "audio/mpeg")

            if method == "GET" and path == "/calls":
                q = f"%{parse_qs(query).get('q', [''])[0]}%"
                rows = db.execute(
                    """SELECT id, started_at, ended_at, lang, title, cost, substr(translation, 1, 140) AS preview
                       FROM calls WHERE translation LIKE ? OR original LIKE ? OR title LIKE ? ORDER BY id DESC""",
                    (q, q, q),
                ).fetchall()
                return self.reply(200, [dict(r) for r in rows])

            if method == "POST" and path == "/calls":
                lang = self.json_body().get("lang")
                if lang not in LANGS:
                    return self.reply(400, {"error": "unsupported language"})
                t = now()
                cur = db.execute("INSERT INTO calls (started_at, ended_at, lang) VALUES (?, ?, ?)", (t, t, lang))
                db.commit()
                return self.reply(201, {"id": cur.lastrowid})

            if call:
                call_id = int(call.group(1))
                if method == "GET":
                    row = db.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
                    if not row:
                        return self.reply(404, {"error": "call not found"})
                    return self.reply(200, {**dict(row), "marks": json.loads(row["marks"])})
                if method == "PUT":
                    data = self.json_body()
                    if "title" in data:  # rename only; the transcript is left alone
                        if not isinstance(data["title"], str):
                            return self.reply(400, {"error": "title must be text"})
                        cur = db.execute("UPDATE calls SET title = ? WHERE id = ?", (data["title"].strip()[:200], call_id))
                        db.commit()
                        return self.reply(200, {"ok": True}) if cur.rowcount else self.reply(404, {"error": "call not found"})
                    original, translation = data.get("original", ""), data.get("translation", "")
                    marks, cost = data.get("marks", []), data.get("cost", 0)
                    if type(cost) not in (int, float) or cost < 0:
                        return self.reply(400, {"error": "cost must be a number"})
                    if not isinstance(original, str) or not isinstance(translation, str):
                        return self.reply(400, {"error": "original and translation must be text"})
                    if not (isinstance(marks, list) and all(
                            isinstance(m, list) and len(m) == 2 and all(type(n) is int for n in m) for m in marks)):
                        return self.reply(400, {"error": "marks must be a list of number pairs"})
                    cur = db.execute(
                        "UPDATE calls SET original = ?, translation = ?, marks = ?, cost = ?, ended_at = ? WHERE id = ?",
                        (original, translation, json.dumps(marks), cost, now(), call_id),
                    )
                    db.commit()
                    return self.reply(200, {"ok": True}) if cur.rowcount else self.reply(404, {"error": "call not found"})
                if method == "DELETE":
                    db.execute("DELETE FROM calls WHERE id = ?", (call_id,))
                    db.commit()
                    return self.reply(200, {"ok": True})

            self.reply(404, {"error": "not found"})
        except ValueError as e:  # includes malformed JSON
            self.reply(400, {"error": str(e)})

    do_GET = do_POST = do_PUT = do_DELETE = route


if __name__ == "__main__":
    os.environ["OPENAI_API_KEY"]  # fail now rather than on the first call
    if PUBLIC_HOST and not PASSWORD:
        raise SystemExit("PUBLIC_HOST is set, so APP_PASSWORD is required: without it anyone could use the API key")
    open_db(os.path.join(ROOT, "calls.db"))
    print(f"http://localhost:{PORT}")
    # Binds to localhost only; on a server an HTTPS proxy or tunnel forwards to it.
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
