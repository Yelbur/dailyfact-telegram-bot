#!/usr/bin/env python3
"""Daily Fact bot.

One #dailyfact per day in a Telegram group. A shuffled-bag rotation picks who
posts next, the bot reminds the assignee once at 18:00 (and on demand with
/pester), and members rate facts 1-5 with inline buttons.

Config (environment variables):
    BOT_TOKEN  required
    TZ_NAME    default Asia/Almaty
    HASHTAG    default #dailyfact
    DB_PATH    default dailyfact.db
    PESTER_FILE default pester_lines.txt next to bot.py (one reminder line per
               line, {name} = the person; edit any time, no restart needed)

Run:  python bot.py          (long polling; keep it running 24/7)
Needs: python-telegram-bot[job-queue]>=21,<23  and  tzdata
"""
import html
import logging
import os
import random
import re
import sqlite3
import time
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, Defaults, MessageHandler, filters)

TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Almaty"))
HASHTAG = os.environ.get("HASHTAG", "#dailyfact").strip()
if not HASHTAG.startswith("#"):
    HASHTAG = "#" + HASHTAG
DB_PATH = os.environ.get("DB_PATH", "dailyfact.db")
PESTER_FILE = os.environ.get(
    "PESTER_FILE", os.path.join(os.path.dirname(os.path.abspath(__file__)), "pester_lines.txt"))
REMINDER_TIME = dtime(18, 0)   # the one automatic reminder each day
NERD = "\U0001F913"
TAG_RE = re.compile(r"(?<![\w#])" + re.escape(HASHTAG) + r"(?!\w)", re.IGNORECASE)
STARTED = time.time()
log = logging.getLogger("dailyfact")

# ---------------------------------------------------------------- database --

SCHEMA = """
CREATE TABLE IF NOT EXISTS members (
    user_id INTEGER PRIMARY KEY, name TEXT, username TEXT,
    active INTEGER NOT NULL DEFAULT 1, away INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS bag (user_id INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
    text TEXT NOT NULL, day TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS ratings (
    fact_id INTEGER NOT NULL, user_id INTEGER NOT NULL, score INTEGER NOT NULL,
    PRIMARY KEY (fact_id, user_id));
CREATE TABLE IF NOT EXISTS pesters (user_id INTEGER PRIMARY KEY, n INTEGER NOT NULL DEFAULT 0);
"""

db: sqlite3.Connection = None  # opened in open_db()


def open_db(path):
    global db
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    cols = {r["name"] for r in db.execute("PRAGMA table_info(members)")}
    if "nick" not in cols:                      # added after the first version
        db.execute("ALTER TABLE members ADD COLUMN nick TEXT")
    db.commit()


def get_state(key):
    row = db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_state(key, value):
    if value is None:
        db.execute("DELETE FROM state WHERE key=?", (key,))
    else:
        db.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?, ?)", (key, str(value)))


def get_assignee():
    v = get_state("assignee")
    return int(v) if v else None


def get_due():
    v = get_state("due")
    return date.fromisoformat(v) if v else None


def assign(user_id, due):
    set_state("assignee", user_id)
    set_state("due", due.isoformat() if due else None)


def member(user_id):
    return db.execute("SELECT * FROM members WHERE user_id=?", (user_id,)).fetchone()


def eligible():
    """Members who can get a turn: joined, not away."""
    return [r[0] for r in db.execute(
        "SELECT user_id FROM members WHERE active=1 AND away=0 ORDER BY user_id")]


def bag_ids():
    return [r[0] for r in db.execute("SELECT user_id FROM bag ORDER BY user_id")]


def fact_on(day):
    return db.execute("SELECT 1 FROM facts WHERE day=?", (day.isoformat(),)).fetchone() is not None


def any_facts():
    return db.execute("SELECT 1 FROM facts LIMIT 1").fetchone() is not None


# ------------------------------------------------------------- core logic --
# Plain functions with no Telegram objects, so they are easy to test.
# Callers wrap writes in `with db:` so each action commits as one unit.

