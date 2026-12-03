"""
Guess The Statement - Telegram Group Game Bot (v3)
Run: BOT_TOKEN=xxxx python bot.py
"""
import asyncio
import html
import json
import logging
import os
import random
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1474104920"))  # sirf ye user /admin aur /broadcast chala sakta hai

GUESS_TIME_PER_STATEMENT = 45   # har statement ke guess ke liye seconds
NEXT_ROUND_DELAY = 30           # round ke beech ka gap (reaction window isi me shamil hai)
REACTION_WINDOW = 10            # 😂🔥 vote karne ka time
POINTS_PER_RIGHT = 2
POINTS_PERFECT_BONUS = 2        # saare guess sahi to bonus
POINTS_FOOLED = 1               # target ne galat guess kiya to writer ko

# Group settings (/settings se badalti hain)
DEFAULT_CFG = {"join": 120, "stime": 120, "minp": 3, "lang": "hi", "filter": 1, "stype": "mix"}
SETTING_OPTIONS = {
    "join": [60, 90, 120, 180],
    "stime": [60, 90, 120, 180],
    "minp": [3, 4, 5, 6],
    "lang": ["hi", "en"],
    "filter": [1, 0],
    "stype": ["mix", "roast", "compliment", "secret"],
}

logging.basicConfig(level=logging.INFO)

games = {}   # chat_id -> game dict
dm_map = {}  # user_id -> chat_id (kis game ke liye statement de raha hai)
number_games = {}  # chat_id -> number game dict

# =====================================================================
#                        LEADERBOARD / DATA STORAGE
# =====================================================================
# Default: JSON file. Agar UPSTASH_REDIS_REST_URL aur UPSTASH_REDIS_REST_TOKEN set hain
# to free Upstash Redis use hoga (data restart/redeploy pe bhi bacha rehta hai).
DATA_FILE = os.environ.get("DATA_FILE", "leaderboard.json")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
_file_lock = threading.RLock()
GROUPS_KEY = "__groups__"      # groups ki info (title, games, active)
SETTINGS_KEY = "__settings__"  # har group ki settings
META_KEYS = {GROUPS_KEY, SETTINGS_KEY}

IST = timezone(timedelta(hours=5, minutes=30))
STAT_FIELDS = ["points", "games", "wins", "right", "asked", "perfect", "fooled", "funny", "hints", "wpts", "mpts"]


def week_id():
    d = datetime.now(IST).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def month_id():
    return datetime.now(IST).strftime("%Y-%m")


def _redis(cmd):
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(cmd).encode(),
        headers={"Authorization": f"Bearer {REDIS_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["result"]


def _load_chat(chat_id):
    if REDIS_URL and REDIS_TOKEN:
        raw = _redis(["HGET", "leaderboard", str(chat_id)])
        return json.loads(raw) if raw else {}
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f).get(str(chat_id), {})
        except (FileNotFoundError, ValueError):
            return {}


def _save_chat(chat_id, data):
    if REDIS_URL and REDIS_TOKEN:
        _redis(["HSET", "leaderboard", str(chat_id), json.dumps(data)])
        return
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                everything = json.load(f)
        except (FileNotFoundError, ValueError):
            everything = {}
        everything[str(chat_id)] = data
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(everything, f, ensure_ascii=False)
        os.replace(tmp, DATA_FILE)


def _load_all():
    """Saare keys (har group ka data + groups info + settings) ek dict me."""
    if REDIS_URL and REDIS_TOKEN:
        flat = _redis(["HGETALL", "leaderboard"]) or []
        out = {}
        for i in range(0, len(flat), 2):
            try:
                out[flat[i]] = json.loads(flat[i + 1])
            except ValueError:
                pass
        return out
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return {}


def _chat_keys(allk):
    return [k for k in allk if k not in META_KEYS]


# ---- groups info ----
def _touch_group_sync(chat_id, title=None, active=None, add_game=False):
    with _file_lock:
        groups = _load_chat(GROUPS_KEY)
        e = groups.setdefault(str(chat_id), {"title": title or "Unknown", "games": 0, "active": True})
        if title:
            e["title"] = title
        if active is not None:
            e["active"] = active
        if add_game:
            e["games"] += 1
        _save_chat(GROUPS_KEY, groups)


async def touch_group(chat, active=None):
    if chat.type not in ("group", "supergroup"):
        return
    try:
        await asyncio.to_thread(_touch_group_sync, chat.id, chat.title, active)
    except Exception:
        logging.exception("group save failed")


# ---- settings ----
def _get_settings_sync(chat_id):
    saved = _load_chat(SETTINGS_KEY).get(str(chat_id), {})
    cfg = dict(DEFAULT_CFG)
    for k, v in saved.items():
        if k in cfg and v in SETTING_OPTIONS[k]:
            cfg[k] = v
    return cfg


def _set_setting_sync(chat_id, key, value):
    with _file_lock:
        allc = _load_chat(SETTINGS_KEY)
        allc.setdefault(str(chat_id), {})[key] = value
        _save_chat(SETTINGS_KEY, allc)


async def chat_lang(chat):
    if chat.type not in ("group", "supergroup"):
        return "hi"
    try:
        return (await asyncio.to_thread(_get_settings_sync, chat.id))["lang"]
    except Exception:
        return "hi"


# ---- badges ----
BADGES = [
    ("🕵️ Detective", "right", 10),     # 10 sahi guess
    ("🔍 Sherlock", "perfect", 3),     # 3 perfect rounds
    ("😂 Funny Star", "funny", 3),     # 3 baar Statement of the Round
    ("🦊 Sneaky Fox", "fooled", 10),   # 10 baar target ko chakma diya
    ("👑 Champion", "wins", 5),        # 5 game jeete
    ("🎮 Veteran", "games", 10),       # 10 games khele
]


def badges_of(e):
    return [label for label, field, need in BADGES if e.get(field, 0) >= need]


def _period_points(e, period):
    if period == "week":
        return e.get("wpts", 0) if e.get("wk") == week_id() else 0
    if period == "month":
        return e.get("mpts", 0) if e.get("mo") == month_id() else 0
    return e.get("points", 0)


# ---- record game ----
def _record_game_sync(chat_id, players, scores, title, pstats, winners):
    new_badges = {}
    with _file_lock:
        data = _load_chat(chat_id)
        wk, mo = week_id(), month_id()
        for u, name in players.items():
            e = data.setdefault(str(u), {"name": name})
            for f in STAT_FIELDS:
                e.setdefault(f, 0)
            e.setdefault("wk", "")
            e.setdefault("mo", "")
            before = set(badges_of(e))
            e["name"] = name
            pts = scores.get(u, 0)
            e["points"] += pts
            e["games"] += 1
            if u in winners:
                e["wins"] += 1
            for k, v in pstats.get(u, {}).items():
                e[k] = e.get(k, 0) + v
            if e["wk"] != wk:
                e["wk"], e["wpts"] = wk, 0
            if e["mo"] != mo:
                e["mo"], e["mpts"] = mo, 0
            e["wpts"] += pts
            e["mpts"] += pts
            nb = [b for b in badges_of(e) if b not in before]
            if nb:
                new_badges[u] = nb
        _save_chat(chat_id, data)
        _touch_group_sync(chat_id, title, add_game=True)
    return new_badges


async def record_game(chat_id, players, scores, title, pstats, winners):
    try:
        return await asyncio.to_thread(_record_game_sync, chat_id, players, scores, title, pstats, winners)
    except Exception:
        logging.exception("leaderboard save failed")
        return {}


# ---- read helpers ----
def _leaderboard_rows_sync(chat_id, period):
    data = _load_chat(chat_id)
    rows = [
        {"name": e["name"], "points": _period_points(e, period), "games": e.get("games", 0)}
        for e in data.values()
    ]
    if period != "all":
        rows = [r for r in rows if r["points"] > 0]
    return sorted(rows, key=lambda r: (-r["points"], -r["games"]))


def _user_stats_sync(uid):
    allk = _load_all()
    tot = {f: 0 for f in STAT_FIELDS}
    name, groups = None, 0
    for k in _chat_keys(allk):
        e = allk[k].get(str(uid))
        if not e:
            continue
        groups += 1
        name = e["name"]
        for f in STAT_FIELDS:
            tot[f] += e.get(f, 0)
    if not groups:
        return None
    tot["name"], tot["groups"] = name, groups
    return tot


def _top_players_sync(limit=15):
    allk = _load_all()
    total = {}
    for k in _chat_keys(allk):
        for uid, e in allk[k].items():
            t = total.setdefault(uid, {"name": e["name"], "points": 0})
            t["name"] = e["name"]
            t["points"] += e.get("points", 0)
    return sorted(total.values(), key=lambda x: -x["points"])[:limit]


def _top_groups_sync(limit=10):
    groups = _load_all().get(GROUPS_KEY, {})
    rows = [g for g in groups.values() if g.get("games", 0) > 0]
    return sorted(rows, key=lambda g: -g["games"])[:limit]


def _active_groups_sync():
    groups = _load_all().get(GROUPS_KEY, {})
    return [int(cid) for cid, g in groups.items() if g.get("active", True)]


def _admin_report_sync():
    allk = _load_all()
    groups = allk.get(GROUPS_KEY, {})
    chat_ids = set(groups) | set(_chat_keys(allk))
    unique_players = set()
    total_games = 0
    group_blocks = []
    active_count = 0
    for cid in sorted(chat_ids):
        meta = groups.get(cid, {"title": "Unknown", "games": 0, "active": True})
        players = allk.get(cid, {})
        unique_players.update(players)
        total_games += meta.get("games", 0)
        active = meta.get("active", True)
        active_count += 1 if active else 0
        status = "✅ bot is in group" if active else "🚫 bot removed"
        head = (
            f"📌 <b>{html.escape(meta.get('title', 'Unknown'))}</b>\n"
            f"🆔 <code>{cid}</code> | {status}\n"
            f"🎮 Games: {meta.get('games', 0)} | 👥 Players: {len(players)}"
        )
        rows = sorted(players.items(), key=lambda kv: -kv[1].get("points", 0))
        lines = [
            f"{html.escape(e['name'][:40])} — <code>{uid}</code> — {e.get('points', 0)} pts"
            for uid, e in rows
        ]
        if not lines:
            group_blocks.append(head)
            continue
        for i in range(0, len(lines), 15):
            part = "\n".join(lines[i:i + 15])
            group_blocks.append((head + "\n\n" if i == 0 else "") + part)
    header = (
        "👑 <b>Admin Panel</b>\n\n"
        f"🏘 Groups: {len(chat_ids)} (bot abhi active: {active_count})\n"
        f"🎮 Total games: {total_games}\n"
        f"👥 Unique players: {len(unique_players)}"
    )
    return [header] + group_blocks


# =====================================================================
#                            TEXTS (Hinglish / English)
# =====================================================================
T = {
    "hi": {
        "lobby": "🎮 <b>Guess The Statement</b> shuru!\n\nJoin karne ke liye /join dabao. Time: {join} second.\nMinimum {minp} players chahiye.\n\nHar player ek baar target banega, to sabki baari aayegi! 🔥",
        "no_open": "Abhi koi game join ke liye open nahi hai. /game se start karo.",
        "already_joined": "Tum pehle se join ho 👍",
        "joined": "✅ {name} join ho gaya! Total players: {n}",
        "running": "Is group me game pehle se chal raha hai!",
        "warn30": "⏳ Sirf 30 second bache hain! Jaldi /join karo.",
        "not_enough": "❌ Sirf {n} player join hue. Minimum {minp} chahiye. Game cancel.",
        "started": "🚀 <b>Game shuru!</b>\n\nPlayers ({total}):\n{plist}\n\nTotal <b>{total} rounds</b> honge — har player ek baar target banega.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nNeeche button dabake mere DM me aao aur target ke liye statement do.\n⏱ Tumhare paas {secs} second hain.",
        "btn_dm": "✍️ DM me statement do",
        "dm_prompt": "🎯 Round {n} ka target hai: <b>{target}</b>\n\n📝 Target ke baare me koi punchline, roast kuch bhi likho (gaali not allowed).\n\n1 message bhejo, {secs} sec ke andar.\nExample: '{example}'",
        "dm_not_giver": "🎯 Tum is round ke target ho! Time khatam ho gaya.",
        "dm_already": "Tum statement de chuke ho. Group me wapas jao ✅",
        "stmt_got": "✅ Statement mil gaya! Ab group me wapas jao.",
        "stmt_bad": "🚫 Is statement me galat shabd hain. Kuch aur likho (clean rakho).",
        "dm_back": "👍 Ab group me wapas jao, guess shuru ho raha hai!",
        "dm_remind": "⏰ Sirf 30 second bache hain! Jaldi statement bhejo.",
        "skip": "❌ Round {n}: kaafi statements nahi aaye. Ye round skip.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, ab guess karo ki kaun si statement kisne boli! 👇\n(Result round khatam hone ke baad milega 🤐)",
        "question": "❓ Statement <b>#{i}</b> kisne boli?",
        "locked": "🔒 Statement #{i}: jawab lock ho gaya. Result round ke baad milega!",
        "locked_alert": "Jawab lock ho gaya 🔒",
        "only_target": "Sirf target guess kar sakta hai! 🎯",
        "round_over": "Ye round khatam ho chuka hai.",
        "opt_gone": "Ye option ab available nahi hai.",
        "timeup": "⌛ Time khatam!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Likha tha: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "koi guess nahi",
        "res_summary": "⭐ {target} ne <b>{right}/{total}</b> sahi kiye → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Target ko chakma diya: {names} (+{p} each)",
        "react_prompt": "😂🔥 Kaunsi statement sabse mazedaar thi? Vote karo! ({secs} sec)",
        "react_own": "Apni statement pe vote nahi kar sakte 😄",
        "react_closed": "Voting band ho chuki hai.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} khatam! <b>Round {nxt}</b> {secs} second me shuru hoga...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nDobara khelne ke liye neeche button dabao ya /game likho! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Kisi ke point nahi bane 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} ko naya badge mila: {badges}",
        "btn_again": "🔁 Dobara khelo",
        "cancelled": "🛑 Game cancel ho gaya.",
        "error": "⚠️ Kuch error aaya, game band.",
        "cancel_denied": "Sirf game starter ya admin cancel kar sakta hai.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nSach sach batana! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nHimmat hai to karke dikhao! 💪",
        "td_prompt": "Truth ya Dare? Chun lo 👇",
        "wyr_q": "🤔 Aap kya choose karoge?",
        "rate": "⭐ {name} ka <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
    "en": {
        "lobby": "🎮 <b>Guess The Statement</b> is starting!\n\nSend /join to play. Time: {join} seconds.\nMinimum {minp} players needed.\n\nEvery player becomes the target once, so everyone gets a turn! 🔥",
        "no_open": "No game is open for joining right now. Start one with /game.",
        "already_joined": "You've already joined 👍",
        "joined": "✅ {name} joined! Total players: {n}",
        "running": "A game is already in progress in this group!",
        "warn30": "⏳ Only 30 seconds left! Send /join quickly.",
        "not_enough": "❌ Only {n} player(s) joined. Minimum {minp} needed. Game cancelled.",
        "started": "🚀 <b>Game on!</b>\n\nPlayers ({total}):\n{plist}\n\n<b>{total} rounds</b> in total — every player becomes the target once.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — the target is chosen! (the name is shown only in DM 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nTap the button below, open my DM and send a statement about the target.\n⏱ You have {secs} seconds.",
        "btn_dm": "✍️ Send statement in DM",
        "dm_prompt": "🎯 Round {n} target: <b>{target}</b>\n\n📝 Write a punchline or roast about the target (no abusive language allowed).\n\nSend 1 message within {secs} sec.\nExample: '{example}'",
        "dm_not_giver": "🎯 You are the target for this round! Time is up.",
        "dm_already": "You've already submitted. Head back to the group ✅",
        "stmt_got": "✅ Got it! Now head back to the group.",
        "stmt_bad": "🚫 That statement has inappropriate words. Please write something else (keep it clean).",
        "dm_back": "👍 Head back to the group, the guessing is starting!",
        "dm_remind": "⏰ Only 30 seconds left! Send your statement quickly.",
        "skip": "❌ Round {n}: not enough statements. Skipping this round.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, now guess who wrote each statement! 👇\n(The result is revealed after the round 🤐)",
        "question": "❓ Who wrote statement <b>#{i}</b>?",
        "locked": "🔒 Statement #{i}: answer locked. The result comes after the round!",
        "locked_alert": "Answer locked 🔒",
        "only_target": "Only the target can guess! 🎯",
        "round_over": "This round is over.",
        "opt_gone": "This option is no longer available.",
        "timeup": "⌛ Time's up!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Written by: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "no guess",
        "res_summary": "⭐ {target} got <b>{right}/{total}</b> right → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Fooled the target: {names} (+{p} each)",
        "react_prompt": "😂🔥 Which statement was the best? Vote! ({secs} sec)",
        "react_own": "You can't vote on your own statement 😄",
        "react_closed": "Voting is closed.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} is over! <b>Round {nxt}</b> starts in {secs} seconds...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nTap the button below or send /game to play again! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Nobody scored any points 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} earned a new badge: {badges}",
        "btn_again": "🔁 Play again",
        "cancelled": "🛑 Game cancelled.",
        "error": "⚠️ Something went wrong, the game has stopped.",
        "cancel_denied": "Only the game starter or an admin can cancel.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nBe honest! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nShow some courage! 💪",
        "td_prompt": "Truth or Dare? Pick one 👇",
        "wyr_q": "🤔 Would you rather...?",
        "rate": "⭐ {name}'s <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
}


def tr(lang, key, **kw):
    return T.get(lang, T["hi"])[key].format(**kw)


# stype -> (label, desc, example)
STYPE_INFO = {
    "hi": {
        "roast": ("Roast 🔥", "halka-fulka funny roast (gaali ya bura mat likho)", "Ye banda selfie lene me 2 ghante lagata hai"),
        "compliment": ("Compliment 💖", "uski tareef karo", "Ye banda hamesha sabki help karta hai"),
        "secret": ("Secret 🤫", "uski koi mazedaar aadat ya secret (hurt mat karo)", "Ye banda raat ko 3 baje tak jagta hai"),
    },
    "en": {
        "roast": ("Roast 🔥", "a light, funny roast (no abuse, keep it friendly)", "This guy takes 2 hours to take one selfie"),
        "compliment": ("Compliment 💖", "say something nice about them", "This person always helps everyone"),
        "secret": ("Secret 🤫", "a funny habit or secret about them (don't hurt anyone)", "This person stays awake till 3 AM every night"),
    },
}

HELP_TEXT = (
    "🎮 <b>Guess The Statement — How to Play</b>\n\n"
    "A fun group game where friends write anonymous statements about one player, "
    "and that player must guess who wrote what!\n\n"
    "<b>Steps</b>\n"
    "1️⃣ Add me to your group and send /game\n"
    "2️⃣ Everyone who wants to play sends /join before the timer ends (minimum 3 players)\n"
    "3️⃣ Each round, one player becomes the 🎯 <b>target</b>\n"
    "4️⃣ All other players tap the button, open my DM and send <b>one statement</b> "
    "about the target\n"
    "5️⃣ Back in the group, I post all statements (numbered, anonymous). "
    "The target guesses who wrote each one by tapping a name. "
    "A name that is already picked disappears from the next options\n"
    "6️⃣ Results are revealed only after the round ends. Everyone can vote 😂🔥 for the best statement\n"
    "7️⃣ Every player becomes the target once. At the end I show the full leaderboard 🏆\n\n"
    "<b>Points</b>\n"
    "• Each correct guess: +2 for the target\n"
    "• All guesses correct: +2 bonus\n"
    "• 💡 Hint (shows the first letter of the writer's name): -1 point\n"
    "• If the target guesses wrong, the writer gets +1 for fooling them 🦊\n\n"
    "<b>Commands</b>\n"
    "/game — start a new game (in a group)\n"
    "/join — join the game\n"
    "/cancel — stop the game (starter or admin)\n"
    "/settings — change group settings (admins)\n"
    "/leaderboard — group leaderboard (all time / week / month)\n"
    "/mystats — your personal stats and badges\n"
    "/topplayers — highest scorers across all groups\n"
    "/topgroup — groups with the most games played\n"
    "/truth, /dare, /td — truth or dare\n"
    "/wyr — would you rather poll\n"
    "/rate — rate yourself (or reply to someone to rate them)\n"
    "/help — show this message"
)

# ---------------- Truth / Dare / Would you rather / Rate ----------------
TRUTHS = {
    "hi": [
        "Aapki life ka sabse embarrassing moment kaun sa tha?",
        "Aapne aaj tak ka sabse bada jhooth kya bola hai?",
        "Is group me sabse funny kaun lagta hai aur kyun?",
        "Aapki sabse weird habit kya hai?",
        "Aapka sabse bada darr kya hai?",
        "Kabhi kisi se jhooth bola jiska aaj tak regret hai?",
        "Phone me aakhri baar kya search kiya tha?",
        "Aapka sabse purana secret kya hai jo kisi ko nahi pata?",
        "Kya kabhi exam me cheating ki hai? Kaise?",
        "Aapki sabse ajeeb dream kaun si thi?",
        "Aapka guilty pleasure gaana kaun sa hai?",
        "Aapne kabhi kisi ka message dekh ke jaanbujh ke ignore kiya hai? Kiska?",
        "Agar 1 din ke liye invisible ho jao to sabse pehle kya karoge?",
        "Aapka pehla crush kis class me hua tha?",
        "Aapne kabhi kisi ko galat naam se bulaya hai? Kya hua tha?",
        "Is group me aap kis par sabse zyada bharosa karte ho?",
        "Aapki life ka sabse bada regret kya hai?",
        "Kabhi darr ke kaaran school ya college bunk kiya hai?",
        "Aap kis cheez me sabse zyada paisa waste kar chuke ho?",
        "Aapke phone me sabse embarrassing app kaun si hai?",
        "Raat ko sabse late kitne baje tak jage ho aur kyun?",
        "Aapko kis celebrity pe sabse zyada crush raha hai?",
        "Aapne kabhi gift ko re-gift kiya hai?",
        "Aapki sabse buri adat kya hai jo aap chhodna chahte ho?",
        "Aapne last time kab roya tha aur kyun?",
        "Kabhi kisi ko block kiya hai? Kyun?",
        "Agar aapko ek superpower mile to kaun si chahoge aur kyun?",
        "Aap kaun sa kaam sirf dikhane ke liye karte ho?",
        "Aapka sabse bura pehla impression kisko diya tha?",
        "Is group me kisko aap sabse zyada miss karte ho?",
        "Aap kis cheez ke liye apne doston me sabse zyada jaane jaate ho?",
        "Aapne kabhi apna phone gusse me zor se pataka hai? Kya hua?",
        "Agar kal aapka naam badal sakte to kya rakhoge?",
        "Aapki life ka sabse accha din kaun sa tha?",
        "Is group ke kisko aap sabse zyada tease karna pasand karte ho?",
        "Kabhi jaan-boojh ke late pahunche ho? Kyun?",
        "Aapki sabse ajeeb khaane ki combination kaun si hai?",
        "Aap kis baat pe sabse zyada overthink karte ho?",
        "Kaun si ek cheez aap apni life se hata dena chahte ho?",
        "Aapne aaj tak ka sabse mehnga kharcha kis par kiya?",
    ],
    "en": [
        "What's the most embarrassing moment of your life?",
        "What's the biggest lie you've ever told?",
        "Who in this group is the funniest and why?",
        "What's your weirdest habit?",
        "What's your biggest fear?",
        "Have you ever lied about something you still regret?",
        "What was the last thing you searched on your phone?",
        "What's a secret nobody here knows about you?",
        "Have you ever cheated in an exam? How?",
        "What's the strangest dream you've ever had?",
        "What's your guilty pleasure song?",
        "Have you ever ignored someone's message on purpose? Whose?",
        "If you were invisible for a day, what would you do first?",
        "In which class did you have your first crush?",
        "Who do you trust the most in this group?",
        "What's the biggest regret of your life?",
        "Have you ever skipped school or college out of fear?",
        "What's the biggest waste of money you've made?",
        "What's the most embarrassing app on your phone?",
        "What's the latest you've ever stayed up and why?",
        "Which celebrity have you had the biggest crush on?",
        "Have you ever re-gifted a present?",
        "What's a bad habit you want to quit?",
        "When did you last cry and why?",
        "Have you ever blocked someone? Why?",
        "If you could have one superpower, what would it be?",
        "What do you do only to show off?",
        "What's the worst first impression you've ever made?",
        "Who in this group do you miss the most?",
        "What are you most known for among your friends?",
        "If you could change your name tomorrow, what would you pick?",
        "What was the best day of your life?",
        "Who in this group do you love teasing the most?",
        "What's the weirdest food combination you enjoy?",
    ],
}

DARES = {
    "hi": [
        "Group me apni sabse funny voice note bhejo. 🎤",
        "Agle 3 messages sirf emojis me bhejo.",
        "Kisi bhi gaane ki 2 line gaake voice note bhejo. 🎶",
        "Group ke kisi bhi ek member ki ek line me tareef karo.",
        "Apne naam ke har letter se ek compliment likho.",
        "'Kachcha papad pakka papad' 5 baar tez bolke voice note bhejo.",
        "10 minute ke liye apna profile photo kisi meme se badal do.",
        "Group me 5 minute tak sirf shayari me baat karo.",
        "Apni gallery ki koi funny photo (jo share karne layak ho) group me bhejo.",
        "Kisi ek member ko 'Aap meri life ke hero ho' bolke tag karo.",
        "Jaanwar ki awaaz nikalke voice note bhejo (kutta, billi, sher kuch bhi).",
        "Agle 10 minute tak har message ke end me '😎' lagao.",
        "Group ke kisi member ki mimicry karke voice note bhejo.",
        "Apna favourite dialogue filmy style me bolke voice note bhejo. 🎬",
        "Ek chhoti si kavita 4 line me abhi likho aur bhejo.",
        "Group me 'Main sabse bada champion hoon!' likho aur 3 emojis lagao.",
        "Kisi bhi ek member ko mazedaar sa nickname do.",
        "30 second tak bina ruke apne baare me bolo aur voice note bhejo.",
        "A se Z tak ek ek jaanwar ka naam jitna jaldi ho sake likho.",
        "Apna sabse accha joke sunao. Agar kisi ko hansi na aaye to 2nd joke bhi sunao!",
        "Aaj ka sabse funny moment likhke bhejo.",
        "Apna favourite emoji aur uska reason batao.",
        "Group ke kisi member ke liye 2 line ka funny (insult-free) roast likho. 😄",
        "Apni sabse achi smile wali selfie bhejo. 😁",
        "Apne dost ko tag karke bolo: 'Tu meri zindagi ka sabse bada support hai!'",
        "Mirror ke saamne funny face banao aur uska photo bhejo.",
        "Agle 3 minute tak har sentence ke baad 'Boss!' bolo.",
        "Group me ek riddle (paheli) poochho jiska jawab koi guess kare.",
        "Group me 'Good morning' ko filmy style me likho.",
        "Aaj raat ka plan 3 emojis me batao.",
        "Group ke kisi member ko 'Player of the Day' award do aur reason batao. 🏆",
        "Voice note me 'Main hoon don!' filmy style me bolo. 😎",
        "Apne naam ka ek funny rap 2 line me banake bhejo. 🎤",
    ],
    "en": [
        "Send your funniest voice note to the group. 🎤",
        "Send your next 3 messages using only emojis.",
        "Sing two lines of any song and send it as a voice note. 🎶",
        "Compliment any member of this group in one line.",
        "Write a compliment for every letter of your name.",
        "Say a tongue twister 5 times fast and send a voice note.",
        "Change your profile picture to a meme for 10 minutes.",
        "Talk only in rhymes for the next 5 minutes.",
        "Send a funny photo from your gallery (something shareable!).",
        "Tag someone and say 'You're the hero of my life'.",
        "Make an animal sound and send it as a voice note.",
        "End every message with '😎' for the next 10 minutes.",
        "Imitate a group member in a voice note.",
        "Say your favourite movie dialogue in a voice note. 🎬",
        "Write a 4-line poem right now and send it.",
        "Write 'I am the champion!' and add 3 emojis.",
        "Give a funny nickname to any member.",
        "Talk about yourself for 30 seconds without stopping (voice note).",
        "Name one animal for every letter A to Z as fast as you can.",
        "Tell your best joke. If nobody laughs, tell a second one!",
        "Share the funniest moment from your day.",
        "Tell us your favourite emoji and why.",
        "Write a funny (insult-free) 2-line roast for a group member. 😄",
        "Send a selfie with your best smile. 😁",
        "Tag a friend and say: 'You are my biggest support!'",
        "Make a funny face in the mirror and send a photo.",
        "Say 'Boss!' after every sentence for the next 3 minutes.",
        "Ask the group a riddle that someone has to solve.",
        "Write 'Good morning' in the most dramatic way you can.",
        "Describe your plan for tonight using only 3 emojis.",
        "Give a group member the 'Player of the Day' award and explain why. 🏆",
        "Say 'I am the boss!' like a movie hero in a voice note. 😎",
        "Make up a funny 2-line rap about your name. 🎤",
    ],
}

WYR = {
    "hi": [
        ("Hamesha sach bolna", "Hamesha jhooth bolna"),
        ("1 crore abhi lena", "Har mahine 1 lakh poori zindagi"),
        ("Past me jana", "Future me jana"),
        ("Hamesha garmi me rehna", "Hamesha sardi me rehna"),
        ("Phone ke bina 1 mahina", "Dost ke bina 1 mahina"),
        ("Udna seekh lena", "Invisible ho jana"),
        ("Roz biryani khana", "Roz pizza khana"),
        ("Sabke mann ki baat sun pana", "Future dekh pana"),
        ("Kabhi sona na pade", "Kabhi khana na khana pade"),
        ("Famous hona par privacy nahi", "Gumnaam rehna par chain se jeena"),
        ("Sirf 1 dost jo hamesha saath de", "100 dost jo kabhi kabhi saath de"),
        ("Hamesha late pahunchna", "Hamesha 2 ghante pehle pahunchna"),
        ("Bina internet ke 1 saal", "Bina TV aur movies ke 1 saal"),
        ("Animals se baat kar pana", "Kisi bhi language me baat kar pana"),
        ("Roz 10 km chalna", "Roz 2 ghante padhna"),
        ("Har exam me full marks", "Har game me jeet"),
        ("Gaana gaate hue chalna", "Naachte hue chalna"),
        ("Bahut ameer par akela", "Normal par khush aur sabke saath"),
        ("Chai chhodna", "Coffee chhodna"),
        ("Sirf meetha khana", "Sirf teekha khana"),
        ("Har jagah free travel", "Har jagah free khana"),
        ("Aapka phone ek din ke liye sabke paas", "Aapki gallery sabko dikhe"),
        ("Hamesha rhymes me bolna", "Hamesha whisper me bolna"),
        ("Superhero banna", "Bahut bada director banna"),
        ("Subah jaldi uthna", "Raat bhar jagna"),
    ],
    "en": [
        ("Always tell the truth", "Always lie"),
        ("Get 1 crore now", "Get 1 lakh every month for life"),
        ("Visit the past", "Visit the future"),
        ("Live in summer forever", "Live in winter forever"),
        ("No phone for a month", "No friends for a month"),
        ("Learn to fly", "Become invisible"),
        ("Eat biryani every day", "Eat pizza every day"),
        ("Read minds", "See the future"),
        ("Never need to sleep", "Never need to eat"),
        ("Be famous with no privacy", "Be unknown but live peacefully"),
        ("Have 1 loyal friend", "Have 100 casual friends"),
        ("Always be late", "Always be 2 hours early"),
        ("No internet for a year", "No TV and movies for a year"),
        ("Talk to animals", "Speak every language"),
        ("Walk 10 km every day", "Study 2 hours every day"),
        ("Get full marks in every exam", "Win every game you play"),
        ("Sing while walking", "Dance while walking"),
        ("Be super rich but alone", "Be normal but happy with everyone"),
        ("Give up tea", "Give up coffee"),
        ("Eat only sweet food", "Eat only spicy food"),
        ("Free travel everywhere", "Free food everywhere"),
        ("Everyone sees your phone for a day", "Everyone sees your gallery"),
        ("Speak only in rhymes", "Speak only in whispers"),
        ("Be a superhero", "Be a famous movie director"),
        ("Wake up very early every day", "Stay up all night every day"),
    ],
}

RATE_THINGS = {
    "hi": ["Swag", "Dimaag", "Attitude", "Dosti", "Style", "Humor", "Gaming skills", "Khaane ka shauk", "Neend", "Selfie game", "Overthinking"],
    "en": ["Swag", "Brain power", "Attitude", "Friendship", "Style", "Humor", "Gaming skills", "Love for food", "Sleeping skills", "Selfie game", "Overthinking"],
}
RATE_COMMENTS = {
    "hi": [
        ["Thoda aur mehnat chahiye! 😅", "Abhi to shuruaat hai bhai 😄", "Koi baat nahi, agli baar better! 💪"],
        ["Theek-thaak hai, par improve ho sakta hai 🙂", "Average, par potential hai!", "Chalta hai boss 😎"],
        ["Mast hai yaar! 🔥", "Kaafi badhiya! 👏", "Bahut accha, aise hi chalte raho!"],
        ["Legend level! 👑", "Kya baat hai, ekdum top! 🏆", "Full paisa vasool! 🤩"],
    ],
    "en": [
        ["Needs a little more work! 😅", "It's just the beginning 😄", "No worries, better luck next time! 💪"],
        ["Decent, but there's room to improve 🙂", "Average, but with potential!", "Not bad, boss 😎"],
        ["Pretty awesome! 🔥", "Really good! 👏", "Great, keep it up!"],
        ["Legend level! 👑", "Absolutely top-tier! 🏆", "Simply perfect! 🤩"],
    ],
}
_bags = {}


def _pick(pool, key):
    if not _bags.get(key):
        _bags[key] = random.sample(pool, len(pool))
    return _bags[key].pop()


# ---------------- bad word filter ----------------
BAD_EXACT = {"mc", "bc", "bsdk", "mkc", "chut", "lund", "lauda", "randi", "raand", "gand", "gaand", "harami", "haramkhor"}
BAD_STEMS = (
    "fuck", "bitch", "shit", "bastard", "asshole", "slut", "whore", "madarchod", "madharchod",
    "behenchod", "bhenchod", "bhosd", "bhosad", "chutiy", "gandu", "gaandu", "motherchod", "randwa", "nigga", "nigger",
)
_LEET = str.maketrans({"@": "a", "$": "s", "0": "o", "1": "i", "3": "e", "4": "a", "5": "s"})


def has_bad_word(text):
    for tok in re.findall(r"[a-z0-9@$]+", text.lower()):
        t = tok.translate(_LEET)
        if t in BAD_EXACT or tok in BAD_EXACT or t.startswith(BAD_STEMS):
            return True
    return False


# =====================================================================
#                              HELPERS
# =====================================================================
_last_cmd = {}


def on_cooldown(uid, key, secs):
    """True agar user ne abhi abhi ye command chalayi thi (spam rokne ke liye)."""
    if uid == ADMIN_ID:
        return False
    now = time.monotonic()
    if len(_last_cmd) > 5000:
        _last_cmd.clear()
    k = (uid, key)
    if now - _last_cmd.get(k, 0) < secs:
        return True
    _last_cmd[k] = now
    return False


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def name_of(user):
    return user.full_name or user.first_name or "Player"


async def say(bot, chat_id, text, **kw):
    return await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kw)


async def send_blocks(bot, chat_id, blocks):
    """Lambe message ko 4096 limit se bachane ke liye chunks me bhejta hai."""
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) + 2 > 3800:
            await say(bot, chat_id, chunk)
            chunk = b
        else:
            chunk = f"{chunk}\n\n{b}" if chunk else b
    if chunk:
        await say(bot, chat_id, chunk)


