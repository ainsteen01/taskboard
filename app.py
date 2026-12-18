import os
import re
import secrets
import smtplib
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from functools import wraps
from typing import Optional
from zoneinfo import ZoneInfo

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import ForeignKey, String, Text, create_engine, select, text
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship, scoped_session, selectinload,
    sessionmaker,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

try:                                   # reads a local .env file if python-dotenv is installed
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
#test
app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",   # set to 1 when served over https
)
if os.environ.get("BEHIND_PROXY") == "1":   # hosts like Render/Railway put a proxy in front
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)


def _database_url():
    url = os.environ.get("DATABASE_URL", "sqlite:///taskboard.db")
    for prefix in ("postgres://", "postgresql://"):          # Supabase gives these; SQLAlchemy needs a driver
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


raw_engine = create_engine(_database_url(), pool_pre_ping=True, pool_recycle=300)

# On Postgres/Supabase the app keeps its tables in their own schema, so it can share a project
# with other apps without touching their tables. Set DB_SCHEMA=public to use the default schema.
SCHEMA = os.environ.get("DB_SCHEMA", "taskboard") if raw_engine.dialect.name == "postgresql" else None
if SCHEMA and not re.fullmatch(r"[a-z_][a-z0-9_]*", SCHEMA):
    raise SystemExit("DB_SCHEMA may only contain lowercase letters, digits and underscores.")
engine = raw_engine.execution_options(schema_translate_map={None: SCHEMA}) if SCHEMA else raw_engine
db = scoped_session(sessionmaker(bind=engine))
STATUSES = {
    "pending": "Not started",
    "in_progress": "In progress",
    "paused": "Paused",
    "completed": "Completed",
}


# Dates and times use APP_TIMEZONE (e.g. Asia/Kolkata) so "today" is right wherever the server runs.
TZ = ZoneInfo(os.environ["APP_TIMEZONE"]) if os.environ.get("APP_TIMEZONE") else None


def local_now():
    return datetime.now(TZ).replace(tzinfo=None)


def local_today():
    return local_now().date()


# ---------- Models ----------
class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    email: Mapped[str] = mapped_column(String(120), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    tasks: Mapped[list["Task"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class Task(Base):
    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    title: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    task_date: Mapped[date]                      # the date of the task
    expected_date: Mapped[date]                  # expected date of completion
    status: Mapped[str] = mapped_column(String(20), default="pending")
    completed_at: Mapped[Optional[datetime]]
    created_at: Mapped[datetime] = mapped_column(default=local_now)
    user: Mapped[User] = relationship(back_populates="tasks")
    logs: Mapped[list["TimeLog"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="TimeLog.started_at"
    )

    @property
    def status_label(self):
        return STATUSES[self.status]

    @property
    def is_overdue(self):
        return self.status != "completed" and self.expected_date < local_today()

    @property
    def days_left(self):
        return (self.expected_date - local_today()).days

    @property
    def days_late(self):
        """Positive if finished after the expected date, 0 or negative if on time."""
        if not self.completed_at:
            return None
        return (self.completed_at.date() - self.expected_date).days

    @property
    def schedule_total(self):
        """Number of days from the task date to the expected date, both included."""
        return (self.expected_date - self.task_date).days + 1

    @property
    def schedule_day(self):
        """Which day of the schedule today is (0 = not started yet, capped at the total)."""
        return max(0, min(self.schedule_total, (local_today() - self.task_date).days + 1))

    @property
    def schedule_pct(self):
        return round(self.schedule_day / self.schedule_total * 100)

    def _seconds(self, kind):
        now = local_now()
        return sum(log.seconds(now) for log in self.logs if log.kind == kind)

    @property
    def work_seconds(self):
        return self._seconds("work")

    @property
    def pause_seconds(self):
        return self._seconds("pause")


class TimeLog(Base):
    """One stretch of working or pausing on a task. ended_at is empty while it is running."""
    __tablename__ = "time_logs"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))   # "work" or "pause"
    started_at: Mapped[datetime]
    ended_at: Mapped[Optional[datetime]]
    task: Mapped[Task] = relationship(back_populates="logs")

    def seconds(self, now):
        end = self.ended_at or now
        return max(0, int((end - self.started_at).total_seconds()))


if SCHEMA and SCHEMA != "public":
    with raw_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))

