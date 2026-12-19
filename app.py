import hashlib
import hmac
import os
import re
import secrets
from datetime import date, datetime, time, timedelta
from functools import wraps
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo
from sqlalchemy import ForeignKey, String, Text, and_, create_engine, or_, select, text
import requests
from dotenv import load_dotenv
from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for
from sqlalchemy import ForeignKey, String, Text, create_engine, select, text
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship, scoped_session, selectinload,
    sessionmaker,
)
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE") == "1",   # set to 1 when served over https
)
if os.environ.get("BEHIND_PROXY") == "1":   # hosts like Render/Railway put a proxy in front
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

TELEGRAM_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TELEGRAM_USERNAME = os.environ["TELEGRAM_BOT_USERNAME"]
TELEGRAM_WEBHOOK_SECRET = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
DEFAULT_COUNTRY_CODE = os.environ.get("DEFAULT_COUNTRY_CODE", "91")

OTP_TTL = timedelta(minutes=10)
OTP_RESEND_WAIT = timedelta(seconds=60)
OTP_MAX_ATTEMPTS = 5
LINK_TTL = timedelta(minutes=30)


def _database_url():
    url = os.environ.get("DATABASE_URL", "sqlite:///taskboard.db")
    for prefix in ("postgres://", "postgresql://"):          # Supabase gives these; SQLAlchemy needs a driver
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


engine = create_engine(_database_url(), pool_pre_ping=True, pool_recycle=300)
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
    mobile: Mapped[str] = mapped_column(String(20), unique=True)     # replaces email
    password_hash: Mapped[str] = mapped_column(String(255))
    telegram_chat_id: Mapped[Optional[str]] = mapped_column(String(50), unique=True, nullable=True)
    telegram_link_token_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    telegram_link_expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    otp_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    otp_expires_at: Mapped[Optional[datetime]] = mapped_column(nullable=True)
    otp_attempts: Mapped[int] = mapped_column(default=0)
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


Base.metadata.create_all(engine)   # creates any missing tables (does NOT alter existing ones)

