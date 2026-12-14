#!/usr/bin/env python3
"""Server, scheduler, and JSON API for a personal BYUI Surplus app."""

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from byui_surplus_scraper import BASE_URL, scrape
from byui_surplus_watch import diff, load_state, save_state

ROOT = Path(__file__).resolve().parent
WEB_ROOT = ROOT / "web"
STATE_FILE = Path(os.environ.get("SURPLUS_STATE", ROOT / "surplus_state.json"))
CHANGES_FILE = Path(os.environ.get("SURPLUS_CHANGES", ROOT / "surplus_changes.json"))
FEEDBACK_DB = Path(os.environ.get("SURPLUS_FEEDBACK_DB", ROOT / "surplus_feedback.sqlite3"))
INTERVAL_SECONDS = int(os.environ.get("SURPLUS_INTERVAL", str(4 * 60 * 60)))
API_TOKEN = os.environ.get("SURPLUS_API_TOKEN", "")
HOST = os.environ.get("SURPLUS_HOST", "0.0.0.0")
PORT = int(os.environ.get("SURPLUS_PORT", "8080"))
AI_PROVIDER = os.environ.get("SURPLUS_AI", "ollama").lower()
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434/api/generate")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "gemma3:1b")
OLLAMA_EMBED_URL = os.environ.get("OLLAMA_EMBED_URL", "http://127.0.0.1:11434/api/embed")
OLLAMA_EMBED_MODEL = os.environ.get("OLLAMA_EMBED_MODEL", "nomic-embed-text")
AI_MAX_ITEMS = int(os.environ.get("SURPLUS_AI_MAX_ITEMS", "5"))
AI_TIMEOUT = int(os.environ.get("SURPLUS_AI_TIMEOUT", "45"))


def now():
    return datetime.now(timezone.utc).isoformat()