def bump(g, uid, field, n=1):
    d = g["pstats"].setdefault(uid, {})
    d[field] = d.get(field, 0) + n


def gm(n):
    return f"{n} game" + ("" if n == 1 else "s")


def medal(i):
    return ["🥇", "🥈", "🥉"][i] if i < 3 else f"{i + 1}."


# =====================================================================
#                           GENERAL COMMANDS
# =====================================================================
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user = update.effective_user
    payload = context.args[0] if context.args else ""

    # Normal /start -> welcome message
    if not payload.startswith("g"):
        name = html.escape(user.first_name or "friend")
        uname = f" (@{html.escape(user.username)})" if user.username else ""
        text = (
            f"👋 <b>Welcome, {name}</b>{uname}!\n\n"
            f"I'm <b>Guess The Statement</b> 🎯 — a fun group game where friends write "
            f"anonymous statements about one player, and that player has to guess who "
            f"wrote what.\n\n"
            f"Add me to your group, send /game and let the fun begin!\n"
            f"Want the rules? Send /help 📖"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(
                "➕ Add me to your group & start the fun!",
                url=f"https://t.me/{context.bot.username}?startgroup=true",
            )]]
        )
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # Deep link from group -> statement dena
    try:
        chat_id = int(payload[1:])
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g["phase"] != "statements" or user.id not in g["givers"]:
        await update.message.reply_text(tr(L, "dm_not_giver"))
        return
    if user.id in g["statements"]:
        await update.message.reply_text(tr(L, "dm_already"))
        return
    dm_map[user.id] = chat_id
    label, desc, example = STYPE_INFO[L][g["stype"]]
    await update.message.reply_text(
        tr(L, "dm_prompt", n=g["round"], target=html.escape(g["players"][g["target"]]),
           stype=label, desc=desc, secs=g["cfg"]["stime"], example=example),
        parse_mode=ParseMode.HTML,
    )


async def dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = dm_map.get(user.id)
    g = games.get(chat_id) if chat_id else None
    if not g:
        await update.message.reply_text(
            "No game is waiting for your statement right now. Send /help to see how to play. 🎮"
        )
        return
    if g["phase"] != "statements" or user.id not in g["givers"] or user.id in g["statements"]:
        return
    L = g["lang"]
    text = update.message.text.strip()[:300]
    if g["cfg"]["filter"] and has_bad_word(text):
        await update.message.reply_text(tr(L, "stmt_bad"))
        return
    g["statements"][user.id] = text
    await update.message.reply_text(tr(L, "stmt_got"))
    if len(g["statements"]) == len(g["givers"]):
        g["all_in"].set()


# =====================================================================
#                        LEADERBOARD & STATS COMMANDS
# =====================================================================
PERIOD_TITLES = {"all": "All Time", "week": "This Week", "month": "This Month"}


def lb_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🏆 All time", callback_data="lb:all"),
        InlineKeyboardButton("📅 This week", callback_data="lb:week"),
        InlineKeyboardButton("🗓 This month", callback_data="lb:month"),
    ]])


def lb_text(rows, period):
    title = f"🏆 <b>Group Leaderboard ({PERIOD_TITLES[period]})</b>\n\n"
    if not rows:
        return title + "No points scored in this period yet."
    lines = [
        f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts ({gm(r['games'])})"
        for i, r in enumerate(rows[:25])
    ]
    extra = f"\n\n...and {len(rows) - 25} more players" if len(rows) > 25 else ""
    return title + "\n".join(lines) + extra


async def leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("You can only view the leaderboard in a group. Type /leaderboard in the group 🏆")
        return
    if on_cooldown(update.effective_user.id, "lb", 5):
        return
    await touch_group(chat)
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, "all")
    except Exception:
        logging.exception("leaderboard load failed")
        await update.message.reply_text("⚠️ Couldn't load the leaderboard right now, please try again after a little while")
        return
    if not rows:
        await update.message.reply_text("No games have been completed in this group yet. Start with /game! 🎮")
        return
    await update.message.reply_text(lb_text(rows, "all"), parse_mode=ParseMode.HTML, reply_markup=lb_markup())


async def lb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    period = q.data.split(":")[1]
    if period not in PERIOD_TITLES:
        return
    chat = update.effective_chat
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, period)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_text(lb_text(rows, period), parse_mode=ParseMode.HTML, reply_markup=lb_markup())
    except Exception:
        pass  # same content -> telegram 'message is not modified'


async def mystats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "stats", 5):
        return
    try:
        st = await asyncio.to_thread(_user_stats_sync, user.id)
    except Exception:
        logging.exception("mystats failed")
        await update.message.reply_text("⚠️ Couldn't load your stats right now, please try again later.")
        return
    if not st:
        await update.message.reply_text("You haven't played any completed game yet. Join one with /game! 🎮")
        return
    games_n = max(st["games"], 1)
    win_pct = st["wins"] * 100 / games_n
    acc = st["right"] * 100 / st["asked"] if st["asked"] else 0
    badges = badges_of(st)
    badge_txt = ", ".join(badges) if badges else "None yet — keep playing! 💪"
    await update.message.reply_text(
        f"📊 <b>Stats for {html.escape(name_of(user))}</b>\n\n"
        f"⭐ Total points: <b>{st['points']}</b>\n"
        f"🎮 Games played: <b>{st['games']}</b>\n"
        f"👑 Wins: <b>{st['wins']}</b> ({win_pct:.0f}% win rate)\n"
        f"🎯 Correct guesses: <b>{st['right']}/{st['asked']}</b> ({acc:.0f}% accuracy)\n"
        f"🔍 Perfect rounds: <b>{st['perfect']}</b>\n"
        f"🦊 Times you fooled the target: <b>{st['fooled']}</b>\n"
        f"😂 Statement of the Round awards: <b>{st['funny']}</b>\n"
        f"🏘 Groups played in: <b>{st['groups']}</b>\n\n"
        f"🏅 Badges: {badge_txt}",
        parse_mode=ParseMode.HTML,
    )


async def topplayers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_players_sync, 15)
    except Exception:
        logging.exception("topplayers failed")
        await update.message.reply_text("⚠️ Couldn't load top players right now, please try again later.")
        return
    rows = [r for r in rows if r["points"] > 0]
    if not rows:
        await update.message.reply_text("No points have been scored yet. Play a game with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🌟 <b>Top Players (All Groups)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


async def topgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_groups_sync, 10)
    except Exception:
        logging.exception("topgroup failed")
        await update.message.reply_text("⚠️ Couldn't load top groups right now, please try again later.")
        return
    if not rows:
        await update.message.reply_text("No games have been completed yet. Start with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['title'])}</b> — {gm(r['games'])}" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🏘 <b>Top Groups (Most Games Played)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


# =====================================================================
#                          ADMIN-ONLY COMMANDS
# =====================================================================
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return  # baaki logon ko kuch nahi dikhega
    if update.effective_chat.type != "private":
        await update.message.reply_text("Use /admin in my DM (private chat).")
        return
    try:
        blocks = await asyncio.to_thread(_admin_report_sync)
    except Exception:
        logging.exception("admin report failed")
        await update.message.reply_text("⚠️ Couldn't build the report. Check the logs.")
        return
    await send_blocks(context.bot, update.effective_chat.id, blocks)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or update.effective_chat.type != "private":
        return
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Usage: /broadcast your message here\n(sends to all groups where the bot is active)")
        return
    msg = "📢 " + parts[1].strip()
    try:
        ids = await asyncio.to_thread(_active_groups_sync)
    except Exception:
        logging.exception("broadcast load failed")
        await update.message.reply_text("⚠️ Couldn't load the group list.")
        return
    sent = failed = 0
    for cid in ids:
        try:
            await context.bot.send_message(cid, msg)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.2)
    await update.message.reply_text(f"✅ Broadcast done. Sent: {sent}, failed: {failed}, total groups: {len(ids)}")


async def my_chat_member_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.my_chat_member
    if m.chat.type not in ("group", "supergroup"):
        return
    active = m.new_chat_member.status in ("member", "administrator")
    await touch_group(m.chat, active=active)


# =====================================================================
#                              SETTINGS
# =====================================================================
def setting_label(key, v):
    if key == "join":
        return f"⏱ Join time: {v}s"
    if key == "stime":
        return f"✍️ Statement time: {v}s"
    if key == "minp":
        return f"👥 Min players: {v}"
    if key == "lang":
        return f"🌐 Language: {'Hinglish' if v == 'hi' else 'English'}"
    if key == "filter":
        return f"🧼 Bad-word filter: {'ON' if v else 'OFF'}"
    return f"📝 Statement type: {'Mix (random)' if v == 'mix' else v.capitalize()}"


def settings_markup(cfg):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(setting_label(k, cfg[k]), callback_data=f"set:{k}")] for k in DEFAULT_CFG]
    )


async def is_group_admin(bot, chat_id, uid):
    if uid == ADMIN_ID:
        return True
    try:
        m = await bot.get_chat_member(chat_id, uid)
        return m.status in ("administrator", "creator")
    except Exception:
        return False


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("Settings can only be changed inside a group. Use /settings there (group admins only).")
        return
    if not await is_group_admin(context.bot, chat.id, update.effective_user.id):
        await update.message.reply_text("Only group admins can change the settings.")
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    await update.message.reply_text(
        "⚙️ <b>Group Settings</b>\nTap a button to change it. Changes apply from the next game.",
        parse_mode=ParseMode.HTML,
        reply_markup=settings_markup(cfg),
    )


async def set_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    key = q.data.split(":")[1]
    if key not in DEFAULT_CFG:
        return
    if not await is_group_admin(context.bot, chat.id, q.from_user.id):
        await q.answer("Only group admins can change settings.", show_alert=True)
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    opts = SETTING_OPTIONS[key]
    nxt = opts[(opts.index(cfg[key]) + 1) % len(opts)]
    await asyncio.to_thread(_set_setting_sync, chat.id, key, nxt)
    cfg[key] = nxt
    await q.answer("Saved ✅")
    try:
        await q.edit_message_reply_markup(reply_markup=settings_markup(cfg))
    except Exception:
        pass


# =====================================================================
#                       FUN COMMANDS (truth/dare/wyr/rate)
# =====================================================================
async def truth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L)))),
        parse_mode=ParseMode.HTML,
    )


async def dare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L)))),
        parse_mode=ParseMode.HTML,
    )


async def td_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🤔 Truth", callback_data="td:truth"),
        InlineKeyboardButton("🔥 Dare", callback_data="td:dare"),
    ]])
    await update.message.reply_text(tr(L, "td_prompt"), reply_markup=kb)


async def td_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    kind = q.data.split(":")[1]
    if on_cooldown(user.id, "tdbtn", 2):
        await q.answer()
        return
    chat = update.effective_chat
    L = await chat_lang(chat)
    await q.answer()
    if kind == "truth":
        text = tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L))))
    else:
        text = tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L))))
    await say(context.bot, chat.id, text)


async def wyr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    a, b = _pick(WYR[L], ("w", L))
    await update.message.reply_poll(question=tr(L, "wyr_q"), options=[a, b], is_anonymous=False)


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    msg = update.message
    target = update.effective_user
    if msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        target = msg.reply_to_message.from_user
    score = random.randint(1, 10)
    band = 0 if score <= 3 else 1 if score <= 6 else 2 if score <= 8 else 3
    await msg.reply_text(
        tr(L, "rate", name=mention(target.id, name_of(target)), thing=random.choice(RATE_THINGS[L]),
           score=score, comment=random.choice(RATE_COMMENTS[L][band])),
        parse_mode=ParseMode.HTML,
    )


# =====================================================================
#                              GAME COMMANDS
# =====================================================================
async def start_lobby(app, chat_id, title, starter_id):
    g = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "bot_username": app.bot.username,
        "title": title,
        "cfg": dict(DEFAULT_CFG),
        "lang": DEFAULT_CFG["lang"],
        "pstats": {},
    }
    games[chat_id] = g  # pehle register, taaki double /game na ho
    try:
        cfg = await asyncio.to_thread(_get_settings_sync, chat_id)
    except Exception:
        logging.exception("settings load failed")
        cfg = dict(DEFAULT_CFG)
    g["cfg"], g["lang"] = cfg, cfg["lang"]
    await say(app.bot, chat_id, tr(g["lang"], "lobby", join=cfg["join"], minp=cfg["minp"]))
    g["task"] = asyncio.create_task(run_game(app, chat_id))


async def game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /game")
        return
    g = games.get(chat.id)
    if g:
        if not on_cooldown(update.effective_user.id, "game", 10):
            await update.message.reply_text(tr(g["lang"], "running"))
        return
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, update.effective_user.id)


async def again_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    if chat.id in games:
        await q.answer("A game is already running!", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, q.from_user.id)