if engine.dialect.name == "postgresql":
    # Supabase exposes public tables through its REST API. Row Level Security with no policies
    # blocks that API; this app connects as the database owner, so it is unaffected.
    try:
        with engine.begin() as conn:
            for table in ("users", "tasks", "time_logs"):
                conn.execute(text(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY'))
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
    if request.endpoint == "static":
        return    
    uid = session.get("user_id")
    g.user = db.get(User, uid) if uid else None
    # Telegram can't send our CSRF token; the webhook is protected by its own secret header instead.
    if request.method == "POST" and request.endpoint != "telegram_webhook":
        token = session.get("csrf_token")
        if not token or token != request.form.get("csrf_token"):
            abort(400, "Invalid form token. Reload the page and try again.")


@app.context_processor
def inject_globals():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_hex(16)
    return {
        "csrf_token": session["csrf_token"],
        "statuses": STATUSES,
        "today": local_today(),
        "bot_username": TELEGRAM_USERNAME,
    }


def hash_password(password):
    return generate_password_hash(password, method="pbkdf2:sha256")


def password_error(password, confirm):
    if len(password) < 8:
        return "Password must be at least 8 characters."
    if password != confirm:
        return "The two passwords don't match."
    return None


def normalize_mobile(raw):
    """Returns +<digits> (E.164 style) or None. A bare 10-digit number gets the default country code."""
    digits = re.sub(r"[\s\-()]", "", raw or "")
    if digits.startswith("00"):
        digits = "+" + digits[2:]
    if not digits.startswith("+"):
        if re.fullmatch(r"\d{10}", digits):
            digits = "+" + DEFAULT_COUNTRY_CODE + digits
        else:
            return None
    return digits if re.fullmatch(r"\+\d{10,15}", digits) else None


def telegram_send_message(chat_id, message, reply_markup=None):
    payload = {"chat_id": chat_id, "text": message}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    r = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
        json=payload,
        timeout=10,
    )
    r.raise_for_status()


SHARE_KEYBOARD = {
    "keyboard": [[{"text": "📱 Share my number", "request_contact": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
}
REMOVE_KEYBOARD = {"remove_keyboard": True}


def _sha256(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _otp_digest(user, otp):
    key = app.config["SECRET_KEY"].encode()
    return hmac.new(key, f"{user.id}:{otp}".encode(), hashlib.sha256).hexdigest()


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
    window_start = datetime.combine(days[0], time.min)
    work = {d: 0 for d in days}
    pause = {d: 0 for d in days}
    done = {d: 0 for d in days}
    due = {d: 0 for d in days}

    logs = db.scalars(
        select(TimeLog).join(Task)
        .where(Task.user_id == user_id, TimeLog.started_at >= window_start)
    ).all()
    for log in logs:
        bucket = work if log.kind == "work" else pause
        bucket[log.started_at.date()] += log.seconds(now)

    # Only tasks completed or due inside the 7-day window can affect these numbers,
    # so there is no need to load the user's whole task history.
    recent_tasks = db.scalars(
        select(Task).where(
            Task.user_id == user_id,
            or_(
                Task.completed_at >= window_start,
                and_(Task.expected_date >= days[0], Task.expected_date <= days[-1]),
            ),
        )
    ).all()

    completed = on_time = 0
    for t in recent_tasks:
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

@app.route("/health")
def health():
    return "ok", 200
# ---------- Auth ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        mobile = normalize_mobile(request.form.get("mobile"))
        password = request.form.get("password", "")
        error = None
        if len(username) < 3:
            error = "Username must be at least 3 characters."
        elif not mobile:
            error = "Enter a valid mobile number."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif db.scalar(select(User).where((User.username == username) | (User.mobile == mobile))):
            error = "That username or mobile number is already registered."
        if error:
            flash(error, "error")
        else:
            user = User(username=username, mobile=mobile, password_hash=hash_password(password))
            db.add(user)
            db.commit()
            session.clear()
            session["user_id"] = user.id
            flash("Account created. Connect Telegram so you can recover your password.", "ok")
            return redirect(url_for("telegram_link"))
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
        mobile = normalize_mobile(request.form.get("mobile"))
        user = db.scalar(select(User).where(User.mobile == mobile)) if mobile else None
        now = local_now()
        if user and user.telegram_chat_id:
            # otp_expires_at - OTP_TTL is when the last code was sent.
            recently_sent = (
                user.otp_expires_at is not None
                and user.otp_expires_at - OTP_TTL > now - OTP_RESEND_WAIT
            )
            if not recently_sent:
                otp = f"{secrets.randbelow(1_000_000):06d}"
                user.otp_hash = _otp_digest(user, otp)
                user.otp_expires_at = now + OTP_TTL
                user.otp_attempts = 0
                db.commit()
                try:
                    telegram_send_message(
                        user.telegram_chat_id,
                        f"Your Taskboard password reset code is {otp}. It expires in 10 minutes. "
                        "If you didn't request this, ignore this message.",
                    )
                except Exception as exc:   # never reveal delivery problems to the visitor
                    print(f"[Taskboard] Could not send OTP: {exc}", flush=True)
        # Same response whether or not the number exists, so accounts can't be guessed.
        session["reset_mobile"] = mobile or ""
        flash("If that number is registered and linked to Telegram, a code has been sent.", "ok")
        return redirect(url_for("verify_otp"))
    return render_template("forgot.html")


@app.route("/forgot/verify", methods=["GET", "POST"])
def verify_otp():
    mobile = session.get("reset_mobile")
    if not mobile:
        return redirect(url_for("forgot_password"))
    if request.method == "POST":
        otp = request.form.get("otp", "").strip()
        password = request.form.get("password", "")
        new_username = request.form.get("username", "").strip()   # optional
        error = password_error(password, request.form.get("confirm", ""))
        user = db.scalar(select(User).where(User.mobile == mobile))
        valid = False
        if not error and user and user.otp_hash and user.otp_expires_at and user.otp_expires_at > local_now():
            if user.otp_attempts >= OTP_MAX_ATTEMPTS:
                error = "Too many wrong attempts. Request a new code."
            else:
                valid = hmac.compare_digest(user.otp_hash, _otp_digest(user, otp))
                if not valid:
                    user.otp_attempts += 1
                    db.commit()

        # Only checked after the code is proven valid, so this can't be used to probe usernames.
        username_error = None
        if valid and new_username and new_username != user.username:
            if not 3 <= len(new_username) <= 50:
                username_error = "Username must be 3 to 50 characters."
            elif db.scalar(select(User).where(User.username == new_username, User.id != user.id)):
                username_error = "That username is already taken."

        if error:
            flash(error, "error")
        elif not valid:
            flash("Invalid or expired code.", "error")
        elif username_error:
            flash(username_error, "error")      # the code stays valid, so they can retry
        else:
            if new_username:
                user.username = new_username
            user.password_hash = hash_password(password)
            user.otp_hash = None
            user.otp_expires_at = None
            user.otp_attempts = 0
            db.commit()
            session.clear()
            flash(f"Updated. Log in as {user.username} with your new password.", "ok")
            return redirect(url_for("login"))
    return render_template("verify_otp.html")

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

@app.route("/telegram/connect")
def telegram_connect():
    return render_template("telegram_connect.html", link=f"https://t.me/{TELEGRAM_USERNAME}")

# ---------- Telegram linking ----------
@app.route("/telegram/link")
@login_required
def telegram_link():
    token = secrets.token_urlsafe(24)            # 32 chars, valid for Telegram's ?start= parameter
    g.user.telegram_link_token_hash = _sha256(token)
    g.user.telegram_link_expires_at = local_now() + LINK_TTL
    db.commit()
    link = f"https://t.me/{TELEGRAM_USERNAME}?start={token}"
    return render_template("telegram_link.html", link=link, linked=bool(g.user.telegram_chat_id))

def _link_chat(user, chat_id):
    """Links a Telegram chat to a user. Returns (reply_text, keyboard)."""
    other = db.scalar(select(User).where(User.telegram_chat_id == chat_id, User.id != user.id))
    if other:
        return "This Telegram account is already linked to another Taskboard user.", REMOVE_KEYBOARD
    user.telegram_chat_id = chat_id
    user.telegram_link_token_hash = None
    user.telegram_link_expires_at = None
    db.commit()
    return f"Connected! Hi {user.username}, password reset codes will be sent here.", REMOVE_KEYBOARD


@app.post("/telegram/webhook")
def telegram_webhook():
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not TELEGRAM_WEBHOOK_SECRET or not hmac.compare_digest(supplied, TELEGRAM_WEBHOOK_SECRET):
        abort(403)

    msg = (request.get_json(silent=True) or {}).get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    sender_id = str((msg.get("from") or {}).get("id", ""))
    text_ = (msg.get("text") or "").strip()
    contact = msg.get("contact")
    if not chat_id:
        return "", 200

    reply, markup = None, None

    if contact:
        # Only accept the sender's own number, not a forwarded contact card.
        if str(contact.get("user_id", "")) != sender_id:
            reply, markup = "Please use the button to share your own number.", SHARE_KEYBOARD
        else:
            digits = re.sub(r"\D", "", contact.get("phone_number", ""))
            mobile = normalize_mobile("+" + digits) if digits else None
            user = db.scalar(select(User).where(User.mobile == mobile)) if mobile else None
            if not user:
                reply, markup = ("No Taskboard account uses this number. "
                                 "Register on the website first, then come back."), REMOVE_KEYBOARD
            else:
                reply, markup = _link_chat(user, chat_id)

    elif text_.startswith("/start"):
        parts = text_.split(maxsplit=1)
        if len(parts) == 2:                          # opened from the website link
            user = db.scalar(select(User).where(User.telegram_link_token_hash == _sha256(parts[1])))
            if user and user.telegram_link_expires_at and user.telegram_link_expires_at >= local_now():
                reply, markup = _link_chat(user, chat_id)
        if reply is None:                            # plain /start, or an expired token
            reply = ("Welcome to Taskboard! Tap the button below to share your phone number "
                     "and connect your account.")
            markup = SHARE_KEYBOARD

    if reply:
        try:
            telegram_send_message(chat_id, reply, markup)
        except Exception as exc:
            print(f"[Taskboard] Telegram reply failed: {exc}", flush=True)
    return "", 200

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
