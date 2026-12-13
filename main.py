from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import shutil
import sqlite3
import warnings
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlparse

try:
    import bleach
except ImportError:  # Optional at runtime; requirements.txt installs it.
    bleach = None
try:
    import markdown
except ImportError:  # Optional at runtime; requirements.txt installs it.
    markdown = None
from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.utils import secure_filename

BASE_DIR = Path(__file__).resolve().parent
DATABASE = os.environ.get("SKILLFORGE_DATABASE", str(BASE_DIR / "skillforge.db"))
REPOSITORY_FOLDER = os.environ.get("SKILLFORGE_REPOSITORY_FOLDER", str(BASE_DIR / "repositories"))
MAX_REPOSITORY_SIZE = 1024 * 1024 * 1024  # 1 GiB per repository
MAX_FILES_PER_REPOSITORY = 10
MAX_UPLOAD_FILE_SIZE = 100 * 1024 * 1024
MAX_USERNAME_LENGTH = 32
MAX_REPOSITORY_NAME_LENGTH = 64
ALLOWED_LEVELS = {"Beginner", "Intermediate", "Advanced"}
ALLOWED_RESOURCE_TYPES = {"channel", "playlist", "video", "course"}

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,31}$")

app = Flask(__name__)
secret = os.environ.get("FLASK_SECRET_KEY")
if not secret:
    secret = secrets.token_hex(32)
    warnings.warn(
        "FLASK_SECRET_KEY is not set. A random development key was generated; sessions will reset on restart. "
        "Set FLASK_SECRET_KEY in production.",
        RuntimeWarning,
    )
app.secret_key = secret
app.config.update(
    MAX_CONTENT_LENGTH=MAX_REPOSITORY_SIZE,
    UPLOAD_FOLDER=REPOSITORY_FOLDER,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("FLASK_SESSION_COOKIE_SECURE", "0") == "1",
)