def upsert_member(user_id, name, username):
    """Register (or re-activate) a member and refresh their name.
    Returns True if they were added to the rotation just now."""
    row = member(user_id)
    if row is None:
        db.execute("INSERT INTO members(user_id, name, username) VALUES (?, ?, ?)",
                   (user_id, name, username))
        db.execute("INSERT OR IGNORE INTO bag(user_id) VALUES (?)", (user_id,))
        return True
    db.execute("UPDATE members SET name=?, username=? WHERE user_id=?", (name, username, user_id))
    if not row["active"]:
        db.execute("UPDATE members SET active=1 WHERE user_id=?", (user_id,))
        db.execute("INSERT OR IGNORE INTO bag(user_id) VALUES (?)", (user_id,))
        return True
    return False


def draw(exclude=None):
    """Take the next person out of the shuffled bag.
    When the bag is empty it is refilled with everyone eligible; `exclude`
    (the person who just had a turn) can't be drawn first, so nobody goes
    twice in a row across a round boundary."""
    elig = set(eligible())
    cand = [u for u in bag_ids() if u in elig and u != exclude]
    if not cand:
        db.execute("DELETE FROM bag")
        db.executemany("INSERT INTO bag(user_id) VALUES (?)", [(u,) for u in sorted(elig)])
        cand = [u for u in sorted(elig) if u != exclude] or sorted(elig)
    if not cand:
        return None
    pick = random.choice(cand)
    db.execute("DELETE FROM bag WHERE user_id=?", (pick,))
    return pick


def post_fact(user_id, text, day):
    """Try to record a fact. Returns (status, info):
    ('already_today', None) | ('not_turn', assignee_id) | ('ok', (fact_id, next_id))"""
    if fact_on(day):
        return "already_today", None
    assignee = get_assignee()
    if assignee is not None and assignee != user_id:
        return "not_turn", assignee
    with db:
        cur = db.execute("INSERT INTO facts(user_id, text, day, ts) VALUES (?, ?, ?, ?)",
                         (user_id, text, day.isoformat(), int(time.time())))
        if assignee is None:
            # Very first fact (or restart after everyone was away):
            # the poster sits out the first round.
            db.execute("DELETE FROM bag")
            db.executemany("INSERT INTO bag(user_id) VALUES (?)",
                           [(u,) for u in eligible() if u != user_id])
        else:
            db.execute("DELETE FROM bag WHERE user_id=?", (user_id,))
        nxt = draw(exclude=user_id)
        assign(nxt, day + timedelta(days=1))
    return "ok", (cur.lastrowid, nxt)


def pass_turn(user_id, today):
    """Assignee gives up the turn (/skip, /away, leaving). They are not put
    back into the current round. Returns the new assignee (or None)."""
    nxt = draw(exclude=user_id)
    due = max(get_due() or today, today)
    assign(nxt, due)
    return nxt


def set_away(user_id, away, today):
    """Returns the new assignee if the turn moved, else None."""
    db.execute("UPDATE members SET away=? WHERE user_id=?", (1 if away else 0, user_id))
    if away and get_assignee() == user_id:
        return pass_turn(user_id, today)
    if not away:
        db.execute("INSERT OR IGNORE INTO bag(user_id) VALUES (?)", (user_id,))
        if get_assignee() is None and any_facts():   # everyone was away until now
            nxt = draw()
            assign(nxt, max(get_due() or today, today))
            return nxt
    return None


def leave(user_id, today):
    """Member left the group. Returns (was_assignee, new_assignee)."""
    db.execute("UPDATE members SET active=0 WHERE user_id=?", (user_id,))
    db.execute("DELETE FROM bag WHERE user_id=?", (user_id,))
    if get_assignee() == user_id:
        return True, pass_turn(user_id, today)
    return False, None


def streak(today):
    days = {date.fromisoformat(r[0]) for r in db.execute("SELECT DISTINCT day FROM facts")}
    d = today if today in days else today - timedelta(days=1)
    n = 0
    while d in days:
        n += 1
        d -= timedelta(days=1)
    return n


def rate(fact_id, user_id, score):
    row = db.execute("SELECT user_id FROM facts WHERE id=?", (fact_id,)).fetchone()
    if row is None:
        return "gone"
    if row[0] == user_id:
        return "own"
    with db:
        db.execute("INSERT OR REPLACE INTO ratings(fact_id, user_id, score) VALUES (?, ?, ?)",
                   (fact_id, user_id, score))
    return "ok"


def rating_summary(fact_id):
    avg, n = db.execute("SELECT AVG(score), COUNT(*) FROM ratings WHERE fact_id=?",
                        (fact_id,)).fetchone()
    return (avg or 0.0), n


