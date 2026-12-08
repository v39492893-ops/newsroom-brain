
import os
import json
import sqlite3
import urllib.request
import urllib.parse
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, render_template

app = Flask(__name__)

DB_PATH = os.environ.get("DB_PATH", "newsroom.db")
GNEWS_KEY = os.environ.get("GNEWS_KEY", "")
GEMINI_KEY = os.environ.get("GEMINI_KEY", "")
GEMINI_MODEL = "gemini-2.5-flash"


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                url TEXT,
                source TEXT,
                category TEXT,
                score INTEGER,
                verdict TEXT,
                why TEXT,
                reasons TEXT,
                script TEXT,
                status TEXT DEFAULT 'pending',
                created_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS api_cache (
                cache_key TEXT PRIMARY KEY,
                data TEXT,
                created_at TEXT
            )
        """)


init_db()


def api_get(url):
    req = urllib.request.Request(
        url, headers={"User-Agent": "NewsroomBrain/1.0"}
    )
    with urllib.request.urlopen(req, timeout=25) as response:
        return json.loads(response.read().decode("utf-8"))


def api_post(url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.loads(response.read().decode("utf-8"))


def get_cached():
    with db() as conn:
        row = conn.execute(
            "SELECT data, created_at FROM api_cache WHERE cache_key='stories'"
        ).fetchone()

    if row:
        created = datetime.fromisoformat(row["created_at"])
        if datetime.utcnow() - created < timedelta(minutes=30):
            return json.loads(row["data"])
    return None


def save_cache(stories):
    with db() as conn:
        conn.execute("""
            INSERT OR REPLACE INTO api_cache
            (cache_key, data, created_at) VALUES (?, ?, ?)
        """, ("stories", json.dumps(stories, ensure_ascii=False),
              datetime.utcnow().isoformat()))


def fetch_news():
    if not GNEWS_KEY:
        raise ValueError("GNews API Key नहीं मिली। Render में GNEWS_KEY सेट करें।")

    params = urllib.parse.urlencode({
        "lang": "hi",
        "country": "in",
        "max": 5,
        "apikey": GNEWS_KEY
    })
    url = "https://gnews.io/api/v4/top-headlines?" + params
    data = api_get(url)
    return data.get("articles", [])


def analyze_news(articles):
    if not GEMINI_KEY:
        raise ValueError("Gemini API Key नहीं मिली। Render में GEMINI_KEY सेट करें।")

    prompt = """
तुम एक Hindi Instagram Newsroom Editor हो।
नीचे दिए गए समाचारों का विश्लेषण करो।
केवल दिए गए title, description और source की जानकारी इस्तेमाल करो।
कोई तथ्य, घटना, आंकड़ा या दावा अपनी तरफ से मत जोड़ो।

हर समाचार के लिए JSON में ये fields दो:
title, url, source, category,
score (0 से 100 तक integer),
verdict ("MAKE" या "SKIP"),
why (छोटा हिंदी कारण),
reasons (ठीक 2 हिंदी कारणों की array),
script (ठीक 4 पंक्तियों की हिंदी Reel Script, पहली पंक्ति Hook हो)।

अगर खबर अधूरी या अस्पष्ट हो तो score कम रखो।
भ्रामक या अपुष्ट दावे मत बनाओ।
केवल valid JSON लौटाओ। Format:
{"stories":[{...}]}

समाचार:
""" + json.dumps(articles, ensure_ascii=False)

    url = (
        "https://generativelanguage.googleapis.com/v1beta/models/"
        + GEMINI_MODEL + ":generateContent?key="
        + urllib.parse.quote(GEMINI_KEY)
    )

    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.3
        }
    }

    result = api_post(url, payload)
    text = result["candidates"][0]["content"]["parts"][0]["text"]
    parsed = json.loads(text)
    stories = parsed.get("stories", [])

    for story in stories:
        story["score"] = max(0, min(100, int(story.get("score", 0))))
        story["verdict"] = (
            "MAKE" if story.get("verdict") == "MAKE" else "SKIP"
        )
        story["reasons"] = story.get("reasons", [])[:2]
        story["script"] = story.get("script", "")

    return stories


def get_stories():
    cached = get_cached()
    if cached is not None:
        return cached

    articles = fetch_news()
    stories = analyze_news(articles)
    save_cache(stories)
    return stories


@app.route("/")
def home():
    return render_template("index.html")


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "app": "Newsroom Brain"})


@app.route("/api/stories")
def stories_api():
    try:
        stories = get_stories()
        return jsonify({"stories": stories})
    except urllib.error.HTTPError as e:
        message = e.read().decode("utf-8", errors="replace")
        if e.code == 429:
            return jsonify({"error": "API की सीमा पूरी हो गई है। थोड़ी देर बाद कोशिश करें।"}), 429
        if e.code in (400, 403):
            return jsonify({"error": "API Key या API अनुमति में समस्या है। अपनी Keys जाँचें।"}), e.code
        return jsonify({"error": "API Error: " + message[:300]}), e.code
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/action", methods=["POST"])
def action():
    data = request.get_json(silent=True) or {}
    title = data.get("title", "").strip()
    status = data.get("status", "")

    if not title or status not in ("approved", "held"):
        return jsonify({"error": "गलत कहानी या Action"}), 400

    with db() as conn:
        conn.execute("""
            INSERT INTO stories
            (title, url, source, category, score, verdict, why,
             reasons, script, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            title, data.get("url", ""), data.get("source", ""),
            data.get("category", ""), int(data.get("score", 0)),
            data.get("verdict", ""), data.get("why", ""),
            json.dumps(data.get("reasons", []), ensure_ascii=False),
            data.get("script", ""), status, datetime.utcnow().isoformat()
        ))

    return jsonify({"success": True, "status": status})


@app.route("/api/history")
def history():
    with db() as conn:
        rows = conn.execute("""
            SELECT * FROM stories ORDER BY id DESC LIMIT 100
        """).fetchall()

    items = []
    for row in rows:
        item = dict(row)
        item["reasons"] = json.loads(item["reasons"] or "[]")
        items.append(item)

    return jsonify({"history": items})


@app.route("/api/analytics")
def analytics():
    with db() as conn:
        rows = conn.execute("""
            SELECT status, COUNT(*) AS total, AVG(score) AS average
            FROM stories GROUP BY status
        """).fetchall()

    result = {
        "approved": 0, "held": 0, "average_score": 0
    }
    total_score = 0
    total_count = 0

    for row in rows:
        result[row["status"]] = row["total"]
        total_score += (row["average"] or 0) * row["total"]
        total_count += row["total"]

    if total_count:
        result["average_score"] = round(total_score / total_count, 1)

    return jsonify(result)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
