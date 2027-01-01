import base64
import json
import base64
import logging
import os
import sqlite3
import unicodedata
import uuid
from datetime import datetime, timezone
from difflib import get_close_matches
from functools import wraps
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "plant_lab.sqlite3"
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}
MAX_UPLOAD_BYTES = 8 * 1024 * 1024
LOGIN_USERNAME = "Pemina"
LOGIN_PASSWORD = "Plant@2506"
LOGIN_ENDPOINT = "/api/login"

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY", "change-this-secret-in-production"),
    MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)
app.logger.setLevel(logging.INFO)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def hash_password(password):
    return generate_password_hash(password)


def check_password(password, encoded):
    try:
        return check_password_hash(encoded, password)
    except (TypeError, ValueError):
        return False


def init_db():
    connection = db()
    connection.executescript("""
        CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, is_admin INTEGER DEFAULT 0, created_at TEXT NOT NULL, last_seen TEXT);
        CREATE TABLE IF NOT EXISTS detections (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, image_name TEXT, image_path TEXT, language TEXT NOT NULL, question TEXT, result_json TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS chats (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, title TEXT DEFAULT 'Plant care chat', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS weather_searches (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, location TEXT NOT NULL, latitude REAL, longitude REAL, result_json TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE);
        CREATE TABLE IF NOT EXISTS contacts (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT NOT NULL, email TEXT NOT NULL, subject TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL);
        CREATE TABLE IF NOT EXISTS feedback (id INTEGER PRIMARY KEY, user_id INTEGER, name TEXT NOT NULL, rating INTEGER NOT NULL, title TEXT NOT NULL, review TEXT NOT NULL, category TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL);
        CREATE TABLE IF NOT EXISTS reviews (id INTEGER PRIMARY KEY, user_id INTEGER, rating INTEGER NOT NULL, title TEXT NOT NULL, review TEXT NOT NULL, created_at TEXT NOT NULL, FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE SET NULL);
        CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages(chat_id);
    """)
    # Ensure the requested primary account exists on every application start.
    # The stored value is always a Werkzeug hash; existing history is preserved.
    default_user = LOGIN_USERNAME
    default_password = LOGIN_PASSWORD
    admin_name = os.getenv("ADMIN_USERNAME", "admin")
    admin_password = os.getenv("ADMIN_PASSWORD", "Admin@2506")
    for username, password, is_admin in ((default_user, default_password, 0), (admin_name, admin_password, 1)):
        existing_user = connection.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if not existing_user:
            connection.execute("INSERT INTO users(username,password_hash,is_admin,created_at) VALUES(?,?,?,?)", (username, hash_password(password), is_admin, now()))
        elif not check_password(password, existing_user["password_hash"]):
            connection.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(password), existing_user["id"]))
    # Migrate an old demo account without losing its user-owned records.
    primary = connection.execute("SELECT id FROM users WHERE username = ?", (LOGIN_USERNAME,)).fetchone()
    legacy = connection.execute("SELECT id FROM users WHERE LOWER(username) = ?", ("demo",)).fetchone()
    if legacy and primary and legacy["id"] != primary["id"]:
        for table in ("detections", "chats", "weather_searches", "contacts", "feedback", "reviews"):
            connection.execute(f"UPDATE {table} SET user_id = ? WHERE user_id = ?", (primary["id"], legacy["id"]))
        connection.execute("DELETE FROM users WHERE id = ?", (legacy["id"],))
    elif legacy and not primary:
        connection.execute("UPDATE users SET username = ?, password_hash = ?, is_admin = 0 WHERE id = ?", (LOGIN_USERNAME, hash_password(LOGIN_PASSWORD), legacy["id"]))
    connection.commit()
    connection.close()


def current_user():
    user_id = session.get("user_id")
    if not user_id:
        return None
    connection = db()
    user = connection.execute("SELECT id, username, is_admin FROM users WHERE id = ?", (user_id,)).fetchone()
    connection.close()
    return user


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return jsonify(success=False, error="Authentication required"), 401
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            return jsonify(success=False, error="Authentication required"), 401
        if not user["is_admin"]:
            return jsonify(success=False, error="Admin access required"), 403
        return view(*args, **kwargs)
    return wrapped


def json_body():
    return request.get_json(silent=True) or {}