async def join_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if on_cooldown(user.id, "join", 2):
        return
    g = games.get(chat.id)
    L = g["lang"] if g else await chat_lang(chat)
    if not g or g["phase"] != "join":
        await update.message.reply_text(tr(L, "no_open"))
        return
    if user.id in g["players"]:
        await update.message.reply_text(tr(L, "already_joined"))
        return
    g["players"][user.id] = name_of(user)
    await update.message.reply_text(tr(L, "joined", name=name_of(user), n=len(g["players"])))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    g = games.get(chat.id)
    if not g:
        return
    uid = update.effective_user.id
    if uid != g["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text(tr(g["lang"], "cancel_denied"))
        return
    g["task"].cancel()


# =====================================================================
#                               GAME FLOW
# =====================================================================
async def run_game(app, chat_id):
    bot = app.bot
    g = games[chat_id]
    L, cfg = g["lang"], g["cfg"]
    try:
        # 1) JOIN PHASE
        join = cfg["join"]
        if join > 30:
            await asyncio.sleep(join - 30)
            await say(bot, chat_id, tr(L, "warn30"))
            await asyncio.sleep(30)
        else:
            await asyncio.sleep(join)

        players = g["players"]
        if len(players) < cfg["minp"]:
            await say(bot, chat_id, tr(L, "not_enough", n=len(players), minp=cfg["minp"]))
            return

        g["scores"] = {u: 0 for u in players}
        g["pstats"] = {u: {} for u in players}
        order = list(players)
        random.shuffle(order)
        total = len(order)
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(bot, chat_id, tr(L, "started", total=total, plist=plist))
        await asyncio.sleep(3)

        # 2) ROUNDS (har player ek baar target)
        for n, target in enumerate(order, start=1):
            played = await play_round(bot, chat_id, g, n, total, target)
            gap = NEXT_ROUND_DELAY
            if played:
                await open_reactions(bot, chat_id, g, n)
            g["phase"] = "between"
            if n < total:
                await say(bot, chat_id, tr(L, "next_round", n=n, nxt=n + 1, secs=NEXT_ROUND_DELAY))
            if played:
                await asyncio.sleep(REACTION_WINDOW)
                await close_reactions(bot, chat_id, g)
                gap = max(NEXT_ROUND_DELAY - REACTION_WINDOW, 0)
            if n < total:
                await asyncio.sleep(gap)

        # 3) FINAL
        await send_final(bot, chat_id, g)

    except asyncio.CancelledError:
        await say(bot, chat_id, tr(L, "cancelled"))
    except Exception:
        logging.exception("game error")
        await say(bot, chat_id, tr(L, "error"))
    finally:
        for u in g.get("players", {}):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def play_round(bot, chat_id, g, n, total, target):
    L, cfg, players = g["lang"], g["cfg"], g["players"]
    givers = [u for u in players if u != target]
    stype = cfg["stype"]
    if stype == "mix":
        stype = random.choice(["roast", "compliment", "secret"])
    secs = cfg["stime"]
    g.update(
        phase="statements", round=n, target=target, givers=givers, statements={}, stype=stype,
        all_in=asyncio.Event(), done=asyncio.Event(), react=None,
    )
    for u in players:
        dm_map.pop(u, None)

    # ---- statements collect ----
    tags = " ".join(mention(u, players[u]) for u in givers)
    link = f"https://t.me/{g['bot_username']}?start=g{chat_id}"
    await say(
        bot, chat_id,
        tr(L, "round_ann", n=n, total=total, stype=STYPE_INFO[L][stype][0], tags=tags, secs=secs),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_dm"), url=link)]]),
    )

    first = max(secs - 30, secs / 2)
    try:
        await asyncio.wait_for(g["all_in"].wait(), timeout=first)
    except asyncio.TimeoutError:
        for u in givers:  # reminder sirf unko jinhone abhi tak statement nahi di
            if u not in g["statements"]:
                try:
                    await bot.send_message(u, tr(L, "dm_remind"))
                except Exception:
                    pass
        try:
            await asyncio.wait_for(g["all_in"].wait(), timeout=secs - first)
        except asyncio.TimeoutError:
            pass

    statements = g["statements"]
    for u in givers:
        if u in statements:
            try:
                await bot.send_message(u, tr(L, "dm_back"))
            except Exception:
                pass

    if len(statements) < 2:
        g["phase"] = "reveal"
        await say(bot, chat_id, tr(L, "skip", n=n))
        return False

    # ---- guess phase ----
    items = list(statements.items())
    random.shuffle(items)
    g.update(phase="guess", items=items, idx=0, guesses=[], used=set(), options=[u for u, _ in items])
    blocks = [tr(L, "stmts_header", n=n)]
    blocks.append("\n".join(f"<b>{i + 1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items)))
    blocks.append(tr(L, "guess_prompt", target=mention(target, players[target])))
    await send_blocks(bot, chat_id, blocks)
    await ask_question(bot, chat_id, g)

    try:
        await asyncio.wait_for(g["done"].wait(), timeout=GUESS_TIME_PER_STATEMENT * len(items) + 30)
    except asyncio.TimeoutError:
        await say(bot, chat_id, tr(L, "timeup"))

    g["phase"] = "reveal"

    # ---- round result + scoring ----
    right, fooled = 0, []
    blocks = [tr(L, "res_header", n=n, total=total, target=html.escape(players[target]))]
    for i, (author, text) in enumerate(items):
        guess = g["guesses"][i] if i < len(g["guesses"]) else None
        if guess is None:
            mark, gtxt = "⏭", tr(L, "no_guess")
        elif guess == author:
            mark, gtxt = "✅", f"<b>{html.escape(players[guess])}</b>"
            right += 1
        else:
            mark, gtxt = "❌", f"<b>{html.escape(players[guess])}</b>"
            fooled.append(author)
        blocks.append(tr(L, "res_item", mark=mark, i=i + 1, text=html.escape(text),
                         author=html.escape(players[author]), guess=gtxt))

    asked = len(g["guesses"])
    bonus = POINTS_PERFECT_BONUS if right == len(items) and len(items) >= 2 else 0
    pts = max(0, right * POINTS_PER_RIGHT + bonus)
    g["scores"][target] += pts
    bump(g, target, "right", right)
    bump(g, target, "asked", asked)
    if bonus:
        bump(g, target, "perfect")
    for a in fooled:
        g["scores"][a] += POINTS_FOOLED
        bump(g, a, "fooled")

    summary = [tr(L, "res_summary", target=html.escape(players[target]), right=right, total=len(items), pts=pts)]
    if bonus:
        summary.append(tr(L, "bonus_line", b=bonus))
    if fooled:
        names = ", ".join(html.escape(players[a]) for a in fooled)
        summary.append(tr(L, "fooled_line", names=names, p=POINTS_FOOLED))
    blocks.append("\n".join(summary))
    await send_blocks(bot, chat_id, blocks)
    return True


# ---------------- guess buttons ----------------
async def ask_question(bot, chat_id, g):
    L = g["lang"]
    i = g["idx"]
    avail = [u for u in g["options"] if u not in g["used"]]
    random.shuffle(avail)  # buttons ka order random, taaki statement order se answer leak na ho
    rows = [
        [InlineKeyboardButton(g["players"][u], callback_data=f"gs:{chat_id}:{g['round']}:{i}:{u}")]
        for u in avail
    ]
    await say(bot, chat_id, tr(L, "question", i=i + 1), reply_markup=InlineKeyboardMarkup(rows))


async def guess_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, uid = q.data.split(":")
        chat_id, rnd, i, uid = int(chat_id), int(rnd), int(i), int(uid)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g.get("phase") != "guess" or g.get("round") != rnd:
        await q.answer(tr(L, "round_over"), show_alert=True)
        return
    if q.from_user.id != g["target"]:
        await q.answer(tr(L, "only_target"), show_alert=True)
        return
    if i != g["idx"] or uid in g["used"]:
        await q.answer(tr(L, "opt_gone"))
        return

    # guess save karo (sahi/galat abhi nahi batana)
    g["guesses"].append(uid)
    g["used"].add(uid)
    await q.answer(tr(L, "locked_alert"))
    await q.edit_message_text(tr(L, "locked", i=i + 1))

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id, g)


# ---------------- reactions (😂 / 🔥) ----------------
def react_markup(chat_id, g):
    r = g["react"]
    rows = []
    for i, v in enumerate(r["votes"]):
        rows.append([
            InlineKeyboardButton(f"😂 #{i + 1} · {len(v['l'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:l"),
            InlineKeyboardButton(f"🔥 #{i + 1} · {len(v['f'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:f"),
        ])
    return InlineKeyboardMarkup(rows)


async def open_reactions(bot, chat_id, g, n):
    g["react"] = {"round": n, "open": True, "votes": [{"l": set(), "f": set()} for _ in g["items"]]}
    msg = await say(bot, chat_id, tr(g["lang"], "react_prompt", secs=REACTION_WINDOW),
                    reply_markup=react_markup(chat_id, g))
    g["react"]["msg"] = msg.message_id


async def close_reactions(bot, chat_id, g):
    r = g.get("react")
    if not r:
        return
    r["open"] = False
    try:
        await bot.edit_message_reply_markup(chat_id, r["msg"], reply_markup=None)
    except Exception:
        pass
    totals = [len(v["l"]) + len(v["f"]) for v in r["votes"]]
    best = max(totals) if totals else 0
    if best > 0:
        i = totals.index(best)
        author, text = g["items"][i]
        bump(g, author, "funny")
        await say(bot, chat_id, tr(g["lang"], "award", text=html.escape(text),
                                   author=html.escape(g["players"][author]), votes=best))


async def react_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, kind = q.data.split(":")
        chat_id, rnd, i = int(chat_id), int(rnd), int(i)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    r = g.get("react") if g else None
    if not r or not r["open"] or r["round"] != rnd:
        await q.answer(tr(L, "react_closed"), show_alert=True)
        return
    uid = q.from_user.id
    if g["items"][i][0] == uid:
        await q.answer(tr(L, "react_own"), show_alert=True)
        return
    v = r["votes"][i]
    mine, other = (v["l"], v["f"]) if kind == "l" else (v["f"], v["l"])
    if uid in mine:
        mine.discard(uid)      # dobara dabane par vote hat jata hai
    else:
        other.discard(uid)
        mine.add(uid)
    await q.answer("👍")
    try:
        await q.edit_message_reply_markup(reply_markup=react_markup(chat_id, g))
    except Exception:
        pass


# ---------------- final ----------------
async def send_final(bot, chat_id, g):
    L, players = g["lang"], g["players"]
    ranking = sorted(g["scores"].items(), key=lambda x: -x[1])
    top = ranking[0][1]
    winners = {u for u, p in ranking if p == top and top > 0}
    new_badges = await record_game(chat_id, players, g["scores"], g.get("title"), g["pstats"], winners)

    lines = [tr(L, "points_line", icon=medal(i), name=mention(u, players[u]), p=p) for i, (u, p) in enumerate(ranking)]
    if top == 0:
        winner = tr(L, "no_points")
    else:
        names = ", ".join(html.escape(players[u]) for u in winners)
        winner = tr(L, "winner", names=names, top=top)
    badges = ""
    if new_badges:
        badges = "\n\n" + "\n".join(
            tr(L, "badge_line", name=mention(u, players[u]), badges=", ".join(b)) for u, b in new_badges.items()
        )
    await say(
        bot, chat_id,
        tr(L, "final", lines="\n".join(lines), winner=winner, badges=badges),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_again"), callback_data="again")]]),
    )


# =====================================================================
#                      NUMBER GUESSING GAME
# =====================================================================
async def guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /guessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=3, max_players=20)


async def p2guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /2pguessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=2, max_players=2)


async def start_number_game(app, chat_id, title, starter_id, min_players, max_players):
    ng = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "title": title,
        "min_players": min_players,
        "max_players": max_players,
        "scores": {},
        "is_2p": max_players == 2,
        "start_now": asyncio.Event() if max_players == 2 else None,
    }
    number_games[chat_id] = ng
    
    mode = "2-Player" if max_players == 2 else "Multi-Player"
    wait_time = "as soon as 2 players join" if max_players == 2 else "90 seconds"
    await say(
        app.bot, chat_id,
        f"🎮 <b>Number Guessing Game ({mode})</b> starting!\n\n"
        f"Type /joinnumber to join.\n"
        f"⏱ Time: {wait_time}\n"
        f"👥 Players: {min_players}-{max_players}\n\n"
        f"🎯 <b>Rules:</b>\n"
        f"• Bot will think of a number between 1-100\n"
        f"• 4 numbers to guess in total\n"
        f"• Each player gets 3 chances (3 rounds)\n"
        f"• Correct guess = +1 point!"
    )
    
    ng["task"] = asyncio.create_task(run_number_game(app, chat_id))


async def joinnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    
    if on_cooldown(user.id, "joinnumber", 2):
        return
    
    ng = number_games.get(chat.id)
    if not ng or ng["phase"] != "join":
        await update.message.reply_text("No number game is open for joining right now.")
        return
    
    if user.id in ng["players"]:
        await update.message.reply_text("You've already joined 👍")
        return
    
    if len(ng["players"]) >= ng["max_players"]:
        await update.message.reply_text(f"❌ Game is full! Maximum {ng['max_players']} players allowed.")
        return
    
    ng["players"][user.id] = name_of(user)
    await update.message.reply_text(
        f"✅ {name_of(user)} joined! Total players: {len(ng['players'])}/{ng['max_players']}"
    )
    
    # 2P mode: jaise hi 2 players join karein, turant start karo
    if ng["is_2p"] and len(ng["players"]) == 2:
        ng["start_now"].set()