def add_pester(user_id):
    db.execute("INSERT INTO pesters(user_id, n) VALUES (?, 1) "
               "ON CONFLICT(user_id) DO UPDATE SET n = n + 1", (user_id,))


# ----------------------------------------------------------------- helpers --

def today_local():
    return datetime.now(TZ).date()


def name_of(user_id):
    """Nickname (or Telegram name), HTML-escaped, without pinging anyone."""
    row = member(user_id)
    if row is None:
        return f"user {user_id}"
    return html.escape(row["nick"] or row["name"] or f"user {user_id}")


def mention(user_id):
    """Pings them. Shows their nickname if set, else @username, else their name."""
    row = member(user_id)
    if row and row["username"] and not row["nick"]:
        return "@" + row["username"]
    return f'<a href="tg://user?id={user_id}">{name_of(user_id)}</a>'


def clean_fact(raw):
    text = TAG_RE.sub("", raw)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(" \n:-\u2013\u2014")


def short(text, n=120):
    text = " ".join(text.split())
    return html.escape(text if len(text) <= n else text[: n - 1] + "\u2026")


def due_words(due, today):
    if due is None:
        return ""
    if due > today:
        return "due tomorrow" if due == today + timedelta(days=1) else f"due {due:%d %b}"
    if due == today:
        return "due today"
    days = (today - due).days
    return f"overdue by {days} day{'s' if days != 1 else ''}"


def rating_keyboard(fact_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton(str(i), callback_data=f"r:{fact_id}:{i}")
                                  for i in range(1, 6)]])


def in_bound_group(update):
    chat, bound = update.effective_chat, get_state("chat_id")
    return chat is not None and bound is not None and str(chat.id) == bound


def group_only(fn):
    """Commands that only make sense in the bound group."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if in_bound_group(update):
            return await fn(update, context)
        if update.effective_chat and update.effective_chat.type == "private":
            await update.effective_message.reply_text("Use this command in the group.")
    wrapper.__name__ = fn.__name__
    return wrapper


def is_member(user_id):
    row = member(user_id)
    return row is not None and bool(row["active"])


def group_or_private(fn):
    """Commands that work in the group, or in a private chat with the bot
    for people who have joined the rotation (keeps the group chat tidy)."""
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if in_bound_group(update):
            return await fn(update, context)
        chat, user = update.effective_chat, update.effective_user
        if chat is None or chat.type != "private" or user is None:
            return                                  # some other group: ignore
        if get_state("chat_id") is None:
            await update.effective_message.reply_text("I'm not set up in a group yet.")
        elif not is_member(user.id):
            await update.effective_message.reply_text(
                "Only people in the group's rotation can do this here. Send /join in the group first.")
        else:
            return await fn(update, context)
    wrapper.__name__ = fn.__name__
    return wrapper


HELP = (
    "<b>Daily Fact bot</b>\n"
    f"Each day one person shares an interesting fact with {html.escape(HASHTAG)} "
    "(text or a photo caption). I pick who's next at random, so everyone gets one turn "
    "per round, and I remind them at 18:00 if the fact isn't in yet.\n\n"
    "/join - join the rotation (writing anything here also works)\n"
    "/who - whose turn it is\n"
    "/skip - pass your turn to someone else\n"
    "/away - pause your turns, /back - resume\n"
    "/streak - days in a row with a fact\n"
    "/random - a random past fact\n"
    "/facts - the last 10 facts\n"
    "/top - best-rated facts (2+ votes)\n"
    "/stats - facts per person\n"
    "/pester - nudge whoever's turn it is\n"
    "/addpester text - add a pester line ({name} = the person)\n"
    "/pesterlines - list the pester lines\n"

    "/forgetful - who needed the most reminders\n"
    "/nick Name - set the name I call you (/nick reset to undo)\n"
    "  (/nick, /addpester and /pesterlines also work in a private chat with me)\n"
    "/ping - is the bot alive?"
)


# ---------------------------------------------------------------- handlers --

async def register(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Runs first for every new group message: registers the sender."""
    user = update.effective_user
    if not in_bound_group(update) or user is None or user.is_bot:
        return
    with db:
        upsert_member(user.id, user.full_name, user.username)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat, user, msg = update.effective_chat, update.effective_user, update.effective_message
    if chat.type == "private":
        if get_state("chat_id") and user and is_member(user.id):
            await msg.reply_text(
                f"Hi {name_of(user.id)}! You can do these here without cluttering the group:\n"
                "/nick Name - set the name I call you (/nick reset to undo)\n"
                "/addpester text - add a pester line ({name} = the person)\n"
                "/pesterlines - list the pester lines\n"
                "/delpester N - remove one (group admins)")
        else:
            await msg.reply_text(HELP + "\n\nAdd me to your group and send /start there. "
                                 "Once you've joined the rotation, you can also add pester lines here.")
        return
    bound = get_state("chat_id")
    if bound and bound != str(chat.id):
        await msg.reply_text("Sorry, I already belong to another group.")
        return
    with db:
        set_state("chat_id", chat.id)
        if user and not user.is_bot:
            upsert_member(user.id, user.full_name, user.username)
    if bound:
        await msg.reply_text("I'm already set up here. /help shows what I can do.")
        return
    await msg.reply_text(
        "Hi! I'm now running this group's daily fact.\n"
        "Everyone who wants a turn: send /join (or just write something here).\n"
        f"Whoever posts the first {html.escape(HASHTAG)} starts the rotation.\n\n/help for all commands.")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(HELP)