def gemini(prompt, image_bytes=None, mime_type="image/jpeg"):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None, "AI service is not configured. Add GEMINI_API_KEY to .env."
    parts = [{"text": prompt}]
    if image_bytes:
        parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}})
    try:
        response = requests.post(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent",
            params={"key": api_key}, json={"contents": [{"parts": parts}], "generationConfig": {"temperature": 0.2}}, timeout=45,
        )
        response.raise_for_status()
        data = response.json()
        return data["candidates"][0]["content"]["parts"][0]["text"], None
    except (requests.RequestException, KeyError, IndexError, TypeError, ValueError) as exc:
        app.logger.exception("AI service request failed")
        return None, f"AI service request failed: {exc}"


def save_record(table, fields, values):
    connection = db()
    marks = ",".join("?" for _ in fields)
    cursor = connection.execute(f"INSERT INTO {table}({','.join(fields)}) VALUES({marks})", values)
    connection.commit()
    record_id = cursor.lastrowid
    connection.close()
    return record_id


@app.after_request
def no_cache(response):
    if request.path.startswith("/api/") or request.path in {"/", "/admin"}:
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def index():
    return render_template(
        "index.html",
        login_endpoint=LOGIN_ENDPOINT,
    )


@app.get("/admin")
def admin_page():
    user = current_user()
    if not user:
        return redirect(url_for("index"))
    if not user["is_admin"]:
        return "Admin access required", 403
    return render_template("admin.html", username=user["username"])


@app.get("/uploads/<path:filename>")
@login_required
def uploaded_file(filename):
    return send_from_directory(UPLOAD_DIR, filename)