Path(REPOSITORY_FOLDER).mkdir(parents=True, exist_ok=True)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_db() -> sqlite3.Connection:
    db = sqlite3.connect(DATABASE, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def init_database() -> None:
    db = get_db()
    try:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                bio TEXT DEFAULT '',
                github TEXT DEFAULT '',
                instagram TEXT DEFAULT '',
                linkedin TEXT DEFAULT '',
                portfolio TEXT DEFAULT '',
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS repositories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                readme TEXT DEFAULT '',
                skill_level TEXT DEFAULT 'Beginner',
                tags TEXT DEFAULT '',
                youtube_url TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                UNIQUE(user_id, name)
            );

            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repository_id INTEGER NOT NULL,
                filename TEXT NOT NULL,
                original_name TEXT NOT NULL,
                size INTEGER NOT NULL,
                uploaded_at TEXT NOT NULL,
                FOREIGN KEY(repository_id) REFERENCES repositories(id) ON DELETE CASCADE,
                UNIQUE(repository_id, filename)
            );

            CREATE TABLE IF NOT EXISTS stars (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                repository_id INTEGER NOT NULL,
                UNIQUE(user_id, repository_id),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(repository_id) REFERENCES repositories(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                repository_id INTEGER NOT NULL,
                comment TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(repository_id) REFERENCES repositories(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                category TEXT DEFAULT 'General',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_skills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                skill_id INTEGER NOT NULL,
                level TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(user_id, skill_id),
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY(skill_id) REFERENCES skills(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS commits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                repository_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(repository_id) REFERENCES repositories(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS resources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                description TEXT DEFAULT '',
                url TEXT UNIQUE NOT NULL,
                resource_type TEXT NOT NULL,
                skill_id INTEGER NOT NULL,
                level TEXT DEFAULT 'Beginner',
                submitted_by INTEGER,
                status TEXT DEFAULT 'pending',
                is_seed INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY(skill_id) REFERENCES skills(id) ON DELETE RESTRICT,
                FOREIGN KEY(submitted_by) REFERENCES users(id) ON DELETE SET NULL
            );
            """
        )

        # Safe migration for databases created by older SkillForge versions.
        if "is_admin" not in table_columns(db, "users"):
            db.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")

        # Older versions did not have uniqueness constraints. Create indexes after preserving data.
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_repositories_user_name ON repositories(user_id, name)")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_files_repository_filename ON files(repository_id, filename)")
        db.commit()
    finally:
        db.close()

    seed_youtube_resources()
    bootstrap_admin_from_env()


def seed_youtube_resources() -> None:
    seeds = [
        ("freeCodeCamp.org", "https://www.youtube.com/@freecodecamp", "Programming", "Beginner", "channel", "Long-form, project-based programming courses from a trusted open-learning publisher."),
        ("Programming with Mosh", "https://www.youtube.com/@programmingwithmosh", "Programming", "Beginner", "channel", "Clear programming tutorials covering foundations through job-ready skills."),
        ("Corey Schafer", "https://www.youtube.com/@coreyms", "Python", "Beginner", "channel", "Well-structured Python tutorials with practical examples and best practices."),
        ("Python for Beginners — Full Course", "https://www.youtube.com/watch?v=rfscVS0vtbw", "Python", "Beginner", "course", "A complete beginner-friendly Python course covering syntax, projects, and core programming concepts."),
        ("JavaScript Algorithms and Data Structures", "https://www.youtube.com/watch?v=PkZNo7MFNFg", "JavaScript", "Beginner", "course", "Build a strong JavaScript foundation with hands-on exercises and programming concepts."),
        ("React Course for Beginners", "https://www.youtube.com/watch?v=bMknfKXIFA8", "React", "Intermediate", "course", "A practical introduction to modern React, components, state, hooks, and application structure."),
        ("CS50: Introduction to Computer Science", "https://www.youtube.com/watch?v=LfaMVlDaQ24", "Computer Science", "Beginner", "course", "University-level introduction to computational thinking, programming, and problem solving."),
        ("Traversy Media", "https://www.youtube.com/@TraversyMedia", "Web Development", "Beginner", "channel", "Modern web development tutorials and guided project builds."),
        ("The Net Ninja", "https://www.youtube.com/@NetNinja", "Web Development", "Intermediate", "channel", "Focused playlists for modern frameworks, tools, and full-stack development."),
        ("Fireship", "https://www.youtube.com/@Fireship", "Web Development", "Intermediate", "channel", "Fast, high-signal explainers on web technologies and software engineering."),
        ("Krish Naik", "https://www.youtube.com/@krishnaik06", "AI", "Intermediate", "channel", "Practical machine learning, AI, and deployment tutorials."),
        ("Codebasics", "https://www.youtube.com/@codebasics", "Data Science", "Beginner", "channel", "Career-focused lessons in data analytics, machine learning, and AI."),
        ("Alex The Analyst", "https://www.youtube.com/@AlexTheAnalyst", "Data Analytics", "Beginner", "channel", "Practical data analytics projects, tools, and portfolio guidance."),
        ("Guy in a Cube", "https://www.youtube.com/@GuyInACube", "Power BI", "Intermediate", "channel", "Professional Power BI, data modelling, and business intelligence guidance."),
        ("NetworkChuck", "https://www.youtube.com/@NetworkChuck", "Cybersecurity", "Beginner", "channel", "Approachable networking, cloud, Linux, and cybersecurity learning content."),
        ("Professor Messer", "https://www.youtube.com/@professormesser", "Cybersecurity", "Intermediate", "channel", "Focused certification preparation for networking and cybersecurity foundations."),
        ("Google for Developers", "https://www.youtube.com/@GoogleDevelopers", "Cloud Computing", "Intermediate", "channel", "Official technical talks, architecture guidance, and cloud developer resources."),
        ("GitHub", "https://www.youtube.com/@GitHub", "Git & GitHub", "Beginner", "channel", "Official GitHub workflows, collaboration practices, and developer productivity resources."),
        ("Figma", "https://www.youtube.com/@Figma", "UI/UX Design", "Beginner", "channel", "Official design tutorials, product walkthroughs, and collaborative workflow guidance."),
    ]
    db = get_db()
    try:
        now = utcnow()
        for title, url, skill_name, level, r_type, description in seeds:
            skill = db.execute("SELECT id FROM skills WHERE name = ?", (skill_name,)).fetchone()
            if not skill:
                skill_id = db.execute(
                    "INSERT INTO skills(name, created_at) VALUES(?, ?)", (skill_name, now)
                ).lastrowid
            else:
                skill_id = skill["id"]
            existing = db.execute("SELECT id FROM resources WHERE url = ?", (url,)).fetchone()
            if existing:
                db.execute(
                    "UPDATE resources SET description = ?, status = CASE WHEN is_seed = 1 THEN 'approved' ELSE status END, is_seed = 1 WHERE id = ?",
                    (description, existing["id"]),
                )
            else:
                db.execute(
                    """INSERT INTO resources
                       (title, description, url, resource_type, skill_id, level, status, is_seed, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, 'approved', 1, ?)""",
                    (title, description, url, r_type, skill_id, level, now),
                )
        db.commit()
    finally:
        db.close()


def bootstrap_admin_from_env() -> None:
    username = os.environ.get("SKILLFORGE_ADMIN_USERNAME", "").strip()
    if not username:
        return
    db = get_db()
    try:
        db.execute("UPDATE users SET is_admin = 1 WHERE LOWER(username) = LOWER(?)", (username,))
        db.commit()
    finally:
        db.close()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256$310000${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        if stored.startswith("pbkdf2_sha256$"):
            _, iterations, salt_hex, digest_hex = stored.split("$", 3)
            digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(iterations))
            return hmac.compare_digest(digest.hex(), digest_hex)
        # Backwards-compatible verification for the original salt:hash format.
        salt, digest_hex = stored.split(":", 1)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


def validate_username(username: str) -> bool:
    return bool(USERNAME_RE.fullmatch(username))


def validate_repo_name(name: str) -> bool:
    return bool(REPO_NAME_RE.fullmatch(name)) and name not in {".", ".."}


def is_youtube_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme in {"http", "https"} and host in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"} and bool(parsed.path)
    except ValueError:
        return False


def csrf_token() -> str:
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


@app.context_processor
def inject_globals():
    return {"current_user": current_user, "csrf_token": csrf_token}


def current_user():
    if not session.get("user_id"):
        return None
    db = get_db()
    try:
        return db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    finally:
        db.close()


def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login", next=request.path))
        return function(*args, **kwargs)
    return wrapper


def admin_required(function):
    @wraps(function)
    @login_required
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user or user["is_admin"] != 1:
            abort(403)
        return function(*args, **kwargs)
    return wrapper


def create_commit(repo_id: int, message: str) -> None:
    if not session.get("user_id"):
        return
    db = get_db()
    try:
        db.execute(
            "INSERT INTO commits(repository_id, user_id, message, created_at) VALUES(?, ?, ?, ?)",
            (repo_id, session["user_id"], message[:500], utcnow()),
        )
        db.commit()
    finally:
        db.close()


def render_markdown(text: str) -> str:
    if not text:
        return ""
    if markdown is None or bleach is None:
        from html import escape
        return f"<p>{escape(text).replace(chr(10), '<br>')}</p>"
    html = markdown.markdown(text, extensions=["fenced_code", "tables"])
    allowed_tags = set(bleach.sanitizer.ALLOWED_TAGS) | {
        "p", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "code", "span", "br", "hr",
        "table", "thead", "tbody", "tr", "th", "td", "blockquote", "ul", "ol", "li", "strong", "em",
    }
    allowed_attrs = {"a": ["href", "title"], "code": ["class"]}
    return bleach.clean(html, tags=allowed_tags, attributes=allowed_attrs, protocols=["http", "https", "mailto"])


def safe_repo_path(username: str, repo_name: str) -> Path:
    root = Path(REPOSITORY_FOLDER).resolve()
    path = (root / username / repo_name).resolve()
    if root not in path.parents:
        abort(400)
    return path


def safe_file_path(username: str, repo_name: str, filename: str) -> Path:
    if not filename or Path(filename).name != filename:
        abort(404)
    repo_path = safe_repo_path(username, repo_name)
    path = (repo_path / filename).resolve()
    if repo_path not in path.parents:
        abort(404)
    return path


def get_repository(db: sqlite3.Connection, username: str, repo_name: str):
    return db.execute(
        """SELECT r.*, u.username FROM repositories r JOIN users u ON r.user_id=u.id
           WHERE LOWER(u.username)=LOWER(?) AND r.name=?""",
        (username, repo_name),
    ).fetchone()


@app.before_request
def protect_state_changes():
    if request.method != "POST":
        return None
    sent = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    if not expected or not sent or not hmac.compare_digest(sent, expected):
        abort(400, description="Invalid or missing CSRF token.")
    return None


@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    return response


@app.route("/")
def home():
    db = get_db()
    try:
        repos = db.execute(
            """SELECT r.*, u.username, (SELECT COUNT(*) FROM stars WHERE repository_id=r.id) AS star_count
               FROM repositories r JOIN users u ON r.user_id=u.id ORDER BY r.id DESC LIMIT 6"""
        ).fetchall()
    finally:
        db.close()
    return render_template("home.html", title="Home", repos=repos)


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not validate_username(username):
            flash("Username must be 3–32 characters and use letters, numbers, dots, underscores, or hyphens.")
            return redirect(url_for("register"))
        if len(email) > 254 or "@" not in email:
            flash("Enter a valid email address.")
            return redirect(url_for("register"))
        if len(password) < 8 or len(password) > 256:
            flash("Password must be between 8 and 256 characters.")
            return redirect(url_for("register"))
        db = get_db()
        try:
            if db.execute("SELECT id FROM users WHERE LOWER(username)=LOWER(?) OR LOWER(email)=LOWER(?)", (username, email)).fetchone():
                flash("Username or email taken.")
                return redirect(url_for("register"))
            user_id = db.execute(
                "INSERT INTO users(username,email,password,created_at) VALUES(?,?,?,?)",
                (username, email, hash_password(password), utcnow()),
            ).lastrowid
            db.commit()
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = secrets.token_urlsafe(32)
        except sqlite3.IntegrityError:
            db.rollback()
            flash("Username or email taken.")
            return redirect(url_for("register"))
        finally:
            db.close()
        return redirect(url_for("dashboard"))
    return render_template("register.html", title="Register")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = get_db()
        try:
            user = db.execute("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (username,)).fetchone()
        finally:
            db.close()
        if user and verify_password(password, user["password"]):
            session.clear()
            session["user_id"] = user["id"]
            session["csrf_token"] = secrets.token_urlsafe(32)
            next_url = request.args.get("next", "")
            if next_url.startswith("/") and not next_url.startswith("//"):
                return redirect(next_url)
            return redirect(url_for("dashboard"))
        flash("Invalid credentials.")
    return render_template("login.html", title="Login")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("home"))


@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    db = get_db()
    try:
        repos = db.execute("SELECT * FROM repositories WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
        suggestions = db.execute(
            "SELECT r.*, s.name AS skill_name FROM resources r JOIN skills s ON r.skill_id=s.id WHERE r.submitted_by=? ORDER BY r.id DESC",
            (user["id"],),
        ).fetchall()
    finally:
        db.close()
    return render_template("dashboard.html", title="Dashboard", repos=repos, suggestions=suggestions)


@app.route("/profile/<username>")
def profile(username):
    db = get_db()
    try:
        user = db.execute("SELECT * FROM users WHERE LOWER(username)=LOWER(?)", (username,)).fetchone()
        if not user:
            flash(f"User '{username}' does not exist.")
            return redirect(url_for("home"))
        repos = db.execute("SELECT * FROM repositories WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
        skills = db.execute(
            """SELECT us.id, s.name, us.level FROM user_skills us JOIN skills s ON us.skill_id=s.id WHERE us.user_id=?""",
            (user["id"],),
        ).fetchall()
    finally:
        db.close()
    return render_template("profile.html", title=user["username"], user=user, repos=repos, skills=skills, is_owner=session.get("user_id") == user["id"])


@app.route("/learn")
def learn_hub():
    q = request.args.get("q", "").strip()[:100]
    skill_slug = request.args.get("skill", "").strip()[:100]
    level_filter = request.args.get("level", "")
    type_filter = request.args.get("type", "")
    if level_filter and level_filter not in ALLOWED_LEVELS:
        level_filter = ""
    if type_filter and type_filter not in ALLOWED_RESOURCE_TYPES:
        type_filter = ""
    db = get_db()
    try:
        query = "SELECT r.*, s.name AS skill_name FROM resources r JOIN skills s ON r.skill_id=s.id WHERE r.status='approved'"
        params = []
        if q:
            query += " AND (r.title LIKE ? OR r.description LIKE ? OR s.name LIKE ?)"
            pattern = f"%{q}%"
            params.extend([pattern, pattern, pattern])
        if skill_slug:
            query += " AND s.name=?"
            params.append(skill_slug)
        if level_filter:
            query += " AND r.level=?"
            params.append(level_filter)
        if type_filter:
            query += " AND r.resource_type=?"
            params.append(type_filter)
        resources = db.execute(query + " ORDER BY s.name ASC, r.level ASC, r.id DESC", params).fetchall()
        popular_skills = db.execute("SELECT name FROM skills ORDER BY name LIMIT 10").fetchall()
    finally:
        db.close()
    return render_template("learn.html", title="Resources", resources=resources, q=q, level=level_filter, type=type_filter, popular_skills=popular_skills)


@app.route("/learning-paths")
def learning_paths():
    db = get_db()
    try:
        skills = db.execute("SELECT name, category FROM skills ORDER BY name LIMIT 9").fetchall()
    finally:
        db.close()
    paths = [
        {"title":"Web Development","description":"Learn the foundations, build responsive interfaces, then ship a polished portfolio.","level":"Beginner to intermediate","duration":"6–8 weeks","icon":"layout-template","skills":["HTML & CSS","JavaScript","Projects"]},
        {"title":"Python & Automation","description":"Go from core Python concepts to useful scripts, data work, and real workflows.","level":"Beginner","duration":"4–6 weeks","icon":"code-2","skills":["Python","Problem solving","Automation"]},
        {"title":"AI & Data Foundations","description":"Build confidence with data, machine learning concepts, and practical AI projects.","level":"Intermediate","duration":"8–10 weeks","icon":"brain-circuit","skills":["Data analysis","Machine learning","AI projects"]},
        {"title":"Frontend Engineering","description":"Move beyond the basics with React, reusable UI patterns, APIs, testing, and deployment.","level":"Intermediate","duration":"8–10 weeks","icon":"panels-top-left","skills":["React","APIs","Testing"]},
        {"title":"Data Analytics","description":"Turn raw data into useful insights with spreadsheets, SQL, dashboards, and storytelling.","level":"Beginner to intermediate","duration":"6–8 weeks","icon":"chart-no-axes-combined","skills":["SQL","Power BI","Dashboards"]},
        {"title":"Cybersecurity Essentials","description":"Build a responsible foundation in networks, Linux, security principles, and safe practice.","level":"Beginner","duration":"6–8 weeks","icon":"shield-check","skills":["Networking","Linux","Security"]},
        {"title":"Cloud & DevOps","description":"Learn modern delivery workflows: cloud fundamentals, containers, CI/CD, and monitoring.","level":"Intermediate","duration":"8–12 weeks","icon":"cloud-cog","skills":["Cloud","Docker","CI/CD"]},
        {"title":"UI/UX Design","description":"Design intuitive digital products through user research, visual systems, prototypes, and feedback.","level":"Beginner","duration":"5–7 weeks","icon":"palette","skills":["Figma","Research","Prototyping"]},
        {"title":"Git & Open Source","description":"Work confidently with version control, collaboration workflows, pull requests, and documentation.","level":"Beginner","duration":"2–3 weeks","icon":"git-branch","skills":["Git","GitHub","Collaboration"]},
    ]
    return render_template("learning_paths.html", title="Learning Paths", paths=paths, skills=skills)


@app.route("/community")
def community():
    db = get_db()
    try:
        repos = db.execute(
            """SELECT r.*, u.username, (SELECT COUNT(*) FROM stars WHERE repository_id=r.id) AS star_count
               FROM repositories r JOIN users u ON r.user_id=u.id ORDER BY r.id DESC LIMIT 9"""
        ).fetchall()
        contributors = db.execute("SELECT username, bio FROM users ORDER BY created_at DESC LIMIT 4").fetchall()
    finally:
        db.close()
    return render_template("community.html", title="Community", repos=repos, contributors=contributors)


@app.route("/suggest-resource", methods=["GET", "POST"])
@login_required
def suggest_resource():
    if request.method == "POST":
        title = request.form.get("title", "").strip()[:200]
        url = request.form.get("url", "").strip()[:500]
        skill_name = request.form.get("skill", "").strip()[:100]
        description = request.form.get("description", "").strip()[:2000]
        level = request.form.get("level", "")
        r_type = request.form.get("resource_type", "")
        if not is_youtube_url(url):
            flash("Invalid YouTube URL.")
            return redirect(url_for("suggest_resource"))
        if len(title) < 5 or len(description) < 25 or not skill_name:
            flash("Add a clear title, skill, and at least 25 characters explaining why this resource helps.")
            return redirect(url_for("suggest_resource"))
        if level not in ALLOWED_LEVELS or r_type not in ALLOWED_RESOURCE_TYPES:
            flash("Please choose a valid difficulty and resource format.")
            return redirect(url_for("suggest_resource"))
        db = get_db()
        success = False
        try:
            skill = db.execute("SELECT id FROM skills WHERE name=?", (skill_name,)).fetchone()
            skill_id = skill["id"] if skill else db.execute(
                "INSERT INTO skills(name, created_at) VALUES(?, ?)", (skill_name, utcnow())
            ).lastrowid
            db.execute(
                "INSERT INTO resources(title,description,url,skill_id,level,resource_type,submitted_by,status,created_at) VALUES(?,?,?,?,?,?,?,'pending',?)",
                (title, description, url, skill_id, level, r_type, session["user_id"], utcnow()),
            )
            db.commit()
            success = True
        except sqlite3.IntegrityError:
            db.rollback()
            flash("This resource URL already exists in our system.")
        finally:
            db.close()
        if success:
            flash("Resource submitted successfully. It will appear in Resources after quality review.")
        return redirect(url_for("learn_hub"))
    db = get_db()
    try:
        skills = db.execute("SELECT name FROM skills ORDER BY name ASC").fetchall()
    finally:
        db.close()
    return render_template("suggest_resource.html", title="Suggest Resource", skills=skills)


@app.route("/admin/resources")
@admin_required
def admin_resources():
    db = get_db()
    try:
        pending = db.execute(
            """SELECT r.*, s.name AS skill_name, u.username FROM resources r
               JOIN skills s ON r.skill_id=s.id LEFT JOIN users u ON r.submitted_by=u.id
               WHERE r.status='pending' ORDER BY r.created_at ASC"""
        ).fetchall()
    finally:
        db.close()
    return render_template("admin_resources.html", title="Admin Resources", pending=pending)


@app.route("/admin/resource/<int:rid>/<action>", methods=["POST"])
@admin_required
def manage_resource(rid, action):
    if action not in {"approve", "reject"}:
        abort(404)
    db = get_db()
    try:
        changed = db.execute("UPDATE resources SET status=? WHERE id=? AND status='pending'", (action + "d", rid)).rowcount
        db.commit()
    finally:
        db.close()
    flash(f"Resource {action}d." if changed else "Resource was already reviewed or not found.")
    return redirect(url_for("admin_resources"))


@app.route("/create-repository", methods=["GET", "POST"])
@login_required
def create_repository():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()[:1000]
        skill_level = request.form.get("skill_level", "Beginner")
        if not validate_repo_name(name):
            flash("Project name must be 1–64 characters and cannot contain path separators.")
            return redirect(url_for("create_repository"))
        if skill_level not in ALLOWED_LEVELS:
            flash("Invalid skill level.")
            return redirect(url_for("create_repository"))
        user = current_user()
        db = get_db()
        try:
            rid = db.execute(
                "INSERT INTO repositories(user_id,name,description,skill_level,created_at) VALUES(?,?,?,?,?)",
                (user["id"], name, description, skill_level, utcnow()),
            ).lastrowid
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            flash("That project name is already taken.")
            return redirect(url_for("create_repository"))
        finally:
            db.close()
        safe_repo_path(user["username"], name).mkdir(parents=True, exist_ok=True)
        create_commit(rid, "Initial repository")
        return redirect(url_for("repository", username=user["username"], repo_name=name))
    return render_template("create_repository.html", title="New Project")


@app.route("/star/<int:rid>", methods=["POST"])
@login_required
def star_repository(rid):
    db = get_db()
    try:
        if not db.execute("SELECT id FROM repositories WHERE id=?", (rid,)).fetchone():
            abort(404)
        existing = db.execute("SELECT id FROM stars WHERE user_id=? AND repository_id=?", (session["user_id"], rid)).fetchone()
        if existing:
            db.execute("DELETE FROM stars WHERE id=?", (existing["id"],))
        else:
            db.execute("INSERT INTO stars(user_id,repository_id) VALUES(?,?)", (session["user_id"], rid))
        db.commit()
    finally:
        db.close()
    return redirect(request.referrer or url_for("explore"))


@app.route("/explore")
def explore():
    q = request.args.get("q", "").strip()[:100]
    db = get_db()
    try:
        if q:
            pattern = f"%{q}%"
            repos = db.execute(
                """SELECT r.*, u.username FROM repositories r JOIN users u ON r.user_id=u.id
                   WHERE r.name LIKE ? OR r.description LIKE ? OR r.tags LIKE ? ORDER BY r.id DESC""",
                (pattern, pattern, pattern),
            ).fetchall()
        else:
            repos = db.execute(
                "SELECT r.*, u.username FROM repositories r JOIN users u ON r.user_id=u.id ORDER BY r.id DESC"
            ).fetchall()
    finally:
        db.close()
    return render_template("explore.html", title="Explore", repos=repos, q=q)


@app.route("/repo/<username>/<repo_name>")
def repository(username, repo_name):
    db = get_db()
    try:
        repo = get_repository(db, username, repo_name)
        if not repo:
            abort(404)
        files = db.execute("SELECT * FROM files WHERE repository_id=? ORDER BY filename", (repo["id"],)).fetchall()
        stars = db.execute("SELECT COUNT(*) FROM stars WHERE repository_id=?", (repo["id"],)).fetchone()[0]
    finally:
        db.close()
    return render_template(
        "repo.html", title=repo["name"], repo=repo, files=files, stars=stars,
        is_owner=session.get("user_id") == repo["user_id"], readme_html=render_markdown(repo["readme"])
    )


@app.route("/repo/<username>/<repo_name>/view/<int:file_id>")
def file_view(username, repo_name, file_id):
    db = get_db()
    try:
        file_record = db.execute(
            """SELECT f.*, r.name AS repo_name, u.username FROM files f
               JOIN repositories r ON f.repository_id=r.id JOIN users u ON r.user_id=u.id
               WHERE f.id=? AND LOWER(u.username)=LOWER(?) AND r.name=?""",
            (file_id, username, repo_name),
        ).fetchone()
    finally:
        db.close()
    if not file_record:
        abort(404)
    path = safe_file_path(file_record["username"], file_record["repo_name"], file_record["filename"])
    if not path.is_file():
        abort(404)
    try:
        if path.stat().st_size > 2 * 1024 * 1024:
            content = "[File is too large to preview. Download it instead.]"
        else:
            content = path.read_text(encoding="utf-8")
    except (UnicodeDecodeError, OSError):
        content = "[Binary or unreadable file]"
    return render_template("file_view.html", title=file_record["original_name"], f=file_record, content=content)


@app.route("/repo/<username>/<repo_name>/download/<int:file_id>")
def download_file(username, repo_name, file_id):
    db = get_db()
    try:
        record = db.execute(
            """SELECT f.*, r.name AS repo_name, u.username FROM files f
               JOIN repositories r ON f.repository_id=r.id JOIN users u ON r.user_id=u.id
               WHERE f.id=? AND LOWER(u.username)=LOWER(?) AND r.name=?""",
            (file_id, username, repo_name),
        ).fetchone()
    finally:
        db.close()
    if not record:
        abort(404)
    path = safe_file_path(record["username"], record["repo_name"], record["filename"])
    if not path.is_file():
        abort(404)
    return send_from_directory(path.parent, path.name, as_attachment=True, download_name=record["original_name"])


@app.route("/repo/<username>/<repo_name>/commits")
def repository_commits(username, repo_name):
    db = get_db()
    try:
        repo = db.execute(
            "SELECT r.id,r.name,u.username FROM repositories r JOIN users u ON r.user_id=u.id WHERE LOWER(u.username)=LOWER(?) AND r.name=?",
            (username, repo_name),
        ).fetchone()
        if not repo:
            abort(404)
        commits = db.execute(
            "SELECT c.*, u.username FROM commits c JOIN users u ON c.user_id=u.id WHERE c.repository_id=? ORDER BY c.id DESC",
            (repo["id"],),
        ).fetchall()
    finally:
        db.close()
    return render_template("commits.html", title="Commits", repo=repo, commits=commits)


@app.route("/repo/<username>/<repo_name>/settings", methods=["GET", "POST"])
@login_required
def repository_settings(username, repo_name):
    db = get_db()
    try:
        repo = get_repository(db, username, repo_name)
        if not repo:
            abort(404)
        if repo["user_id"] != session["user_id"]:
            abort(403)

        if request.method == "POST" and "update_repo" in request.form:
            skill_level = request.form.get("skill_level", repo["skill_level"])
            youtube_url = request.form.get("youtube_url", "").strip()[:500]
            if skill_level not in ALLOWED_LEVELS:
                flash("Invalid skill level.")
                return redirect(request.path)
            if youtube_url and not is_youtube_url(youtube_url):
                flash("YouTube link must be a valid YouTube URL.")
                return redirect(request.path)
            db.execute(
                "UPDATE repositories SET description=?,readme=?,skill_level=?,youtube_url=? WHERE id=?",
                (request.form.get("description", "").strip()[:1000], request.form.get("readme", "")[:100000], skill_level, youtube_url, repo["id"]),
            )
            db.commit()
            create_commit(repo["id"], "Updated repository details")
            flash("Settings saved.")
            return redirect(request.path)

        if request.method == "POST" and "files" in request.files:
            uploads = [f for f in request.files.getlist("files") if f and f.filename]
            if not uploads:
                flash("Choose at least one file to upload.")
                return redirect(request.path)
            current_count = db.execute("SELECT COUNT(*) FROM files WHERE repository_id=?", (repo["id"],)).fetchone()[0]
            current_size = db.execute("SELECT COALESCE(SUM(size),0) FROM files WHERE repository_id=?", (repo["id"],)).fetchone()[0]
            if current_count + len(uploads) > MAX_FILES_PER_REPOSITORY:
                flash(f"Limit: {MAX_FILES_PER_REPOSITORY} files per repository.")
                return redirect(request.path)

            repo_path = safe_repo_path(repo["username"], repo["name"])
            repo_path.mkdir(parents=True, exist_ok=True)
            staged = []
            temporary = []
            total_size = current_size
            try:
                for uploaded in uploads:
                    safe_name = secure_filename(uploaded.filename)
                    if not safe_name or safe_name in {".", ".."}:
                        raise ValueError("One file has an invalid name.")
                    if len(safe_name) > 255:
                        raise ValueError("A filename is too long.")
                    if db.execute("SELECT id FROM files WHERE repository_id=? AND filename=?", (repo["id"], safe_name)).fetchone():
                        raise ValueError(f"'{uploaded.filename}' already exists in this repository.")
                    temp_path = repo_path / f".{secrets.token_hex(16)}.uploading"
                    temporary.append(temp_path)
                    file_size = 0
                    with temp_path.open("wb") as destination:
                        while True:
                            chunk = uploaded.stream.read(1024 * 1024)
                            if not chunk:
                                break
                            file_size += len(chunk)
                            if file_size > MAX_UPLOAD_FILE_SIZE:
                                raise ValueError("Each uploaded file must be 100 MiB or smaller.")
                            if total_size + file_size > MAX_REPOSITORY_SIZE:
                                raise ValueError("Repository storage limit is 1 GiB.")
                            destination.write(chunk)
                    total_size += file_size
                    staged.append((temp_path, safe_name, uploaded.filename[:255], file_size))

                for temp_path, safe_name, original_name, file_size in staged:
                    final_path = repo_path / safe_name
                    temp_path.replace(final_path)
                    db.execute(
                        "INSERT INTO files(repository_id,filename,original_name,size,uploaded_at) VALUES(?,?,?,?,?)",
                        (repo["id"], safe_name, original_name, file_size, utcnow()),
                    )
                db.commit()
            except (ValueError, OSError, sqlite3.IntegrityError) as exc:
                db.rollback()
                for temp_path in temporary:
                    try:
                        temp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                if isinstance(exc, ValueError):
                    flash(str(exc))
                else:
                    flash("File upload failed. No database changes were saved.")
                return redirect(request.path)
            create_commit(repo["id"], f"Uploaded {len(staged)} file(s)")
            flash(f"Uploaded {len(staged)} file(s).")
            return redirect(request.path)
    finally:
        db.close()
    return render_template("repository_settings.html", title="Settings", repo=repo)


@app.route("/repo/<username>/<repo_name>/delete", methods=["POST"])
@login_required
def delete_repository(username, repo_name):
    db = get_db()
    try:
        repo = get_repository(db, username, repo_name)
        if not repo:
            abort(404)
        if repo["user_id"] != session["user_id"]:
            abort(403)
        repo_path = safe_repo_path(repo["username"], repo["name"])
        db.execute("DELETE FROM repositories WHERE id=?", (repo["id"],))
        db.commit()
    finally:
        db.close()
    if repo_path.exists():
        shutil.rmtree(repo_path)
    flash(f"Repository '{repo_name}' deleted successfully.")
    return redirect(url_for("dashboard"))


@app.errorhandler(RequestEntityTooLarge)
def too_large(_error):
    return render_template("404.html", title="Upload Too Large"), 413


@app.errorhandler(400)
def bad_request(error):
    return render_template("404.html", title="Bad Request"), 400


@app.errorhandler(403)
def forbidden(error):
    return render_template("404.html", title="Forbidden"), 403


@app.errorhandler(404)
def page_not_found(error):
    return render_template("404.html", title="Target Not Found"), 404


init_database()

if __name__ == "__main__":
    # Debug is opt-in; never enabled implicitly for production deployments.
    app.run(debug=os.environ.get("FLASK_DEBUG", "0") == "1")
