# SkillForge

SkillForge is a Flask + SQLite learning and project-sharing community. It combines project repositories, learning resources, learning paths, profiles, stars, and an admin review flow for submitted YouTube resources.

## What was fixed

- Consolidated the old `app.py` implementation into `main.py`; `app.py` is now a compatibility launcher.
- Added real database migrations for older databases, including the missing `users.is_admin` column.
- Added SQLite foreign-key enforcement and cascade behavior.
- Added missing `Markdown` and `bleach` dependencies.
- Fixed Markdown sanitization and the broken `render_markdown` helper.
- Replaced the hard-coded Flask secret with an environment variable; development uses a random ephemeral key.
- Disabled implicit Flask debug mode.
- Added CSRF protection to all state-changing POST requests.
- Hardened session-cookie defaults and common security headers.
- Added validation for usernames, repository names, skill levels, resource types, and YouTube URLs.
- Added path-containment checks for repository and file access.
- Added per-file upload limits, repository size limits, and atomic staging of uploads.
- Added safe repository deletion with database cascades and filesystem containment.
- Added safer password hashing for new accounts while retaining compatibility with existing accounts.
- Added explicit admin bootstrap through `SKILLFORGE_ADMIN_USERNAME` instead of silently making the first user an admin.
- Removed the unused Grok API placeholder and the duplicate legacy implementation.

## Run locally

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Copy `.env.example` to `.env` and set `FLASK_SECRET_KEY` for a stable installation. If using the existing bundled database, the app automatically migrates the old schema on startup.

Then:

```bash
python main.py
```

For a production deployment, use a WSGI server such as Gunicorn or Waitress rather than Flask's development server, terminate TLS at your reverse proxy, set a strong `FLASK_SECRET_KEY`, and set `FLASK_SESSION_COOKIE_SECURE=1`.

## Admin

Set `SKILLFORGE_ADMIN_USERNAME` to an existing username before starting the app. The matching account is marked as an administrator on startup.

## Data compatibility

The included `skillforge.db` is retained so existing seed resources and local data are not thrown away. The application performs additive migrations at startup rather than assuming a fresh database.