Base.metadata.create_all(engine)   # creates any missing tables

if raw_engine.dialect.name == "postgresql":
    # Row Level Security with no policies blocks Supabase's REST API from reading these tables.
    # The app connects as the database owner, so it is unaffected. Only Taskboard's own tables are touched.
    try:
        with raw_engine.begin() as conn:
            for table in ("users", "tasks", "time_logs"):
                conn.execute(text(f'ALTER TABLE "{SCHEMA or "public"}"."{table}" ENABLE ROW LEVEL SECURITY'))
    except Exception as exc:
        print(f"[Taskboard] Could not enable row level security: {exc}", flush=True)

if app.config["SECRET_KEY"] == "dev-only-change-me" and engine.dialect.name != "sqlite":
    print("[Taskboard] WARNING: set SECRET_KEY before using a shared database.", flush=True)


# ---------- Helpers ----------
@app.template_filter("dur")
def format_duration(seconds):
    minutes = int(seconds) // 60
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"


@app.teardown_appcontext
def close_session(_exc):
    db.remove()


@app.before_request
def load_user_and_check_csrf():
    uid = session.get("user_id")
    g.user = db.get(User, uid) if uid else None
    if request.method == "POST":
        token = session.get("csrf_token")
        if not token or token != request.form.get("csrf_token"):
            abort(400, "Invalid form token. Reload the page and try again.")


@app.context_processor
def inject_globals():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return {"csrf_token": session["csrf_token"], "statuses": STATUSES, "today": local_today()}


RESET_MAX_AGE = 3600  # reset links work for one hour


def hash_password(password):
    return generate_password_hash(password, method="pbkdf2:sha256")


def password_error(password, confirm):
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if password != confirm:
        return "The two passwords don't match."
    return None


def _reset_serializer():
    return URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="password-reset")


def make_reset_token(user):
    # Includes the tail of the current hash, so the link stops working once the password changes.
    return _reset_serializer().dumps({"uid": user.id, "h": user.password_hash[-10:]})


def user_from_reset_token(token):
    try:
        data = _reset_serializer().loads(token, max_age=RESET_MAX_AGE)
    except BadSignature:   # also covers expired links
        return None
    user = db.get(User, data.get("uid"))
    return user if user and user.password_hash[-10:] == data.get("h") else None