async def cancelnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    ng = number_games.get(chat.id)
    if not ng:
        return
    
    uid = update.effective_user.id
    if uid != ng["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text("Only the game starter or an admin can cancel.")
        return
    
    ng["task"].cancel()


async def run_number_game(app, chat_id):
    bot = app.bot
    ng = number_games[chat_id]
    
    try:
        # Join phase - 2P mode me instant start, baaki me 90 seconds
        if ng["is_2p"]:
            # Wait until 2 players join
            await ng["start_now"].wait()
        else:
            await asyncio.sleep(90)
        
        players = ng["players"]
        if len(players) < ng["min_players"]:
            await say(bot, chat_id, f"❌ Only {len(players)} player(s) joined. Minimum {ng['min_players']} required. Game cancelled.")
            return
        
        ng["scores"] = {u: 0 for u in players}
        ng["phase"] = "playing"
        
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(
            bot, chat_id,
            f"🚀 <b>Game Start!</b>\n\n"
            f"Players ({len(players)}):\n{plist}\n\n"
            f"You need to guess 4 numbers. Each player gets 3 rounds. Let's begin! 🎯"
        )
        await asyncio.sleep(3)
        
        # 4 numbers guess karne hain
        for num_round in range(1, 5):
            await play_number_round(bot, chat_id, ng, num_round)
            if num_round < 4:
                await asyncio.sleep(5)
        
        # Final result
        await send_number_final(bot, chat_id, ng)
        
    except asyncio.CancelledError:
        await say(bot, chat_id, "🛑 Number game cancelled.")
    except Exception:
        logging.exception("number game error")
        await say(bot, chat_id, "⚠️ Something went wrong, game stopped.")
    finally:
        number_games.pop(chat_id, None)


async def play_number_round(bot, chat_id, ng, num_round):
    players = ng["players"]
    secret_number = random.randint(1, 100)
    ng["secret"] = secret_number
    ng["range_min"] = 1
    ng["range_max"] = 100
    ng["guesses"] = {u: [] for u in players}  # har player ke guesses
    ng["winner"] = None
    
    await say(
        bot, chat_id,
        f"🎯 <b>Number {num_round}/4</b>\n\n"
        f"I'm thinking of a number between 1-100! 🤔\n"
        f"3 rounds to guess it. Each player gets one turn per round.\n\n"
        f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
    )
    await asyncio.sleep(2)
    
    # 3 rounds (har player ko 3 chances)
    player_list = list(players.keys())
    
    for round_num in range(1, 4):
        await say(bot, chat_id, f"🔄 <b>Round {round_num}/3</b>")
        await asyncio.sleep(1)
        
        for uid in player_list:
            if ng["winner"]:
                break
            
            await say(
                bot, chat_id,
                f"🎲 {mention(uid, players[uid])}, send your guess!\n"
                f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
            )
            
            # Wait for guess (30 seconds)
            ng["waiting_for"] = uid
            ng["guess_received"] = asyncio.Event()
            
            try:
                await asyncio.wait_for(ng["guess_received"].wait(), timeout=30)
            except asyncio.TimeoutError:
                await say(bot, chat_id, f"⏰ Time out! {players[uid]} didn't guess.")
                continue
            
            guess = ng["last_guess"]
            ng["guesses"][uid].append(guess)
            
            if guess == secret_number:
                ng["winner"] = uid
                ng["scores"][uid] += 1
                await say(
                    bot, chat_id,
                    f"🎉 <b>CORRECT!</b> 🎉\n\n"
                    f"{mention(uid, players[uid])} guessed it right!\n"
                    f"The number was: <b>{secret_number}</b>\n"
                    f"+1 point! 🏆"
                )
                break
            elif guess < secret_number:
                ng["range_min"] = guess + 1
                await say(
                    bot, chat_id,
                    f"📈 Higher! The number is <b>above {guess}</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            else:
                ng["range_max"] = guess - 1
                await say(
                    bot, chat_id,
                    f"📉 Lower! The number is <b>below {guess}</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            
            await asyncio.sleep(2)
        
        if ng["winner"]:
            break
    
    # Agar kisi ne guess nahi kiya
    if not ng["winner"]:
        await say(
            bot, chat_id,
            f"💔 Nobody guessed it right!\n"
            f"The correct number was: <b>{secret_number}</b>"
        )


async def number_guess_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle number guesses during the game"""
    chat = update.effective_chat
    user = update.effective_user
    ng = number_games.get(chat.id)
    
    if not ng or ng["phase"] != "playing":
        return
    
    if user.id != ng.get("waiting_for"):
        return
    
    try:
        guess = int(update.message.text.strip())
        if guess < 1 or guess > 100:
            await update.message.reply_text("⚠️ Send a number between 1-100!")
            return
        
        if guess < ng["range_min"] or guess > ng["range_max"]:
            await update.message.reply_text(
                f"⚠️ Guess within the range: {ng['range_min']}-{ng['range_max']}"
            )
            return
        
        ng["last_guess"] = guess
        ng["guess_received"].set()
    
    except ValueError:
        pass  # Not a number, ignore


async def send_number_final(bot, chat_id, ng):
    players = ng["players"]
    ranking = sorted(ng["scores"].items(), key=lambda x: -x[1])
    top_score = ranking[0][1]
    winners = [u for u, s in ranking if s == top_score and s > 0]
    
    lines = [
        f"{medal(i)} {mention(u, players[u])} — <b>{s}</b> points"
        for i, (u, s) in enumerate(ranking)
    ]
    
    if top_score == 0:
        winner_text = "Nobody scored any points! 😅"
    else:
        winner_names = ", ".join(html.escape(players[u]) for u in winners)
        winner_text = f"👑 Winner: <b>{winner_names}</b> ({top_score} points)"
    
    await say(
        bot, chat_id,
        f"🏆 <b>GAME OVER</b>\n\n"
        f"{chr(10).join(lines)}\n\n"
        f"{winner_text}\n\n"
        f"Play again: /guessnumbergame or /2pguessnumbergame! 🎮"
    )
    
    # Save to leaderboard
    game_scores = {u: ng["scores"][u] for u in players}
    pstats = {u: {} for u in players}  # Number game ke liye stats alag nahi track kar rahe
    await record_game(chat_id, players, game_scores, ng["title"], pstats, winners)
    await record_game(chat_id, players, game_scores, ng["title"], pstats, winners)


# =====================================================================
#                      tiny web server + main
# =====================================================================
def keep_alive():
    port = os.environ.get("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"bot is running")

        def log_message(self, *a):
            pass

    threading.Thread(target=lambda: HTTPServer(("", int(port)), H).serve_forever(), daemon=True).start()


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Welcome message"),
        BotCommand("help", "How to play"),
        BotCommand("game", "Start a new game (in group)"),
        BotCommand("join", "Join the running game"),
        BotCommand("guessnumbergame", "Start number guessing game (3-20 players)"),
        BotCommand("2pguessnumbergame", "Start 2-player number game"),
        BotCommand("joinnumber", "Join number guessing game"),
        BotCommand("leaderboard", "Group leaderboard"),
        BotCommand("mystats", "Your stats and badges"),
        BotCommand("topplayers", "Highest scorers across all groups"),
        BotCommand("topgroup", "Groups with the most games"),
        BotCommand("settings", "Group settings (admins)"),
        BotCommand("truth", "Get a random truth"),
        BotCommand("dare", "Get a random dare"),
        BotCommand("td", "Truth or Dare buttons"),
        BotCommand("wyr", "Would you rather poll"),
        BotCommand("rate", "Rate yourself or reply to rate someone"),
        BotCommand("cancel", "Cancel the game"),
        BotCommand("cancelnumber", "Cancel number game"),
    ])


def main():
    keep_alive()
    # naye Python (3.14) me event loop khud banana padta hai
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", start_cmd), ("help", help_cmd), ("game", game_cmd), ("join", join_cmd),
        ("cancel", cancel_cmd), ("leaderboard", leaderboard_cmd), ("mystats", mystats_cmd),
        ("topplayers", topplayers_cmd), ("topgroup", topgroup_cmd), ("settings", settings_cmd),
        ("truth", truth_cmd), ("dare", dare_cmd), ("td", td_cmd), ("wyr", wyr_cmd), ("rate", rate_cmd),
        ("admin", admin_cmd), ("broadcast", broadcast_cmd),
        ("guessnumbergame", guessnumbergame_cmd), ("2pguessnumbergame", p2guessnumbergame_cmd),
        ("joinnumber", joinnumber_cmd), ("cancelnumber", cancelnumber_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(CallbackQueryHandler(react_cb, pattern=r"^rx:"))
    app.add_handler(CallbackQueryHandler(lb_cb, pattern=r"^lb:"))
    app.add_handler(CallbackQueryHandler(set_cb, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(td_cb, pattern=r"^td:"))
    app.add_handler(CallbackQueryHandler(again_cb, pattern=r"^again$"))
    app.add_handler(ChatMemberHandler(my_chat_member_cb, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.GROUPS, number_guess_handler))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
"""
Guess The Statement - Telegram Group Game Bot (v3)
Run: BOT_TOKEN=xxxx python bot.py
"""
import asyncio
import html
import json
import logging
import os
import random
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1474104920"))  # sirf ye user /admin aur /broadcast chala sakta hai

GUESS_TIME_PER_STATEMENT = 45   # har statement ke guess ke liye seconds
NEXT_ROUND_DELAY = 30           # round ke beech ka gap (reaction window isi me shamil hai)
REACTION_WINDOW = 10            # 😂🔥 vote karne ka time
POINTS_PER_RIGHT = 2
POINTS_PERFECT_BONUS = 2        # saare guess sahi to bonus
POINTS_FOOLED = 1               # target ne galat guess kiya to writer ko

# Group settings (/settings se badalti hain)
DEFAULT_CFG = {"join": 120, "stime": 120, "minp": 3, "lang": "hi", "filter": 1, "stype": "mix"}
SETTING_OPTIONS = {
    "join": [60, 90, 120, 180],
    "stime": [60, 90, 120, 180],
    "minp": [3, 4, 5, 6],
    "lang": ["hi", "en"],
    "filter": [1, 0],
    "stype": ["mix", "roast", "compliment", "secret"],
}

logging.basicConfig(level=logging.INFO)

games = {}   # chat_id -> game dict
dm_map = {}  # user_id -> chat_id (kis game ke liye statement de raha hai)
number_games = {}  # chat_id -> number game dict

# =====================================================================
#                        LEADERBOARD / DATA STORAGE
# =====================================================================
# Default: JSON file. Agar UPSTASH_REDIS_REST_URL aur UPSTASH_REDIS_REST_TOKEN set hain
# to free Upstash Redis use hoga (data restart/redeploy pe bhi bacha rehta hai).
DATA_FILE = os.environ.get("DATA_FILE", "leaderboard.json")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
_file_lock = threading.RLock()
GROUPS_KEY = "__groups__"      # groups ki info (title, games, active)
SETTINGS_KEY = "__settings__"  # har group ki settings
META_KEYS = {GROUPS_KEY, SETTINGS_KEY}

IST = timezone(timedelta(hours=5, minutes=30))
STAT_FIELDS = ["points", "games", "wins", "right", "asked", "perfect", "fooled", "funny", "hints", "wpts", "mpts"]


def week_id():
    d = datetime.now(IST).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def month_id():
    return datetime.now(IST).strftime("%Y-%m")


def _redis(cmd):
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(cmd).encode(),
        headers={"Authorization": f"Bearer {REDIS_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["result"]


def _load_chat(chat_id):
    if REDIS_URL and REDIS_TOKEN:
        raw = _redis(["HGET", "leaderboard", str(chat_id)])
        return json.loads(raw) if raw else {}
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f).get(str(chat_id), {})
        except (FileNotFoundError, ValueError):
            return {}


def _save_chat(chat_id, data):
    if REDIS_URL and REDIS_TOKEN:
        _redis(["HSET", "leaderboard", str(chat_id), json.dumps(data)])
        return
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                everything = json.load(f)
        except (FileNotFoundError, ValueError):
            everything = {}
        everything[str(chat_id)] = data
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(everything, f, ensure_ascii=False)
        os.replace(tmp, DATA_FILE)


def _load_all():
    """Saare keys (har group ka data + groups info + settings) ek dict me."""
    if REDIS_URL and REDIS_TOKEN:
        flat = _redis(["HGETALL", "leaderboard"]) or []
        out = {}
        for i in range(0, len(flat), 2):
            try:
                out[flat[i]] = json.loads(flat[i + 1])
            except ValueError:
                pass
        return out
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return {}


def _chat_keys(allk):
    return [k for k in allk if k not in META_KEYS]


# ---- groups info ----
def _touch_group_sync(chat_id, title=None, active=None, add_game=False):
    with _file_lock:
        groups = _load_chat(GROUPS_KEY)
        e = groups.setdefault(str(chat_id), {"title": title or "Unknown", "games": 0, "active": True})
        if title:
            e["title"] = title
        if active is not None:
            e["active"] = active
        if add_game:
            e["games"] += 1
        _save_chat(GROUPS_KEY, groups)


async def touch_group(chat, active=None):
    if chat.type not in ("group", "supergroup"):
        return
    try:
        await asyncio.to_thread(_touch_group_sync, chat.id, chat.title, active)
    except Exception:
        logging.exception("group save failed")


# ---- settings ----
def _get_settings_sync(chat_id):
    saved = _load_chat(SETTINGS_KEY).get(str(chat_id), {})
    cfg = dict(DEFAULT_CFG)
    for k, v in saved.items():
        if k in cfg and v in SETTING_OPTIONS[k]:
            cfg[k] = v
    return cfg


def _set_setting_sync(chat_id, key, value):
    with _file_lock:
        allc = _load_chat(SETTINGS_KEY)
        allc.setdefault(str(chat_id), {})[key] = value
        _save_chat(SETTINGS_KEY, allc)


async def chat_lang(chat):
    if chat.type not in ("group", "supergroup"):
        return "hi"
    try:
        return (await asyncio.to_thread(_get_settings_sync, chat.id))["lang"]
    except Exception:
        return "hi"


# ---- badges ----
BADGES = [
    ("🕵️ Detective", "right", 10),     # 10 sahi guess
    ("🔍 Sherlock", "perfect", 3),     # 3 perfect rounds
    ("😂 Funny Star", "funny", 3),     # 3 baar Statement of the Round
    ("🦊 Sneaky Fox", "fooled", 10),   # 10 baar target ko chakma diya
    ("👑 Champion", "wins", 5),        # 5 game jeete
    ("🎮 Veteran", "games", 10),       # 10 games khele
]


def badges_of(e):
    return [label for label, field, need in BADGES if e.get(field, 0) >= need]


def _period_points(e, period):
    if period == "week":
        return e.get("wpts", 0) if e.get("wk") == week_id() else 0
    if period == "month":
        return e.get("mpts", 0) if e.get("mo") == month_id() else 0
    return e.get("points", 0)


# ---- record game ----
def _record_game_sync(chat_id, players, scores, title, pstats, winners):
    new_badges = {}
    with _file_lock:
        data = _load_chat(chat_id)
        wk, mo = week_id(), month_id()
        for u, name in players.items():
            e = data.setdefault(str(u), {"name": name})
            for f in STAT_FIELDS:
                e.setdefault(f, 0)
            e.setdefault("wk", "")
            e.setdefault("mo", "")
            before = set(badges_of(e))
            e["name"] = name
            pts = scores.get(u, 0)
            e["points"] += pts
            e["games"] += 1
            if u in winners:
                e["wins"] += 1
            for k, v in pstats.get(u, {}).items():
                e[k] = e.get(k, 0) + v
            if e["wk"] != wk:
                e["wk"], e["wpts"] = wk, 0
            if e["mo"] != mo:
                e["mo"], e["mpts"] = mo, 0
            e["wpts"] += pts
            e["mpts"] += pts
            nb = [b for b in badges_of(e) if b not in before]
            if nb:
                new_badges[u] = nb
        _save_chat(chat_id, data)
        _touch_group_sync(chat_id, title, add_game=True)
    return new_badges


async def record_game(chat_id, players, scores, title, pstats, winners):
    try:
        return await asyncio.to_thread(_record_game_sync, chat_id, players, scores, title, pstats, winners)
    except Exception:
        logging.exception("leaderboard save failed")
        return {}


# ---- read helpers ----
def _leaderboard_rows_sync(chat_id, period):
    data = _load_chat(chat_id)
    rows = [
        {"name": e["name"], "points": _period_points(e, period), "games": e.get("games", 0)}
        for e in data.values()
    ]
    if period != "all":
        rows = [r for r in rows if r["points"] > 0]
    return sorted(rows, key=lambda r: (-r["points"], -r["games"]))


def _user_stats_sync(uid):
    allk = _load_all()
    tot = {f: 0 for f in STAT_FIELDS}
    name, groups = None, 0
    for k in _chat_keys(allk):
        e = allk[k].get(str(uid))
        if not e:
            continue
        groups += 1
        name = e["name"]
        for f in STAT_FIELDS:
            tot[f] += e.get(f, 0)
    if not groups:
        return None
    tot["name"], tot["groups"] = name, groups
    return tot


def _top_players_sync(limit=15):
    allk = _load_all()
    total = {}
    for k in _chat_keys(allk):
        for uid, e in allk[k].items():
            t = total.setdefault(uid, {"name": e["name"], "points": 0})
            t["name"] = e["name"]
            t["points"] += e.get("points", 0)
    return sorted(total.values(), key=lambda x: -x["points"])[:limit]


def _top_groups_sync(limit=10):
    groups = _load_all().get(GROUPS_KEY, {})
    rows = [g for g in groups.values() if g.get("games", 0) > 0]
    return sorted(rows, key=lambda g: -g["games"])[:limit]


def _active_groups_sync():
    groups = _load_all().get(GROUPS_KEY, {})
    return [int(cid) for cid, g in groups.items() if g.get("active", True)]


def _admin_report_sync():
    allk = _load_all()
    groups = allk.get(GROUPS_KEY, {})
    chat_ids = set(groups) | set(_chat_keys(allk))
    unique_players = set()
    total_games = 0
    group_blocks = []
    active_count = 0
    for cid in sorted(chat_ids):
        meta = groups.get(cid, {"title": "Unknown", "games": 0, "active": True})
        players = allk.get(cid, {})
        unique_players.update(players)
        total_games += meta.get("games", 0)
        active = meta.get("active", True)
        active_count += 1 if active else 0
        status = "✅ bot is in group" if active else "🚫 bot removed"
        head = (
            f"📌 <b>{html.escape(meta.get('title', 'Unknown'))}</b>\n"
            f"🆔 <code>{cid}</code> | {status}\n"
            f"🎮 Games: {meta.get('games', 0)} | 👥 Players: {len(players)}"
        )
        rows = sorted(players.items(), key=lambda kv: -kv[1].get("points", 0))
        lines = [
            f"{html.escape(e['name'][:40])} — <code>{uid}</code> — {e.get('points', 0)} pts"
            for uid, e in rows
        ]
        if not lines:
            group_blocks.append(head)
            continue
        for i in range(0, len(lines), 15):
            part = "\n".join(lines[i:i + 15])
            group_blocks.append((head + "\n\n" if i == 0 else "") + part)
    header = (
        "👑 <b>Admin Panel</b>\n\n"
        f"🏘 Groups: {len(chat_ids)} (bot abhi active: {active_count})\n"
        f"🎮 Total games: {total_games}\n"
        f"👥 Unique players: {len(unique_players)}"
    )
    return [header] + group_blocks


# =====================================================================
#                            TEXTS (Hinglish / English)
# =====================================================================
T = {
    "hi": {
        "lobby": "🎮 <b>Guess The Statement</b> shuru!\n\nJoin karne ke liye /join dabao. Time: {join} second.\nMinimum {minp} players chahiye.\n\nHar player ek baar target banega, to sabki baari aayegi! 🔥",
        "no_open": "Abhi koi game join ke liye open nahi hai. /game se start karo.",
        "already_joined": "Tum pehle se join ho 👍",
        "joined": "✅ {name} join ho gaya! Total players: {n}",
        "running": "Is group me game pehle se chal raha hai!",
        "warn30": "⏳ Sirf 30 second bache hain! Jaldi /join karo.",
        "not_enough": "❌ Sirf {n} player join hue. Minimum {minp} chahiye. Game cancel.",
        "started": "🚀 <b>Game shuru!</b>\n\nPlayers ({total}):\n{plist}\n\nTotal <b>{total} rounds</b> honge — har player ek baar target banega.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nNeeche button dabake mere DM me aao aur target ke liye statement do.\n⏱ Tumhare paas {secs} second hain.",
        "btn_dm": "✍️ DM me statement do",
        "dm_prompt": "🎯 Round {n} ka target hai: <b>{target}</b>\n\n📝 Target ke baare me koi punchline, roast kuch bhi likho (gaali not allowed).\n\n1 message bhejo, {secs} sec ke andar.\nExample: '{example}'",
        "dm_not_giver": "🎯 Tum is round ke target ho! Time khatam ho gaya.",
        "dm_already": "Tum statement de chuke ho. Group me wapas jao ✅",
        "stmt_got": "✅ Statement mil gaya! Ab group me wapas jao.",
        "stmt_bad": "🚫 Is statement me galat shabd hain. Kuch aur likho (clean rakho).",
        "dm_back": "👍 Ab group me wapas jao, guess shuru ho raha hai!",
        "dm_remind": "⏰ Sirf 30 second bache hain! Jaldi statement bhejo.",
        "skip": "❌ Round {n}: kaafi statements nahi aaye. Ye round skip.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, ab guess karo ki kaun si statement kisne boli! 👇\n(Result round khatam hone ke baad milega 🤐)",
        "question": "❓ Statement <b>#{i}</b> kisne boli?",
        "locked": "🔒 Statement #{i}: jawab lock ho gaya. Result round ke baad milega!",
        "locked_alert": "Jawab lock ho gaya 🔒",
        "only_target": "Sirf target guess kar sakta hai! 🎯",
        "round_over": "Ye round khatam ho chuka hai.",
        "opt_gone": "Ye option ab available nahi hai.",
        "timeup": "⌛ Time khatam!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Likha tha: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "koi guess nahi",
        "res_summary": "⭐ {target} ne <b>{right}/{total}</b> sahi kiye → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Target ko chakma diya: {names} (+{p} each)",
        "react_prompt": "😂🔥 Kaunsi statement sabse mazedaar thi? Vote karo! ({secs} sec)",
        "react_own": "Apni statement pe vote nahi kar sakte 😄",
        "react_closed": "Voting band ho chuki hai.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} khatam! <b>Round {nxt}</b> {secs} second me shuru hoga...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nDobara khelne ke liye neeche button dabao ya /game likho! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Kisi ke point nahi bane 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} ko naya badge mila: {badges}",
        "btn_again": "🔁 Dobara khelo",
        "cancelled": "🛑 Game cancel ho gaya.",
        "error": "⚠️ Kuch error aaya, game band.",
        "cancel_denied": "Sirf game starter ya admin cancel kar sakta hai.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nSach sach batana! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nHimmat hai to karke dikhao! 💪",
        "td_prompt": "Truth ya Dare? Chun lo 👇",
        "wyr_q": "🤔 Aap kya choose karoge?",
        "rate": "⭐ {name} ka <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
    "en": {
        "lobby": "🎮 <b>Guess The Statement</b> is starting!\n\nSend /join to play. Time: {join} seconds.\nMinimum {minp} players needed.\n\nEvery player becomes the target once, so everyone gets a turn! 🔥",
        "no_open": "No game is open for joining right now. Start one with /game.",
        "already_joined": "You've already joined 👍",
        "joined": "✅ {name} joined! Total players: {n}",
        "running": "A game is already in progress in this group!",
        "warn30": "⏳ Only 30 seconds left! Send /join quickly.",
        "not_enough": "❌ Only {n} player(s) joined. Minimum {minp} needed. Game cancelled.",
        "started": "🚀 <b>Game on!</b>\n\nPlayers ({total}):\n{plist}\n\n<b>{total} rounds</b> in total — every player becomes the target once.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — the target is chosen! (the name is shown only in DM 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nTap the button below, open my DM and send a statement about the target.\n⏱ You have {secs} seconds.",
        "btn_dm": "✍️ Send statement in DM",
        "dm_prompt": "🎯 Round {n} target: <b>{target}</b>\n\n📝 Write a punchline or roast about the target (no abusive language allowed).\n\nSend 1 message within {secs} sec.\nExample: '{example}'",
        "dm_not_giver": "🎯 You are the target for this round! Time is up.",
        "dm_already": "You've already submitted. Head back to the group ✅",
        "stmt_got": "✅ Got it! Now head back to the group.",
        "stmt_bad": "🚫 That statement has inappropriate words. Please write something else (keep it clean).",
        "dm_back": "👍 Head back to the group, the guessing is starting!",
        "dm_remind": "⏰ Only 30 seconds left! Send your statement quickly.",
        "skip": "❌ Round {n}: not enough statements. Skipping this round.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, now guess who wrote each statement! 👇\n(The result is revealed after the round 🤐)",
        "question": "❓ Who wrote statement <b>#{i}</b>?",
        "locked": "🔒 Statement #{i}: answer locked. The result comes after the round!",
        "locked_alert": "Answer locked 🔒",
        "only_target": "Only the target can guess! 🎯",
        "round_over": "This round is over.",
        "opt_gone": "This option is no longer available.",
        "timeup": "⌛ Time's up!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Written by: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "no guess",
        "res_summary": "⭐ {target} got <b>{right}/{total}</b> right → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Fooled the target: {names} (+{p} each)",
        "react_prompt": "😂🔥 Which statement was the best? Vote! ({secs} sec)",
        "react_own": "You can't vote on your own statement 😄",
        "react_closed": "Voting is closed.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} is over! <b>Round {nxt}</b> starts in {secs} seconds...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nTap the button below or send /game to play again! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Nobody scored any points 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} earned a new badge: {badges}",
        "btn_again": "🔁 Play again",
        "cancelled": "🛑 Game cancelled.",
        "error": "⚠️ Something went wrong, the game has stopped.",
        "cancel_denied": "Only the game starter or an admin can cancel.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nBe honest! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nShow some courage! 💪",
        "td_prompt": "Truth or Dare? Pick one 👇",
        "wyr_q": "🤔 Would you rather...?",
        "rate": "⭐ {name}'s <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
}


def tr(lang, key, **kw):
    return T.get(lang, T["hi"])[key].format(**kw)


# stype -> (label, desc, example)
STYPE_INFO = {
    "hi": {
        "roast": ("Roast 🔥", "halka-fulka funny roast (gaali ya bura mat likho)", "Ye banda selfie lene me 2 ghante lagata hai"),
        "compliment": ("Compliment 💖", "uski tareef karo", "Ye banda hamesha sabki help karta hai"),
        "secret": ("Secret 🤫", "uski koi mazedaar aadat ya secret (hurt mat karo)", "Ye banda raat ko 3 baje tak jagta hai"),
    },
    "en": {
        "roast": ("Roast 🔥", "a light, funny roast (no abuse, keep it friendly)", "This guy takes 2 hours to take one selfie"),
        "compliment": ("Compliment 💖", "say something nice about them", "This person always helps everyone"),
        "secret": ("Secret 🤫", "a funny habit or secret about them (don't hurt anyone)", "This person stays awake till 3 AM every night"),
    },
}

HELP_TEXT = (
    "🎮 <b>Guess The Statement — How to Play</b>\n\n"
    "A fun group game where friends write anonymous statements about one player, "
    "and that player must guess who wrote what!\n\n"
    "<b>Steps</b>\n"
    "1️⃣ Add me to your group and send /game\n"
    "2️⃣ Everyone who wants to play sends /join before the timer ends (minimum 3 players)\n"
    "3️⃣ Each round, one player becomes the 🎯 <b>target</b>\n"
    "4️⃣ All other players tap the button, open my DM and send <b>one statement</b> "
    "about the target\n"
    "5️⃣ Back in the group, I post all statements (numbered, anonymous). "
    "The target guesses who wrote each one by tapping a name. "
    "A name that is already picked disappears from the next options\n"
    "6️⃣ Results are revealed only after the round ends. Everyone can vote 😂🔥 for the best statement\n"
    "7️⃣ Every player becomes the target once. At the end I show the full leaderboard 🏆\n\n"
    "<b>Points</b>\n"
    "• Each correct guess: +2 for the target\n"
    "• All guesses correct: +2 bonus\n"
    "• 💡 Hint (shows the first letter of the writer's name): -1 point\n"
    "• If the target guesses wrong, the writer gets +1 for fooling them 🦊\n\n"
    "<b>Commands</b>\n"
    "/game — start a new game (in a group)\n"
    "/join — join the game\n"
    "/cancel — stop the game (starter or admin)\n"
    "/settings — change group settings (admins)\n"
    "/leaderboard — group leaderboard (all time / week / month)\n"
    "/mystats — your personal stats and badges\n"
    "/topplayers — highest scorers across all groups\n"
    "/topgroup — groups with the most games played\n"
    "/truth, /dare, /td — truth or dare\n"
    "/wyr — would you rather poll\n"
    "/rate — rate yourself (or reply to someone to rate them)\n"
    "/help — show this message"
)

# ---------------- Truth / Dare / Would you rather / Rate ----------------
TRUTHS = {
    "hi": [
        "Aapki life ka sabse embarrassing moment kaun sa tha?",
        "Aapne aaj tak ka sabse bada jhooth kya bola hai?",
        "Is group me sabse funny kaun lagta hai aur kyun?",
        "Aapki sabse weird habit kya hai?",
        "Aapka sabse bada darr kya hai?",
        "Kabhi kisi se jhooth bola jiska aaj tak regret hai?",
        "Phone me aakhri baar kya search kiya tha?",
        "Aapka sabse purana secret kya hai jo kisi ko nahi pata?",
        "Kya kabhi exam me cheating ki hai? Kaise?",
        "Aapki sabse ajeeb dream kaun si thi?",
        "Aapka guilty pleasure gaana kaun sa hai?",
        "Aapne kabhi kisi ka message dekh ke jaanbujh ke ignore kiya hai? Kiska?",
        "Agar 1 din ke liye invisible ho jao to sabse pehle kya karoge?",
        "Aapka pehla crush kis class me hua tha?",
        "Aapne kabhi kisi ko galat naam se bulaya hai? Kya hua tha?",
        "Is group me aap kis par sabse zyada bharosa karte ho?",
        "Aapki life ka sabse bada regret kya hai?",
        "Kabhi darr ke kaaran school ya college bunk kiya hai?",
        "Aap kis cheez me sabse zyada paisa waste kar chuke ho?",
        "Aapke phone me sabse embarrassing app kaun si hai?",
        "Raat ko sabse late kitne baje tak jage ho aur kyun?",
        "Aapko kis celebrity pe sabse zyada crush raha hai?",
        "Aapne kabhi gift ko re-gift kiya hai?",
        "Aapki sabse buri adat kya hai jo aap chhodna chahte ho?",
        "Aapne last time kab roya tha aur kyun?",
        "Kabhi kisi ko block kiya hai? Kyun?",
        "Agar aapko ek superpower mile to kaun si chahoge aur kyun?",
        "Aap kaun sa kaam sirf dikhane ke liye karte ho?",
        "Aapka sabse bura pehla impression kisko diya tha?",
        "Is group me kisko aap sabse zyada miss karte ho?",
        "Aap kis cheez ke liye apne doston me sabse zyada jaane jaate ho?",
        "Aapne kabhi apna phone gusse me zor se pataka hai? Kya hua?",
        "Agar kal aapka naam badal sakte to kya rakhoge?",
        "Aapki life ka sabse accha din kaun sa tha?",
        "Is group ke kisko aap sabse zyada tease karna pasand karte ho?",
        "Kabhi jaan-boojh ke late pahunche ho? Kyun?",
        "Aapki sabse ajeeb khaane ki combination kaun si hai?",
        "Aap kis baat pe sabse zyada overthink karte ho?",
        "Kaun si ek cheez aap apni life se hata dena chahte ho?",
        "Aapne aaj tak ka sabse mehnga kharcha kis par kiya?",
    ],
    "en": [
        "What's the most embarrassing moment of your life?",
        "What's the biggest lie you've ever told?",
        "Who in this group is the funniest and why?",
        "What's your weirdest habit?",
        "What's your biggest fear?",
        "Have you ever lied about something you still regret?",
        "What was the last thing you searched on your phone?",
        "What's a secret nobody here knows about you?",
        "Have you ever cheated in an exam? How?",
        "What's the strangest dream you've ever had?",
        "What's your guilty pleasure song?",
        "Have you ever ignored someone's message on purpose? Whose?",
        "If you were invisible for a day, what would you do first?",
        "In which class did you have your first crush?",
        "Who do you trust the most in this group?",
        "What's the biggest regret of your life?",
        "Have you ever skipped school or college out of fear?",
        "What's the biggest waste of money you've made?",
        "What's the most embarrassing app on your phone?",
        "What's the latest you've ever stayed up and why?",
        "Which celebrity have you had the biggest crush on?",
        "Have you ever re-gifted a present?",
        "What's a bad habit you want to quit?",
        "When did you last cry and why?",
        "Have you ever blocked someone? Why?",
        "If you could have one superpower, what would it be?",
        "What do you do only to show off?",
        "What's the worst first impression you've ever made?",
        "Who in this group do you miss the most?",
        "What are you most known for among your friends?",
        "If you could change your name tomorrow, what would you pick?",
        "What was the best day of your life?",
        "Who in this group do you love teasing the most?",
        "What's the weirdest food combination you enjoy?",
    ],
}

DARES = {
    "hi": [
        "Group me apni sabse funny voice note bhejo. 🎤",
        "Agle 3 messages sirf emojis me bhejo.",
        "Kisi bhi gaane ki 2 line gaake voice note bhejo. 🎶",
        "Group ke kisi bhi ek member ki ek line me tareef karo.",
        "Apne naam ke har letter se ek compliment likho.",
        "'Kachcha papad pakka papad' 5 baar tez bolke voice note bhejo.",
        "10 minute ke liye apna profile photo kisi meme se badal do.",
        "Group me 5 minute tak sirf shayari me baat karo.",
        "Apni gallery ki koi funny photo (jo share karne layak ho) group me bhejo.",
        "Kisi ek member ko 'Aap meri life ke hero ho' bolke tag karo.",
        "Jaanwar ki awaaz nikalke voice note bhejo (kutta, billi, sher kuch bhi).",
        "Agle 10 minute tak har message ke end me '😎' lagao.",
        "Group ke kisi member ki mimicry karke voice note bhejo.",
        "Apna favourite dialogue filmy style me bolke voice note bhejo. 🎬",
        "Ek chhoti si kavita 4 line me abhi likho aur bhejo.",
        "Group me 'Main sabse bada champion hoon!' likho aur 3 emojis lagao.",
        "Kisi bhi ek member ko mazedaar sa nickname do.",
        "30 second tak bina ruke apne baare me bolo aur voice note bhejo.",
        "A se Z tak ek ek jaanwar ka naam jitna jaldi ho sake likho.",
        "Apna sabse accha joke sunao. Agar kisi ko hansi na aaye to 2nd joke bhi sunao!",
        "Aaj ka sabse funny moment likhke bhejo.",
        "Apna favourite emoji aur uska reason batao.",
        "Group ke kisi member ke liye 2 line ka funny (insult-free) roast likho. 😄",
        "Apni sabse achi smile wali selfie bhejo. 😁",
        "Apne dost ko tag karke bolo: 'Tu meri zindagi ka sabse bada support hai!'",
        "Mirror ke saamne funny face banao aur uska photo bhejo.",
        "Agle 3 minute tak har sentence ke baad 'Boss!' bolo.",
        "Group me ek riddle (paheli) poochho jiska jawab koi guess kare.",
        "Group me 'Good morning' ko filmy style me likho.",
        "Aaj raat ka plan 3 emojis me batao.",
        "Group ke kisi member ko 'Player of the Day' award do aur reason batao. 🏆",
        "Voice note me 'Main hoon don!' filmy style me bolo. 😎",
        "Apne naam ka ek funny rap 2 line me banake bhejo. 🎤",
    ],
    "en": [
        "Send your funniest voice note to the group. 🎤",
        "Send your next 3 messages using only emojis.",
        "Sing two lines of any song and send it as a voice note. 🎶",
        "Compliment any member of this group in one line.",
        "Write a compliment for every letter of your name.",
        "Say a tongue twister 5 times fast and send a voice note.",
        "Change your profile picture to a meme for 10 minutes.",
        "Talk only in rhymes for the next 5 minutes.",
        "Send a funny photo from your gallery (something shareable!).",
        "Tag someone and say 'You're the hero of my life'.",
        "Make an animal sound and send it as a voice note.",
        "End every message with '😎' for the next 10 minutes.",
        "Imitate a group member in a voice note.",
        "Say your favourite movie dialogue in a voice note. 🎬",
        "Write a 4-line poem right now and send it.",
        "Write 'I am the champion!' and add 3 emojis.",
        "Give a funny nickname to any member.",
        "Talk about yourself for 30 seconds without stopping (voice note).",
        "Name one animal for every letter A to Z as fast as you can.",
        "Tell your best joke. If nobody laughs, tell a second one!",
        "Share the funniest moment from your day.",
        "Tell us your favourite emoji and why.",
        "Write a funny (insult-free) 2-line roast for a group member. 😄",
        "Send a selfie with your best smile. 😁",
        "Tag a friend and say: 'You are my biggest support!'",
        "Make a funny face in the mirror and send a photo.",
        "Say 'Boss!' after every sentence for the next 3 minutes.",
        "Ask the group a riddle that someone has to solve.",
        "Write 'Good morning' in the most dramatic way you can.",
        "Describe your plan for tonight using only 3 emojis.",
        "Give a group member the 'Player of the Day' award and explain why. 🏆",
        "Say 'I am the boss!' like a movie hero in a voice note. 😎",
        "Make up a funny 2-line rap about your name. 🎤",
    ],
}

WYR = {
    "hi": [
        ("Hamesha sach bolna", "Hamesha jhooth bolna"),
        ("1 crore abhi lena", "Har mahine 1 lakh poori zindagi"),
        ("Past me jana", "Future me jana"),
        ("Hamesha garmi me rehna", "Hamesha sardi me rehna"),
        ("Phone ke bina 1 mahina", "Dost ke bina 1 mahina"),
        ("Udna seekh lena", "Invisible ho jana"),
        ("Roz biryani khana", "Roz pizza khana"),
        ("Sabke mann ki baat sun pana", "Future dekh pana"),
        ("Kabhi sona na pade", "Kabhi khana na khana pade"),
        ("Famous hona par privacy nahi", "Gumnaam rehna par chain se jeena"),
        ("Sirf 1 dost jo hamesha saath de", "100 dost jo kabhi kabhi saath de"),
        ("Hamesha late pahunchna", "Hamesha 2 ghante pehle pahunchna"),
        ("Bina internet ke 1 saal", "Bina TV aur movies ke 1 saal"),
        ("Animals se baat kar pana", "Kisi bhi language me baat kar pana"),
        ("Roz 10 km chalna", "Roz 2 ghante padhna"),
        ("Har exam me full marks", "Har game me jeet"),
        ("Gaana gaate hue chalna", "Naachte hue chalna"),
        ("Bahut ameer par akela", "Normal par khush aur sabke saath"),
        ("Chai chhodna", "Coffee chhodna"),
        ("Sirf meetha khana", "Sirf teekha khana"),
        ("Har jagah free travel", "Har jagah free khana"),
        ("Aapka phone ek din ke liye sabke paas", "Aapki gallery sabko dikhe"),
        ("Hamesha rhymes me bolna", "Hamesha whisper me bolna"),
        ("Superhero banna", "Bahut bada director banna"),
        ("Subah jaldi uthna", "Raat bhar jagna"),
    ],
    "en": [
        ("Always tell the truth", "Always lie"),
        ("Get 1 crore now", "Get 1 lakh every month for life"),
        ("Visit the past", "Visit the future"),
        ("Live in summer forever", "Live in winter forever"),
        ("No phone for a month", "No friends for a month"),
        ("Learn to fly", "Become invisible"),
        ("Eat biryani every day", "Eat pizza every day"),
        ("Read minds", "See the future"),
        ("Never need to sleep", "Never need to eat"),
        ("Be famous with no privacy", "Be unknown but live peacefully"),
        ("Have 1 loyal friend", "Have 100 casual friends"),
        ("Always be late", "Always be 2 hours early"),
        ("No internet for a year", "No TV and movies for a year"),
        ("Talk to animals", "Speak every language"),
        ("Walk 10 km every day", "Study 2 hours every day"),
        ("Get full marks in every exam", "Win every game you play"),
        ("Sing while walking", "Dance while walking"),
        ("Be super rich but alone", "Be normal but happy with everyone"),
        ("Give up tea", "Give up coffee"),
        ("Eat only sweet food", "Eat only spicy food"),
        ("Free travel everywhere", "Free food everywhere"),
        ("Everyone sees your phone for a day", "Everyone sees your gallery"),
        ("Speak only in rhymes", "Speak only in whispers"),
        ("Be a superhero", "Be a famous movie director"),
        ("Wake up very early every day", "Stay up all night every day"),
    ],
}

RATE_THINGS = {
    "hi": ["Swag", "Dimaag", "Attitude", "Dosti", "Style", "Humor", "Gaming skills", "Khaane ka shauk", "Neend", "Selfie game", "Overthinking"],
    "en": ["Swag", "Brain power", "Attitude", "Friendship", "Style", "Humor", "Gaming skills", "Love for food", "Sleeping skills", "Selfie game", "Overthinking"],
}
RATE_COMMENTS = {
    "hi": [
        ["Thoda aur mehnat chahiye! 😅", "Abhi to shuruaat hai bhai 😄", "Koi baat nahi, agli baar better! 💪"],
        ["Theek-thaak hai, par improve ho sakta hai 🙂", "Average, par potential hai!", "Chalta hai boss 😎"],
        ["Mast hai yaar! 🔥", "Kaafi badhiya! 👏", "Bahut accha, aise hi chalte raho!"],
        ["Legend level! 👑", "Kya baat hai, ekdum top! 🏆", "Full paisa vasool! 🤩"],
    ],
    "en": [
        ["Needs a little more work! 😅", "It's just the beginning 😄", "No worries, better luck next time! 💪"],
        ["Decent, but there's room to improve 🙂", "Average, but with potential!", "Not bad, boss 😎"],
        ["Pretty awesome! 🔥", "Really good! 👏", "Great, keep it up!"],
        ["Legend level! 👑", "Absolutely top-tier! 🏆", "Simply perfect! 🤩"],
    ],
}
_bags = {}


def _pick(pool, key):
    if not _bags.get(key):
        _bags[key] = random.sample(pool, len(pool))
    return _bags[key].pop()


# ---------------- bad word filter ----------------
BAD_EXACT = {"mc", "bc", "bsdk", "mkc", "chut", "lund", "lauda", "randi", "raand", "gand", "gaand", "harami", "haramkhor"}
BAD_STEMS = (
    "fuck", "bitch", "shit", "bastard", "asshole", "slut", "whore", "madarchod", "madharchod",
    "behenchod", "bhenchod", "bhosd", "bhosad", "chutiy", "gandu", "gaandu", "motherchod", "randwa", "nigga", "nigger",
)
_LEET = str.maketrans({"@": "a", "$": "s", "0": "o", "1": "i", "3": "e", "4": "a", "5": "s"})


def has_bad_word(text):
    for tok in re.findall(r"[a-z0-9@$]+", text.lower()):
        t = tok.translate(_LEET)
        if t in BAD_EXACT or tok in BAD_EXACT or t.startswith(BAD_STEMS):
            return True
    return False


# =====================================================================
#                              HELPERS
# =====================================================================
_last_cmd = {}


def on_cooldown(uid, key, secs):
    """True agar user ne abhi abhi ye command chalayi thi (spam rokne ke liye)."""
    if uid == ADMIN_ID:
        return False
    now = time.monotonic()
    if len(_last_cmd) > 5000:
        _last_cmd.clear()
    k = (uid, key)
    if now - _last_cmd.get(k, 0) < secs:
        return True
    _last_cmd[k] = now
    return False


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def name_of(user):
    return user.full_name or user.first_name or "Player"


async def say(bot, chat_id, text, **kw):
    return await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kw)


async def send_blocks(bot, chat_id, blocks):
    """Lambe message ko 4096 limit se bachane ke liye chunks me bhejta hai."""
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) + 2 > 3800:
            await say(bot, chat_id, chunk)
            chunk = b
        else:
            chunk = f"{chunk}\n\n{b}" if chunk else b
    if chunk:
        await say(bot, chat_id, chunk)


def bump(g, uid, field, n=1):
    d = g["pstats"].setdefault(uid, {})
    d[field] = d.get(field, 0) + n


def gm(n):
    return f"{n} game" + ("" if n == 1 else "s")


def medal(i):
    return ["🥇", "🥈", "🥉"][i] if i < 3 else f"{i + 1}."


# =====================================================================
#                           GENERAL COMMANDS
# =====================================================================
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user = update.effective_user
    payload = context.args[0] if context.args else ""

    # Normal /start -> welcome message
    if not payload.startswith("g"):
        name = html.escape(user.first_name or "friend")
        uname = f" (@{html.escape(user.username)})" if user.username else ""
        text = (
            f"👋 <b>Welcome, {name}</b>{uname}!\n\n"
            f"I'm <b>Guess The Statement</b> 🎯 — a fun group game where friends write "
            f"anonymous statements about one player, and that player has to guess who "
            f"wrote what.\n\n"
            f"Add me to your group, send /game and let the fun begin!\n"
            f"Want the rules? Send /help 📖"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(
                "➕ Add me to your group & start the fun!",
                url=f"https://t.me/{context.bot.username}?startgroup=true",
            )]]
        )
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # Deep link from group -> statement dena
    try:
        chat_id = int(payload[1:])
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g["phase"] != "statements" or user.id not in g["givers"]:
        await update.message.reply_text(tr(L, "dm_not_giver"))
        return
    if user.id in g["statements"]:
        await update.message.reply_text(tr(L, "dm_already"))
        return
    dm_map[user.id] = chat_id
    label, desc, example = STYPE_INFO[L][g["stype"]]
    await update.message.reply_text(
        tr(L, "dm_prompt", n=g["round"], target=html.escape(g["players"][g["target"]]),
           stype=label, desc=desc, secs=g["cfg"]["stime"], example=example),
        parse_mode=ParseMode.HTML,
    )


async def dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = dm_map.get(user.id)
    g = games.get(chat_id) if chat_id else None
    if not g:
        await update.message.reply_text(
            "No game is waiting for your statement right now. Send /help to see how to play. 🎮"
        )
        return
    if g["phase"] != "statements" or user.id not in g["givers"] or user.id in g["statements"]:
        return
    L = g["lang"]
    text = update.message.text.strip()[:300]
    if g["cfg"]["filter"] and has_bad_word(text):
        await update.message.reply_text(tr(L, "stmt_bad"))
        return
    g["statements"][user.id] = text
    await update.message.reply_text(tr(L, "stmt_got"))
    if len(g["statements"]) == len(g["givers"]):
        g["all_in"].set()


# =====================================================================
#                        LEADERBOARD & STATS COMMANDS
# =====================================================================
PERIOD_TITLES = {"all": "All Time", "week": "This Week", "month": "This Month"}


def lb_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🏆 All time", callback_data="lb:all"),
        InlineKeyboardButton("📅 This week", callback_data="lb:week"),
        InlineKeyboardButton("🗓 This month", callback_data="lb:month"),
    ]])


def lb_text(rows, period):
    title = f"🏆 <b>Group Leaderboard ({PERIOD_TITLES[period]})</b>\n\n"
    if not rows:
        return title + "No points scored in this period yet."
    lines = [
        f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts ({gm(r['games'])})"
        for i, r in enumerate(rows[:25])
    ]
    extra = f"\n\n...and {len(rows) - 25} more players" if len(rows) > 25 else ""
    return title + "\n".join(lines) + extra


async def leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("You can only view the leaderboard in a group. Type /leaderboard in the group 🏆")
        return
    if on_cooldown(update.effective_user.id, "lb", 5):
        return
    await touch_group(chat)
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, "all")
    except Exception:
        logging.exception("leaderboard load failed")
        await update.message.reply_text("⚠️ Couldn't load the leaderboard right now, please try again after a little while")
        return
    if not rows:
        await update.message.reply_text("No games have been completed in this group yet. Start with /game! 🎮")
        return
    await update.message.reply_text(lb_text(rows, "all"), parse_mode=ParseMode.HTML, reply_markup=lb_markup())


async def lb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    period = q.data.split(":")[1]
    if period not in PERIOD_TITLES:
        return
    chat = update.effective_chat
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, period)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_text(lb_text(rows, period), parse_mode=ParseMode.HTML, reply_markup=lb_markup())
    except Exception:
        pass  # same content -> telegram 'message is not modified'


async def mystats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "stats", 5):
        return
    try:
        st = await asyncio.to_thread(_user_stats_sync, user.id)
    except Exception:
        logging.exception("mystats failed")
        await update.message.reply_text("⚠️ Couldn't load your stats right now, please try again later.")
        return
    if not st:
        await update.message.reply_text("You haven't played any completed game yet. Join one with /game! 🎮")
        return
    games_n = max(st["games"], 1)
    win_pct = st["wins"] * 100 / games_n
    acc = st["right"] * 100 / st["asked"] if st["asked"] else 0
    badges = badges_of(st)
    badge_txt = ", ".join(badges) if badges else "None yet — keep playing! 💪"
    await update.message.reply_text(
        f"📊 <b>Stats for {html.escape(name_of(user))}</b>\n\n"
        f"⭐ Total points: <b>{st['points']}</b>\n"
        f"🎮 Games played: <b>{st['games']}</b>\n"
        f"👑 Wins: <b>{st['wins']}</b> ({win_pct:.0f}% win rate)\n"
        f"🎯 Correct guesses: <b>{st['right']}/{st['asked']}</b> ({acc:.0f}% accuracy)\n"
        f"🔍 Perfect rounds: <b>{st['perfect']}</b>\n"
        f"🦊 Times you fooled the target: <b>{st['fooled']}</b>\n"
        f"😂 Statement of the Round awards: <b>{st['funny']}</b>\n"
        f"🏘 Groups played in: <b>{st['groups']}</b>\n\n"
        f"🏅 Badges: {badge_txt}",
        parse_mode=ParseMode.HTML,
    )


async def topplayers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_players_sync, 15)
    except Exception:
        logging.exception("topplayers failed")
        await update.message.reply_text("⚠️ Couldn't load top players right now, please try again later.")
        return
    rows = [r for r in rows if r["points"] > 0]
    if not rows:
        await update.message.reply_text("No points have been scored yet. Play a game with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🌟 <b>Top Players (All Groups)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


async def topgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_groups_sync, 10)
    except Exception:
        logging.exception("topgroup failed")
        await update.message.reply_text("⚠️ Couldn't load top groups right now, please try again later.")
        return
    if not rows:
        await update.message.reply_text("No games have been completed yet. Start with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['title'])}</b> — {gm(r['games'])}" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🏘 <b>Top Groups (Most Games Played)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


# =====================================================================
#                          ADMIN-ONLY COMMANDS
# =====================================================================
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return  # baaki logon ko kuch nahi dikhega
    if update.effective_chat.type != "private":
        await update.message.reply_text("Use /admin in my DM (private chat).")
        return
    try:
        blocks = await asyncio.to_thread(_admin_report_sync)
    except Exception:
        logging.exception("admin report failed")
        await update.message.reply_text("⚠️ Couldn't build the report. Check the logs.")
        return
    await send_blocks(context.bot, update.effective_chat.id, blocks)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or update.effective_chat.type != "private":
        return
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Usage: /broadcast your message here\n(sends to all groups where the bot is active)")
        return
    msg = "📢 " + parts[1].strip()
    try:
        ids = await asyncio.to_thread(_active_groups_sync)
    except Exception:
        logging.exception("broadcast load failed")
        await update.message.reply_text("⚠️ Couldn't load the group list.")
        return
    sent = failed = 0
    for cid in ids:
        try:
            await context.bot.send_message(cid, msg)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.2)
    await update.message.reply_text(f"✅ Broadcast done. Sent: {sent}, failed: {failed}, total groups: {len(ids)}")


async def my_chat_member_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.my_chat_member
    if m.chat.type not in ("group", "supergroup"):
        return
    active = m.new_chat_member.status in ("member", "administrator")
    await touch_group(m.chat, active=active)


# =====================================================================
#                              SETTINGS
# =====================================================================
def setting_label(key, v):
    if key == "join":
        return f"⏱ Join time: {v}s"
    if key == "stime":
        return f"✍️ Statement time: {v}s"
    if key == "minp":
        return f"👥 Min players: {v}"
    if key == "lang":
        return f"🌐 Language: {'Hinglish' if v == 'hi' else 'English'}"
    if key == "filter":
        return f"🧼 Bad-word filter: {'ON' if v else 'OFF'}"
    return f"📝 Statement type: {'Mix (random)' if v == 'mix' else v.capitalize()}"


def settings_markup(cfg):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(setting_label(k, cfg[k]), callback_data=f"set:{k}")] for k in DEFAULT_CFG]
    )


async def is_group_admin(bot, chat_id, uid):
    if uid == ADMIN_ID:
        return True
    try:
        m = await bot.get_chat_member(chat_id, uid)
        return m.status in ("administrator", "creator")
    except Exception:
        return False


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("Settings can only be changed inside a group. Use /settings there (group admins only).")
        return
    if not await is_group_admin(context.bot, chat.id, update.effective_user.id):
        await update.message.reply_text("Only group admins can change the settings.")
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    await update.message.reply_text(
        "⚙️ <b>Group Settings</b>\nTap a button to change it. Changes apply from the next game.",
        parse_mode=ParseMode.HTML,
        reply_markup=settings_markup(cfg),
    )


async def set_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    key = q.data.split(":")[1]
    if key not in DEFAULT_CFG:
        return
    if not await is_group_admin(context.bot, chat.id, q.from_user.id):
        await q.answer("Only group admins can change settings.", show_alert=True)
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    opts = SETTING_OPTIONS[key]
    nxt = opts[(opts.index(cfg[key]) + 1) % len(opts)]
    await asyncio.to_thread(_set_setting_sync, chat.id, key, nxt)
    cfg[key] = nxt
    await q.answer("Saved ✅")
    try:
        await q.edit_message_reply_markup(reply_markup=settings_markup(cfg))
    except Exception:
        pass


# =====================================================================
#                       FUN COMMANDS (truth/dare/wyr/rate)
# =====================================================================
async def truth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L)))),
        parse_mode=ParseMode.HTML,
    )


async def dare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L)))),
        parse_mode=ParseMode.HTML,
    )


async def td_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🤔 Truth", callback_data="td:truth"),
        InlineKeyboardButton("🔥 Dare", callback_data="td:dare"),
    ]])
    await update.message.reply_text(tr(L, "td_prompt"), reply_markup=kb)


async def td_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    kind = q.data.split(":")[1]
    if on_cooldown(user.id, "tdbtn", 2):
        await q.answer()
        return
    chat = update.effective_chat
    L = await chat_lang(chat)
    await q.answer()
    if kind == "truth":
        text = tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L))))
    else:
        text = tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L))))
    await say(context.bot, chat.id, text)


async def wyr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    a, b = _pick(WYR[L], ("w", L))
    await update.message.reply_poll(question=tr(L, "wyr_q"), options=[a, b], is_anonymous=False)


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    msg = update.message
    target = update.effective_user
    if msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        target = msg.reply_to_message.from_user
    score = random.randint(1, 10)
    band = 0 if score <= 3 else 1 if score <= 6 else 2 if score <= 8 else 3
    await msg.reply_text(
        tr(L, "rate", name=mention(target.id, name_of(target)), thing=random.choice(RATE_THINGS[L]),
           score=score, comment=random.choice(RATE_COMMENTS[L][band])),
        parse_mode=ParseMode.HTML,
    )


# =====================================================================
#                              GAME COMMANDS
# =====================================================================
async def start_lobby(app, chat_id, title, starter_id):
    g = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "bot_username": app.bot.username,
        "title": title,
        "cfg": dict(DEFAULT_CFG),
        "lang": DEFAULT_CFG["lang"],
        "pstats": {},
    }
    games[chat_id] = g  # pehle register, taaki double /game na ho
    try:
        cfg = await asyncio.to_thread(_get_settings_sync, chat_id)
    except Exception:
        logging.exception("settings load failed")
        cfg = dict(DEFAULT_CFG)
    g["cfg"], g["lang"] = cfg, cfg["lang"]
    await say(app.bot, chat_id, tr(g["lang"], "lobby", join=cfg["join"], minp=cfg["minp"]))
    g["task"] = asyncio.create_task(run_game(app, chat_id))


async def game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /game")
        return
    g = games.get(chat.id)
    if g:
        if not on_cooldown(update.effective_user.id, "game", 10):
            await update.message.reply_text(tr(g["lang"], "running"))
        return
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, update.effective_user.id)


async def again_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    if chat.id in games:
        await q.answer("A game is already running!", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, q.from_user.id)


async def join_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if on_cooldown(user.id, "join", 2):
        return
    g = games.get(chat.id)
    L = g["lang"] if g else await chat_lang(chat)
    if not g or g["phase"] != "join":
        await update.message.reply_text(tr(L, "no_open"))
        return
    if user.id in g["players"]:
        await update.message.reply_text(tr(L, "already_joined"))
        return
    g["players"][user.id] = name_of(user)
    await update.message.reply_text(tr(L, "joined", name=name_of(user), n=len(g["players"])))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    g = games.get(chat.id)
    if not g:
        return
    uid = update.effective_user.id
    if uid != g["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text(tr(g["lang"], "cancel_denied"))
        return
    g["task"].cancel()


# =====================================================================
#                               GAME FLOW
# =====================================================================
async def run_game(app, chat_id):
    bot = app.bot
    g = games[chat_id]
    L, cfg = g["lang"], g["cfg"]
    try:
        # 1) JOIN PHASE
        join = cfg["join"]
        if join > 30:
            await asyncio.sleep(join - 30)
            await say(bot, chat_id, tr(L, "warn30"))
            await asyncio.sleep(30)
        else:
            await asyncio.sleep(join)

        players = g["players"]
        if len(players) < cfg["minp"]:
            await say(bot, chat_id, tr(L, "not_enough", n=len(players), minp=cfg["minp"]))
            return

        g["scores"] = {u: 0 for u in players}
        g["pstats"] = {u: {} for u in players}
        order = list(players)
        random.shuffle(order)
        total = len(order)
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(bot, chat_id, tr(L, "started", total=total, plist=plist))
        await asyncio.sleep(3)

        # 2) ROUNDS (har player ek baar target)
        for n, target in enumerate(order, start=1):
            played = await play_round(bot, chat_id, g, n, total, target)
            gap = NEXT_ROUND_DELAY
            if played:
                await open_reactions(bot, chat_id, g, n)
            g["phase"] = "between"
            if n < total:
                await say(bot, chat_id, tr(L, "next_round", n=n, nxt=n + 1, secs=NEXT_ROUND_DELAY))
            if played:
                await asyncio.sleep(REACTION_WINDOW)
                await close_reactions(bot, chat_id, g)
                gap = max(NEXT_ROUND_DELAY - REACTION_WINDOW, 0)
            if n < total:
                await asyncio.sleep(gap)

        # 3) FINAL
        await send_final(bot, chat_id, g)

    except asyncio.CancelledError:
        await say(bot, chat_id, tr(L, "cancelled"))
    except Exception:
        logging.exception("game error")
        await say(bot, chat_id, tr(L, "error"))
    finally:
        for u in g.get("players", {}):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def play_round(bot, chat_id, g, n, total, target):
    L, cfg, players = g["lang"], g["cfg"], g["players"]
    givers = [u for u in players if u != target]
    stype = cfg["stype"]
    if stype == "mix":
        stype = random.choice(["roast", "compliment", "secret"])
    secs = cfg["stime"]
    g.update(
        phase="statements", round=n, target=target, givers=givers, statements={}, stype=stype,
        all_in=asyncio.Event(), done=asyncio.Event(), react=None,
    )
    for u in players:
        dm_map.pop(u, None)

    # ---- statements collect ----
    tags = " ".join(mention(u, players[u]) for u in givers)
    link = f"https://t.me/{g['bot_username']}?start=g{chat_id}"
    await say(
        bot, chat_id,
        tr(L, "round_ann", n=n, total=total, stype=STYPE_INFO[L][stype][0], tags=tags, secs=secs),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_dm"), url=link)]]),
    )

    first = max(secs - 30, secs / 2)
    try:
        await asyncio.wait_for(g["all_in"].wait(), timeout=first)
    except asyncio.TimeoutError:
        for u in givers:  # reminder sirf unko jinhone abhi tak statement nahi di
            if u not in g["statements"]:
                try:
                    await bot.send_message(u, tr(L, "dm_remind"))
                except Exception:
                    pass
        try:
            await asyncio.wait_for(g["all_in"].wait(), timeout=secs - first)
        except asyncio.TimeoutError:
            pass

    statements = g["statements"]
    for u in givers:
        if u in statements:
            try:
                await bot.send_message(u, tr(L, "dm_back"))
            except Exception:
                pass

    if len(statements) < 2:
        g["phase"] = "reveal"
        await say(bot, chat_id, tr(L, "skip", n=n))
        return False

    # ---- guess phase ----
    items = list(statements.items())
    random.shuffle(items)
    g.update(phase="guess", items=items, idx=0, guesses=[], used=set(), options=[u for u, _ in items])
    blocks = [tr(L, "stmts_header", n=n)]
    blocks.append("\n".join(f"<b>{i + 1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items)))
    blocks.append(tr(L, "guess_prompt", target=mention(target, players[target])))
    await send_blocks(bot, chat_id, blocks)
    await ask_question(bot, chat_id, g)

    try:
        await asyncio.wait_for(g["done"].wait(), timeout=GUESS_TIME_PER_STATEMENT * len(items) + 30)
    except asyncio.TimeoutError:
        await say(bot, chat_id, tr(L, "timeup"))

    g["phase"] = "reveal"

    # ---- round result + scoring ----
    right, fooled = 0, []
    blocks = [tr(L, "res_header", n=n, total=total, target=html.escape(players[target]))]
    for i, (author, text) in enumerate(items):
        guess = g["guesses"][i] if i < len(g["guesses"]) else None
        if guess is None:
            mark, gtxt = "⏭", tr(L, "no_guess")
        elif guess == author:
            mark, gtxt = "✅", f"<b>{html.escape(players[guess])}</b>"
            right += 1
        else:
            mark, gtxt = "❌", f"<b>{html.escape(players[guess])}</b>"
            fooled.append(author)
        blocks.append(tr(L, "res_item", mark=mark, i=i + 1, text=html.escape(text),
                         author=html.escape(players[author]), guess=gtxt))

    asked = len(g["guesses"])
    bonus = POINTS_PERFECT_BONUS if right == len(items) and len(items) >= 2 else 0
    pts = max(0, right * POINTS_PER_RIGHT + bonus)
    g["scores"][target] += pts
    bump(g, target, "right", right)
    bump(g, target, "asked", asked)
    if bonus:
        bump(g, target, "perfect")
    for a in fooled:
        g["scores"][a] += POINTS_FOOLED
        bump(g, a, "fooled")

    summary = [tr(L, "res_summary", target=html.escape(players[target]), right=right, total=len(items), pts=pts)]
    if bonus:
        summary.append(tr(L, "bonus_line", b=bonus))
    if fooled:
        names = ", ".join(html.escape(players[a]) for a in fooled)
        summary.append(tr(L, "fooled_line", names=names, p=POINTS_FOOLED))
    blocks.append("\n".join(summary))
    await send_blocks(bot, chat_id, blocks)
    return True


# ---------------- guess buttons ----------------
async def ask_question(bot, chat_id, g):
    L = g["lang"]
    i = g["idx"]
    avail = [u for u in g["options"] if u not in g["used"]]
    random.shuffle(avail)  # buttons ka order random, taaki statement order se answer leak na ho
    rows = [
        [InlineKeyboardButton(g["players"][u], callback_data=f"gs:{chat_id}:{g['round']}:{i}:{u}")]
        for u in avail
    ]
    await say(bot, chat_id, tr(L, "question", i=i + 1), reply_markup=InlineKeyboardMarkup(rows))


async def guess_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, uid = q.data.split(":")
        chat_id, rnd, i, uid = int(chat_id), int(rnd), int(i), int(uid)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g.get("phase") != "guess" or g.get("round") != rnd:
        await q.answer(tr(L, "round_over"), show_alert=True)
        return
    if q.from_user.id != g["target"]:
        await q.answer(tr(L, "only_target"), show_alert=True)
        return
    if i != g["idx"] or uid in g["used"]:
        await q.answer(tr(L, "opt_gone"))
        return

    # guess save karo (sahi/galat abhi nahi batana)
    g["guesses"].append(uid)
    g["used"].add(uid)
    await q.answer(tr(L, "locked_alert"))
    await q.edit_message_text(tr(L, "locked", i=i + 1))

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id, g)


# ---------------- reactions (😂 / 🔥) ----------------
def react_markup(chat_id, g):
    r = g["react"]
    rows = []
    for i, v in enumerate(r["votes"]):
        rows.append([
            InlineKeyboardButton(f"😂 #{i + 1} · {len(v['l'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:l"),
            InlineKeyboardButton(f"🔥 #{i + 1} · {len(v['f'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:f"),
        ])
    return InlineKeyboardMarkup(rows)


async def open_reactions(bot, chat_id, g, n):
    g["react"] = {"round": n, "open": True, "votes": [{"l": set(), "f": set()} for _ in g["items"]]}
    msg = await say(bot, chat_id, tr(g["lang"], "react_prompt", secs=REACTION_WINDOW),
                    reply_markup=react_markup(chat_id, g))
    g["react"]["msg"] = msg.message_id


async def close_reactions(bot, chat_id, g):
    r = g.get("react")
    if not r:
        return
    r["open"] = False
    try:
        await bot.edit_message_reply_markup(chat_id, r["msg"], reply_markup=None)
    except Exception:
        pass
    totals = [len(v["l"]) + len(v["f"]) for v in r["votes"]]
    best = max(totals) if totals else 0
    if best > 0:
        i = totals.index(best)
        author, text = g["items"][i]
        bump(g, author, "funny")
        await say(bot, chat_id, tr(g["lang"], "award", text=html.escape(text),
                                   author=html.escape(g["players"][author]), votes=best))


async def react_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, kind = q.data.split(":")
        chat_id, rnd, i = int(chat_id), int(rnd), int(i)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    r = g.get("react") if g else None
    if not r or not r["open"] or r["round"] != rnd:
        await q.answer(tr(L, "react_closed"), show_alert=True)
        return
    uid = q.from_user.id
    if g["items"][i][0] == uid:
        await q.answer(tr(L, "react_own"), show_alert=True)
        return
    v = r["votes"][i]
    mine, other = (v["l"], v["f"]) if kind == "l" else (v["f"], v["l"])
    if uid in mine:
        mine.discard(uid)      # dobara dabane par vote hat jata hai
    else:
        other.discard(uid)
        mine.add(uid)
    await q.answer("👍")
    try:
        await q.edit_message_reply_markup(reply_markup=react_markup(chat_id, g))
    except Exception:
        pass


# ---------------- final ----------------
async def send_final(bot, chat_id, g):
    L, players = g["lang"], g["players"]
    ranking = sorted(g["scores"].items(), key=lambda x: -x[1])
    top = ranking[0][1]
    winners = {u for u, p in ranking if p == top and top > 0}
    new_badges = await record_game(chat_id, players, g["scores"], g.get("title"), g["pstats"], winners)

    lines = [tr(L, "points_line", icon=medal(i), name=mention(u, players[u]), p=p) for i, (u, p) in enumerate(ranking)]
    if top == 0:
        winner = tr(L, "no_points")
    else:
        names = ", ".join(html.escape(players[u]) for u in winners)
        winner = tr(L, "winner", names=names, top=top)
    badges = ""
    if new_badges:
        badges = "\n\n" + "\n".join(
            tr(L, "badge_line", name=mention(u, players[u]), badges=", ".join(b)) for u, b in new_badges.items()
        )
    await say(
        bot, chat_id,
        tr(L, "final", lines="\n".join(lines), winner=winner, badges=badges),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_again"), callback_data="again")]]),
    )


# =====================================================================
#                      NUMBER GUESSING GAME
# =====================================================================
async def guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /guessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=3, max_players=20)


async def p2guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /2pguessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=2, max_players=2)


async def start_number_game(app, chat_id, title, starter_id, min_players, max_players):
    ng = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "title": title,
        "min_players": min_players,
        "max_players": max_players,
        "scores": {},
        "is_2p": max_players == 2,
    }
    number_games[chat_id] = ng
    
    mode = "2-Player" if max_players == 2 else "Multi-Player"
    wait_time = "as soon as 2 players join" if max_players == 2 else "90 seconds"
    await say(
        app.bot, chat_id,
        f"🎮 <b>Number Guessing Game ({mode})</b> starting!\n\n"
        f"Type /joinnumber to join.\n"
        f"⏱ Time: {wait_time}\n"
        f"👥 Players: {min_players}-{max_players}\n\n"
        f"🎯 <b>Rules:</b>\n"
        f"• Bot will think of a number between 1-100\n"
        f"• 4 numbers to guess in total\n"
        f"• Each player gets 3 chances (3 rounds)\n"
        f"• Correct guess = +1 point!"
    )
    
    ng["task"] = asyncio.create_task(run_number_game(app, chat_id))


async def joinnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    
    if on_cooldown(user.id, "joinnumber", 2):
        return
    
    ng = number_games.get(chat.id)
    if not ng or ng["phase"] != "join":
        await update.message.reply_text("No number game is open for joining right now.")
        return
    
    if user.id in ng["players"]:
        await update.message.reply_text("You've already joined 👍")
        return
    
    if len(ng["players"]) >= ng["max_players"]:
        await update.message.reply_text(f"❌ Game is full! Maximum {ng['max_players']} players allowed.")
        return
    
    ng["players"][user.id] = name_of(user)
    await update.message.reply_text(
        f"✅ {name_of(user)} joined! Total players: {len(ng['players'])}/{ng['max_players']}"
    )
    
    # 2P mode: jaise hi 2 players join karein, turant start karo
    if ng["is_2p"] and len(ng["players"]) == 2:
        ng["start_now"] = asyncio.Event()
        ng["start_now"].set()


async def cancelnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    ng = number_games.get(chat.id)
    if not ng:
        return
    
    uid = update.effective_user.id
    if uid != ng["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text("Only the game starter or an admin can cancel.")
        return
    
    ng["task"].cancel()


async def run_number_game(app, chat_id):
    bot = app.bot
    ng = number_games[chat_id]
    
    try:
        # Join phase - 2P mode me instant start, baaki me 90 seconds
        if ng["is_2p"]:
            ng["start_now"] = asyncio.Event()
            # Wait until 2 players join
            await ng["start_now"].wait()
        else:
            await asyncio.sleep(90)
        
        players = ng["players"]
        if len(players) < ng["min_players"]:
            await say(bot, chat_id, f"❌ Only {len(players)} player(s) joined. Minimum {ng['min_players']} required. Game cancelled.")
            return
        
        ng["scores"] = {u: 0 for u in players}
        ng["phase"] = "playing"
        
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(
            bot, chat_id,
            f"🚀 <b>Game Start!</b>\n\n"
            f"Players ({len(players)}):\n{plist}\n\n"
            f"You need to guess 4 numbers. Each player gets 3 rounds. Let's begin! 🎯"
        )
        await asyncio.sleep(3)
        
        # 4 numbers guess karne hain
        for num_round in range(1, 5):
            await play_number_round(bot, chat_id, ng, num_round)
            if num_round < 4:
                await asyncio.sleep(5)
        
        # Final result
        await send_number_final(bot, chat_id, ng)
        
    except asyncio.CancelledError:
        await say(bot, chat_id, "🛑 Number game cancelled.")
    except Exception:
        logging.exception("number game error")
        await say(bot, chat_id, "⚠️ Something went wrong, game stopped.")
    finally:
        number_games.pop(chat_id, None)


async def play_number_round(bot, chat_id, ng, num_round):
    players = ng["players"]
    secret_number = random.randint(1, 100)
    ng["secret"] = secret_number
    ng["range_min"] = 1
    ng["range_max"] = 100
    ng["guesses"] = {u: [] for u in players}  # har player ke guesses
    ng["winner"] = None
    
    await say(
        bot, chat_id,
        f"🎯 <b>Number {num_round}/4</b>\n\n"
        f"I'm thinking of a number between 1-100! 🤔\n"
        f"3 rounds to guess it. Each player gets one turn per round.\n\n"
        f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
    )
    await asyncio.sleep(2)
    
    # 3 rounds (har player ko 3 chances)
    player_list = list(players.keys())
    
    for round_num in range(1, 4):
        await say(bot, chat_id, f"🔄 <b>Round {round_num}/3</b>")
        await asyncio.sleep(1)
        
        for uid in player_list:
            if ng["winner"]:
                break
            
            await say(
                bot, chat_id,
                f"🎲 {mention(uid, players[uid])}, send your guess!\n"
                f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
            )
            
            # Wait for guess (30 seconds)
            ng["waiting_for"] = uid
            ng["guess_received"] = asyncio.Event()
            
            try:
                await asyncio.wait_for(ng["guess_received"].wait(), timeout=30)
            except asyncio.TimeoutError:
                await say(bot, chat_id, f"⏰ Time out! {players[uid]} didn't guess.")
                continue
            
            guess = ng["last_guess"]
            ng["guesses"][uid].append(guess)
            
            if guess == secret_number:
                ng["winner"] = uid
                ng["scores"][uid] += 1
                await say(
                    bot, chat_id,
                    f"🎉 <b>CORRECT!</b> 🎉\n\n"
                    f"{mention(uid, players[uid])} guessed it right!\n"
                    f"The number was: <b>{secret_number}</b>\n"
                    f"+1 point! 🏆"
                )
                break
            elif guess < secret_number:
                ng["range_min"] = guess + 1
                await say(
                    bot, chat_id,
                    f"📈 Higher! The number is <b>above {guess}</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            else:
                ng["range_max"] = guess - 1
                await say(
                    bot, chat_id,
                    f"📉 Lower! The number is <b>below {guess}</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            
            await asyncio.sleep(2)
        
        if ng["winner"]:
            break
    
    # Agar kisi ne guess nahi kiya
    if not ng["winner"]:
        await say(
            bot, chat_id,
            f"💔 Nobody guessed it right!\n"
            f"The correct number was: <b>{secret_number}</b>"
        )


async def number_guess_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle number guesses during the game"""
    chat = update.effective_chat
    user = update.effective_user
    ng = number_games.get(chat.id)
    
    if not ng or ng["phase"] != "playing":
        return
    
    if user.id != ng.get("waiting_for"):
        return
    
    try:
        guess = int(update.message.text.strip())
        if guess < 1 or guess > 100:
            await update.message.reply_text("⚠️ Send a number between 1-100!")
            return
        
        if guess < ng["range_min"] or guess > ng["range_max"]:
            await update.message.reply_text(
                f"⚠️ Guess within the range: {ng['range_min']}-{ng['range_max']}"
            )
            return
        
        ng["last_guess"] = guess
        ng["guess_received"].set()
    
    except ValueError:
        pass  # Not a number, ignore


async def send_number_final(bot, chat_id, ng):
    players = ng["players"]
    ranking = sorted(ng["scores"].items(), key=lambda x: -x[1])
    top_score = ranking[0][1]
    winners = [u for u, s in ranking if s == top_score and s > 0]
    
    lines = [
        f"{medal(i)} {mention(u, players[u])} — <b>{s}</b> points"
        for i, (u, s) in enumerate(ranking)
    ]
    
    if top_score == 0:
        winner_text = "Nobody scored any points! 😅"
    else:
        winner_names = ", ".join(html.escape(players[u]) for u in winners)
        winner_text = f"👑 Winner: <b>{winner_names}</b> ({top_score} points)"
    
    await say(
        bot, chat_id,
        f"🏆 <b>GAME OVER</b>\n\n"
        f"{chr(10).join(lines)}\n\n"
        f"{winner_text}\n\n"
        f"Play again: /guessnumbergame or /2pguessnumbergame! 🎮"
    )
    
    # Save to leaderboard
    game_scores = {u: ng["scores"][u] for u in players}
    pstats = {u: {} for u in players}  # Number game ke liye stats alag nahi track kar rahe
    await record_game(chat_id, players, game_scores, ng["title"], pstats, winners)
    await record_game(chat_id, players, game_scores, ng["title"], pstats, winners)


# =====================================================================
#                      tiny web server + main
# =====================================================================
def keep_alive():
    port = os.environ.get("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"bot is running")

        def log_message(self, *a):
            pass

    threading.Thread(target=lambda: HTTPServer(("", int(port)), H).serve_forever(), daemon=True).start()


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Welcome message"),
        BotCommand("help", "How to play"),
        BotCommand("game", "Start a new game (in group)"),
        BotCommand("join", "Join the running game"),
        BotCommand("guessnumbergame", "Start number guessing game (3-20 players)"),
        BotCommand("2pguessnumbergame", "Start 2-player number game"),
        BotCommand("joinnumber", "Join number guessing game"),
        BotCommand("leaderboard", "Group leaderboard"),
        BotCommand("mystats", "Your stats and badges"),
        BotCommand("topplayers", "Highest scorers across all groups"),
        BotCommand("topgroup", "Groups with the most games"),
        BotCommand("settings", "Group settings (admins)"),
        BotCommand("truth", "Get a random truth"),
        BotCommand("dare", "Get a random dare"),
        BotCommand("td", "Truth or Dare buttons"),
        BotCommand("wyr", "Would you rather poll"),
        BotCommand("rate", "Rate yourself or reply to rate someone"),
        BotCommand("cancel", "Cancel the game"),
        BotCommand("cancelnumber", "Cancel number game"),
    ])


def main():
    keep_alive()
    # naye Python (3.14) me event loop khud banana padta hai
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", start_cmd), ("help", help_cmd), ("game", game_cmd), ("join", join_cmd),
        ("cancel", cancel_cmd), ("leaderboard", leaderboard_cmd), ("mystats", mystats_cmd),
        ("topplayers", topplayers_cmd), ("topgroup", topgroup_cmd), ("settings", settings_cmd),
        ("truth", truth_cmd), ("dare", dare_cmd), ("td", td_cmd), ("wyr", wyr_cmd), ("rate", rate_cmd),
        ("admin", admin_cmd), ("broadcast", broadcast_cmd),
        ("guessnumbergame", guessnumbergame_cmd), ("2pguessnumbergame", p2guessnumbergame_cmd),
        ("joinnumber", joinnumber_cmd), ("cancelnumber", cancelnumber_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(CallbackQueryHandler(react_cb, pattern=r"^rx:"))
    app.add_handler(CallbackQueryHandler(lb_cb, pattern=r"^lb:"))
    app.add_handler(CallbackQueryHandler(set_cb, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(td_cb, pattern=r"^td:"))
    app.add_handler(CallbackQueryHandler(again_cb, pattern=r"^again$"))
    app.add_handler(ChatMemberHandler(my_chat_member_cb, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.GROUPS, number_guess_handler))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
"""
Guess The Statement - Telegram Group Game Bot (v3)
Run: BOT_TOKEN=xxxx python bot.py
"""
import asyncio
import html
import json
import logging
import os
import random
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    ChatMemberHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1474104920"))  # sirf ye user /admin aur /broadcast chala sakta hai

GUESS_TIME_PER_STATEMENT = 45   # har statement ke guess ke liye seconds
NEXT_ROUND_DELAY = 30           # round ke beech ka gap (reaction window isi me shamil hai)
REACTION_WINDOW = 10            # 😂🔥 vote karne ka time
POINTS_PER_RIGHT = 2
POINTS_PERFECT_BONUS = 2        # saare guess sahi to bonus
POINTS_FOOLED = 1               # target ne galat guess kiya to writer ko

# Group settings (/settings se badalti hain)
DEFAULT_CFG = {"join": 120, "stime": 120, "minp": 3, "lang": "hi", "filter": 1, "stype": "mix"}
SETTING_OPTIONS = {
    "join": [60, 90, 120, 180],
    "stime": [60, 90, 120, 180],
    "minp": [3, 4, 5, 6],
    "lang": ["hi", "en"],
    "filter": [1, 0],
    "stype": ["mix", "roast", "compliment", "secret"],
}

logging.basicConfig(level=logging.INFO)

games = {}   # chat_id -> game dict
dm_map = {}  # user_id -> chat_id (kis game ke liye statement de raha hai)
number_games = {}  # chat_id -> number game dict

# =====================================================================
#                        LEADERBOARD / DATA STORAGE
# =====================================================================
# Default: JSON file. Agar UPSTASH_REDIS_REST_URL aur UPSTASH_REDIS_REST_TOKEN set hain
# to free Upstash Redis use hoga (data restart/redeploy pe bhi bacha rehta hai).
DATA_FILE = os.environ.get("DATA_FILE", "leaderboard.json")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
_file_lock = threading.RLock()
GROUPS_KEY = "__groups__"      # groups ki info (title, games, active)
SETTINGS_KEY = "__settings__"  # har group ki settings
META_KEYS = {GROUPS_KEY, SETTINGS_KEY}

IST = timezone(timedelta(hours=5, minutes=30))
STAT_FIELDS = ["points", "games", "wins", "right", "asked", "perfect", "fooled", "funny", "hints", "wpts", "mpts"]


def week_id():
    d = datetime.now(IST).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def month_id():
    return datetime.now(IST).strftime("%Y-%m")


def _redis(cmd):
    req = urllib.request.Request(
        REDIS_URL,
        data=json.dumps(cmd).encode(),
        headers={"Authorization": f"Bearer {REDIS_TOKEN}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["result"]


def _load_chat(chat_id):
    if REDIS_URL and REDIS_TOKEN:
        raw = _redis(["HGET", "leaderboard", str(chat_id)])
        return json.loads(raw) if raw else {}
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f).get(str(chat_id), {})
        except (FileNotFoundError, ValueError):
            return {}


def _save_chat(chat_id, data):
    if REDIS_URL and REDIS_TOKEN:
        _redis(["HSET", "leaderboard", str(chat_id), json.dumps(data)])
        return
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                everything = json.load(f)
        except (FileNotFoundError, ValueError):
            everything = {}
        everything[str(chat_id)] = data
        tmp = DATA_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(everything, f, ensure_ascii=False)
        os.replace(tmp, DATA_FILE)


def _load_all():
    """Saare keys (har group ka data + groups info + settings) ek dict me."""
    if REDIS_URL and REDIS_TOKEN:
        flat = _redis(["HGETALL", "leaderboard"]) or []
        out = {}
        for i in range(0, len(flat), 2):
            try:
                out[flat[i]] = json.loads(flat[i + 1])
            except ValueError:
                pass
        return out
    with _file_lock:
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):
            return {}


def _chat_keys(allk):
    return [k for k in allk if k not in META_KEYS]


# ---- groups info ----
def _touch_group_sync(chat_id, title=None, active=None, add_game=False):
    with _file_lock:
        groups = _load_chat(GROUPS_KEY)
        e = groups.setdefault(str(chat_id), {"title": title or "Unknown", "games": 0, "active": True})
        if title:
            e["title"] = title
        if active is not None:
            e["active"] = active
        if add_game:
            e["games"] += 1
        _save_chat(GROUPS_KEY, groups)


async def touch_group(chat, active=None):
    if chat.type not in ("group", "supergroup"):
        return
    try:
        await asyncio.to_thread(_touch_group_sync, chat.id, chat.title, active)
    except Exception:
        logging.exception("group save failed")


# ---- settings ----
def _get_settings_sync(chat_id):
    saved = _load_chat(SETTINGS_KEY).get(str(chat_id), {})
    cfg = dict(DEFAULT_CFG)
    for k, v in saved.items():
        if k in cfg and v in SETTING_OPTIONS[k]:
            cfg[k] = v
    return cfg


def _set_setting_sync(chat_id, key, value):
    with _file_lock:
        allc = _load_chat(SETTINGS_KEY)
        allc.setdefault(str(chat_id), {})[key] = value
        _save_chat(SETTINGS_KEY, allc)


async def chat_lang(chat):
    if chat.type not in ("group", "supergroup"):
        return "hi"
    try:
        return (await asyncio.to_thread(_get_settings_sync, chat.id))["lang"]
    except Exception:
        return "hi"


# ---- badges ----
BADGES = [
    ("🕵️ Detective", "right", 10),     # 10 sahi guess
    ("🔍 Sherlock", "perfect", 3),     # 3 perfect rounds
    ("😂 Funny Star", "funny", 3),     # 3 baar Statement of the Round
    ("🦊 Sneaky Fox", "fooled", 10),   # 10 baar target ko chakma diya
    ("👑 Champion", "wins", 5),        # 5 game jeete
    ("🎮 Veteran", "games", 10),       # 10 games khele
]


def badges_of(e):
    return [label for label, field, need in BADGES if e.get(field, 0) >= need]


def _period_points(e, period):
    if period == "week":
        return e.get("wpts", 0) if e.get("wk") == week_id() else 0
    if period == "month":
        return e.get("mpts", 0) if e.get("mo") == month_id() else 0
    return e.get("points", 0)


# ---- record game ----
def _record_game_sync(chat_id, players, scores, title, pstats, winners):
    new_badges = {}
    with _file_lock:
        data = _load_chat(chat_id)
        wk, mo = week_id(), month_id()
        for u, name in players.items():
            e = data.setdefault(str(u), {"name": name})
            for f in STAT_FIELDS:
                e.setdefault(f, 0)
            e.setdefault("wk", "")
            e.setdefault("mo", "")
            before = set(badges_of(e))
            e["name"] = name
            pts = scores.get(u, 0)
            e["points"] += pts
            e["games"] += 1
            if u in winners:
                e["wins"] += 1
            for k, v in pstats.get(u, {}).items():
                e[k] = e.get(k, 0) + v
            if e["wk"] != wk:
                e["wk"], e["wpts"] = wk, 0
            if e["mo"] != mo:
                e["mo"], e["mpts"] = mo, 0
            e["wpts"] += pts
            e["mpts"] += pts
            nb = [b for b in badges_of(e) if b not in before]
            if nb:
                new_badges[u] = nb
        _save_chat(chat_id, data)
        _touch_group_sync(chat_id, title, add_game=True)
    return new_badges


async def record_game(chat_id, players, scores, title, pstats, winners):
    try:
        return await asyncio.to_thread(_record_game_sync, chat_id, players, scores, title, pstats, winners)
    except Exception:
        logging.exception("leaderboard save failed")
        return {}


# ---- read helpers ----
def _leaderboard_rows_sync(chat_id, period):
    data = _load_chat(chat_id)
    rows = [
        {"name": e["name"], "points": _period_points(e, period), "games": e.get("games", 0)}
        for e in data.values()
    ]
    if period != "all":
        rows = [r for r in rows if r["points"] > 0]
    return sorted(rows, key=lambda r: (-r["points"], -r["games"]))


def _user_stats_sync(uid):
    allk = _load_all()
    tot = {f: 0 for f in STAT_FIELDS}
    name, groups = None, 0
    for k in _chat_keys(allk):
        e = allk[k].get(str(uid))
        if not e:
            continue
        groups += 1
        name = e["name"]
        for f in STAT_FIELDS:
            tot[f] += e.get(f, 0)
    if not groups:
        return None
    tot["name"], tot["groups"] = name, groups
    return tot


def _top_players_sync(limit=15):
    allk = _load_all()
    total = {}
    for k in _chat_keys(allk):
        for uid, e in allk[k].items():
            t = total.setdefault(uid, {"name": e["name"], "points": 0})
            t["name"] = e["name"]
            t["points"] += e.get("points", 0)
    return sorted(total.values(), key=lambda x: -x["points"])[:limit]


def _top_groups_sync(limit=10):
    groups = _load_all().get(GROUPS_KEY, {})
    rows = [g for g in groups.values() if g.get("games", 0) > 0]
    return sorted(rows, key=lambda g: -g["games"])[:limit]


def _active_groups_sync():
    groups = _load_all().get(GROUPS_KEY, {})
    return [int(cid) for cid, g in groups.items() if g.get("active", True)]


def _admin_report_sync():
    allk = _load_all()
    groups = allk.get(GROUPS_KEY, {})
    chat_ids = set(groups) | set(_chat_keys(allk))
    unique_players = set()
    total_games = 0
    group_blocks = []
    active_count = 0
    for cid in sorted(chat_ids):
        meta = groups.get(cid, {"title": "Unknown", "games": 0, "active": True})
        players = allk.get(cid, {})
        unique_players.update(players)
        total_games += meta.get("games", 0)
        active = meta.get("active", True)
        active_count += 1 if active else 0
        status = "✅ bot is in group" if active else "🚫 bot removed"
        head = (
            f"📌 <b>{html.escape(meta.get('title', 'Unknown'))}</b>\n"
            f"🆔 <code>{cid}</code> | {status}\n"
            f"🎮 Games: {meta.get('games', 0)} | 👥 Players: {len(players)}"
        )
        rows = sorted(players.items(), key=lambda kv: -kv[1].get("points", 0))
        lines = [
            f"{html.escape(e['name'][:40])} — <code>{uid}</code> — {e.get('points', 0)} pts"
            for uid, e in rows
        ]
        if not lines:
            group_blocks.append(head)
            continue
        for i in range(0, len(lines), 15):
            part = "\n".join(lines[i:i + 15])
            group_blocks.append((head + "\n\n" if i == 0 else "") + part)
    header = (
        "👑 <b>Admin Panel</b>\n\n"
        f"🏘 Groups: {len(chat_ids)} (bot abhi active: {active_count})\n"
        f"🎮 Total games: {total_games}\n"
        f"👥 Unique players: {len(unique_players)}"
    )
    return [header] + group_blocks


# =====================================================================
#                            TEXTS (Hinglish / English)
# =====================================================================
T = {
    "hi": {
        "lobby": "🎮 <b>Guess The Statement</b> shuru!\n\nJoin karne ke liye /join dabao. Time: {join} second.\nMinimum {minp} players chahiye.\n\nHar player ek baar target banega, to sabki baari aayegi! 🔥",
        "no_open": "Abhi koi game join ke liye open nahi hai. /game se start karo.",
        "already_joined": "Tum pehle se join ho 👍",
        "joined": "✅ {name} join ho gaya! Total players: {n}",
        "running": "Is group me game pehle se chal raha hai!",
        "warn30": "⏳ Sirf 30 second bache hain! Jaldi /join karo.",
        "not_enough": "❌ Sirf {n} player join hue. Minimum {minp} chahiye. Game cancel.",
        "started": "🚀 <b>Game shuru!</b>\n\nPlayers ({total}):\n{plist}\n\nTotal <b>{total} rounds</b> honge — har player ek baar target banega.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nNeeche button dabake mere DM me aao aur target ke liye statement do.\n⏱ Tumhare paas {secs} second hain.",
        "btn_dm": "✍️ DM me statement do",
        "dm_prompt": "🎯 Round {n} ka target hai: <b>{target}</b>\n\n📝 Target ke baare me koi punchline, roast kuch bhi likho (gaali not allowed).\n\n1 message bhejo, {secs} sec ke andar.\nExample: '{example}'",
        "dm_not_giver": "🎯 Tum is round ke target ho! Time khatam ho gaya.",
        "dm_already": "Tum statement de chuke ho. Group me wapas jao ✅",
        "stmt_got": "✅ Statement mil gaya! Ab group me wapas jao.",
        "stmt_bad": "🚫 Is statement me galat shabd hain. Kuch aur likho (clean rakho).",
        "dm_back": "👍 Ab group me wapas jao, guess shuru ho raha hai!",
        "dm_remind": "⏰ Sirf 30 second bache hain! Jaldi statement bhejo.",
        "skip": "❌ Round {n}: kaafi statements nahi aaye. Ye round skip.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, ab guess karo ki kaun si statement kisne boli! 👇\n(Result round khatam hone ke baad milega 🤐)",
        "question": "❓ Statement <b>#{i}</b> kisne boli?",
        "locked": "🔒 Statement #{i}: jawab lock ho gaya. Result round ke baad milega!",
        "locked_alert": "Jawab lock ho gaya 🔒",
        "only_target": "Sirf target guess kar sakta hai! 🎯",
        "round_over": "Ye round khatam ho chuka hai.",
        "opt_gone": "Ye option ab available nahi hai.",
        "timeup": "⌛ Time khatam!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Likha tha: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "koi guess nahi",
        "res_summary": "⭐ {target} ne <b>{right}/{total}</b> sahi kiye → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Target ko chakma diya: {names} (+{p} each)",
        "react_prompt": "😂🔥 Kaunsi statement sabse mazedaar thi? Vote karo! ({secs} sec)",
        "react_own": "Apni statement pe vote nahi kar sakte 😄",
        "react_closed": "Voting band ho chuki hai.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} khatam! <b>Round {nxt}</b> {secs} second me shuru hoga...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nDobara khelne ke liye neeche button dabao ya /game likho! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Kisi ke point nahi bane 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} ko naya badge mila: {badges}",
        "btn_again": "🔁 Dobara khelo",
        "cancelled": "🛑 Game cancel ho gaya.",
        "error": "⚠️ Kuch error aaya, game band.",
        "cancel_denied": "Sirf game starter ya admin cancel kar sakta hai.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nSach sach batana! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nHimmat hai to karke dikhao! 💪",
        "td_prompt": "Truth ya Dare? Chun lo 👇",
        "wyr_q": "🤔 Aap kya choose karoge?",
        "rate": "⭐ {name} ka <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
    "en": {
        "lobby": "🎮 <b>Guess The Statement</b> is starting!\n\nSend /join to play. Time: {join} seconds.\nMinimum {minp} players needed.\n\nEvery player becomes the target once, so everyone gets a turn! 🔥",
        "no_open": "No game is open for joining right now. Start one with /game.",
        "already_joined": "You've already joined 👍",
        "joined": "✅ {name} joined! Total players: {n}",
        "running": "A game is already in progress in this group!",
        "warn30": "⏳ Only 30 seconds left! Send /join quickly.",
        "not_enough": "❌ Only {n} player(s) joined. Minimum {minp} needed. Game cancelled.",
        "started": "🚀 <b>Game on!</b>\n\nPlayers ({total}):\n{plist}\n\n<b>{total} rounds</b> in total — every player becomes the target once.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — the target is chosen! (the name is shown only in DM 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nTap the button below, open my DM and send a statement about the target.\n⏱ You have {secs} seconds.",
        "btn_dm": "✍️ Send statement in DM",
        "dm_prompt": "🎯 Round {n} target: <b>{target}</b>\n\n📝 Write a punchline or roast about the target (no abusive language allowed).\n\nSend 1 message within {secs} sec.\nExample: '{example}'",
        "dm_not_giver": "🎯 You are the target for this round! Time is up.",
        "dm_already": "You've already submitted. Head back to the group ✅",
        "stmt_got": "✅ Got it! Now head back to the group.",
        "stmt_bad": "🚫 That statement has inappropriate words. Please write something else (keep it clean).",
        "dm_back": "👍 Head back to the group, the guessing is starting!",
        "dm_remind": "⏰ Only 30 seconds left! Send your statement quickly.",
        "skip": "❌ Round {n}: not enough statements. Skipping this round.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, now guess who wrote each statement! 👇\n(The result is revealed after the round 🤐)",
        "question": "❓ Who wrote statement <b>#{i}</b>?",
        "locked": "🔒 Statement #{i}: answer locked. The result comes after the round!",
        "locked_alert": "Answer locked 🔒",
        "only_target": "Only the target can guess! 🎯",
        "round_over": "This round is over.",
        "opt_gone": "This option is no longer available.",
        "timeup": "⌛ Time's up!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Written by: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "no guess",
        "res_summary": "⭐ {target} got <b>{right}/{total}</b> right → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Fooled the target: {names} (+{p} each)",
        "react_prompt": "😂🔥 Which statement was the best? Vote! ({secs} sec)",
        "react_own": "You can't vote on your own statement 😄",
        "react_closed": "Voting is closed.",
        "award": "🎖 <b>Statement of the Round</b>\n\n{text}\n— <b>{author}</b> ({votes} votes) 🎉",
        "next_round": "⏳ Round {n} is over! <b>Round {nxt}</b> starts in {secs} seconds...",
        "final": "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n{lines}\n\n{winner}{badges}\n\nTap the button below or send /game to play again! 🎮",
        "winner": "👑 Winner: <b>{names}</b> ({top} points)",
        "no_points": "Nobody scored any points 😅",
        "points_line": "{icon} {name} — <b>{p}</b> points",
        "badge_line": "🏅 {name} earned a new badge: {badges}",
        "btn_again": "🔁 Play again",
        "cancelled": "🛑 Game cancelled.",
        "error": "⚠️ Something went wrong, the game has stopped.",
        "cancel_denied": "Only the game starter or an admin can cancel.",
        "truth_head": "🤔 <b>TRUTH</b> for {name}:\n\n{q}\n\nBe honest! 😏",
        "dare_head": "🔥 <b>DARE</b> for {name}:\n\n{q}\n\nShow some courage! 💪",
        "td_prompt": "Truth or Dare? Pick one 👇",
        "wyr_q": "🤔 Would you rather...?",
        "rate": "⭐ {name}'s <b>{thing}</b> rating: <b>{score}/10</b>\n{comment}",
    },
}


def tr(lang, key, **kw):
    return T.get(lang, T["hi"])[key].format(**kw)


# stype -> (label, desc, example)
STYPE_INFO = {
    "hi": {
        "roast": ("Roast 🔥", "halka-fulka funny roast (gaali ya bura mat likho)", "Ye banda selfie lene me 2 ghante lagata hai"),
        "compliment": ("Compliment 💖", "uski tareef karo", "Ye banda hamesha sabki help karta hai"),
        "secret": ("Secret 🤫", "uski koi mazedaar aadat ya secret (hurt mat karo)", "Ye banda raat ko 3 baje tak jagta hai"),
    },
    "en": {
        "roast": ("Roast 🔥", "a light, funny roast (no abuse, keep it friendly)", "This guy takes 2 hours to take one selfie"),
        "compliment": ("Compliment 💖", "say something nice about them", "This person always helps everyone"),
        "secret": ("Secret 🤫", "a funny habit or secret about them (don't hurt anyone)", "This person stays awake till 3 AM every night"),
    },
}

HELP_TEXT = (
    "🎮 <b>Guess The Statement — How to Play</b>\n\n"
    "A fun group game where friends write anonymous statements about one player, "
    "and that player must guess who wrote what!\n\n"
    "<b>Steps</b>\n"
    "1️⃣ Add me to your group and send /game\n"
    "2️⃣ Everyone who wants to play sends /join before the timer ends (minimum 3 players)\n"
    "3️⃣ Each round, one player becomes the 🎯 <b>target</b>\n"
    "4️⃣ All other players tap the button, open my DM and send <b>one statement</b> "
    "about the target\n"
    "5️⃣ Back in the group, I post all statements (numbered, anonymous). "
    "The target guesses who wrote each one by tapping a name. "
    "A name that is already picked disappears from the next options\n"
    "6️⃣ Results are revealed only after the round ends. Everyone can vote 😂🔥 for the best statement\n"
    "7️⃣ Every player becomes the target once. At the end I show the full leaderboard 🏆\n\n"
    "<b>Points</b>\n"
    "• Each correct guess: +2 for the target\n"
    "• All guesses correct: +2 bonus\n"
    "• 💡 Hint (shows the first letter of the writer's name): -1 point\n"
    "• If the target guesses wrong, the writer gets +1 for fooling them 🦊\n\n"
    "<b>Commands</b>\n"
    "/game — start a new game (in a group)\n"
    "/join — join the game\n"
    "/cancel — stop the game (starter or admin)\n"
    "/settings — change group settings (admins)\n"
    "/leaderboard — group leaderboard (all time / week / month)\n"
    "/mystats — your personal stats and badges\n"
    "/topplayers — highest scorers across all groups\n"
    "/topgroup — groups with the most games played\n"
    "/truth, /dare, /td — truth or dare\n"
    "/wyr — would you rather poll\n"
    "/rate — rate yourself (or reply to someone to rate them)\n"
    "/help — show this message"
)

# ---------------- Truth / Dare / Would you rather / Rate ----------------
TRUTHS = {
    "hi": [
        "Aapki life ka sabse embarrassing moment kaun sa tha?",
        "Aapne aaj tak ka sabse bada jhooth kya bola hai?",
        "Is group me sabse funny kaun lagta hai aur kyun?",
        "Aapki sabse weird habit kya hai?",
        "Aapka sabse bada darr kya hai?",
        "Kabhi kisi se jhooth bola jiska aaj tak regret hai?",
        "Phone me aakhri baar kya search kiya tha?",
        "Aapka sabse purana secret kya hai jo kisi ko nahi pata?",
        "Kya kabhi exam me cheating ki hai? Kaise?",
        "Aapki sabse ajeeb dream kaun si thi?",
        "Aapka guilty pleasure gaana kaun sa hai?",
        "Aapne kabhi kisi ka message dekh ke jaanbujh ke ignore kiya hai? Kiska?",
        "Agar 1 din ke liye invisible ho jao to sabse pehle kya karoge?",
        "Aapka pehla crush kis class me hua tha?",
        "Aapne kabhi kisi ko galat naam se bulaya hai? Kya hua tha?",
        "Is group me aap kis par sabse zyada bharosa karte ho?",
        "Aapki life ka sabse bada regret kya hai?",
        "Kabhi darr ke kaaran school ya college bunk kiya hai?",
        "Aap kis cheez me sabse zyada paisa waste kar chuke ho?",
        "Aapke phone me sabse embarrassing app kaun si hai?",
        "Raat ko sabse late kitne baje tak jage ho aur kyun?",
        "Aapko kis celebrity pe sabse zyada crush raha hai?",
        "Aapne kabhi gift ko re-gift kiya hai?",
        "Aapki sabse buri adat kya hai jo aap chhodna chahte ho?",
        "Aapne last time kab roya tha aur kyun?",
        "Kabhi kisi ko block kiya hai? Kyun?",
        "Agar aapko ek superpower mile to kaun si chahoge aur kyun?",
        "Aap kaun sa kaam sirf dikhane ke liye karte ho?",
        "Aapka sabse bura pehla impression kisko diya tha?",
        "Is group me kisko aap sabse zyada miss karte ho?",
        "Aap kis cheez ke liye apne doston me sabse zyada jaane jaate ho?",
        "Aapne kabhi apna phone gusse me zor se pataka hai? Kya hua?",
        "Agar kal aapka naam badal sakte to kya rakhoge?",
        "Aapki life ka sabse accha din kaun sa tha?",
        "Is group ke kisko aap sabse zyada tease karna pasand karte ho?",
        "Kabhi jaan-boojh ke late pahunche ho? Kyun?",
        "Aapki sabse ajeeb khaane ki combination kaun si hai?",
        "Aap kis baat pe sabse zyada overthink karte ho?",
        "Kaun si ek cheez aap apni life se hata dena chahte ho?",
        "Aapne aaj tak ka sabse mehnga kharcha kis par kiya?",
    ],
    "en": [
        "What's the most embarrassing moment of your life?",
        "What's the biggest lie you've ever told?",
        "Who in this group is the funniest and why?",
        "What's your weirdest habit?",
        "What's your biggest fear?",
        "Have you ever lied about something you still regret?",
        "What was the last thing you searched on your phone?",
        "What's a secret nobody here knows about you?",
        "Have you ever cheated in an exam? How?",
        "What's the strangest dream you've ever had?",
        "What's your guilty pleasure song?",
        "Have you ever ignored someone's message on purpose? Whose?",
        "If you were invisible for a day, what would you do first?",
        "In which class did you have your first crush?",
        "Who do you trust the most in this group?",
        "What's the biggest regret of your life?",
        "Have you ever skipped school or college out of fear?",
        "What's the biggest waste of money you've made?",
        "What's the most embarrassing app on your phone?",
        "What's the latest you've ever stayed up and why?",
        "Which celebrity have you had the biggest crush on?",
        "Have you ever re-gifted a present?",
        "What's a bad habit you want to quit?",
        "When did you last cry and why?",
        "Have you ever blocked someone? Why?",
        "If you could have one superpower, what would it be?",
        "What do you do only to show off?",
        "What's the worst first impression you've ever made?",
        "Who in this group do you miss the most?",
        "What are you most known for among your friends?",
        "If you could change your name tomorrow, what would you pick?",
        "What was the best day of your life?",
        "Who in this group do you love teasing the most?",
        "What's the weirdest food combination you enjoy?",
    ],
}

DARES = {
    "hi": [
        "Group me apni sabse funny voice note bhejo. 🎤",
        "Agle 3 messages sirf emojis me bhejo.",
        "Kisi bhi gaane ki 2 line gaake voice note bhejo. 🎶",
        "Group ke kisi bhi ek member ki ek line me tareef karo.",
        "Apne naam ke har letter se ek compliment likho.",
        "'Kachcha papad pakka papad' 5 baar tez bolke voice note bhejo.",
        "10 minute ke liye apna profile photo kisi meme se badal do.",
        "Group me 5 minute tak sirf shayari me baat karo.",
        "Apni gallery ki koi funny photo (jo share karne layak ho) group me bhejo.",
        "Kisi ek member ko 'Aap meri life ke hero ho' bolke tag karo.",
        "Jaanwar ki awaaz nikalke voice note bhejo (kutta, billi, sher kuch bhi).",
        "Agle 10 minute tak har message ke end me '😎' lagao.",
        "Group ke kisi member ki mimicry karke voice note bhejo.",
        "Apna favourite dialogue filmy style me bolke voice note bhejo. 🎬",
        "Ek chhoti si kavita 4 line me abhi likho aur bhejo.",
        "Group me 'Main sabse bada champion hoon!' likho aur 3 emojis lagao.",
        "Kisi bhi ek member ko mazedaar sa nickname do.",
        "30 second tak bina ruke apne baare me bolo aur voice note bhejo.",
        "A se Z tak ek ek jaanwar ka naam jitna jaldi ho sake likho.",
        "Apna sabse accha joke sunao. Agar kisi ko hansi na aaye to 2nd joke bhi sunao!",
        "Aaj ka sabse funny moment likhke bhejo.",
        "Apna favourite emoji aur uska reason batao.",
        "Group ke kisi member ke liye 2 line ka funny (insult-free) roast likho. 😄",
        "Apni sabse achi smile wali selfie bhejo. 😁",
        "Apne dost ko tag karke bolo: 'Tu meri zindagi ka sabse bada support hai!'",
        "Mirror ke saamne funny face banao aur uska photo bhejo.",
        "Agle 3 minute tak har sentence ke baad 'Boss!' bolo.",
        "Group me ek riddle (paheli) poochho jiska jawab koi guess kare.",
        "Group me 'Good morning' ko filmy style me likho.",
        "Aaj raat ka plan 3 emojis me batao.",
        "Group ke kisi member ko 'Player of the Day' award do aur reason batao. 🏆",
        "Voice note me 'Main hoon don!' filmy style me bolo. 😎",
        "Apne naam ka ek funny rap 2 line me banake bhejo. 🎤",
    ],
    "en": [
        "Send your funniest voice note to the group. 🎤",
        "Send your next 3 messages using only emojis.",
        "Sing two lines of any song and send it as a voice note. 🎶",
        "Compliment any member of this group in one line.",
        "Write a compliment for every letter of your name.",
        "Say a tongue twister 5 times fast and send a voice note.",
        "Change your profile picture to a meme for 10 minutes.",
        "Talk only in rhymes for the next 5 minutes.",
        "Send a funny photo from your gallery (something shareable!).",
        "Tag someone and say 'You're the hero of my life'.",
        "Make an animal sound and send it as a voice note.",
        "End every message with '😎' for the next 10 minutes.",
        "Imitate a group member in a voice note.",
        "Say your favourite movie dialogue in a voice note. 🎬",
        "Write a 4-line poem right now and send it.",
        "Write 'I am the champion!' and add 3 emojis.",
        "Give a funny nickname to any member.",
        "Talk about yourself for 30 seconds without stopping (voice note).",
        "Name one animal for every letter A to Z as fast as you can.",
        "Tell your best joke. If nobody laughs, tell a second one!",
        "Share the funniest moment from your day.",
        "Tell us your favourite emoji and why.",
        "Write a funny (insult-free) 2-line roast for a group member. 😄",
        "Send a selfie with your best smile. 😁",
        "Tag a friend and say: 'You are my biggest support!'",
        "Make a funny face in the mirror and send a photo.",
        "Say 'Boss!' after every sentence for the next 3 minutes.",
        "Ask the group a riddle that someone has to solve.",
        "Write 'Good morning' in the most dramatic way you can.",
        "Describe your plan for tonight using only 3 emojis.",
        "Give a group member the 'Player of the Day' award and explain why. 🏆",
        "Say 'I am the boss!' like a movie hero in a voice note. 😎",
        "Make up a funny 2-line rap about your name. 🎤",
    ],
}

WYR = {
    "hi": [
        ("Hamesha sach bolna", "Hamesha jhooth bolna"),
        ("1 crore abhi lena", "Har mahine 1 lakh poori zindagi"),
        ("Past me jana", "Future me jana"),
        ("Hamesha garmi me rehna", "Hamesha sardi me rehna"),
        ("Phone ke bina 1 mahina", "Dost ke bina 1 mahina"),
        ("Udna seekh lena", "Invisible ho jana"),
        ("Roz biryani khana", "Roz pizza khana"),
        ("Sabke mann ki baat sun pana", "Future dekh pana"),
        ("Kabhi sona na pade", "Kabhi khana na khana pade"),
        ("Famous hona par privacy nahi", "Gumnaam rehna par chain se jeena"),
        ("Sirf 1 dost jo hamesha saath de", "100 dost jo kabhi kabhi saath de"),
        ("Hamesha late pahunchna", "Hamesha 2 ghante pehle pahunchna"),
        ("Bina internet ke 1 saal", "Bina TV aur movies ke 1 saal"),
        ("Animals se baat kar pana", "Kisi bhi language me baat kar pana"),
        ("Roz 10 km chalna", "Roz 2 ghante padhna"),
        ("Har exam me full marks", "Har game me jeet"),
        ("Gaana gaate hue chalna", "Naachte hue chalna"),
        ("Bahut ameer par akela", "Normal par khush aur sabke saath"),
        ("Chai chhodna", "Coffee chhodna"),
        ("Sirf meetha khana", "Sirf teekha khana"),
        ("Har jagah free travel", "Har jagah free khana"),
        ("Aapka phone ek din ke liye sabke paas", "Aapki gallery sabko dikhe"),
        ("Hamesha rhymes me bolna", "Hamesha whisper me bolna"),
        ("Superhero banna", "Bahut bada director banna"),
        ("Subah jaldi uthna", "Raat bhar jagna"),
    ],
    "en": [
        ("Always tell the truth", "Always lie"),
        ("Get 1 crore now", "Get 1 lakh every month for life"),
        ("Visit the past", "Visit the future"),
        ("Live in summer forever", "Live in winter forever"),
        ("No phone for a month", "No friends for a month"),
        ("Learn to fly", "Become invisible"),
        ("Eat biryani every day", "Eat pizza every day"),
        ("Read minds", "See the future"),
        ("Never need to sleep", "Never need to eat"),
        ("Be famous with no privacy", "Be unknown but live peacefully"),
        ("Have 1 loyal friend", "Have 100 casual friends"),
        ("Always be late", "Always be 2 hours early"),
        ("No internet for a year", "No TV and movies for a year"),
        ("Talk to animals", "Speak every language"),
        ("Walk 10 km every day", "Study 2 hours every day"),
        ("Get full marks in every exam", "Win every game you play"),
        ("Sing while walking", "Dance while walking"),
        ("Be super rich but alone", "Be normal but happy with everyone"),
        ("Give up tea", "Give up coffee"),
        ("Eat only sweet food", "Eat only spicy food"),
        ("Free travel everywhere", "Free food everywhere"),
        ("Everyone sees your phone for a day", "Everyone sees your gallery"),
        ("Speak only in rhymes", "Speak only in whispers"),
        ("Be a superhero", "Be a famous movie director"),
        ("Wake up very early every day", "Stay up all night every day"),
    ],
}

RATE_THINGS = {
    "hi": ["Swag", "Dimaag", "Attitude", "Dosti", "Style", "Humor", "Gaming skills", "Khaane ka shauk", "Neend", "Selfie game", "Overthinking"],
    "en": ["Swag", "Brain power", "Attitude", "Friendship", "Style", "Humor", "Gaming skills", "Love for food", "Sleeping skills", "Selfie game", "Overthinking"],
}
RATE_COMMENTS = {
    "hi": [
        ["Thoda aur mehnat chahiye! 😅", "Abhi to shuruaat hai bhai 😄", "Koi baat nahi, agli baar better! 💪"],
        ["Theek-thaak hai, par improve ho sakta hai 🙂", "Average, par potential hai!", "Chalta hai boss 😎"],
        ["Mast hai yaar! 🔥", "Kaafi badhiya! 👏", "Bahut accha, aise hi chalte raho!"],
        ["Legend level! 👑", "Kya baat hai, ekdum top! 🏆", "Full paisa vasool! 🤩"],
    ],
    "en": [
        ["Needs a little more work! 😅", "It's just the beginning 😄", "No worries, better luck next time! 💪"],
        ["Decent, but there's room to improve 🙂", "Average, but with potential!", "Not bad, boss 😎"],
        ["Pretty awesome! 🔥", "Really good! 👏", "Great, keep it up!"],
        ["Legend level! 👑", "Absolutely top-tier! 🏆", "Simply perfect! 🤩"],
    ],
}
_bags = {}


def _pick(pool, key):
    if not _bags.get(key):
        _bags[key] = random.sample(pool, len(pool))
    return _bags[key].pop()


# ---------------- bad word filter ----------------
BAD_EXACT = {"mc", "bc", "bsdk", "mkc", "chut", "lund", "lauda", "randi", "raand", "gand", "gaand", "harami", "haramkhor"}
BAD_STEMS = (
    "fuck", "bitch", "shit", "bastard", "asshole", "slut", "whore", "madarchod", "madharchod",
    "behenchod", "bhenchod", "bhosd", "bhosad", "chutiy", "gandu", "gaandu", "motherchod", "randwa", "nigga", "nigger",
)
_LEET = str.maketrans({"@": "a", "$": "s", "0": "o", "1": "i", "3": "e", "4": "a", "5": "s"})


def has_bad_word(text):
    for tok in re.findall(r"[a-z0-9@$]+", text.lower()):
        t = tok.translate(_LEET)
        if t in BAD_EXACT or tok in BAD_EXACT or t.startswith(BAD_STEMS):
            return True
    return False


# =====================================================================
#                              HELPERS
# =====================================================================
_last_cmd = {}


def on_cooldown(uid, key, secs):
    """True agar user ne abhi abhi ye command chalayi thi (spam rokne ke liye)."""
    if uid == ADMIN_ID:
        return False
    now = time.monotonic()
    if len(_last_cmd) > 5000:
        _last_cmd.clear()
    k = (uid, key)
    if now - _last_cmd.get(k, 0) < secs:
        return True
    _last_cmd[k] = now
    return False


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def name_of(user):
    return user.full_name or user.first_name or "Player"


async def say(bot, chat_id, text, **kw):
    return await bot.send_message(chat_id, text, parse_mode=ParseMode.HTML, **kw)


async def send_blocks(bot, chat_id, blocks):
    """Lambe message ko 4096 limit se bachane ke liye chunks me bhejta hai."""
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) + 2 > 3800:
            await say(bot, chat_id, chunk)
            chunk = b
        else:
            chunk = f"{chunk}\n\n{b}" if chunk else b
    if chunk:
        await say(bot, chat_id, chunk)


def bump(g, uid, field, n=1):
    d = g["pstats"].setdefault(uid, {})
    d[field] = d.get(field, 0) + n


def gm(n):
    return f"{n} game" + ("" if n == 1 else "s")


def medal(i):
    return ["🥇", "🥈", "🥉"][i] if i < 3 else f"{i + 1}."


# =====================================================================
#                           GENERAL COMMANDS
# =====================================================================
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    user = update.effective_user
    payload = context.args[0] if context.args else ""

    # Normal /start -> welcome message
    if not payload.startswith("g"):
        name = html.escape(user.first_name or "friend")
        uname = f" (@{html.escape(user.username)})" if user.username else ""
        text = (
            f"👋 <b>Welcome, {name}</b>{uname}!\n\n"
            f"I'm <b>Guess The Statement</b> 🎯 — a fun group game where friends write "
            f"anonymous statements about one player, and that player has to guess who "
            f"wrote what.\n\n"
            f"Add me to your group, send /game and let the fun begin!\n"
            f"Want the rules? Send /help 📖"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton(
                "➕ Add me to your group & start the fun!",
                url=f"https://t.me/{context.bot.username}?startgroup=true",
            )]]
        )
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # Deep link from group -> statement dena
    try:
        chat_id = int(payload[1:])
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g["phase"] != "statements" or user.id not in g["givers"]:
        await update.message.reply_text(tr(L, "dm_not_giver"))
        return
    if user.id in g["statements"]:
        await update.message.reply_text(tr(L, "dm_already"))
        return
    dm_map[user.id] = chat_id
    label, desc, example = STYPE_INFO[L][g["stype"]]
    await update.message.reply_text(
        tr(L, "dm_prompt", n=g["round"], target=html.escape(g["players"][g["target"]]),
           stype=label, desc=desc, secs=g["cfg"]["stime"], example=example),
        parse_mode=ParseMode.HTML,
    )


async def dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = dm_map.get(user.id)
    g = games.get(chat_id) if chat_id else None
    if not g:
        await update.message.reply_text(
            "No game is waiting for your statement right now. Send /help to see how to play. 🎮"
        )
        return
    if g["phase"] != "statements" or user.id not in g["givers"] or user.id in g["statements"]:
        return
    L = g["lang"]
    text = update.message.text.strip()[:300]
    if g["cfg"]["filter"] and has_bad_word(text):
        await update.message.reply_text(tr(L, "stmt_bad"))
        return
    g["statements"][user.id] = text
    await update.message.reply_text(tr(L, "stmt_got"))
    if len(g["statements"]) == len(g["givers"]):
        g["all_in"].set()


# =====================================================================
#                        LEADERBOARD & STATS COMMANDS
# =====================================================================
PERIOD_TITLES = {"all": "All Time", "week": "This Week", "month": "This Month"}


def lb_markup():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🏆 All time", callback_data="lb:all"),
        InlineKeyboardButton("📅 This week", callback_data="lb:week"),
        InlineKeyboardButton("🗓 This month", callback_data="lb:month"),
    ]])


