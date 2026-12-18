# Taskboard

Flask + SQLAlchemy task tracker: register, add tasks with a date and expected completion date,
track work and pause time, see a 7-day performance chart.

## Run locally
    python3 -m venv venv && source venv/bin/activate
    pip install -r requirements.txt
    cp .env.example .env        # then edit it
    flask --app app run --port 5001 --debug

With no `DATABASE_URL` it uses a local SQLite file (`taskboard.db`).

## Use Supabase as the database
1. Create a project at supabase.com and note the database password.
2. Dashboard > Connect > **Session pooler** > copy the URI into `DATABASE_URL` in `.env`.
3. Start the app. Tables are created on first run and Row Level Security is switched on for them.

## Host it so it works from anywhere
Supabase only stores data. Deploy the app to a host such as Render, Railway or Fly.io:
build command `pip install -r requirements.txt`, start command `gunicorn app:app`, and set the
environment variables from `.env.example` (including `COOKIE_SECURE=1` and `BEHIND_PROXY=1`).