@group_only
async def cmd_join(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    with db:
        upsert_member(user.id, user.full_name, user.username)
    row = member(user.id)
    extra = " You're marked away; send /back when you want turns again." if row["away"] else ""
    await update.effective_message.reply_text(
        f"{name_of(user.id)}, you're in the rotation ({len(eligible())} active).{extra}")


@group_only
async def cmd_who(update: Update, context: ContextTypes.DEFAULT_TYPE):
    today, a = today_local(), get_assignee()
    if a is None:
        text = (f"Nobody's turn yet. The first person to post {html.escape(HASHTAG)} starts the rotation."
                if not any_facts() or eligible() else "Nobody is available right now (everyone is away).")
    else:
        text = f"Current turn: <b>{name_of(a)}</b>, {due_words(get_due(), today)}."
        if fact_on(today):
            text += "\nToday's fact is already in."
    elig = set(eligible())
    left = [u for u in bag_ids() if u in elig and u != a]
    if left:
        text += "\nStill to go this round: " + ", ".join(name_of(u) for u in left)
    away = [r[0] for r in db.execute("SELECT user_id FROM members WHERE active=1 AND away=1")]
    if away:
        text += "\nAway: " + ", ".join(name_of(u) for u in away)
    await update.effective_message.reply_text(text)


@group_only
async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, a = update.effective_user, get_assignee()
    if a != user.id:
        who = f"It's {name_of(a)}'s turn, so only they can skip." if a else "Nobody has a turn to skip."
        await update.effective_message.reply_text(who)
        return
    today = today_local()
    with db:
        nxt = pass_turn(user.id, today)
    if nxt is None or nxt == user.id:
        await update.effective_message.reply_text("There's nobody else to pass to, so it's still yours.")
        return
    await update.effective_message.reply_text(
        f"{name_of(user.id)} passed. The fact is now {mention(nxt)}'s, {due_words(get_due(), today)}.")


@group_only
async def cmd_away(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, today = update.effective_user, today_local()
    with db:
        upsert_member(user.id, user.full_name, user.username)
        nxt = set_away(user.id, True, today)
    text = f"{name_of(user.id)} is away and will be skipped. Send /back to rejoin."
    if nxt and nxt != user.id:
        text += f"\nThe current fact moves to {mention(nxt)}, {due_words(get_due(), today)}."
    await update.effective_message.reply_text(text)


@group_only
async def cmd_back(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user, today = update.effective_user, today_local()
    with db:
        upsert_member(user.id, user.full_name, user.username)
        nxt = set_away(user.id, False, today)
    text = f"Welcome back, {name_of(user.id)}! You're in the rotation again."
    if nxt:
        text += f"\nNext fact: {mention(nxt)}, {due_words(get_due(), today)}."
    await update.effective_message.reply_text(text)


@group_only
async def cmd_streak(update: Update, context: ContextTypes.DEFAULT_TYPE):
    n = streak(today_local())
    await update.effective_message.reply_text(f"\U0001F525 Streak: {n} day{'s' if n != 1 else ''} in a row.")


def fact_line(row):
    avg, n = rating_summary(row["id"])
    stars = f" \u2b50 {avg:.1f} ({n})" if n else ""
    day = date.fromisoformat(row["day"])
    return f"{day:%d %b} \u2014 {name_of(row['user_id'])}: {short(row['text'])}{stars}"


@group_only
async def cmd_random(update: Update, context: ContextTypes.DEFAULT_TYPE):
    row = db.execute("SELECT * FROM facts ORDER BY RANDOM() LIMIT 1").fetchone()
    await update.effective_message.reply_text(
        "\U0001F3B2 " + fact_line(row) if row else "No facts yet!")


@group_only
async def cmd_facts(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute("SELECT * FROM facts ORDER BY id DESC LIMIT 10").fetchall()
    if not rows:
        await update.effective_message.reply_text("No facts yet!")
        return
    await update.effective_message.reply_text(
        "<b>Last facts</b>\n" + "\n".join(fact_line(r) for r in rows))


@group_only
async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute(
        "SELECT f.*, AVG(r.score) AS avg, COUNT(*) AS n FROM facts f JOIN ratings r ON r.fact_id = f.id "
        "GROUP BY f.id HAVING COUNT(*) >= 2 ORDER BY avg DESC, n DESC, f.id DESC LIMIT 5").fetchall()
    if not rows:
        await update.effective_message.reply_text("No fact has 2 or more ratings yet.")
        return
    lines = [f"{i}. {fact_line(r)}" for i, r in enumerate(rows, 1)]
    await update.effective_message.reply_text("<b>Top facts</b>\n" + "\n".join(lines))


@group_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute("SELECT user_id, COUNT(*) AS n FROM facts GROUP BY user_id "
                      "ORDER BY n DESC").fetchall()
    if not rows:
        await update.effective_message.reply_text("No facts yet!")
        return
    total = sum(r["n"] for r in rows)
    lines = [f"{name_of(r['user_id'])}: {r['n']}" for r in rows]
    await update.effective_message.reply_text(
        f"<b>Facts per person</b> ({total} total)\n" + "\n".join(lines))


@group_only
async def cmd_forgetful(update: Update, context: ContextTypes.DEFAULT_TYPE):
    rows = db.execute("SELECT user_id, n FROM pesters WHERE n > 0 ORDER BY n DESC LIMIT 10").fetchall()
    if not rows:
        await update.effective_message.reply_text("Nobody has needed a reminder yet. Impressive!")
        return
    lines = [f"{name_of(r['user_id'])}: {r['n']} reminder{'s' if r['n'] != 1 else ''}" for r in rows]
    await update.effective_message.reply_text("<b>Most forgetful</b>\n" + "\n".join(lines))


NICK_MAX = 32


async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Admin of the bound group (works from a private chat too)."""
    chat_id = get_state("chat_id")
    if not chat_id:
        return False
    m = await context.bot.get_chat_member(int(chat_id), update.effective_user.id)
    return m.status in ("creator", "administrator")


def mentioned_users(msg):
    """Members @-mentioned in a message: (ids, unknown @names)."""
    ids, unknown = [], []
    for ent, text in msg.parse_entities([MessageEntity.MENTION, MessageEntity.TEXT_MENTION]).items():
        if ent.type == MessageEntity.TEXT_MENTION and ent.user:
            if member(ent.user.id):
                ids.append(ent.user.id)
            else:
                unknown.append(ent.user.first_name)
            continue
        row = db.execute("SELECT user_id FROM members WHERE lower(username)=lower(?)", (text.lstrip("@"),)).fetchone()
        (ids if row else unknown).append(row[0] if row else text)
    return ids, unknown


@group_or_private
async def cmd_nick(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/nick Name (yourself), /nick reset, or /nick @someone Name (admins only)."""
    msg, user = update.effective_message, update.effective_user
    args = (msg.text or "").split(maxsplit=1)
    rest = args[1].strip() if len(args) > 1 else ""
    target = user.id
    ids, unknown = mentioned_users(msg)
    if ids or unknown:
        if unknown:
            await msg.reply_text(f"I don't know {html.escape(', '.join(map(str, unknown)))} yet. "
                                 "They need to /join first.")
            return
        if ids[0] != user.id and not await is_admin(update, context):
            await msg.reply_text("Only group admins can set someone else's nickname.")
            return
        target = ids[0]
        rest = re.sub(r"^\S+\s*", "", rest)          # drop the @mention itself
    with db:
        upsert_member(user.id, user.full_name, user.username)
    if not rest:
        row = member(target)
        now = f"Current nickname: <b>{html.escape(row['nick'])}</b>." if row["nick"] else "No nickname set."
        await msg.reply_text(f"{now}\nUse /nick YourName to set one, /nick reset to remove it.")
        return
    if rest.lower() == "reset":
        with db:
            db.execute("UPDATE members SET nick=NULL WHERE user_id=?", (target,))
        await msg.reply_text(f"Nickname removed. I'll call them {name_of(target)} again.")
        return
    nick = " ".join(rest.split())[:NICK_MAX]
    with db:
        db.execute("UPDATE members SET nick=? WHERE user_id=?", (nick, target))
    await msg.reply_text(f"Done. From now on I'll call {'you' if target == user.id else 'them'} "
                         f"<b>{html.escape(nick)}</b>.")


async def cmd_ping(update: Update, context: ContextTypes.DEFAULT_TYPE):
    up = int(time.time() - STARTED)
    await update.effective_message.reply_text(f"pong \u2014 up {up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m")


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Group text or photo caption: is it a fact?"""
    msg, user = update.effective_message, update.effective_user
    if not in_bound_group(update) or user is None or user.is_bot:
        return
    raw = msg.text or msg.caption or ""
    if not TAG_RE.search(raw):
        return
    text = clean_fact(raw)
    if msg.photo:
        text = "[photo] " + text if text else "[photo]"
    if not text:
        await msg.reply_text("Add the fact itself next to the hashtag \U0001F642")
        return
    day = msg.date.astimezone(TZ).date()      # the day it was posted, even if processed late
    status, info = post_fact(user.id, text, day)
    if status == "already_today":
        await msg.reply_text(f"Today's fact is already in. The next one is due tomorrow {NERD}")
        return
    if status == "not_turn":
        await msg.reply_text(f"Thanks! But today's fact is {name_of(info)}'s turn.")
        return
    fact_id, nxt = info
    n = streak(day)
    nxt_text = mention(nxt) if nxt else "nobody available (everyone is away)"
    await msg.reply_text(
        f"\u2705 Fact #{fact_id} saved, thanks {name_of(user.id)}!\n"
        f"\U0001F525 Streak: {n} day{'s' if n != 1 else ''}\n"
        f"Tomorrow's fact: {nxt_text}\n"
        "Rate it 1\u20135 below \U0001F447",
        reply_markup=rating_keyboard(fact_id))


async def on_rate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    _, fact_id, score = q.data.split(":")
    fact_id, score = int(fact_id), int(score)
    result = rate(fact_id, q.from_user.id, score)
    if result == "own":
        await q.answer("You can't rate your own fact \U0001F642")
        return
    if result == "gone":
        await q.answer("That fact no longer exists.")
        return
    await q.answer(f"You rated it {score}/5")
    base = getattr(q.message, "text_html", None)     # None if the message is too old to edit
    if not base:
        return
    avg, n = rating_summary(fact_id)
    lines = [ln for ln in base.split("\n") if not ln.startswith("Rating:")]
    lines.append(f"Rating: {avg:.1f}/5 from {n} vote{'s' if n != 1 else ''}")
    try:
        await q.edit_message_text("\n".join(lines), reply_markup=rating_keyboard(fact_id))
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def on_left(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not in_bound_group(update):
        return
    gone = update.effective_message.left_chat_member
    if gone is None or gone.is_bot or member(gone.id) is None:
        return
    today = today_local()
    with db:
        was_assignee, nxt = leave(gone.id, today)
    if was_assignee and nxt:
        await update.effective_message.reply_text(
            f"{name_of(gone.id)} left, so the current fact moves to {mention(nxt)}, "
            f"{due_words(get_due(), today)}.")


async def on_migrate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """A group upgraded to a supergroup gets a new chat id: follow it."""
    msg, bound = update.effective_message, get_state("chat_id")
    with db:
        if msg.migrate_to_chat_id and str(msg.chat.id) == bound:
            set_state("chat_id", msg.migrate_to_chat_id)
        elif msg.migrate_from_chat_id and str(msg.migrate_from_chat_id) == bound:
            set_state("chat_id", msg.chat.id)


REMINDER_TEXT = "\u23F0 {m}, the group is still waiting for today's {tag}. Post it with the hashtag!"

DEFAULT_PESTER_LINES = """\
# Lines /pester picks from at random. One per line; {name} = the person.
# Lines starting with "# " (hash + space) are ignored. Edit any time, no restart needed.
# Add lines from Telegram with /addpester, list them with /pesterlines.
{name}, the group is starving for knowledge. Where's today's fact?
Knock knock, {name}! Who's there? Not today's fact, apparently.
{name}, even a goldfish would have remembered by now. Fact, please!
Breaking news: {name} still hasn't posted today's fact. More at 11.
{name}, your fans are waiting. One fact. That's all we ask.
"""


def ensure_pester_file():
    if not os.path.exists(PESTER_FILE):
        with open(PESTER_FILE, "w", encoding="utf-8") as f:
            f.write(DEFAULT_PESTER_LINES)


PESTER_MAX_LEN = 200      # characters per line
PESTER_MAX_LINES = 100


def is_pester_line(line):
    """Comments start with "# " so lines like "#dailyfact, {name}!" still count."""
    s = line.strip()
    return bool(s) and s != "#" and not s.startswith("# ")


def read_pester_file():
    ensure_pester_file()
    with open(PESTER_FILE, encoding="utf-8") as f:
        return f.read().splitlines()


def write_pester_file(lines):
    tmp = PESTER_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, PESTER_FILE)          # all-or-nothing, never a half-written file


def pester_lines():
    """Read the lines fresh every time, so edits apply at once."""
    try:
        lines = [ln.strip() for ln in read_pester_file() if is_pester_line(ln)]
    except OSError:
        lines = []
    return lines or [ln for ln in DEFAULT_PESTER_LINES.splitlines() if is_pester_line(ln)]


def add_pester_line(text):
    """Returns (status, number): 'ok' | 'empty' | 'too_long' | 'full' | 'duplicate'."""
    line = " ".join(text.split())
    if line.startswith("# "):
        line = line[2:]
    if not line:
        return "empty", None
    if len(line) > PESTER_MAX_LEN:
        return "too_long", None
    all_lines = read_pester_file()
    current = [ln.strip() for ln in all_lines if is_pester_line(ln)]
    if any(ln.lower() == line.lower() for ln in current):
        return "duplicate", None
    if len(current) >= PESTER_MAX_LINES:
        return "full", None
    write_pester_file(all_lines + [line])
    return "ok", len(current) + 1


def delete_pester_line(number):
    """Remove the Nth line (as numbered by /pesterlines).
    Returns its text, None if there's no such line, or "" if it's the last one left."""
    all_lines = read_pester_file()
    if sum(1 for ln in all_lines if is_pester_line(ln)) <= 1:
        return ""
    seen = 0
    for i, ln in enumerate(all_lines):
        if is_pester_line(ln):
            seen += 1
            if seen == number:
                write_pester_file(all_lines[:i] + all_lines[i + 1:])
                return ln.strip()
    return None


def pester_text(user_id):
    line = html.escape(random.choice(pester_lines()))
    if "{name}" not in line:
        line = "{name}, " + line
    return line.replace("{name}", mention(user_id))


def needs_reminder(today):
    """Assignee to remind, or None if nobody owes a fact right now."""
    a, due = get_assignee(), get_due()
    if a is None or due is None or due > today or fact_on(today):
        return None
    return a


async def remind(context: ContextTypes.DEFAULT_TYPE):
    """The one automatic reminder (18:00)."""
    chat_id, today = get_state("chat_id"), today_local()
    a = needs_reminder(today)
    if not chat_id or a is None:
        return
    with db:
        add_pester(a)
    text = REMINDER_TEXT.format(m=mention(a), tag=html.escape(HASHTAG))
    due = get_due()
    if due < today:
        text += f" (It's been due since {due:%d %b}.)"
    await context.bot.send_message(int(chat_id), text)


@group_only
async def cmd_pester(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Anyone can ask the bot to nudge the current assignee."""
    today, user, msg = today_local(), update.effective_user, update.effective_message
    a = needs_reminder(today)
    if a is None:
        if get_assignee() is None:
            await msg.reply_text("There's nobody to pester yet.")
        else:
            await msg.reply_text(f"Nothing to pester about: today's fact is in or not due yet {NERD}")
        return
    if a == user.id:
        await msg.reply_text("Pestering yourself? Just post it! \U0001F605")
        return
    with db:
        add_pester(a)
    await context.bot.send_message(update.effective_chat.id, pester_text(a))


@group_or_private
async def cmd_addpester(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/addpester Hey {name}, where's the fact?  (anyone can add)"""
    msg, user = update.effective_message, update.effective_user
    parts = (msg.text or "").split(maxsplit=1)
    status, number = add_pester_line(parts[1] if len(parts) > 1 else "")
    if status == "empty":
        await msg.reply_text(
            "Write the line after the command. Use {name} where the person's name goes, e.g.\n"
            "<code>/addpester {name}, the facts won't post themselves!</code>")
    elif status == "too_long":
        await msg.reply_text(f"That's too long. Please keep it under {PESTER_MAX_LEN} characters.")
    elif status == "duplicate":
        await msg.reply_text("That line is already in the list.")
    elif status == "full":
        await msg.reply_text(f"The list is full ({PESTER_MAX_LINES} lines). An admin can remove some with /delpester.")
    else:
        line = pester_lines()[number - 1]
        preview = html.escape(line if "{name}" in line else "{name}, " + line)
        preview = preview.replace("{name}", f"<b>{name_of(user.id)}</b>")
        await msg.reply_text(f"Added as line {number}. It will look like:\n{preview}")


@group_or_private
async def cmd_pesterlines(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = pester_lines()
    out = [f"<b>Pester lines</b> ({len(lines)}). Add with /addpester, admins remove with /delpester N"]
    out += [f"{i}. {html.escape(ln)}" for i, ln in enumerate(lines, 1)]
    chunk = ""
    for ln in out:                       # Telegram messages max out at 4096 characters
        if len(chunk) + len(ln) > 3800:
            await update.effective_message.reply_text(chunk)
            chunk = ""
        chunk += ln + "\n"
    await update.effective_message.reply_text(chunk)


@group_or_private
async def cmd_delpester(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/delpester 3  (group admins only)"""
    msg = update.effective_message
    if not await is_admin(update, context):
        await msg.reply_text("Only group admins can remove pester lines.")
        return
    parts = (msg.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await msg.reply_text("Which one? Send /pesterlines to see the numbers, then e.g. /delpester 3")
        return
    removed = delete_pester_line(int(parts[1]))
    if removed == "":
        await msg.reply_text("That's the last line, so I'll keep it. Add another with /addpester first.")
        return
    if removed is None:
        await msg.reply_text(f"There's no line {int(parts[1])}. Send /pesterlines to see the numbers.")
        return
    await msg.reply_text(f"Removed: {html.escape(removed)}")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Error while handling an update", exc_info=context.error)


# -------------------------------------------------------------------- main --

def build_app(token):
    app = (Application.builder().token(token)
           .defaults(Defaults(parse_mode=ParseMode.HTML, tzinfo=TZ)).build())
    new_group_msgs = filters.ChatType.GROUPS & filters.UpdateType.MESSAGE
    app.add_handler(MessageHandler(new_group_msgs & ~filters.StatusUpdate.ALL, register), group=-1)
    for name, fn in [("start", cmd_start), ("help", cmd_help), ("join", cmd_join), ("who", cmd_who),
                     ("skip", cmd_skip), ("away", cmd_away), ("back", cmd_back),
                     ("streak", cmd_streak), ("random", cmd_random), ("facts", cmd_facts),
                     ("top", cmd_top), ("stats", cmd_stats), ("pester", cmd_pester),
                     ("forgetful", cmd_forgetful), ("nick", cmd_nick),
                     ("addpester", cmd_addpester), ("pesterlines", cmd_pesterlines),
                     ("delpester", cmd_delpester),
                     ("ping", cmd_ping)]:
        app.add_handler(CommandHandler(name, fn, filters=filters.UpdateType.MESSAGE))
    app.add_handler(MessageHandler(new_group_msgs & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND,
                                   on_message))
    app.add_handler(MessageHandler(filters.StatusUpdate.LEFT_CHAT_MEMBER, on_left))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, on_migrate))
    app.add_handler(CallbackQueryHandler(on_rate, pattern=r"^r:\d+:[1-5]$"))
    app.add_error_handler(on_error)
    app.job_queue.run_daily(remind, time=REMINDER_TIME.replace(tzinfo=TZ), name="remind-18")
    return app


def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("BOT_TOKEN is not set (see ~/.config/dailyfact.env)")
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)   # its INFO lines would print the token
    open_db(DB_PATH)
    ensure_pester_file()
    log.info("Starting: TZ=%s hashtag=%s db=%s", TZ.key, HASHTAG, DB_PATH)
    build_app(token).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