def lb_text(rows, period):
    title = f"🏆 <b>Group Leaderboard ({PERIOD_TITLES[period]})</b>\n\n"
    if not rows:
        return title + "No points scored in this period yet."
    lines = [
        f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts ({gm(r['games'])})"
        for i, r in enumerate(rows[:25])
    ]
    extra = f"\n\n...and {len(rows) - 25} more players" if len(rows) > 25 else ""
    return title + "\n".join(lines) + extra


async def leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("You can only view the leaderboard in a group. Type /leaderboard in the group 🏆")
        return
    if on_cooldown(update.effective_user.id, "lb", 5):
        return
    await touch_group(chat)
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, "all")
    except Exception:
        logging.exception("leaderboard load failed")
        await update.message.reply_text("⚠️ Couldn't load the leaderboard right now, please try again after a little while")
        return
    if not rows:
        await update.message.reply_text("No games have been completed in this group yet. Start with /game! 🎮")
        return
    await update.message.reply_text(lb_text(rows, "all"), parse_mode=ParseMode.HTML, reply_markup=lb_markup())


async def lb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    period = q.data.split(":")[1]
    if period not in PERIOD_TITLES:
        return
    chat = update.effective_chat
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, period)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_text(lb_text(rows, period), parse_mode=ParseMode.HTML, reply_markup=lb_markup())
    except Exception:
        pass  # same content -> telegram 'message is not modified'