def read_changes():
    if not CHANGES_FILE.exists():
        return []
    try:
        return json.loads(CHANGES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []


def write_changes(changes):
    CHANGES_FILE.write_text(json.dumps(changes[-500:], indent=2), encoding="utf-8")


def init_feedback_db():
    with sqlite3.connect(FEEDBACK_DB) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS feedback (
                item_number TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                importance INTEGER NOT NULL DEFAULT 5,
                reason TEXT NOT NULL DEFAULT '',
                item_text TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS favorites (
                item_number TEXT PRIMARY KEY,
                item_text TEXT NOT NULL,
                saved_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS ai_cache (
                cache_key TEXT PRIMARY KEY,
                score INTEGER NOT NULL,
                explanation TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)


def tokens(text):
    return re.findall(r"[a-z0-9]{3,}", (text or "").lower())


def item_text(item):
    return " ".join(str(item.get(key, "")) for key in
                     ("description", "condition", "unit_of_measure", "sale_type"))


def ai_profile():
    with sqlite3.connect(FEEDBACK_DB) as db:
        rows = db.execute("SELECT item_number, importance, reason, item_text FROM feedback").fetchall()
    return [{"item_number": number, "rating": importance, "reason": reason, "listing": text}
            for number, importance, reason, text in rows]


def ai_status():
    return {"mode": "ollama" if AI_PROVIDER == "ollama" else "basic",
            "model": OLLAMA_EMBED_MODEL if AI_PROVIDER == "ollama" else None,
            "feedback_count": len(ai_profile()),
            "ready": AI_PROVIDER == "ollama" and len(ai_profile()) >= 3}


def embedding_scores(items, profile):
    """Score listings by similarity to the user's rated listings."""
    if AI_PROVIDER != "ollama" or len(profile) < 3:
        return {}
    texts = [item_text(item) for item in items]
    texts.extend(row["listing"] + " Reason: " + row["reason"] for row in profile)
    body = json.dumps({"model": OLLAMA_EMBED_MODEL, "input": texts}).encode()
    request = urllib.request.Request(OLLAMA_EMBED_URL, data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=AI_TIMEOUT) as response:
            vectors = json.loads(response.read().decode("utf-8"))["embeddings"]
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return {}

    listing_vectors = vectors[:len(items)]
    profile_vectors = vectors[len(items):]
    result = {}
    for item, vector in zip(items, listing_vectors):
        matches = []
        for row, rated_vector in zip(profile, profile_vectors):
            similarity = sum(a * b for a, b in zip(vector, rated_vector))
            matches.append((similarity, row))
        matches.sort(key=lambda pair: pair[0], reverse=True)
        matches = [pair for pair in matches[:5] if pair[0] > 0.25]
        if not matches:
            continue
        weights = [max(similarity, 0.01) ** 3 for similarity, _ in matches]
        weighted_rating = sum(weight * row["rating"] for weight, (_, row) in zip(weights, matches)) / sum(weights)
        score = round(max(0, min(100, (weighted_rating - 1) / 9 * 100)), 1)
        best_similarity, best = matches[0]
        explanation = f"Similar to a listing you rated {best['rating']}/10"
        if best["reason"]:
            explanation += f" ({best['reason']})"
        result[item["item_number"]] = {"score": score, "explanation": explanation}
    return result


def ollama_score(item, profile):
    if AI_PROVIDER != "ollama" or len(profile) < 3:
        return None
    profile_hash = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    cache_key = hashlib.sha256((item_text(item) + profile_hash).encode()).hexdigest()
    init_feedback_db()
    with sqlite3.connect(FEEDBACK_DB) as db:
        cached = db.execute("SELECT score, explanation FROM ai_cache WHERE cache_key=?", (cache_key,)).fetchone()
    if cached:
        return {"score": cached[0], "explanation": cached[1]}

    prompt = """You are a personal shopping preference scorer. Learn only from the user's examples.
Return JSON with an integer score from 0 to 100 and one short explanation. Do not invent facts.
User feedback examples:
{examples}
Listing to score:
{listing}
JSON shape: {{\"score\": 0, \"explanation\": \"short reason\"}}""".format(
        examples=json.dumps(profile[-40:], ensure_ascii=False),
        listing=json.dumps({"description": item.get("description"), "condition": item.get("condition"),
                            "price": item.get("price_text"), "sale_type": item.get("sale_type"),
                            "unit": item.get("unit_of_measure")}, ensure_ascii=False))
    body = json.dumps({"model": OLLAMA_MODEL, "prompt": prompt, "stream": False,
                       "format": "json",
                       "options": {"temperature": 0}}).encode()
    request = urllib.request.Request(OLLAMA_URL, data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=AI_TIMEOUT) as response:
            result = json.loads(response.read().decode("utf-8"))
        parsed = json.loads(result.get("response", "{}"))
        score = max(0, min(100, int(parsed["score"])))
        explanation = str(parsed["explanation"])[:300]
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return None
    with sqlite3.connect(FEEDBACK_DB) as db:
        db.execute("INSERT OR REPLACE INTO ai_cache(cache_key,score,explanation,updated_at) VALUES(?,?,?,?)",
                   (cache_key, score, explanation, now()))
    return {"score": score, "explanation": explanation}


def recommendations(items):
    init_feedback_db()
    with sqlite3.connect(FEEDBACK_DB) as db:
        rows = db.execute("SELECT item_number, label, importance, reason, item_text FROM feedback").fetchall()

    weights = defaultdict(float)
    feedback_by_item = {}
    for number, label, importance, reason, text_value in rows:
        feedback_by_item[number] = {"label": label, "importance": importance, "reason": reason}
        direction = (int(importance) - 5.5) / 4.5
        strength = direction * (0.5 + abs(direction) / 2)
        for token in set(tokens(text_value)):
            weights[token] += strength

    with sqlite3.connect(FEEDBACK_DB) as db:
        favorite_numbers = {row[0] for row in db.execute("SELECT item_number FROM favorites")}
    profile = ai_profile()
    embedding_results = embedding_scores(items, profile)
    result = []
    for index, item in enumerate(items):
        present = set(tokens(item_text(item)))
        evidence = sorted(((weights[token], token) for token in present if weights[token]), reverse=True)
        raw = sum(value for value, _ in evidence)
        score = round(50 + 50 * __import__("math").tanh(raw / 4), 1) if evidence else 50.0
        if evidence:
            positives = [token for value, token in evidence if value > 0][:3]
            negatives = [token for value, token in evidence if value < 0][:3]
            explanation = (f"Matches your interest in {', '.join(positives)}." if positives else
                           f"Matches words you have not liked: {', '.join(negatives)}.")
        else:
            explanation = "Give this listing feedback to start teaching the model."
        enriched = dict(item)
        enriched["interest_score"] = score
        enriched["interest_explanation"] = explanation
        enriched["feedback"] = feedback_by_item.get(item["item_number"])
        enriched["favorite"] = item["item_number"] in favorite_numbers
        ai_result = embedding_results.get(item["item_number"])
        if ai_result:
            enriched["interest_score"] = ai_result["score"]
            enriched["interest_explanation"] = "AI: " + ai_result["explanation"]
        result.append(enriched)
    return sorted(result, key=lambda item: item["interest_score"], reverse=True)


def save_feedback(payload):
    number = str(payload.get("item_number", "")).strip()
    if not number:
        raise ValueError("item_number is required")
    importance = max(1, min(10, int(payload.get("importance", 5))))
    label = "interest"
    reason = ""
    text_value = str(payload.get("item_text", ""))[:2000]
    init_feedback_db()
    with sqlite3.connect(FEEDBACK_DB) as db:
        if payload.get("clear"):
            db.execute("DELETE FROM feedback WHERE item_number=?", (number,))
            return
        db.execute("""INSERT INTO feedback(item_number,label,importance,reason,item_text,updated_at)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(item_number) DO UPDATE SET
                     label=excluded.label, importance=excluded.importance, reason=excluded.reason,
                     item_text=excluded.item_text, updated_at=excluded.updated_at""",
                   (number, label, importance, reason, text_value, now()))


def save_favorite(payload):
    number = str(payload.get("item_number", "")).strip()
    if not number:
        raise ValueError("item_number is required")
    init_feedback_db()
    with sqlite3.connect(FEEDBACK_DB) as db:
        if payload.get("favorite", True):
            db.execute("INSERT OR REPLACE INTO favorites(item_number,item_text,saved_at) VALUES(?,?,?)",
                       (number, str(payload.get("item_text", ""))[:2000], now()))
        else:
            db.execute("DELETE FROM favorites WHERE item_number=?", (number,))


def run_scrape():
    items = scrape()
    scraped_at = now()
    previous = load_state(STATE_FILE)
    changes = read_changes()
    if previous is not None:
        added, removed, changed = diff(previous.get("items", []), items)
        if added or removed or changed:
            changes.append({"scraped_at": scraped_at, "added": added,
                            "removed": removed, "changed": changed})
            write_changes(changes)
    save_state(STATE_FILE, items, scraped_at)


def scheduler():
    while True:
        try:
            run_scrape()
        except Exception as exc:
            print(f"scrape failed: {exc}", flush=True)
        time.sleep(INTERVAL_SECONDS)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(WEB_ROOT), **kwargs)

    def authorized(self):
        if not API_TOKEN:
            return True
        token = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        return self.headers.get("Authorization") == f"Bearer {API_TOKEN}" or token == API_TOKEN

    def send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/api/") and not self.authorized():
            self.send_json({"error": "unauthorized"}, 401)
            return
        if path == "/api/items":
            self.send_json(load_state(STATE_FILE) or {"items": [], "count": 0})
        elif path == "/api/recommendations":
            state = load_state(STATE_FILE) or {"items": [], "count": 0}
            try:
                payload = {**state, "items": recommendations(state.get("items", []))}
                payload["ai_status"] = ai_status()
                self.send_json(payload)
            except Exception as exc:
                print(f"recommendations failed: {exc!r}", flush=True)
                self.send_json({"error": "recommendations unavailable"}, 500)
        elif path == "/api/changes":
            self.send_json({"changes": read_changes()})
        elif path == "/api/status":
            state = load_state(STATE_FILE) or {}
            self.send_json({"scraped_at": state.get("scraped_at"),
                            "count": state.get("count", 0),
                            "interval_hours": INTERVAL_SECONDS / 3600,
                            "ai_status": ai_status()})
        else:
            super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        if path.startswith("/api/") and not self.authorized():
            self.send_json({"error": "unauthorized"}, 401)
            return
        if path != "/api/feedback":
            if path == "/api/favorites":
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    save_favorite(json.loads(self.rfile.read(length)))
                    self.send_json({"ok": True})
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    self.send_json({"error": str(exc)}, 400)
                return
            self.send_json({"error": "not found"}, 404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            save_feedback(json.loads(self.rfile.read(length)))
            self.send_json({"ok": True})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.send_json({"error": str(exc)}, 400)


if __name__ == "__main__":
    init_feedback_db()
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"BYUI Surplus app listening on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
