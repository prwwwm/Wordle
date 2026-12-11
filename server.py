```python
#!/usr/bin/env python3
"""WordExpressive Server: NYT Wordle Proxy + User Auth + SQLite Cloud Streak Sync."""

import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.error
import urllib.request

PORT = int(os.environ.get("PORT", "8000"))
DB_PATH = os.environ.get("WORDEXPRESSIVE_DB", "wordexpressive.db")
TOKEN_TTL_SECONDS = 60 * 60 * 24 * 30  # 30 days
MAX_BODY_BYTES = 1_500_000

DATE_RE = re.compile(r"^/api/wordle/(\d{4}-\d{2}-\d{2})$")
USER_RE = re.compile(r"^[a-zA-Z0-9_.-]{3,24}$")
WORDLIST_CACHE = None
DB_LOCK = threading.Lock()


def init_db():
    with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                salt_hex TEXT NOT NULL,
                pwd_hash_hex TEXT NOT NULL,
                created_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS backups (
                user_id INTEGER PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            )
            """
        )
        conn.commit()


def hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000).hex()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class WordExpressiveHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/health":
            self.send_json(200, {"ok": True, "service": "WordExpressive"})
            return

        if path == "/api/sync":
            self.handle_get_sync()
            return

        match = DATE_RE.match(path)
        if match:
            self.proxy_nyt_wordle(match.group(1))
            return

        if path == "/api/wordlist":
            self.proxy_wordlist()
            return

        super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/auth/register":
            self.handle_register()
        elif path == "/api/auth/login":
            self.handle_login()
        elif path == "/api/auth/logout":
            self.handle_logout()
        else:
            self.send_json(404, {"error": "Not found"})

    def do_PUT(self):
        path = self.path.split("?")[0]
        if path == "/api/sync":
            self.handle_put_sync()
        else:
            self.send_json(404, {"error": "Not found"})

    # ---------------- AUTH ---------------- #
    def handle_register(self):
        body = self.read_json_body()
        if body is None:
            return
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))
        initial_backup = body.get("backup") or {}

        if not USER_RE.match(username):
            self.send_json(400, {"error": "Username must be 3-24 characters (letters, numbers, _ . -)."})
            return
        if len(password) < 6:
            self.send_json(400, {"error": "Password must be at least 6 characters."})
            return

        salt = os.urandom(16)
        pwd_hash = hash_password(password, salt)
        now = int(time.time())
        token = secrets.token_urlsafe(32)
        t_hash = hash_token(token)

        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO users (username, salt_hex, pwd_hash_hex, created_at) VALUES (?, ?, ?, ?)",
                    (username, salt.hex(), pwd_hash, now),
                )
                user_id = cur.lastrowid
            except sqlite3.IntegrityError:
                self.send_json(409, {"error": "Username already taken."})
                return

            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (t_hash, user_id, now + TOKEN_TTL_SECONDS),
            )
            conn.execute(
                "INSERT INTO backups (user_id, payload_json, updated_at) VALUES (?, ?, ?)",
                (user_id, json.dumps(initial_backup), now),
            )
            conn.commit()

        self.send_json(201, {
            "token": token,
            "user": {"username": username},
            "backup": initial_backup,
            "updatedAt": now,
        })

    def handle_login(self):
        body = self.read_json_body()
        if body is None:
            return
        username = str(body.get("username", "")).strip()
        password = str(body.get("password", ""))

        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT id, username, salt_hex, pwd_hash_hex FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if not row:
                self.send_json(401, {"error": "Invalid username or password."})
                return

            user_id, canonical_name, salt_hex, stored_hash = row
            computed = hash_password(password, bytes.fromhex(salt_hex))
            if not hmac.compare_digest(computed, stored_hash):
                self.send_json(401, {"error": "Invalid username or password."})
                return

            now = int(time.time())
            token = secrets.token_urlsafe(32)
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (hash_token(token), user_id, now + TOKEN_TTL_SECONDS),
            )
            backup_row = conn.execute(
                "SELECT payload_json, updated_at FROM backups WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            conn.commit()

        backup = json.loads(backup_row[0]) if backup_row else {}
        updated_at = backup_row[1] if backup_row else now

        self.send_json(200, {
            "token": token,
            "user": {"username": canonical_name},
            "backup": backup,
            "updatedAt": updated_at,
        })

    def handle_logout(self):
        token = self.extract_bearer_token()
        if token:
            with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
                conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(token),))
                conn.commit()
        self.send_json(200, {"ok": True})

    # ---------------- CLOUD SYNC ---------------- #
    def handle_get_sync(self):
        user = self.require_auth()
        if not user:
            return
        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT payload_json, updated_at FROM backups WHERE user_id = ?",
                (user["id"],),
            ).fetchone()
        backup = json.loads(row[0]) if row else {}
        self.send_json(200, {
            "user": {"username": user["username"]},
            "backup": backup,
            "updatedAt": row[1] if row else None,
        })

    def handle_put_sync(self):
        user = self.require_auth()
        if not user:
            return
        body = self.read_json_body()
        if body is None:
            return
        backup = body.get("backup")
        if not isinstance(backup, dict):
            self.send_json(400, {"error": "Missing backup object."})
            return

        now = int(time.time())
        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                """
                INSERT INTO backups (user_id, payload_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (user["id"], json.dumps(backup), now),
            )
            conn.commit()

        self.send_json(200, {"ok": True, "updatedAt": now})

    # ---------------- NYT PROXY ---------------- #
    def proxy_nyt_wordle(self, date_str: str):
        url = f"https://www.nytimes.com/svc/wordle/v2/{date_str}.json"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (compatible; WordExpressive/1.0)",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.end_headers()
                self.wfile.write(data)
        except urllib.error.HTTPError as err:
            self.send_json(err.code, {"error": f"NYT returned HTTP {err.code}"})
        except Exception as err:
            self.send_json(502, {"error": f"Upstream fetch failed: {err}"})

    def proxy_wordlist(self):
        global WORDLIST_CACHE
        if WORDLIST_CACHE is None:
            url = "https://raw.githubusercontent.com/tabatkins/wordle-list/main/words"
            try:
                with urllib.request.urlopen(url, timeout=8) as resp:
                    WORDLIST_CACHE = resp.read()
            except Exception as err:
                self.send_json(502, {"error": f"Wordlist fetch failed: {err}"})
                return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(WORDLIST_CACHE)

    # ---------------- HELPERS ---------------- #
    def extract_bearer_token(self):
        auth = self.headers.get("Authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return None

    def require_auth(self):
        token = self.extract_bearer_token()
        if not token:
            self.send_json(401, {"error": "Authentication required."})
            return None
        now = int(time.time())
        with DB_LOCK, sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                """
                SELECT users.id, users.username
                FROM sessions
                JOIN users ON users.id = sessions.user_id
                WHERE sessions.token_hash = ? AND sessions.expires_at >= ?
                """,
                (hash_token(token), now),
            ).fetchone()
        if not row:
            self.send_json(401, {"error": "Session expired. Please log in again."})
            return None
        return {"id": row[0], "username": row[1]}

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.send_json(400, {"error": "Invalid Content-Length."})
            return None
        if length <= 0 or length > MAX_BODY_BYTES:
            self.send_json(400, {"error": "Invalid request body size."})
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            self.send_json(400, {"error": "Malformed JSON."})
            return None

    def send_json(self, code: int, obj: dict):
        payload = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(payload)


if __name__ == "__main__":
    init_db()
    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), WordExpressiveHandler)
    print(f"WordExpressive running on http://0.0.0.0:{PORT}")
    server.serve_forever()
```

---

```html