async def mystats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "stats", 5):
        return
    try:
        st = await asyncio.to_thread(_user_stats_sync, user.id)
    except Exception:
        logging.exception("mystats failed")
        await update.message.reply_text("⚠️ Couldn't load your stats right now, please try again later.")
        return
    if not st:
        await update.message.reply_text("You haven't played any completed game yet. Join one with /game! 🎮")
        return
    games_n = max(st["games"], 1)
    win_pct = st["wins"] * 100 / games_n
    acc = st["right"] * 100 / st["asked"] if st["asked"] else 0
    badges = badges_of(st)
    badge_txt = ", ".join(badges) if badges else "None yet — keep playing! 💪"
    await update.message.reply_text(
        f"📊 <b>Stats for {html.escape(name_of(user))}</b>\n\n"
        f"⭐ Total points: <b>{st['points']}</b>\n"
        f"🎮 Games played: <b>{st['games']}</b>\n"
        f"👑 Wins: <b>{st['wins']}</b> ({win_pct:.0f}% win rate)\n"
        f"🎯 Correct guesses: <b>{st['right']}/{st['asked']}</b> ({acc:.0f}% accuracy)\n"
        f"🔍 Perfect rounds: <b>{st['perfect']}</b>\n"
        f"🦊 Times you fooled the target: <b>{st['fooled']}</b>\n"
        f"😂 Statement of the Round awards: <b>{st['funny']}</b>\n"
        f"🏘 Groups played in: <b>{st['groups']}</b>\n\n"
        f"🏅 Badges: {badge_txt}",
        parse_mode=ParseMode.HTML,
    )