def send_reset_email(user, link):
    """Emails the link if SMTP_HOST is set; otherwise prints it in the terminal (local use)."""
    host = os.environ.get("SMTP_HOST")
    if not host:
        print(f"\n[Taskboard] Password reset link for {user.email}:\n{link}\n", flush=True)
        return
    msg = EmailMessage()
    msg["Subject"] = "Reset your Taskboard password"
    msg["From"] = os.environ.get("MAIL_FROM", os.environ.get("SMTP_USER", "no-reply@taskboard.local"))
    msg["To"] = user.email
    msg.set_content(
        f"Hi {user.username},\n\nUse this link to choose a new password. It works for 1 hour:\n\n{link}\n\n"
        "If you didn't ask for this, you can ignore this email."
    )
    try:
        with smtplib.SMTP(host, int(os.environ.get("SMTP_PORT", "587")), timeout=15) as smtp:
            smtp.starttls()
            if os.environ.get("SMTP_USER"):
                smtp.login(os.environ["SMTP_USER"], os.environ.get("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
    except Exception as exc:   # never reveal mail problems to the visitor
        print(f"[Taskboard] Could not send reset email: {exc}", flush=True)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def own_task_or_404(task_id):
    task = db.get(Task, task_id)
    if task is None or task.user_id != g.user.id:
        abort(404)
    return task


def close_open_logs(task, now):
    for log in task.logs:
        if log.ended_at is None:
            log.ended_at = now


def open_log(task, kind, now):
    task.logs.append(TimeLog(kind=kind, started_at=now))


def performance(user_id):
    """Numbers for the 7-day panel: daily work/pause time, tasks done and due, plus totals."""
    now = local_now()
    days = [local_today() - timedelta(days=i) for i in range(6, -1, -1)]
    work = {d: 0 for d in days}
    pause = {d: 0 for d in days}
    done = {d: 0 for d in days}
    due = {d: 0 for d in days}

    logs = db.scalars(
        select(TimeLog).join(Task)
        .where(Task.user_id == user_id, TimeLog.started_at >= datetime.combine(days[0], time.min))
    ).all()
    for log in logs:
        bucket = work if log.kind == "work" else pause
        bucket[log.started_at.date()] += log.seconds(now)

    completed = on_time = 0
    for t in db.scalars(select(Task).where(Task.user_id == user_id)).all():
        if t.completed_at and t.completed_at.date() in done:
            done[t.completed_at.date()] += 1
            completed += 1
            on_time += t.days_late <= 0
        if t.expected_date in due:
            due[t.expected_date] += 1

    peak = max([work[d] + pause[d] for d in days] + [1])
    chart = []
    for d in days:
        wh = round(work[d] / peak * 120)
        ph = round(pause[d] / peak * 120)
        chart.append({
            "label": "Today" if d == local_today() else d.strftime("%a"),
            "work_h": max(wh, 3) if work[d] else 0,
            "pause_h": max(ph, 3) if pause[d] else 0,
            "work": work[d], "pause": pause[d], "done": done[d], "due": due[d],
        })
    total_work, total_pause = sum(work.values()), sum(pause.values())
    tracked = total_work + total_pause
    return {
        "chart": chart, "work": total_work, "pause": total_pause,
        "pause_pct": round(total_pause / tracked * 100) if tracked else None,
        "completed": completed, "on_time": on_time, "tracked": tracked,
    }


# ---------- Auth ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        error = None
        if len(username) < 3:
            error = "Username must be at least 3 characters."
        elif "@" not in email:
            error = "Enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif db.scalar(select(User).where((User.username == username) | (User.email == email))):
            error = "That username or email is already registered."
        if error:
            flash(error, "error")
        else:
            user = User(
                username=username, email=email,
                password_hash=hash_password(password),
            )
            db.add(user)
            db.commit()
            session.clear()
            session["user_id"] = user.id
            return redirect(url_for("dashboard"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        user = db.scalar(select(User).where(User.username == username))
        if user and check_password_hash(user.password_hash, request.form.get("password", "")):
            session.clear()
            session["user_id"] = user.id
            return redirect(url_for("dashboard"))
        flash("Username or password is incorrect.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/forgot", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        user = db.scalar(select(User).where(User.email == email))
        if user:
            send_reset_email(user, url_for("reset_password", token=make_reset_token(user), _external=True))
        # Same message whether or not the email exists, so accounts can't be guessed.
        flash("If that email is registered, a reset link is on its way. It works for 1 hour.", "ok")
        return redirect(url_for("login"))
    return render_template("forgot.html")


@app.route("/reset/<token>", methods=["GET", "POST"])
def reset_password(token):
    user = user_from_reset_token(token)
    if user is None:
        flash("This reset link is invalid or has expired. Request a new one.", "error")
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        password = request.form.get("password", "")
        error = password_error(password, request.form.get("confirm", ""))
        if error:
            flash(error, "error")
        else:
            user.password_hash = hash_password(password)
            db.commit()
            session.clear()
            flash("Password updated. Log in with your new password.", "ok")
            return redirect(url_for("login"))
    return render_template("reset.html")


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        password = request.form.get("password", "")
        if not check_password_hash(g.user.password_hash, request.form.get("current", "")):
            flash("Your current password is incorrect.", "error")
        elif (error := password_error(password, request.form.get("confirm", ""))):
            flash(error, "error")
        else:
            g.user.password_hash = hash_password(password)
            db.commit()
            flash("Password changed.", "ok")
            return redirect(url_for("dashboard"))
    return render_template("password.html")


# ---------- Tasks ----------
@app.route("/")
@login_required
def dashboard():
    tasks = db.scalars(
        select(Task).options(selectinload(Task.logs))
        .where(Task.user_id == g.user.id, Task.status != "completed")
        .order_by(Task.expected_date, Task.id)
    ).all()
    counts = {
        "pending": sum(t.status == "pending" for t in tasks),
        "in_progress": sum(t.status == "in_progress" for t in tasks),
        "paused": sum(t.status == "paused" for t in tasks),
        "overdue": sum(t.is_overdue for t in tasks),
    }
    return render_template("dashboard.html", tasks=tasks, counts=counts, stats=performance(g.user.id))


@app.route("/completed")
@login_required
def completed():
    tasks = db.scalars(
        select(Task).options(selectinload(Task.logs))
        .where(Task.user_id == g.user.id, Task.status == "completed")
        .order_by(Task.completed_at.desc())
        .limit(20)
    ).all()
    return render_template("completed.html", tasks=tasks)


@app.route("/tasks/new", methods=["GET", "POST"])
@login_required
def new_task():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        try:
            task_date = date.fromisoformat(request.form.get("task_date", ""))
            expected = date.fromisoformat(request.form.get("expected_date", ""))
        except ValueError:
            task_date = expected = None
        error = None
        if not title:
            error = "Give the task a title."
        elif not task_date or not expected:
            error = "Choose both a task date and an expected completion date."
        elif expected < task_date:
            error = "The expected completion date can't be before the task date."
        if error:
            flash(error, "error")
        else:
            db.add(Task(
                user_id=g.user.id, title=title,
                description=request.form.get("description", "").strip(),
                task_date=task_date, expected_date=expected,
            ))
            db.commit()
            flash("Task added.", "ok")
            return redirect(url_for("dashboard"))
    return render_template("new_task.html")


@app.route("/tasks/<int:task_id>")
@login_required
def task_detail(task_id):
    task = own_task_or_404(task_id)
    now = local_now()
    entries = [
        {"kind": log.kind, "start": log.started_at, "end": log.ended_at, "seconds": log.seconds(now)}
        for log in task.logs
    ]
    longest = max((e["seconds"] for e in entries if e["kind"] == "work"), default=0)
    return render_template("task.html", task=task, entries=entries, longest=longest)


@app.post("/tasks/<int:task_id>/action")
@login_required
def task_action(task_id):
    task = own_task_or_404(task_id)
    action = request.form.get("action")
    now = local_now()

    if action == "start" and task.status == "pending":
        open_log(task, "work", now)
        task.status = "in_progress"
    elif action == "pause" and task.status == "in_progress":
        close_open_logs(task, now)
        open_log(task, "pause", now)
        task.status = "paused"
    elif action == "resume" and task.status == "paused":
        close_open_logs(task, now)
        open_log(task, "work", now)
        task.status = "in_progress"
    elif action == "complete" and task.status != "completed":
        close_open_logs(task, now)
        task.status = "completed"
        task.completed_at = now
    elif action == "reopen" and task.status == "completed":
        task.completed_at = None
        open_log(task, "work", now)
        task.status = "in_progress"
    else:
        abort(400)

    db.commit()
    return redirect(request.referrer or url_for("dashboard"))


@app.post("/tasks/<int:task_id>/delete")
@login_required
def delete_task(task_id):
    db.delete(own_task_or_404(task_id))
    db.commit()
    return redirect(request.referrer or url_for("dashboard"))


if __name__ == "__main__":
    app.run(debug=True)