@app.post("/api/login")
def login():
    data = json_body()
    username = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    connection = None
    try:
        connection = db()
        user = connection.execute("SELECT * FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
        matches = bool(user and check_password(password, user["password_hash"]))
        app.logger.info("Login attempt username=%r password_present=%s user_found=%s password_match=%s", username, bool(password), bool(user), matches)
        if not matches:
            return jsonify(success=False, error="Incorrect username or password."), 401
        connection.execute("UPDATE users SET last_seen = ? WHERE id = ?", (now(), user["id"]))
        connection.commit()
        session.clear()
        session["user_id"] = user["id"]
        app.logger.info("Login succeeded username=%r user_id=%s", user["username"], user["id"])
        session.permanent = True
        return jsonify(success=True, username=user["username"], is_admin=bool(user["is_admin"]), redirect=url_for("index", _anchor="home"))
    except Exception:
        app.logger.exception("Login backend error username=%r password_present=%s", username, bool(password))
        return jsonify(success=False, error="Login service error. Please try again."), 500
    finally:
        if connection is not None:
            connection.close()


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(success=True)


@app.get("/api/me")
@app.get("/api/session")
def me():
    user = current_user()
    return jsonify(authenticated=bool(user), username=user["username"] if user else None, is_admin=bool(user["is_admin"]) if user else False)


@app.post("/api/detect")
@login_required
def detect():
    image = request.files.get("image")
    language = request.form.get("language", "English")
    if not image or not image.filename or Path(image.filename).suffix.lower().lstrip(".") not in ALLOWED_EXTENSIONS:
        return jsonify(success=False, error="Please upload a PNG, JPG, JPEG, or WEBP image."), 400
    image_bytes = image.read()
    if not image_bytes or len(image_bytes) > MAX_UPLOAD_BYTES:
        return jsonify(success=False, error="Image must be between 1 byte and 8 MB."), 400
    filename = f"{uuid.uuid4().hex}{Path(secure_filename(image.filename)).suffix.lower() or '.jpg'}"
    (UPLOAD_DIR / filename).write_bytes(image_bytes)
    language_name = "Tamil" if language.lower().startswith("tamil") else "English"
    prompt = f"""Act as a cautious agricultural plant pathologist. Analyze this plant image and answer in {language_name}. Never invent a diagnosis. If unclear, say that the image is inconclusive and recommend another clear photo. Return ONLY valid JSON with keys plant_name, disease_name, status, confidence, description, symptoms, causes, effects, treatment_steps, prevention, recommendations, uncertain. Arrays must be short strings."""
    answer, error = gemini(prompt, image_bytes, image.mimetype or "image/jpeg")
    if error:
        return jsonify(success=False, error=error), 503
    try:
        result = json.loads(answer.replace("```json", "").replace("```", "").strip())
    except json.JSONDecodeError:
        result = {"plant_name": "Review required", "disease_name": "Inconclusive", "status": "Uncertain", "confidence": "Uncertain", "description": answer, "symptoms": [], "causes": [], "effects": [], "treatment_steps": [], "prevention": [], "recommendations": [], "uncertain": True}
    user = current_user()
    record_id = save_record("detections", ["user_id", "image_name", "image_path", "language", "question", "result_json", "created_at"], [user["id"], secure_filename(image.filename), filename, language_name, "", json.dumps(result, ensure_ascii=False), now()])
    return jsonify(success=True, id=record_id, image_url=f"/uploads/{filename}", result=result)


@app.post("/api/chats")
@login_required
def create_chat():
    title = str(json_body().get("title", "New conversation")).strip()[:80] or "New conversation"
    user = current_user()
    chat_id = save_record("chats", ["user_id", "title", "created_at", "updated_at"], [user["id"], title, now(), now()])
    return jsonify(success=True, chat_id=chat_id, title=title)


@app.post("/api/chat")
@login_required
def chat():
    data = json_body()
    message = str(data.get("message", "")).strip()[:2000]
    language = str(data.get("language", "English"))
    if not message:
        return jsonify(success=False, error="Message cannot be empty."), 400
    user = current_user()
    connection = db()
    chat_id = data.get("chat_id")
    chat_row = connection.execute("SELECT id FROM chats WHERE id = ? AND user_id = ?", (chat_id, user["id"])).fetchone() if chat_id else None
    if not chat_row:
        cursor = connection.execute("INSERT INTO chats(user_id,title,created_at,updated_at) VALUES(?,?,?,?)", (user["id"], message[:60], now(), now()))
        chat_id = cursor.lastrowid
    history = connection.execute("SELECT role,content FROM messages WHERE chat_id = ? ORDER BY id DESC LIMIT 12", (chat_id,)).fetchall()
    connection.execute("INSERT INTO messages(chat_id,role,content,created_at) VALUES(?,?,?,?)", (chat_id, "user", message, now()))
    connection.commit()
    connection.close()
    transcript = "\n".join(f"{row['role']}: {row['content']}" for row in reversed(history))
    prompt = f"You are Plant Lab's careful agricultural assistant. Answer in {'Tamil' if language.lower().startswith('tamil') else 'English'}. Do not claim certainty without evidence. Conversation:\n{transcript}\nuser: {message}"
    answer, error = gemini(prompt)
    if error:
        return jsonify(success=False, error=error), 503
    connection = db()
    connection.execute("INSERT INTO messages(chat_id,role,content,created_at) VALUES(?,?,?,?)", (chat_id, "assistant", answer, now()))
    connection.execute("UPDATE chats SET updated_at = ? WHERE id = ?", (now(), chat_id))
    connection.commit()
    connection.close()
    return jsonify(success=True, chat_id=chat_id, answer=answer, reply=answer)


@app.get("/api/history")
@login_required
def history():
    user = current_user()
    connection = db()
    detections = []
    for row in connection.execute("SELECT id,image_name,image_path,language,result_json,created_at FROM detections WHERE user_id = ? ORDER BY id DESC", (user["id"],)):
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json"))
        detections.append(item)
    chats = [dict(row) for row in connection.execute("SELECT id,title,created_at,updated_at FROM chats WHERE user_id = ? ORDER BY updated_at DESC", (user["id"],))]
    weather = [dict(row) | {"result": json.loads(row["result_json"])} for row in connection.execute("SELECT id,location,result_json,created_at FROM weather_searches WHERE user_id = ? ORDER BY id DESC", (user["id"],))]
    connection.close()
    return jsonify(success=True, detections=detections, chats=chats, weather=weather)


@app.get("/api/chats/<int:chat_id>")
@login_required
def chat_messages(chat_id):
    user = current_user()
    connection = db()
    rows = connection.execute("SELECT m.* FROM messages m JOIN chats c ON c.id=m.chat_id WHERE c.id=? AND c.user_id=? ORDER BY m.id", (chat_id, user["id"])).fetchall()
    connection.close()
    return jsonify(success=True, messages=[dict(row) for row in rows])


@app.delete("/api/history/<kind>/<int:record_id>")
@login_required
def delete_history(kind, record_id):
    table = {"detection": "detections", "chat": "chats", "weather": "weather_searches"}.get(kind)
    if not table:
        return jsonify(success=False, error="Invalid record type"), 400
    user = current_user()
    connection = db()
    cursor = connection.execute(f"DELETE FROM {table} WHERE id = ? AND user_id = ?", (record_id, user["id"]))
    connection.commit()
    connection.close()
    return jsonify(success=True, deleted=cursor.rowcount > 0)


WEATHER_CODES = {0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast", 45: "Fog", 48: "Depositing rime fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain", 80: "Rain showers", 81: "Rain showers", 82: "Heavy rain showers", 95: "Thunderstorm", 96: "Thunderstorm with hail", 99: "Thunderstorm with hail"}

TAMIL_NADU_LOCATIONS = {
    "ariyalur": (11.1401, 79.0786), "chengalpattu": (12.6819, 79.9888), "chennai": (13.0827, 80.2707),
    "coimbatore": (11.0168, 76.9558), "cuddalore": (11.7480, 79.7714), "dharmapuri": (12.1277, 78.1579),
    "dindigul": (10.3673, 77.9803), "erode": (11.3410, 77.7172), "kallakurichi": (11.7401, 78.9597),
    "kancheepuram": (12.8342, 79.7036), "kanchipuram": (12.8342, 79.7036), "karur": (10.9601, 78.0766),
    "krishnagiri": (12.5186, 78.2137), "madurai": (9.9252, 78.1198), "mayiladuthurai": (11.1035, 79.6520),
    "nagapattinam": (10.7672, 79.8449), "nagercoil": (8.1833, 77.4119), "kanniyakumari": (8.0883, 77.5385),
    "kanyakumari": (8.0883, 77.5385), "namakkal": (11.2194, 78.1677), "perambalur": (11.2320, 78.8801),
    "pudukkottai": (10.3833, 78.8001), "ramanathapuram": (9.3639, 78.8395), "ranipet": (12.9249, 79.3333),
    "salem": (11.6643, 78.1460), "sivaganga": (9.8433, 78.4809), "tenkasi": (8.9590, 77.3152),
    "thanjavur": (10.7870, 79.1378), "theni": (10.0104, 77.4768), "thoothukudi": (8.7642, 78.1348),
    "tuticorin": (8.7642, 78.1348), "tiruchirappalli": (10.7905, 78.7047), "trichy": (10.7905, 78.7047),
    "tirunelveli": (8.7139, 77.7567), "tirupathur": (12.4961, 78.5730), "tiruppur": (11.1085, 77.3411),
    "tiruvallur": (13.1439, 79.9089), "tiruvannamalai": (12.2253, 79.0747), "tiruvarur": (10.7727, 79.6368),
    "vellore": (12.9165, 79.1325), "viluppuram": (11.9401, 79.4861), "virudhunagar": (9.5851, 77.9579),
    "villupuram": (11.9401, 79.4861),
}
TAMIL_NADU_ALIASES = {
    "kovai": "coimbatore", "madras": "chennai", "trichinopoly": "tiruchirappalli", "thoothukkudi": "thoothukudi",
    "kumbakonam": "thanjavur", "vellore district": "vellore", "thirunelveli": "tirunelveli",
    "thiruvallur": "tiruvallur", "thiruvannamalai": "tiruvannamalai", "thiruvarur": "tiruvarur",
}
TAMIL_LOCATION_ALIASES = {
    "அரியலூர்": "ariyalur", "செங்கல்பட்டு": "chengalpattu", "சென்னை": "chennai", "கோயம்புத்தூர்": "coimbatore", "கடலூர்": "cuddalore", "தர்மபுரி": "dharmapuri", "திண்டுக்கல்": "dindigul", "ஈரோடு": "erode", "கள்ளக்குறிச்சி": "kallakurichi", "காஞ்சிபுரம்": "kancheepuram", "கரூர்": "karur", "கிருஷ்ணகிரி": "krishnagiri", "மதுரை": "madurai", "மயிலாடுதுறை": "mayiladuthurai", "நாகப்பட்டினம்": "nagapattinam", "கன்னியாகுமரி": "kanniyakumari", "நாமக்கல்": "namakkal", "பெரம்பலூர்": "perambalur", "புதுக்கோட்டை": "pudukkottai", "ராமநாதபுரம்": "ramanathapuram", "ராணிப்பேட்டை": "ranipet", "சேலம்": "salem", "சிவகங்கை": "sivaganga", "தென்காசி": "tenkasi", "தஞ்சாவூர்": "thanjavur", "தேனி": "theni", "தூத்துக்குடி": "thoothukudi", "திருச்சிராப்பள்ளி": "tiruchirappalli", "திருநெல்வேலி": "tirunelveli", "திருப்பத்தூர்": "tirupathur", "திருப்பூர்": "tiruppur", "திருவள்ளூர்": "tiruvallur", "திருவண்ணாமலை": "tiruvannamalai", "திருவாரூர்": "tiruvarur", "வேலூர்": "vellore", "விழுப்புரம்": "viluppuram", "விருதுநகர்": "virudhunagar",
    "கும்பகோணம்": "thanjavur", "கோவை": "coimbatore", "திருச்சி": "tiruchirappalli", "நாகர்கோவில்": "kanniyakumari"
}


def normalize_location(value):
    raw = " ".join(str(value or "").lower().split())
    if raw in TAMIL_LOCATION_ALIASES:
        return TAMIL_LOCATION_ALIASES[raw]
    value = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode().lower()
    return " ".join("".join(char if char.isalnum() else " " for char in value).split())


def location_candidates(location):
    normalized = normalize_location(location)
    candidates = [location]
    alias = TAMIL_NADU_ALIASES.get(normalized)
    if alias:
        candidates.append(alias)
    if normalized in TAMIL_NADU_LOCATIONS:
        candidates.append(normalized)
    else:
        close = get_close_matches(normalized, TAMIL_NADU_LOCATIONS, n=1, cutoff=0.82)
        if close:
            candidates.append(close[0])
    return list(dict.fromkeys(candidates))


def tamil_nadu_place(results):
    valid = [item for item in results if str(item.get("country_code", "IN")).upper() == "IN"]
    tamil = [item for item in valid if "tamil" in str(item.get("admin1", "")).lower() or "tamil" in str(item.get("admin2", "")).lower()]
    return (tamil or valid)[0] if (tamil or valid) else None


@app.get("/api/weather")
@login_required
def weather():
    location = request.args.get("location", "").strip()
    if not location:
        return jsonify(success=False, error="Enter a district, town, village, or city."), 400
    try:
        normalized = normalize_location(location)
        fallback_key = TAMIL_NADU_ALIASES.get(normalized, normalized)
        place = None
        suggestions = []
        resolution = "geocoded"
        if fallback_key in TAMIL_NADU_LOCATIONS:
            lat, lon = TAMIL_NADU_LOCATIONS[fallback_key]
            place = {"name": fallback_key.title(), "admin1": "Tamil Nadu", "country": "India", "latitude": lat, "longitude": lon}
            resolution = "Tamil Nadu district fallback"
        else:
            for candidate in location_candidates(location):
                geo_response = requests.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": candidate, "count": 10, "language": "en", "format": "json", "countryCode": "IN"}, timeout=15)
                geo_response.raise_for_status()
                results = geo_response.json().get("results", [])
                suggestions.extend(item.get("name") for item in results if item.get("name"))
                place = tamil_nadu_place(results)
                if place:
                    break
        if not place:
            suggestions = list(dict.fromkeys(suggestions))[:5]
            return jsonify(success=False, error="Location not found. Try a nearby town or district name.", suggestions=suggestions), 404
        lat, lon = float(place["latitude"]), float(place["longitude"])
        weather_response = requests.get("https://api.open-meteo.com/v1/forecast", params={"latitude": lat, "longitude": lon, "current": "temperature_2m,relative_humidity_2m,precipitation,cloud_cover,wind_speed_10m,weather_code", "hourly": "temperature_2m,relative_humidity_2m,precipitation_probability,precipitation,wind_speed_10m,weather_code", "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum", "forecast_days": 7, "forecast_hours": 24, "timezone": "auto"}, timeout=15)
        weather_response.raise_for_status()
        raw = weather_response.json()
        current = raw.get("current", {})
        hourly = raw.get("hourly", {})
        daily = raw.get("daily", {})
        hourly_forecast = [{"time": time, "temperature": temperature, "humidity": humidity, "rain_probability": probability, "precipitation": precipitation, "wind_speed": wind, "condition": WEATHER_CODES.get(code, "Weather data available")} for time, temperature, humidity, probability, precipitation, wind, code in zip(hourly.get("time", []), hourly.get("temperature_2m", []), hourly.get("relative_humidity_2m", []), hourly.get("precipitation_probability", []), hourly.get("precipitation", []), hourly.get("wind_speed_10m", []), hourly.get("weather_code", []))]
        forecast = [{"date": date, "weather_code": code, "condition": WEATHER_CODES.get(code, "Weather data available"), "max": high, "min": low, "rain_probability": probability, "rain": rain} for date, code, high, low, probability, rain in zip(daily.get("time", []), daily.get("weather_code", []), daily.get("temperature_2m_max", []), daily.get("temperature_2m_min", []), daily.get("precipitation_probability_max", []), daily.get("precipitation_sum", []))]
        result = {"place": place.get("name"), "admin1": place.get("admin1"), "country": place.get("country"), "latitude": lat, "longitude": lon, "resolution": resolution, "current": {"temperature": current.get("temperature_2m"), "humidity": current.get("relative_humidity_2m"), "precipitation": current.get("precipitation"), "cloud_cover": current.get("cloud_cover"), "wind_speed": current.get("wind_speed_10m"), "rain_probability": None, "condition": WEATHER_CODES.get(current.get("weather_code"), "Weather data available")}, "hourly": hourly_forecast, "forecast": forecast}
        save_record("weather_searches", ["user_id", "location", "latitude", "longitude", "result_json", "created_at"], [current_user()["id"], location, lat, lon, json.dumps(result), now()])
        return jsonify(success=True, result=result)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        app.logger.warning("Weather service unavailable for location=%r", location)
        return jsonify(success=False, error="The weather service is unavailable right now. Please try again."), 503


@app.post("/api/contact")
@login_required
def contact():
    data = json_body()
    required = ["name", "email", "subject", "message"]
    if any(not str(data.get(key, "")).strip() for key in required):
        return jsonify(success=False, error="Please complete every field."), 400
    user = current_user()
    save_record("contacts", ["user_id", "name", "email", "subject", "message", "created_at"], [user["id"], *[str(data[key]).strip()[:2000] for key in required], now()])
    return jsonify(success=True, message="Your message has been sent.")


@app.post("/api/feedback")
@login_required
def feedback():
    data = json_body()
    user = current_user()
    category = str(data.get("category", "General feedback")).strip()[:100]
    message = str(data.get("message", data.get("review", ""))).strip()[:3000]
    if not message:
        return jsonify(success=False, error="Please share your feedback."), 400
    save_record("feedback", ["user_id", "name", "rating", "title", "review", "category", "created_at"], [user["id"], user["username"], 0, "Feedback", message, category, now()])
    return jsonify(success=True, message="Thank you for your feedback.")


@app.get("/api/reviews")
@login_required
def reviews():
    connection = db()
    rows = connection.execute("SELECT r.*, u.username FROM reviews r LEFT JOIN users u ON u.id=r.user_id ORDER BY r.id DESC LIMIT 50").fetchall()
    connection.close()
    return jsonify(success=True, reviews=[dict(row) for row in rows])


@app.post("/api/reviews")
@login_required
def create_review():
    data = json_body()
    try:
        rating = int(data.get("rating", 0))
    except (TypeError, ValueError):
        rating = 0
    title = str(data.get("title", "")).strip()[:200]
    review = str(data.get("review", "")).strip()[:3000]
    if rating not in range(1, 6) or not title or not review:
        return jsonify(success=False, error="Choose a rating and complete the review."), 400
    user = current_user()
    save_record("reviews", ["user_id", "rating", "title", "review", "created_at"], [user["id"], rating, title, review, now()])
    return jsonify(success=True, message="Your review has been published.")


@app.get("/api/library")
@login_required
def library():
    return jsonify(success=True, items=DISEASES)


@app.get("/api/admin")
@app.get("/api/admin/dashboard")
@admin_required
def admin_data():
    connection = db()
    tables = {"users": "users", "detections": "detections", "chats": "chats", "messages": "messages", "feedback": "feedback", "reviews": "reviews", "contacts": "contacts", "weather_searches": "weather_searches"}
    counts = {name: connection.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"] for name, table in tables.items()}
    counts["average_rating"] = round(connection.execute("SELECT COALESCE(AVG(rating),0) AS n FROM reviews WHERE rating > 0").fetchone()["n"], 2)
    records = {}
    for name, table in tables.items():
        rows = connection.execute(f"SELECT * FROM {table} ORDER BY id DESC LIMIT 100").fetchall()
        records[name] = [dict(row) for row in rows]
        if name == "users":
            for item in records[name]:
                item.pop("password_hash", None)
    connection.close()
    return jsonify(success=True, stats=counts, records=records)


@app.delete("/api/admin/<table>/<int:record_id>")
@admin_required
def admin_delete(table, record_id):
    if table not in {"users", "detections", "chats", "messages", "feedback", "reviews", "contacts", "weather_searches"}:
        return jsonify(success=False, error="Invalid table"), 400
    connection = db()
    connection.execute(f"DELETE FROM {table} WHERE id=?", (record_id,))
    connection.commit()
    connection.close()
    return jsonify(success=True)


DISEASES = [
    {"plant": "Tomato", "disease": "Early blight", "description": "A fungal disease that causes concentric lesions and progressive leaf loss.", "symptoms": ["Brown target-like spots", "Yellowing leaves", "Lower leaves affected first"], "causes": ["Alternaria fungi", "Warm, humid foliage", "Crop debris"], "prevention": ["Use clean seed", "Improve airflow", "Water at soil level"], "treatment": "Remove affected leaves and use a locally approved fungicide according to its label.", "image_url": "https://images.unsplash.com/photo-1592841200221-a6898f307baa?auto=format&fit=crop&w=900&q=80"},
    {"plant": "Tomato", "disease": "Late blight", "description": "A rapidly spreading oomycete disease favored by cool, wet weather.", "symptoms": ["Water-soaked patches", "White growth in humid conditions", "Fruit browning"], "causes": ["Phytophthora infestans", "Persistent leaf wetness"], "prevention": ["Avoid overhead irrigation", "Remove infected material", "Use resistant varieties"], "treatment": "Isolate infected plants and follow local extension guidance for approved fungicides.", "image_url": "https://images.unsplash.com/photo-1546094096-0df4bcaaa337?auto=format&fit=crop&w=900&q=80"},
    {"plant": "Rice", "disease": "Rice blast", "description": "A fungal disease affecting leaves, nodes and panicles of rice.", "symptoms": ["Spindle-shaped leaf lesions", "Neck discoloration", "Broken panicles"], "causes": ["Magnaporthe oryzae", "Excess nitrogen", "High humidity"], "prevention": ["Balanced fertilization", "Resistant varieties", "Field sanitation"], "treatment": "Use certified seed and local agricultural recommendations for fungicide timing."},
    {"plant": "Rice", "disease": "Bacterial leaf blight", "description": "A bacterial disease that can reduce leaf function and yield.", "symptoms": ["Water-soaked leaf margins", "Yellow to straw-colored lesions", "Leaf wilting"], "causes": ["Xanthomonas bacteria", "Storm damage", "Standing water"], "prevention": ["Clean seed", "Balanced nitrogen", "Good drainage"], "treatment": "Remove volunteer hosts and consult extension guidance for resistant varieties and management."},
    {"plant": "Chilli", "disease": "Anthracnose / fruit rot", "description": "A fungal complex that causes sunken fruit lesions and dieback.", "symptoms": ["Sunken dark fruit spots", "Concentric rings", "Shoot dieback"], "causes": ["Colletotrichum fungi", "Wet fruit surfaces", "Infected seed"], "prevention": ["Use clean seed", "Remove infected fruit", "Avoid wet foliage"], "treatment": "Improve sanitation and use locally approved treatment options."},
    {"plant": "Brinjal", "disease": "Phomopsis fruit rot", "description": "A fungal fruit and leaf disease common in humid growing conditions.", "symptoms": ["Circular pale leaf spots", "Soft fruit rot", "Dark fruiting bodies"], "causes": ["Phomopsis fungi", "Poor sanitation", "High humidity"], "prevention": ["Crop rotation", "Remove diseased fruit", "Use healthy seedlings"], "treatment": "Improve airflow, discard affected produce and follow local crop advice."},
    {"plant": "Potato", "disease": "Late blight", "description": "A destructive disease of potato foliage and tubers.", "symptoms": ["Dark leaf lesions", "White edge growth", "Brown tuber patches"], "causes": ["Phytophthora infestans", "Cool wet weather"], "prevention": ["Certified seed", "Avoid overhead watering", "Destroy cull piles"], "treatment": "Act early with an approved integrated disease-management program."},
    {"plant": "Cotton", "disease": "Bacterial blight", "description": "A bacterial disease that affects leaves, bracts and bolls.", "symptoms": ["Angular leaf spots", "Vein blackening", "Boll rot"], "causes": ["Xanthomonas bacteria", "Rain splash", "Infected seed"], "prevention": ["Treated seed", "Resistant varieties", "Field sanitation"], "treatment": "Use clean seed and follow regional cotton extension recommendations."},
    {"plant": "Mango", "disease": "Powdery mildew", "description": "A fungal disease producing powdery growth on flowers, leaves and young fruit.", "symptoms": ["White powdery coating", "Flower drop", "Poor fruit set"], "causes": ["Oidium fungi", "Dry days with humid nights"], "prevention": ["Prune for airflow", "Monitor flowering", "Remove infected tissue"], "treatment": "Use a locally approved fungicide program during flowering when indicated."},
    {"plant": "Banana", "disease": "Panama disease", "description": "A soil-borne Fusarium disease that blocks water movement in banana plants.", "symptoms": ["Yellowing lower leaves", "Leaf collapse", "Brown vascular tissue"], "causes": ["Fusarium oxysporum", "Contaminated soil or tools"], "prevention": ["Clean planting material", "Sanitize tools", "Use resistant cultivars"], "treatment": "Remove severely affected plants and seek local plant-health guidance; do not move contaminated soil."},
]


DISEASES.extend([
    {"plant": "Groundnut", "disease": "Early leaf spot", "description": "A fungal leaf disease that reduces photosynthetic area and can cause premature defoliation.", "symptoms": ["Small brown spots with yellow halos", "Leaf drop", "Dark specks in lesions"], "causes": ["Cercospora fungi", "Warm humid weather", "Infected residue"], "prevention": ["Use clean seed", "Rotate crops", "Remove crop debris"], "treatment": "Improve field sanitation and follow locally approved fungicide guidance."},
    {"plant": "Maize", "disease": "Turcicum leaf blight", "description": "A fungal disease that creates long grey-green lesions on maize leaves.", "symptoms": ["Long cigar-shaped lesions", "Lower leaf drying", "Reduced vigor"], "causes": ["Exserohilum turcicum", "High humidity", "Susceptible hybrids"], "prevention": ["Use resistant hybrids", "Rotate crops", "Manage residue"], "treatment": "Monitor early lesions and use locally approved products when thresholds are reached."},
    {"plant": "Onion", "disease": "Purple blotch", "description": "A foliar fungal disease that produces expanding purple lesions on onion leaves.", "symptoms": ["Purple oval lesions", "Leaf tip drying", "Bulb size reduction"], "causes": ["Alternaria porri", "Leaf wetness", "Poor airflow"], "prevention": ["Use healthy planting material", "Improve spacing", "Avoid overhead irrigation"], "treatment": "Remove severely affected leaves and follow regional crop protection guidance."},
    {"plant": "Sugarcane", "disease": "Red rot", "description": "A serious fungal disease that damages sugarcane stalks and reduces cane quality.", "symptoms": ["Red internal tissue", "White patches across the pith", "Leaf drying"], "causes": ["Colletotrichum falcatum", "Infected setts", "Water stress"], "prevention": ["Use disease-free setts", "Remove infected clumps", "Maintain drainage"], "treatment": "Use clean planting material and consult local extension services for resistant varieties."},
    {"plant": "Coconut", "disease": "Bud rot", "description": "A destructive disease of the growing point, favored by prolonged wet conditions.", "symptoms": ["Yellowing spear leaf", "Foul smell", "Collapsing crown"], "causes": ["Phytophthora palmivora", "Persistent rain", "Poor drainage"], "prevention": ["Improve drainage", "Remove affected tissue", "Disinfect tools"], "treatment": "Remove rotted tissue promptly and follow local plant-health recommendations."},
    {"plant": "Papaya", "disease": "Papaya ringspot", "description": "A viral disease that affects leaves and fruit and can reduce plant productivity.", "symptoms": ["Mosaic leaves", "Leaf distortion", "Ring markings on fruit"], "causes": ["Plant viruses", "Aphid vectors", "Infected planting material"], "prevention": ["Use healthy seedlings", "Remove infected plants", "Control vectors"], "treatment": "There is no curative treatment; remove infected plants and manage vectors."},
    {"plant": "Guava", "disease": "Wilt", "description": "A soil-associated disease complex that restricts water movement in guava plants.", "symptoms": ["Yellowing leaves", "Sudden wilting", "Branch dieback"], "causes": ["Soil-borne fungi", "Poor drainage", "Root injury"], "prevention": ["Use healthy nursery stock", "Improve drainage", "Avoid root damage"], "treatment": "Remove severely affected plants and seek local diagnostic guidance."},
    {"plant": "Grapes", "disease": "Downy mildew", "description": "A disease favored by humid conditions that affects grape leaves and clusters.", "symptoms": ["Oil spots on leaves", "White underside growth", "Cluster browning"], "causes": ["Plasmopara viticola", "High humidity", "Extended leaf wetness"], "prevention": ["Prune for airflow", "Avoid prolonged wet foliage", "Monitor after rain"], "treatment": "Use locally approved integrated disease management according to label instructions."},
    {"plant": "Okra", "disease": "Yellow vein mosaic", "description": "A viral disease that causes yellowing of veins and reduced pod production.", "symptoms": ["Yellow vein network", "Stunted growth", "Small deformed pods"], "causes": ["Begomovirus", "Whitefly vectors", "Infected plants"], "prevention": ["Use tolerant varieties", "Remove infected plants", "Manage whiteflies"], "treatment": "Remove infected plants and follow local vector-management advice."},
    {"plant": "Wheat", "disease": "Leaf rust", "description": "A rust disease that produces orange-brown pustules and can reduce grain filling.", "symptoms": ["Orange pustules", "Leaf yellowing", "Premature drying"], "causes": ["Puccinia fungi", "Mild humid weather", "Susceptible varieties"], "prevention": ["Use resistant varieties", "Sow at recommended time", "Monitor fields"], "treatment": "Use locally approved fungicide guidance when disease thresholds are reached."},
])

init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=os.getenv("FLASK_DEBUG", "0") == "1")