async def topplayers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_players_sync, 15)
    except Exception:
        logging.exception("topplayers failed")
        await update.message.reply_text("⚠️ Couldn't load top players right now, please try again later.")
        return
    rows = [r for r in rows if r["points"] > 0]
    if not rows:
        await update.message.reply_text("No points have been scored yet. Play a game with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['name'])}</b> — {r['points']} pts" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🌟 <b>Top Players (All Groups)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


async def topgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_groups_sync, 10)
    except Exception:
        logging.exception("topgroup failed")
        await update.message.reply_text("⚠️ Couldn't load top groups right now, please try again later.")
        return
    if not rows:
        await update.message.reply_text("No games have been completed yet. Start with /game! 🎮")
        return
    lines = [f"{medal(i)} <b>{html.escape(r['title'])}</b> — {gm(r['games'])}" for i, r in enumerate(rows)]
    await update.message.reply_text(
        "🏘 <b>Top Groups (Most Games Played)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


# =====================================================================
#                          ADMIN-ONLY COMMANDS
# =====================================================================
async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return  # baaki logon ko kuch nahi dikhega
    if update.effective_chat.type != "private":
        await update.message.reply_text("Use /admin in my DM (private chat).")
        return
    try:
        blocks = await asyncio.to_thread(_admin_report_sync)
    except Exception:
        logging.exception("admin report failed")
        await update.message.reply_text("⚠️ Couldn't build the report. Check the logs.")
        return
    await send_blocks(context.bot, update.effective_chat.id, blocks)


async def broadcast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID or update.effective_chat.type != "private":
        return
    parts = update.message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await update.message.reply_text("Usage: /broadcast your message here\n(sends to all groups where the bot is active)")
        return
    msg = "📢 " + parts[1].strip()
    try:
        ids = await asyncio.to_thread(_active_groups_sync)
    except Exception:
        logging.exception("broadcast load failed")
        await update.message.reply_text("⚠️ Couldn't load the group list.")
        return
    sent = failed = 0
    for cid in ids:
        try:
            await context.bot.send_message(cid, msg)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.2)
    await update.message.reply_text(f"✅ Broadcast done. Sent: {sent}, failed: {failed}, total groups: {len(ids)}")


async def my_chat_member_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.my_chat_member
    if m.chat.type not in ("group", "supergroup"):
        return
    active = m.new_chat_member.status in ("member", "administrator")
    await touch_group(m.chat, active=active)


# =====================================================================
#                              SETTINGS
# =====================================================================
def setting_label(key, v):
    if key == "join":
        return f"⏱ Join time: {v}s"
    if key == "stime":
        return f"✍️ Statement time: {v}s"
    if key == "minp":
        return f"👥 Min players: {v}"
    if key == "lang":
        return f"🌐 Language: {'Hinglish' if v == 'hi' else 'English'}"
    if key == "filter":
        return f"🧼 Bad-word filter: {'ON' if v else 'OFF'}"
    return f"📝 Statement type: {'Mix (random)' if v == 'mix' else v.capitalize()}"


def settings_markup(cfg):
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(setting_label(k, cfg[k]), callback_data=f"set:{k}")] for k in DEFAULT_CFG]
    )


async def is_group_admin(bot, chat_id, uid):
    if uid == ADMIN_ID:
        return True
    try:
        m = await bot.get_chat_member(chat_id, uid)
        return m.status in ("administrator", "creator")
    except Exception:
        return False


async def settings_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("Settings can only be changed inside a group. Use /settings there (group admins only).")
        return
    if not await is_group_admin(context.bot, chat.id, update.effective_user.id):
        await update.message.reply_text("Only group admins can change the settings.")
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    await update.message.reply_text(
        "⚙️ <b>Group Settings</b>\nTap a button to change it. Changes apply from the next game.",
        parse_mode=ParseMode.HTML,
        reply_markup=settings_markup(cfg),
    )


async def set_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    key = q.data.split(":")[1]
    if key not in DEFAULT_CFG:
        return
    if not await is_group_admin(context.bot, chat.id, q.from_user.id):
        await q.answer("Only group admins can change settings.", show_alert=True)
        return
    cfg = await asyncio.to_thread(_get_settings_sync, chat.id)
    opts = SETTING_OPTIONS[key]
    nxt = opts[(opts.index(cfg[key]) + 1) % len(opts)]
    await asyncio.to_thread(_set_setting_sync, chat.id, key, nxt)
    cfg[key] = nxt
    await q.answer("Saved ✅")
    try:
        await q.edit_message_reply_markup(reply_markup=settings_markup(cfg))
    except Exception:
        pass


# =====================================================================
#                       FUN COMMANDS (truth/dare/wyr/rate)
# =====================================================================
async def truth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L)))),
        parse_mode=ParseMode.HTML,
    )


async def dare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if on_cooldown(user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    await update.message.reply_text(
        tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L)))),
        parse_mode=ParseMode.HTML,
    )


async def td_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("🤔 Truth", callback_data="td:truth"),
        InlineKeyboardButton("🔥 Dare", callback_data="td:dare"),
    ]])
    await update.message.reply_text(tr(L, "td_prompt"), reply_markup=kb)


async def td_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    user = q.from_user
    kind = q.data.split(":")[1]
    if on_cooldown(user.id, "tdbtn", 2):
        await q.answer()
        return
    chat = update.effective_chat
    L = await chat_lang(chat)
    await q.answer()
    if kind == "truth":
        text = tr(L, "truth_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(TRUTHS[L], ("t", L))))
    else:
        text = tr(L, "dare_head", name=mention(user.id, name_of(user)), q=html.escape(_pick(DARES[L], ("d", L))))
    await say(context.bot, chat.id, text)


async def wyr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    a, b = _pick(WYR[L], ("w", L))
    await update.message.reply_poll(question=tr(L, "wyr_q"), options=[a, b], is_anonymous=False)


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    msg = update.message
    target = update.effective_user
    if msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        target = msg.reply_to_message.from_user
    score = random.randint(1, 10)
    band = 0 if score <= 3 else 1 if score <= 6 else 2 if score <= 8 else 3
    await msg.reply_text(
        tr(L, "rate", name=mention(target.id, name_of(target)), thing=random.choice(RATE_THINGS[L]),
           score=score, comment=random.choice(RATE_COMMENTS[L][band])),
        parse_mode=ParseMode.HTML,
    )


# =====================================================================
#                              GAME COMMANDS
# =====================================================================
async def start_lobby(app, chat_id, title, starter_id):
    g = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "bot_username": app.bot.username,
        "title": title,
        "cfg": dict(DEFAULT_CFG),
        "lang": DEFAULT_CFG["lang"],
        "pstats": {},
    }
    games[chat_id] = g  # pehle register, taaki double /game na ho
    try:
        cfg = await asyncio.to_thread(_get_settings_sync, chat_id)
    except Exception:
        logging.exception("settings load failed")
        cfg = dict(DEFAULT_CFG)
    g["cfg"], g["lang"] = cfg, cfg["lang"]
    await say(app.bot, chat_id, tr(g["lang"], "lobby", join=cfg["join"], minp=cfg["minp"]))
    g["task"] = asyncio.create_task(run_game(app, chat_id))


async def game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /game")
        return
    g = games.get(chat.id)
    if g:
        if not on_cooldown(update.effective_user.id, "game", 10):
            await update.message.reply_text(tr(g["lang"], "running"))
        return
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, update.effective_user.id)


async def again_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    chat = update.effective_chat
    if chat.id in games:
        await q.answer("A game is already running!", show_alert=True)
        return
    await q.answer()
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, q.from_user.id)


async def join_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if on_cooldown(user.id, "join", 2):
        return
    g = games.get(chat.id)
    L = g["lang"] if g else await chat_lang(chat)
    if not g or g["phase"] != "join":
        await update.message.reply_text(tr(L, "no_open"))
        return
    if user.id in g["players"]:
        await update.message.reply_text(tr(L, "already_joined"))
        return
    g["players"][user.id] = name_of(user)
    await update.message.reply_text(tr(L, "joined", name=name_of(user), n=len(g["players"])))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    g = games.get(chat.id)
    if not g:
        return
    uid = update.effective_user.id
    if uid != g["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text(tr(g["lang"], "cancel_denied"))
        return
    g["task"].cancel()


# =====================================================================
#                               GAME FLOW
# =====================================================================
async def run_game(app, chat_id):
    bot = app.bot
    g = games[chat_id]
    L, cfg = g["lang"], g["cfg"]
    try:
        # 1) JOIN PHASE
        join = cfg["join"]
        if join > 30:
            await asyncio.sleep(join - 30)
            await say(bot, chat_id, tr(L, "warn30"))
            await asyncio.sleep(30)
        else:
            await asyncio.sleep(join)

        players = g["players"]
        if len(players) < cfg["minp"]:
            await say(bot, chat_id, tr(L, "not_enough", n=len(players), minp=cfg["minp"]))
            return

        g["scores"] = {u: 0 for u in players}
        g["pstats"] = {u: {} for u in players}
        order = list(players)
        random.shuffle(order)
        total = len(order)
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(bot, chat_id, tr(L, "started", total=total, plist=plist))
        await asyncio.sleep(3)

        # 2) ROUNDS (har player ek baar target)
        for n, target in enumerate(order, start=1):
            played = await play_round(bot, chat_id, g, n, total, target)
            gap = NEXT_ROUND_DELAY
            if played:
                await open_reactions(bot, chat_id, g, n)
            g["phase"] = "between"
            if n < total:
                await say(bot, chat_id, tr(L, "next_round", n=n, nxt=n + 1, secs=NEXT_ROUND_DELAY))
            if played:
                await asyncio.sleep(REACTION_WINDOW)
                await close_reactions(bot, chat_id, g)
                gap = max(NEXT_ROUND_DELAY - REACTION_WINDOW, 0)
            if n < total:
                await asyncio.sleep(gap)

        # 3) FINAL
        await send_final(bot, chat_id, g)

    except asyncio.CancelledError:
        await say(bot, chat_id, tr(L, "cancelled"))
    except Exception:
        logging.exception("game error")
        await say(bot, chat_id, tr(L, "error"))
    finally:
        for u in g.get("players", {}):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def play_round(bot, chat_id, g, n, total, target):
    L, cfg, players = g["lang"], g["cfg"], g["players"]
    givers = [u for u in players if u != target]
    stype = cfg["stype"]
    if stype == "mix":
        stype = random.choice(["roast", "compliment", "secret"])
    secs = cfg["stime"]
    g.update(
        phase="statements", round=n, target=target, givers=givers, statements={}, stype=stype,
        all_in=asyncio.Event(), done=asyncio.Event(), react=None,
    )
    for u in players:
        dm_map.pop(u, None)

    # ---- statements collect ----
    tags = " ".join(mention(u, players[u]) for u in givers)
    link = f"https://t.me/{g['bot_username']}?start=g{chat_id}"
    await say(
        bot, chat_id,
        tr(L, "round_ann", n=n, total=total, stype=STYPE_INFO[L][stype][0], tags=tags, secs=secs),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_dm"), url=link)]]),
    )

    first = max(secs - 30, secs / 2)
    try:
        await asyncio.wait_for(g["all_in"].wait(), timeout=first)
    except asyncio.TimeoutError:
        for u in givers:  # reminder sirf unko jinhone abhi tak statement nahi di
            if u not in g["statements"]:
                try:
                    await bot.send_message(u, tr(L, "dm_remind"))
                except Exception:
                    pass
        try:
            await asyncio.wait_for(g["all_in"].wait(), timeout=secs - first)
        except asyncio.TimeoutError:
            pass

    statements = g["statements"]
    for u in givers:
        if u in statements:
            try:
                await bot.send_message(u, tr(L, "dm_back"))
            except Exception:
                pass

    if len(statements) < 2:
        g["phase"] = "reveal"
        await say(bot, chat_id, tr(L, "skip", n=n))
        return False

    # ---- guess phase ----
    items = list(statements.items())
    random.shuffle(items)
    g.update(phase="guess", items=items, idx=0, guesses=[], used=set(), options=[u for u, _ in items])
    blocks = [tr(L, "stmts_header", n=n)]
    blocks.append("\n".join(f"<b>{i + 1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items)))
    blocks.append(tr(L, "guess_prompt", target=mention(target, players[target])))
    await send_blocks(bot, chat_id, blocks)
    await ask_question(bot, chat_id, g)

    try:
        await asyncio.wait_for(g["done"].wait(), timeout=GUESS_TIME_PER_STATEMENT * len(items) + 30)
    except asyncio.TimeoutError:
        await say(bot, chat_id, tr(L, "timeup"))

    g["phase"] = "reveal"

    # ---- round result + scoring ----
    right, fooled = 0, []
    blocks = [tr(L, "res_header", n=n, total=total, target=html.escape(players[target]))]
    for i, (author, text) in enumerate(items):
        guess = g["guesses"][i] if i < len(g["guesses"]) else None
        if guess is None:
            mark, gtxt = "⏭", tr(L, "no_guess")
        elif guess == author:
            mark, gtxt = "✅", f"<b>{html.escape(players[guess])}</b>"
            right += 1
        else:
            mark, gtxt = "❌", f"<b>{html.escape(players[guess])}</b>"
            fooled.append(author)
        blocks.append(tr(L, "res_item", mark=mark, i=i + 1, text=html.escape(text),
                         author=html.escape(players[author]), guess=gtxt))

    asked = len(g["guesses"])
    bonus = POINTS_PERFECT_BONUS if right == len(items) and len(items) >= 2 else 0
    pts = max(0, right * POINTS_PER_RIGHT + bonus)
    g["scores"][target] += pts
    bump(g, target, "right", right)
    bump(g, target, "asked", asked)
    if bonus:
        bump(g, target, "perfect")
    for a in fooled:
        g["scores"][a] += POINTS_FOOLED
        bump(g, a, "fooled")

    summary = [tr(L, "res_summary", target=html.escape(players[target]), right=right, total=len(items), pts=pts)]
    if bonus:
        summary.append(tr(L, "bonus_line", b=bonus))
    if fooled:
        names = ", ".join(html.escape(players[a]) for a in fooled)
        summary.append(tr(L, "fooled_line", names=names, p=POINTS_FOOLED))
    blocks.append("\n".join(summary))
    await send_blocks(bot, chat_id, blocks)
    return True


# ---------------- guess buttons ----------------
async def ask_question(bot, chat_id, g):
    L = g["lang"]
    i = g["idx"]
    avail = [u for u in g["options"] if u not in g["used"]]
    random.shuffle(avail)  # buttons ka order random, taaki statement order se answer leak na ho
    rows = [
        [InlineKeyboardButton(g["players"][u], callback_data=f"gs:{chat_id}:{g['round']}:{i}:{u}")]
        for u in avail
    ]
    await say(bot, chat_id, tr(L, "question", i=i + 1), reply_markup=InlineKeyboardMarkup(rows))


async def guess_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, uid = q.data.split(":")
        chat_id, rnd, i, uid = int(chat_id), int(rnd), int(i), int(uid)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    if not g or g.get("phase") != "guess" or g.get("round") != rnd:
        await q.answer(tr(L, "round_over"), show_alert=True)
        return
    if q.from_user.id != g["target"]:
        await q.answer(tr(L, "only_target"), show_alert=True)
        return
    if i != g["idx"] or uid in g["used"]:
        await q.answer(tr(L, "opt_gone"))
        return

    # guess save karo (sahi/galat abhi nahi batana)
    g["guesses"].append(uid)
    g["used"].add(uid)
    await q.answer(tr(L, "locked_alert"))
    await q.edit_message_text(tr(L, "locked", i=i + 1))

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id, g)


# ---------------- reactions (😂 / 🔥) ----------------
def react_markup(chat_id, g):
    r = g["react"]
    rows = []
    for i, v in enumerate(r["votes"]):
        rows.append([
            InlineKeyboardButton(f"😂 #{i + 1} · {len(v['l'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:l"),
            InlineKeyboardButton(f"🔥 #{i + 1} · {len(v['f'])}", callback_data=f"rx:{chat_id}:{r['round']}:{i}:f"),
        ])
    return InlineKeyboardMarkup(rows)


async def open_reactions(bot, chat_id, g, n):
    g["react"] = {"round": n, "open": True, "votes": [{"l": set(), "f": set()} for _ in g["items"]]}
    msg = await say(bot, chat_id, tr(g["lang"], "react_prompt", secs=REACTION_WINDOW),
                    reply_markup=react_markup(chat_id, g))
    g["react"]["msg"] = msg.message_id


async def close_reactions(bot, chat_id, g):
    r = g.get("react")
    if not r:
        return
    r["open"] = False
    try:
        await bot.edit_message_reply_markup(chat_id, r["msg"], reply_markup=None)
    except Exception:
        pass
    totals = [len(v["l"]) + len(v["f"]) for v in r["votes"]]
    best = max(totals) if totals else 0
    if best > 0:
        i = totals.index(best)
        author, text = g["items"][i]
        bump(g, author, "funny")
        await say(bot, chat_id, tr(g["lang"], "award", text=html.escape(text),
                                   author=html.escape(g["players"][author]), votes=best))


async def react_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, kind = q.data.split(":")
        chat_id, rnd, i = int(chat_id), int(rnd), int(i)
    except ValueError:
        return
    g = games.get(chat_id)
    L = g["lang"] if g else "hi"
    r = g.get("react") if g else None
    if not r or not r["open"] or r["round"] != rnd:
        await q.answer(tr(L, "react_closed"), show_alert=True)
        return
    uid = q.from_user.id
    if g["items"][i][0] == uid:
        await q.answer(tr(L, "react_own"), show_alert=True)
        return
    v = r["votes"][i]
    mine, other = (v["l"], v["f"]) if kind == "l" else (v["f"], v["l"])
    if uid in mine:
        mine.discard(uid)      # dobara dabane par vote hat jata hai
    else:
        other.discard(uid)
        mine.add(uid)
    await q.answer("👍")
    try:
        await q.edit_message_reply_markup(reply_markup=react_markup(chat_id, g))
    except Exception:
        pass


# ---------------- final ----------------
async def send_final(bot, chat_id, g):
    L, players = g["lang"], g["players"]
    ranking = sorted(g["scores"].items(), key=lambda x: -x[1])
    top = ranking[0][1]
    winners = {u for u, p in ranking if p == top and top > 0}
    new_badges = await record_game(chat_id, players, g["scores"], g.get("title"), g["pstats"], winners)

    lines = [tr(L, "points_line", icon=medal(i), name=mention(u, players[u]), p=p) for i, (u, p) in enumerate(ranking)]
    if top == 0:
        winner = tr(L, "no_points")
    else:
        names = ", ".join(html.escape(players[u]) for u in winners)
        winner = tr(L, "winner", names=names, top=top)
    badges = ""
    if new_badges:
        badges = "\n\n" + "\n".join(
            tr(L, "badge_line", name=mention(u, players[u]), badges=", ".join(b)) for u, b in new_badges.items()
        )
    await say(
        bot, chat_id,
        tr(L, "final", lines="\n".join(lines), winner=winner, badges=badges),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_again"), callback_data="again")]]),
    )


# =====================================================================
#                      NUMBER GUESSING GAME
# =====================================================================
async def guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /guessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=3, max_players=20)


async def p2guessnumbergame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /2pguessnumbergame")
        return
    
    if chat.id in number_games:
        await update.message.reply_text("🎮 A number guessing game is already running!")
        return
    
    if chat.id in games:
        await update.message.reply_text("⚠️ Statement game is running. Finish that first!")
        return
    
    await touch_group(chat)
    await start_number_game(context.application, chat.id, chat.title, update.effective_user.id, min_players=2, max_players=2)


async def start_number_game(app, chat_id, title, starter_id, min_players, max_players):
    ng = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "title": title,
        "min_players": min_players,
        "max_players": max_players,
        "scores": {},
        "is_2p": max_players == 2,
    }
    number_games[chat_id] = ng
    
    mode = "2-Player" if max_players == 2 else "Multi-Player"
    wait_time = "as soon as 2 players join" if max_players == 2 else "90 seconds"
    await say(
        app.bot, chat_id,
        f"🎮 <b>Number Guessing Game ({mode})</b> starting!\n\n"
        f"Type /joinnumber to join.\n"
        f"⏱ Time: {wait_time}\n"
        f"👥 Players: {min_players}-{max_players}\n\n"
        f"🎯 <b>Rules:</b>\n"
        f"• Bot will think of a number between 1-100\n"
        f"• 4 numbers to guess in total\n"
        f"• Each player gets 3 chances (3 rounds)\n"
        f"• Correct guess = +1 point!"
    )
    
    ng["task"] = asyncio.create_task(run_number_game(app, chat_id))


async def joinnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    
    if on_cooldown(user.id, "joinnumber", 2):
        return
    
    ng = number_games.get(chat.id)
    if not ng or ng["phase"] != "join":
        await update.message.reply_text("No number game is open for joining right now.")
        return
    
    if user.id in ng["players"]:
        await update.message.reply_text("You've already joined 👍")
        return
    
    if len(ng["players"]) >= ng["max_players"]:
        await update.message.reply_text(f"❌ Game is full! Maximum {ng['max_players']} players allowed.")
        return
    
    ng["players"][user.id] = name_of(user)
    await update.message.reply_text(
        f"✅ {name_of(user)} joined! Total players: {len(ng['players'])}/{ng['max_players']}"
    )
    ng["players"][user.id] = name_of(user)
    await update.message.reply_text(
        f"✅ {name_of(user)} joined! Total players: {len(ng['players'])}/{ng['max_players']}"
    )
    
    # 2P mode: jaise hi 2 players join karein, turant start karo
    if ng["is_2p"] and len(ng["players"]) == 2:
        ng["start_now"] = asyncio.Event()
        ng["start_now"].set()


async def cancelnumber_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    ng = number_games.get(chat.id)
    if not ng:
        return
    
    uid = update.effective_user.id
    if uid != ng["starter"] and not await is_group_admin(context.bot, chat.id, uid):
        await update.message.reply_text("Only the game starter or an admin can cancel.")
        return
    
    ng["task"].cancel()


async def run_number_game(app, chat_id):
    bot = app.bot
    ng = number_games[chat_id]
    
    try:
        # Join phase - 90 seconds
        await asyncio.sleep(90)
        
        players = ng["players"]
        if len(players) < ng["min_players"]:
            await say(bot, chat_id, f"❌ Sirf {len(players)} player join hue. Minimum {ng['min_players']} chahiye. Game cancel.")
            return
        
        ng["scores"] = {u: 0 for u in players}
        ng["phase"] = "playing"
        
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await say(
            bot, chat_id,
            f"🚀 <b>Game Start!</b>\n\n"
            f"Players ({len(players)}):\n{plist}\n\n"
            f"4 numbers guess karne hain. Har player ko 3 rounds milenge. Chalo shuru karte hain! 🎯"
        )
        await asyncio.sleep(3)
        
        # 4 numbers guess karne hain
        for num_round in range(1, 5):
            await play_number_round(bot, chat_id, ng, num_round)
            if num_round < 4:
                await asyncio.sleep(5)
        
        # Final result
        await send_number_final(bot, chat_id, ng)
        
    except asyncio.CancelledError:
        await say(bot, chat_id, "🛑 Number game cancel ho gaya.")
    except Exception:
        logging.exception("number game error")
        await say(bot, chat_id, "⚠️ Kuch error aaya, game band.")
    finally:
        number_games.pop(chat_id, None)


async def play_number_round(bot, chat_id, ng, num_round):
    players = ng["players"]
    secret_number = random.randint(1, 100)
    ng["secret"] = secret_number
    ng["range_min"] = 1
    ng["range_max"] = 100
    ng["guesses"] = {u: [] for u in players}  # har player ke guesses
    ng["winner"] = None
    
    await say(
        bot, chat_id,
        f"🎯 <b>Number {num_round}/4</b>\n\n"
        f"Maine 1-100 ke beech ek number socha hai! 🤔\n"
        f"3 rounds me guess karo. Har player ka ek-ek turn aayega.\n\n"
        f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
    )
    await asyncio.sleep(2)
    
    # 3 rounds (har player ko 3 chances)
    player_list = list(players.keys())
    
    for round_num in range(1, 4):
        await say(bot, chat_id, f"🔄 <b>Round {round_num}/3</b>")
        await asyncio.sleep(1)
        
        for uid in player_list:
            if ng["winner"]:
                break
            
            await say(
                bot, chat_id,
                f"🎲 {mention(uid, players[uid])}, apna guess bhejo!\n"
                f"Range: <b>{ng['range_min']} - {ng['range_max']}</b>"
            )
            
            # Wait for guess (30 seconds)
            ng["waiting_for"] = uid
            ng["guess_received"] = asyncio.Event()
            
            try:
                await asyncio.wait_for(ng["guess_received"].wait(), timeout=30)
            except asyncio.TimeoutError:
                await say(bot, chat_id, f"⏰ Time out! {players[uid]} ne guess nahi kiya.")
                continue
            
            guess = ng["last_guess"]
            ng["guesses"][uid].append(guess)
            
            if guess == secret_number:
                ng["winner"] = uid
                ng["scores"][uid] += 1
                await say(
                    bot, chat_id,
                    f"🎉 <b>CORRECT!</b> 🎉\n\n"
                    f"{mention(uid, players[uid])} ne sahi guess kiya!\n"
                    f"Number tha: <b>{secret_number}</b>\n"
                    f"+1 point! 🏆"
                )
                break
            elif guess < secret_number:
                ng["range_min"] = guess + 1
                await say(
                    bot, chat_id,
                    f"📈 Higher! Number hai <b>{guess}</b> se <b>upar</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            else:
                ng["range_max"] = guess - 1
                await say(
                    bot, chat_id,
                    f"📉 Lower! Number hai <b>{guess}</b> se <b>neeche</b>\n"
                    f"New range: <b>{ng['range_min']} - {ng['range_max']}</b>"
                )
            
            await asyncio.sleep(2)
        
        if ng["winner"]:
            break
    
    # Agar kisi ne guess nahi kiya
    if not ng["winner"]:
        await say(
            bot, chat_id,
            f"💔 Kisi ne sahi guess nahi kiya!\n"
            f"Sahi number tha: <b>{secret_number}</b>"
        )


async def number_guess_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handle number guesses during the game"""
    chat = update.effective_chat
    user = update.effective_user
    ng = number_games.get(chat.id)
    
    if not ng or ng["phase"] != "playing":
        return
    
    if user.id != ng.get("waiting_for"):
        return
    
    try:
        guess = int(update.message.text.strip())
        if guess < 1 or guess > 100:
            await update.message.reply_text("⚠️ 1-100 ke beech ka number bhejo!")
            return
        
        if guess < ng["range_min"] or guess > ng["range_max"]:
            await update.message.reply_text(
                f"⚠️ Range ke andar guess karo: {ng['range_min']}-{ng['range_max']}"
            )
            return
        
        ng["last_guess"] = guess
        ng["guess_received"].set()
    
    except ValueError:
        pass  # Not a number, ignore


async def send_number_final(bot, chat_id, ng):
    players = ng["players"]
    ranking = sorted(ng["scores"].items(), key=lambda x: -x[1])
    top_score = ranking[0][1]
    winners = [u for u, s in ranking if s == top_score and s > 0]
    
    lines = [
        f"{medal(i)} {mention(u, players[u])} — <b>{s}</b> points"
        for i, (u, s) in enumerate(ranking)
    ]
    
    if top_score == 0:
        winner_text = "Kisi ne point nahi banaya! 😅"
    else:
        winner_names = ", ".join(html.escape(players[u]) for u in winners)
        winner_text = f"👑 Winner: <b>{winner_names}</b> ({top_score} points)"
    
    await say(
        bot, chat_id,
        f"🏆 <b>GAME OVER</b>\n\n"
        f"{chr(10).join(lines)}\n\n"
        f"{winner_text}\n\n"
        f"Dobara khelne ke liye /guessnumbergame ya /2pguessnumbergame type karo! 🎮"
    )
    
    # Save to leaderboard
    game_scores = {u: ng["scores"][u] for u in players}
    pstats = {u: {} for u in players}  # Number game ke liye stats alag nahi track kar rahe
    await record_game(chat_id, players, game_scores, ng["title"], pstats, winners)


# =====================================================================
#                      tiny web server + main
# =====================================================================
def keep_alive():
    port = os.environ.get("PORT")
    if not port:
        return

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"bot is running")

        def log_message(self, *a):
            pass

    threading.Thread(target=lambda: HTTPServer(("", int(port)), H).serve_forever(), daemon=True).start()


async def post_init(app):
    await app.bot.set_my_commands([
        BotCommand("start", "Welcome message"),
        BotCommand("help", "How to play"),
        BotCommand("game", "Start a new game (in group)"),
        BotCommand("join", "Join the running game"),
        BotCommand("guessnumbergame", "Start number guessing game (3-20 players)"),
        BotCommand("2pguessnumbergame", "Start 2-player number game"),
        BotCommand("joinnumber", "Join number guessing game"),
        BotCommand("leaderboard", "Group leaderboard"),
        BotCommand("mystats", "Your stats and badges"),
        BotCommand("topplayers", "Highest scorers across all groups"),
        BotCommand("topgroup", "Groups with the most games"),
        BotCommand("settings", "Group settings (admins)"),
        BotCommand("truth", "Get a random truth"),
        BotCommand("dare", "Get a random dare"),
        BotCommand("td", "Truth or Dare buttons"),
        BotCommand("wyr", "Would you rather poll"),
        BotCommand("rate", "Rate yourself or reply to rate someone"),
        BotCommand("cancel", "Cancel the game"),
        BotCommand("cancelnumber", "Cancel number game"),
    ])


def main():
    keep_alive()
    # naye Python (3.14) me event loop khud banana padta hai
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    for name, fn in [
        ("start", start_cmd), ("help", help_cmd), ("game", game_cmd), ("join", join_cmd),
        ("cancel", cancel_cmd), ("leaderboard", leaderboard_cmd), ("mystats", mystats_cmd),
        ("topplayers", topplayers_cmd), ("topgroup", topgroup_cmd), ("settings", settings_cmd),
        ("truth", truth_cmd), ("dare", dare_cmd), ("td", td_cmd), ("wyr", wyr_cmd), ("rate", rate_cmd),
        ("admin", admin_cmd), ("broadcast", broadcast_cmd),
        ("guessnumbergame", guessnumbergame_cmd), ("2pguessnumbergame", p2guessnumbergame_cmd),
        ("joinnumber", joinnumber_cmd), ("cancelnumber", cancelnumber_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(CallbackQueryHandler(react_cb, pattern=r"^rx:"))
    app.add_handler(CallbackQueryHandler(lb_cb, pattern=r"^lb:"))
    app.add_handler(CallbackQueryHandler(set_cb, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(td_cb, pattern=r"^td:"))
    app.add_handler(CallbackQueryHandler(again_cb, pattern=r"^again$"))
    app.add_handler(ChatMemberHandler(my_chat_member_cb, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.GROUPS, number_guess_handler))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
