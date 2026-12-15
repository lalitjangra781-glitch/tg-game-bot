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

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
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
REACTION_WINDOW = 20            # 😂🔥 vote karne ka time
POINTS_PER_RIGHT = 2
POINTS_PERFECT_BONUS = 2        # saare guess sahi to bonus
POINTS_FOOLED = 1               # target ne galat guess kiya to writer ko
HARD_STATEMENT_TIME = 150       # /hardgame: 2 statements dene ke liye seconds
POINTS_HARD_BONUS = 5           # /hardgame: saare guess sahi to bonus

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
DICE_KEY = "__dice__"          # /dicebonus: kis user ne last kab claim kiya
DICE_COOLDOWN = 24 * 3600      # 24 ghante me ek hi baar
META_KEYS = {GROUPS_KEY, SETTINGS_KEY, DICE_KEY}

IST = timezone(timedelta(hours=5, minutes=30))
STAT_FIELDS = ["points", "games", "wins", "right", "asked", "perfect", "fooled", "funny", "wpts", "mpts", "dpts", "dice", "sixes"]


def week_id():
    d = datetime.now(IST).isocalendar()
    return f"{d[0]}-W{d[1]:02d}"


def month_id():
    return datetime.now(IST).strftime("%Y-%m")


def day_id():
    return datetime.now(IST).strftime("%Y-%m-%d")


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
def _touch_group_sync(chat_id, title=None, active=None, add_game=False, username=None):
    with _file_lock:
        groups = _load_chat(GROUPS_KEY)
        e = groups.setdefault(str(chat_id), {"title": title or "Unknown", "games": 0, "active": True})
        if title:
            e["title"] = title
        if username is not None:
            e["username"] = username
        if active is not None:
            e["active"] = active
        if add_game:
            e["games"] += 1
        _save_chat(GROUPS_KEY, groups)


async def touch_group(chat, active=None):
    if chat.type not in ("group", "supergroup"):
        return
    try:
        await asyncio.to_thread(_touch_group_sync, chat.id, chat.title, active, False, chat.username or "")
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
    # ---- naye badges ----
    ("🌱 Rookie", "games", 1),             # pehla game
    ("🎮 Regular", "games", 5),            # 5 games
    ("🏅 Dedicated", "games", 25),         # 25 games
    ("🥇 First Win", "wins", 1),           # pehli jeet
    ("🔥 On Fire", "wins", 3),             # 3 jeet
    ("🎯 Sharpshooter", "right", 25),      # 25 sahi guess
    ("🧠 Mastermind", "right", 50),        # 50 sahi guess
    ("🔮 Mind Reader", "right", 100),      # 100 sahi guess
    ("💎 Flawless", "perfect", 1),         # pehla perfect round
    ("🏆 Grandmaster", "perfect", 10),     # 10 perfect rounds
    ("😈 Trickster", "fooled", 25),        # 25 baar target ko chakma diya
    ("🎭 Master of Disguise", "fooled", 50),  # 50 baar chakma diya
    ("🤣 Comedian", "funny", 1),           # pehla Statement of the Round
    ("🎤 Stand-up Star", "funny", 10),     # 10 awards
    ("⭐ Rising Star", "points", 50),      # 50 points
    ("🌟 Superstar", "points", 200),       # 200 points
    ("🚀 Legend", "points", 1000),         # 1000 points
    ("🍀 Lucky Charm", "sixes", 1),        # dice me pehli baar 6
    ("🎰 Jackpot King", "sixes", 5),       # dice me 5 baar 6
    ("🎲 Dice Addict", "dice", 7),         # 7 baar /dicebonus liya
    # ---- aur naye badges ----
    ("🧓 Old Timer", "games", 50),          # 50 games
    ("🏛 Hall of Famer", "games", 100),     # 100 games
    ("🌍 Marathoner", "games", 200),        # 200 games
    ("👑 Dynasty", "wins", 15),             # 15 jeet
    ("🦁 Alpha", "wins", 30),               # 30 jeet
    ("🐉 Unbeatable", "wins", 75),          # 75 jeet
    ("🎯 Bullseye", "right", 5),            # 5 sahi guess
    ("🧐 Keen Eye", "right", 15),           # 15 sahi guess
    ("🛰 Oracle", "right", 250),            # 250 sahi guess
    ("⚡ Lightning Mind", "right", 500),    # 500 sahi guess
    ("🗣 Brave Guesser", "asked", 30),      # 30 guess try kiye
    ("📣 Guess Machine", "asked", 100),     # 100 guess
    ("🎙 Guess Master", "asked", 300),      # 300 guess
    ("🔱 Perfectionist", "perfect", 25),    # 25 perfect rounds
    ("🌠 Untouchable", "perfect", 50),      # 50 perfect rounds
    ("🦊 Cunning Fox", "fooled", 5),        # 5 baar chakma
    ("🕶 Phantom", "fooled", 100),          # 100 baar chakma
    ("🎩 Illusionist", "fooled", 200),      # 200 baar chakma
    ("😂 Meme Lord", "funny", 5),           # 5 awards
    ("🎬 Entertainer", "funny", 25),        # 25 awards
    ("🎪 Joke Legend", "funny", 50),        # 50 awards
    ("✨ Beginner's Luck", "points", 10),   # 10 points
    ("💫 Climber", "points", 100),          # 100 points
    ("💰 High Roller", "points", 500),      # 500 points
    ("💎 Diamond", "points", 2500),         # 2500 points
    ("🌌 Immortal", "points", 5000),        # 5000 points
    ("🎲 Roll Rookie", "dice", 1),          # pehla /dicebonus
    ("🌈 Dice Master", "dice", 15),         # 15 baar /dicebonus
]


def badges_of(e):
    return [label for label, field, need in BADGES if e.get(field, 0) >= need]


def _period_points(e, period):
    if period == "today":
        return e.get("dpts", 0) if e.get("dy") == day_id() else 0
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
        wk, mo, dy = week_id(), month_id(), day_id()
        for u, name in players.items():
            e = data.setdefault(str(u), {"name": name})
            for f in STAT_FIELDS:
                e.setdefault(f, 0)
            e.setdefault("wk", "")
            e.setdefault("mo", "")
            e.setdefault("dy", "")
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
            if e["dy"] != dy:
                e["dy"], e["dpts"] = dy, 0
            e["wpts"] += pts
            e["mpts"] += pts
            e["dpts"] += pts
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


# ---- /dicebonus ----
def _dice_claim_sync(uid):
    """24 ghante me ek hi baar. Cooldown chal raha ho to bacha hua time (sec) return karta hai, warna claim mark karke 0."""
    with _file_lock:
        data = _load_chat(DICE_KEY)
        now = time.time()
        left = int(data.get(str(uid), 0) + DICE_COOLDOWN - now)
        if left > 0:
            return left
        data[str(uid)] = now
        _save_chat(DICE_KEY, data)
        return 0


def _dice_release_sync(uid):
    """Points add na ho paye to claim wapas le lo, taaki user dobara try kar sake."""
    with _file_lock:
        data = _load_chat(DICE_KEY)
        data.pop(str(uid), None)
        _save_chat(DICE_KEY, data)


def _add_bonus_sync(chat_id, uid, name, pts):
    """Dice ke points us group me user ke total me jodta hai. Naye badges ki list return karta hai."""
    with _file_lock:
        data = _load_chat(chat_id)
        e = data.setdefault(str(uid), {"name": name})
        for f in STAT_FIELDS:
            e.setdefault(f, 0)
        e.setdefault("wk", "")
        e.setdefault("mo", "")
        e.setdefault("dy", "")
        before = set(badges_of(e))
        e["name"] = name
        e["points"] += pts
        e["dice"] += 1
        if pts == 6:
            e["sixes"] += 1
        wk, mo, dy = week_id(), month_id(), day_id()
        if e["wk"] != wk:
            e["wk"], e["wpts"] = wk, 0
        if e["mo"] != mo:
            e["mo"], e["mpts"] = mo, 0
        if e["dy"] != dy:
            e["dy"], e["dpts"] = dy, 0
        e["wpts"] += pts
        e["mpts"] += pts
        e["dpts"] += pts
        _save_chat(chat_id, data)
        return [b for b in badges_of(e) if b not in before]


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
    allk = _load_all()
    groups = allk.get(GROUPS_KEY, {})
    rows = [
        {**g, "players": len(allk.get(cid, {}))}
        for cid, g in groups.items() if g.get("games", 0) > 0
    ]
    return sorted(rows, key=lambda g: -g["games"])[:limit]


def _active_groups_sync():
    groups = _load_all().get(GROUPS_KEY, {})
    return [int(cid) for cid, g in groups.items() if g.get("active", True)]


ADMIN_PAGE_SIZE = 10
ADMIN_VIEWS = {"all": "📋 All Groups", "active": "✅ Active Groups", "removed": "🚫 Removed Groups"}


def _admin_report_sync(page=0, flt="all"):
    """Admin panel: upar total members, phir 10-10 groups ke pages. (text, page, pages) return karta hai."""
    allk = _load_all()
    groups = allk.get(GROUPS_KEY, {})
    chat_ids = set(groups) | set(_chat_keys(allk))
    unique_players = set()
    total_games = 0
    active_count = 0
    infos = []
    for cid in chat_ids:
        meta = groups.get(cid, {"title": "Unknown", "games": 0, "active": True})
        players = allk.get(cid, {})
        unique_players.update(players)
        total_games += meta.get("games", 0)
        active = meta.get("active", True)
        active_count += 1 if active else 0
        infos.append((cid, meta, players, active))
    infos.sort(key=lambda x: (-x[1].get("games", 0), x[1].get("title", "")))

    if flt not in ADMIN_VIEWS:
        flt = "all"
    if flt == "active":       # bot abhi group me hai (jahan game chal raha hai ya khele ja chuke hain)
        view = [i for i in infos if i[3]]
    elif flt == "removed":    # bot add hua tha, phir remove kar diya gaya
        view = [i for i in infos if not i[3]]
    else:
        view = infos
    pages = max(1, -(-len(view) // ADMIN_PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    chunk = view[page * ADMIN_PAGE_SIZE:(page + 1) * ADMIN_PAGE_SIZE]

    header = (
        "👑 <b>ADMIN PANEL</b>\n"
        "━━━━━━━━━━━━━━━━\n"
        f"👥 Total Members: <b>{len(unique_players)}</b> <i>(jinhone game khela)</i>\n"
        f"🏘 Groups: <b>{len(chat_ids)}</b> <i>(abhi active: {active_count})</i>\n"
        f"🎮 Total Games: <b>{total_games}</b>\n"
        "━━━━━━━━━━━━━━━━"
        + f"\n🔎 View: <b>{ADMIN_VIEWS[flt]}</b> ({len(view)})"
        + (f"\n📄 Page {page + 1}/{pages}" if pages > 1 else "")
    )

    def build(max_players):
        parts = []
        for n, (cid, meta, players, active) in enumerate(chunk, start=page * ADMIN_PAGE_SIZE + 1):
            title = html.escape(meta.get("title", "Unknown"))
            uname = meta.get("username")
            if uname:
                name_line = f'<a href="https://t.me/{html.escape(uname)}">{title}</a> · @{html.escape(uname)}'
            else:
                name_line = f"<b>{title}</b>"
            status = "✅ bot is in group" if active else "🚫 bot removed"
            if int(cid) in games:
                status += " · 🔴 LIVE game"
            block = (
                f"<b>#{n}</b> 📌 {name_line}\n"
                f"🆔 <code>{cid}</code> · {status}\n"
                f"🎮 Games: {meta.get('games', 0)} · 👥 Players: {len(players)}"
            )
            rows = sorted(players.items(), key=lambda kv: -kv[1].get("points", 0))
            for uid, e in rows[:max_players]:
                block += f"\n   • {html.escape(e['name'][:30])} — <code>{uid}</code> — {e.get('points', 0)} pts"
            if len(rows) > max_players:
                block += f"\n   … +{len(rows) - max_players} more"
            parts.append(block)
        return header + "\n\n" + "\n\n".join(parts) if parts else header

    if not chunk:
        return header + "\n\n😴 No groups in this view yet.", page, pages
    text = build(10)
    for cap in (5, 3, 1, 0):          # message 4096 limit se bada ho to players ki list chhoti karte jao
        if len(text) <= 3900:
            break
        text = build(cap)
    return text, page, pages


# =====================================================================
#                            TEXTS (Hinglish / English)
# =====================================================================
T = {
    "hi": {
        "lobby": "🎮 <b>Guess The Statement</b> shuru!\n\nJoin karne ke liye /join dabao. Time: {join} second.\nMinimum {minp} players chahiye.\n\nHar player ek baar target banega, to sabki baari aayegi! 🔥",
        "no_open": "Abhi koi game join ke liye open nahi hai. /game se start karo.",
        "already_joined": "abey konse nashe kar rakhe hai ...? jab uper already join kar liya fir bhi /join pe click kar raha/rahi ,  saste nashe chor de burh....🖕",
        "joined": "✅ {name} Join Ho Gaya/Gayi , Ab Total Player : {n}",
        "running": "Is group me game pehle se chal raha hai!",
        "warn30": "⏳ Are or koi jinda hai tohh /join kar loh warna eaisa shraap dunga ki subhe hugte time nonstep lossee motion ho jaaayege ",
        "not_enough": "❌ Sirf {n} player join hue. Minimum {minp} chahiye. Game cancel.",
        "started": "🚀 <b>Game shuru!</b>\n\nPlayers ({total}):\n{plist}\n\nTotal <b>{total} rounds</b> honge — har player ek baar target banega.",
        "round_ann": "🎯 <b>Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nNeeche button dabake mere DM me aao aur target ke liye statement do.\n⏱ Tumhare paas {secs} second hain.",
        "btn_dm": "✍️ DM me statement do",
        "dm_prompt": "🎯 Round {n} ka target hai: <b>{target}</b>\n\n📝 Type: <b>{stype}</b> — {desc}\n\nUske baare me ek statement likh ke bhejo (1 message, {secs} sec ke andar).\nExample: '{example}'",
        "dm_not_giver": " hehehehehehe....... 🤭🤭 , tu hi hai target aww.... ",
        "dm_already": "abe mental insaan tu statment de chuka/chuki ja chal group me ja wapes... chal hurrrrrr ✅",
        "stmt_got": "✅ Statement mil gaya! Ab group me wapas jao.",
        "stmt_bad": "🚫 beta gaali or galat sabad allowed nahi hai chupchap sidhi simple bhasa me likh leeee",
        "dm_back": "👍 Ab group me wapas jao, guess shuru ho raha hai!",
        "dm_remind": "⏰abe sogaya/sogayi kya ? jaldi likh statment sirf 30 second bache hai jaldi likhoooo",
        "skip": "❌ Round {n}: kaafi statements nahi aaye. Ye round skip.",
        "stmts_header": "📜 <b>Round {n} — Statements:</b>",
        "guess_prompt": "{target}, ab guess karo ki kaun si statement kisne boli! 👇\n(Result round khatam hone ke baad milega 🤐)",
        "question": "❓ Statement <b>#{i}</b> kisne boli?",
        "locked": "🔒 Statement #{i}: jawab lock ho gaya. Result round ke baad milega!",
        "locked_alert": "Jawab lock ho gaya 🔒",
        "only_target": "abey apni baari me guess kar lena ulle ke pathe/pathi .badi jaldi hai teri baari aayegi tab dekhege nashediii ! 🎯",
        "round_over": "Ye round khatam ho chuka hai.",
        "opt_gone": "Ye option ab available nahi hai.",
        "timeup": "⌛ Time khatam!",
        "res_header": "🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{target}</b>",
        "res_item": "{mark} <b>#{i}</b> {text}\n✍️ Likha tha: <b>{author}</b>\n🎯 Guess: {guess}",
        "no_guess": "koi guess nahi",
        "res_summary": "⭐ {target} ne <b>{right}/{total}</b> sahi kiye → <b>+{pts} points</b>",
        "bonus_line": "🎁 Perfect round bonus: +{b}",
        "fooled_line": "🦊 Target ko chakma diya: {names} (+{p} each)",
        "react_prompt": "❤️ Kaunsi statement sabse best thi? Heart wale button pe vote karo! ({secs} sec)",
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
        "wyr_q": "🤔 Aap kya choose karoge?",
        "wyr18_q": "🔞 18+ — Aap kya choose karoge?",
        "lobby_hard": "🔥 <b>Guess The Statement — HARD MODE</b> shuru!\n\nJoin karne ke liye /join dabao. Time: {join} second.\nMinimum {minp} players chahiye.\n\n⚡ Har player target ke liye <b>2 statements</b> dega ({hsecs} sec)\n🔀 Saari statements mix hongi\n🎯 Har naam ko <b>2 baar</b> choose karna padega\n🎁 Saare guess sahi = <b>+5 bonus</b>\n\nHar player ek baar target banega! 🔥",
        "round_ann_hard": "🔥 <b>HARD Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nNeeche button dabake mere DM me aao aur target ke liye <b>2 statements</b> do.\n⏱ Tumhare paas {secs} second hain.",
        "dm_prompt_hard": "🎯 Round {n} ka target hai: <b>{target}</b>\n\n🔥 HARD MODE — statement <b>{k}/2</b>\n📝 Type: <b>{stype}</b> — {desc}\n\nUske baare me statement #{k} likh ke bhejo (1 message, {secs} sec ke andar).\nExample: '{example}'",
        "stmt_got_1": "✅ 1st statement mil gaya! Ab 2nd statement bhejo 👇",
        "stmt_got_2": "✅ Dono statements mil gaye! Ab group me wapas jao.",
        "rate_f1": "🛰 {name} ka aura scan ho raha hai…\n<code>▰▱▱▱▱▱▱▱▱▱</code>",
        "rate_f2": "🧬 Game stats padh raha hoon…\n<code>▰▰▰▱▱▱▱▱▱▱</code>",
        "rate_f3": "📡 Vibes analyze ho rahi hain…\n<code>▰▰▰▰▰▰▱▱▱▱</code>",
        "rate_f4": "🧾 Report generate ho rahi hai…\n<code>▰▰▰▰▰▰▰▰▰▱</code>",
        "rate_best": "💪 Sabse strong: {t} ({s}/10)",
        "rate_weak": "⚠️ Sudhaar chahiye: {t} ({s}/10)",
        "rate_note_stats": "📊 Kuch ratings aapke real game stats se nikli hain",
        "rate_note_daily": "🔁 Aura roz refresh hota hai",
        "rate": "🧾 <b>LIVE AURA REPORT</b>\n👤 {name}  ·  🆔 #{rid}\n{line}\n{lines}\n{line}\n🏆 <b>Overall: {avg}/10</b>  ·  ✨ Aura {aura}%\n<code>{abar}</code>\n🏷 <b>{title}</b>\n\n{insights}\n💬 {comment}\n\n{note}\n🕒 {time} IST",
        "fee_none": "Abhi is group me koi game nahi chal raha.",
        "fee_notin": "Tum is game me ho hi nahi 😅",
        "fee_done": "🏃 {name} game chhod ke bhaag gaya/gayi! Ab total player : {n}",
        "out_denied": "Sirf game creator ya group admin kisi ko bahar nikal sakta hai.",
        "out_usage": "Kisi player ke message pe reply karke /out likho, ya /out @username likho.",
        "out_notfound": "Ye player is game me nahi mila.",
        "out_done": "🚫 {name} ko {by} ne game se bahar nikal diya! Ab total player : {n}",
        "few_left": "😬 Players kam reh gaye (minimum 3 chahiye), game band!",
        "target_left": "🚪 Target {name} game chhod gaya! Ye round skip.",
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
        "dm_prompt": "🎯 Round {n} target: <b>{target}</b>\n\n📝 Type: <b>{stype}</b> — {desc}\n\nSend one statement about them (1 message, within {secs} sec).\nExample: '{example}'",
        "dm_not_giver": "You don't need to submit a statement right now (you are the target, or the time is up).",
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
        "react_prompt": "❤️ Which statement was the best? Vote with the heart buttons! ({secs} sec)",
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
        "wyr_q": "🤔 Would you rather...?",
        "wyr18_q": "🔞 18+ — Would you rather...?",
        "lobby_hard": "🔥 <b>Guess The Statement — HARD MODE</b> is starting!\n\nSend /join to play. Time: {join} seconds.\nMinimum {minp} players needed.\n\n⚡ Every player writes <b>2 statements</b> about the target ({hsecs} sec)\n🔀 All statements get mixed together\n🎯 Every name must be picked <b>twice</b>\n🎁 All guesses correct = <b>+5 bonus</b>\n\nEvery player becomes the target once! 🔥",
        "round_ann_hard": "🔥 <b>HARD Round {n}/{total}</b> — the target is chosen! (the name is shown only in DM 🤫)\n📝 Type: <b>{stype}</b>\n\n{tags}\n\nTap the button below, open my DM and send <b>2 statements</b> about the target.\n⏱ You have {secs} seconds.",
        "dm_prompt_hard": "🎯 Round {n} target: <b>{target}</b>\n\n🔥 HARD MODE — statement <b>{k}/2</b>\n📝 Type: <b>{stype}</b> — {desc}\n\nSend statement #{k} about them (1 message, within {secs} sec).\nExample: '{example}'",
        "stmt_got_1": "✅ 1st statement received! Now send the 2nd one 👇",
        "stmt_got_2": "✅ Both statements received! Now head back to the group.",
        "rate_f1": "🛰 Scanning {name}'s aura…\n<code>▰▱▱▱▱▱▱▱▱▱</code>",
        "rate_f2": "🧬 Reading game stats…\n<code>▰▰▰▱▱▱▱▱▱▱</code>",
        "rate_f3": "📡 Analyzing the vibes…\n<code>▰▰▰▰▰▰▱▱▱▱</code>",
        "rate_f4": "🧾 Generating the report…\n<code>▰▰▰▰▰▰▰▰▰▱</code>",
        "rate_best": "💪 Strongest: {t} ({s}/10)",
        "rate_weak": "⚠️ Needs work: {t} ({s}/10)",
        "rate_note_stats": "📊 Some ratings come from your real game stats",
        "rate_note_daily": "🔁 Your aura refreshes daily",
        "rate": "🧾 <b>LIVE AURA REPORT</b>\n👤 {name}  ·  🆔 #{rid}\n{line}\n{lines}\n{line}\n🏆 <b>Overall: {avg}/10</b>  ·  ✨ Aura {aura}%\n<code>{abar}</code>\n🏷 <b>{title}</b>\n\n{insights}\n💬 {comment}\n\n{note}\n🕒 {time} IST",
        "fee_none": "There's no game running in this group right now.",
        "fee_notin": "You're not in this game 😅",
        "fee_done": "🏃 {name} left the game! Players left: {n}",
        "out_denied": "Only the game creator or a group admin can remove a player.",
        "out_usage": "Reply to a player's message with /out, or use /out @username.",
        "out_notfound": "That player isn't in this game.",
        "out_done": "🚫 {name} was removed from the game by {by}! Players left: {n}",
        "few_left": "😬 Not enough players left (minimum 3), the game is over!",
        "target_left": "🚪 Target {name} left the game! Skipping this round.",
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
    "6️⃣ Results are revealed only after the round ends. Everyone can vote ❤️ for the best statement\n"
    "7️⃣ Every player becomes the target once. At the end I show the full leaderboard 🏆\n\n"
    "<b>Points</b>\n"
    "• Each correct guess: +2 for the target\n"
    "• All guesses correct: +2 bonus\n"
    "• If the target guesses wrong, the writer gets +1 for fooling them 🦊\n\n"
    "<b>Commands</b>\n"
    "/game — start a new game (in a group)\n"
    "/hardgame — HARD mode: 2 statements each, every name picked twice, +5 bonus for a perfect round\n"
    "/join — join the game\n"
    "/cancel — stop the game (starter or admin)\n"
    "/fee — quit the running game\n"
    "/out — remove a player (creator/admin: reply to them or /out @username)\n"
    "/settings — change group settings (admins)\n"
    "/leaderboard — group leaderboard (overall / today / this week)\n"
    "/mystats — your personal stats and badges\n"
    "/dicebonus — roll a dice for free points (once every 24 hours)\n"
    "/topplayers — highest scorers across all groups\n"
    "/topgroup — groups with the most games played\n"
    "/truth, /dare — truth or dare\n"
    "/wyr — would you rather poll\n"
    "/wyr18plus — 🔞 18+ would you rather poll (adults only)\n"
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
        "Aapne kabhi kisi dost ka secret kisi aur ko bataya hai? Kiska?",
        "Aapki life ka sabse bada 'kaash' kya hai?",
        "Aapne kabhi kisi ko bina wajah ignore kiya hai? Kyun?",
        "Aapki gallery me sabse zyada kis cheez ki photos hain?",
        "Agar ek din ke liye kisi aur ki life jee sakte to kiski jeete?",
        "Aapne last time kisse sorry bola tha aur kyun?",
        "Aapka sabse bada talent kya hai jo kisi ko nahi pata?",
        "Kabhi kisi ko impress karne ke liye jhooth bola hai? Kya bola tha?",
        "Aapko kaun si baat sunke sabse zyada gussa aata hai?",
        "Kabhi kisi ka pen ya charger lekar wapas nahi diya? Kiska?",
        "Aap kis cheez ke bina ek din bhi nahi reh sakte?",
        "Aapko kisi ne kaun si sabse bekar nickname di thi?",
        "Aapne kaun si movie dekhke roya tha?",
        "Aapne kabhi shaadi me bina bulaye khana khaya hai?",
        "Aapki sabse bekar haircut kaun si thi?",
        "Teacher ya boss se kabhi kaun sa sabse bada bahana banaya hai?",
        "Bachpan me aap kis hero ya heroine jaisa banna chahte the?",
        "Aapka sabse bada phone addiction kya hai: reels, games ya chat?",
        "Kabhi kisi ko galti se galat message bheja hai? Kya tha?",
        "Aapne apni sabse badi galti se kya seekha?",
        "Raat ko akele aap kis cheez se darte ho?",
        "Is group me kaun sabse natkhat lekin pyara hai?",
        "Kabhi kisi ko dekh ke rasta badal diya hai? Kyun?",
        "Kya aap ek hafte ke liye phone chhod sakte ho? Sach batao!",
        "Aapke dost aapko sabse zyada kis baat pe tease karte hain?",
        "Aap kaunsi cheez baar-baar dekhna pasand karte ho (show, reel ya movie)?",
        "Kabhi khana jalaya ya bigada hai? Kya bana rahe the?",
        "Aap kis baat pe sabse zyada hanste ho jo doosron ko funny nahi lagti?",
        "Kabhi galat number pe call ya message kiya hai? Kya hua tha?",
        "Aapki kaun si cheez hai jo aap kisi ke saath share nahi karte?",
        "Aap khud ko kis cheez me sabse kamzor maante ho?",
        "Agar aapko 1 crore mile to pehla kharcha kis par karoge?",
        "Kabhi kisi ka birthday bhool ke baad me jhooth bola hai?",
        "Aap friend group me kaunsa role nibhate ho: funny, chup ya gyaani?",
        "Kabhi mirror ke saamne acting ya dance kiya hai?",
        "Aapko kaun si purani yaad sabse zyada hasati hai?",
        "Aapne aaj tak ki sabse overpriced cheez kaun si kharidi hai?",
        "Kabhi exam me kuch aisa likha jo sirf aap hi samajh sake?",
        "Aapki sabse badi quality aur sabse badi kamzori kya hai?",
        "Kabhi 'main busy hoon' bolke ghar baithe kuch nahi kiya hai?",
        "Aaj aapne sabse chhota jhooth kaun sa bola hai?",
        "Aapko sabse bewakoof cheez se kab darr laga tha?",
        "Aapka sabse bekaar talent kaun sa hai?",
        "Aapka favourite teacher kaun tha aur kyun?",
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
        "Have you ever told someone else a friend's secret? Whose?",
        "What's the biggest 'I wish I had' of your life?",
        "Have you ever ignored someone for no reason? Why?",
        "What do you have the most photos of in your gallery?",
        "If you could live one day as anyone else, who would it be?",
        "Who did you last say sorry to, and why?",
        "What's a hidden talent nobody knows about?",
        "Have you ever lied to impress someone? What was it?",
        "What makes you angriest when you hear it?",
        "Have you ever borrowed a pen or charger and never returned it? From whom?",
        "What's one thing you can't live without for even a day?",
        "What's the worst nickname someone gave you?",
        "Which movie made you cry the most?",
        "Have you ever eaten at a wedding without being invited?",
        "What's your worst haircut ever?",
        "What's the best excuse you've ever made to a teacher or boss?",
        "Which actor did you want to be like when you were a kid?",
        "What's your biggest phone addiction: reels, games or chats?",
        "Have you ever sent a message to the wrong person? What was it?",
        "What did you learn from your biggest mistake?",
        "What scares you the most when you're alone at night?",
        "Who in this group is the naughtiest but cutest?",
        "Have you ever changed your route to avoid someone? Why?",
        "Could you stay away from your phone for a week? Be honest!",
        "What do your friends tease you about the most?",
        "What do you love watching again and again (show, reel, movie)?",
        "Have you ever burned or ruined food? What were you cooking?",
        "What do you laugh at that nobody else finds funny?",
        "Have you ever called or texted a wrong number? What happened?",
        "What's one thing you never share with anyone?",
        "What do you think is your weakest point?",
        "If you got 1 crore, what's the first thing you'd buy?",
        "Have you ever forgotten someone's birthday and lied about it?",
        "Which role do you play in a friend group: the funny one, the silent one or the wise one?",
        "Have you ever acted or danced in front of the mirror?",
        "Which old memory makes you laugh the most?",
        "What's the most overpriced thing you've ever bought?",
        "Have you ever written something in an exam that only you could understand?",
        "What's your biggest strength and your biggest weakness?",
        "Have you ever said you were busy when you were just sitting at home?",
        "What's the smallest lie you told today?",
        "What's the silliest thing you've ever been scared of?",
        "What's your most useless skill?",
        "Who was your favourite teacher and why?",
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
        "Apne last 5 emojis se ek chhoti si kahani banao.",
        "Group me 'Mujhe maaf karo' ko 3 alag styles me likho.",
        "Kisi ek member ke liye chhota sa gaana ya jingle banao aur voice note bhejo.",
        "Agle 5 minute har message me kisi movie ka naam use karo.",
        "Apna current wallpaper group me bhejo (agar share karne layak ho).",
        "Group ke kisi member ko 3 emojis me describe karo.",
        "Apna sabse purana saved meme group me bhejo.",
        "30 second me jitne jaanwaron ki awaaz nikaal sako, voice note me nikaalo.",
        "Apna naam ulta likho aur group ko padhne ko bolo.",
        "Ek tongue twister likho aur dekho group me kaun sabse tez bolta hai.",
        "Agle 3 messages sirf shayari ya rhyme me bhejo.",
        "Apne favourite khane ka review news anchor ki tarah voice note me do.",
        "Kisi member ko tag karke ek compliment aur ek insult-free roast do.",
        "Apni 'filmy entry' ka description likho.",
        "Apni life ke baare me ek funny 'Breaking News' banao.",
        "Agle 10 minute tak group ke har message pe ek emoji reaction do.",
        "Apne favourite gaane ki 2 line gaao (voice note).",
        "Kisi member ke naam ka funny acronym banao.",
        "Apna dream vacation 5 emojis me describe karo.",
        "Group ke kisi member ki 'superhero' identity banao: naam aur power.",
        "'Namaste doston!' ko 3 emotions me bolo: khush, gussa aur rota hua (voice note).",
        "Aaj ka apna mood ek meme ya GIF se batao.",
        "Agle 5 minute har sentence ke end me 'ji' lagao.",
        "Group me ek quiz question poochho aur dekho kaun sabse pehle jawab deta hai.",
        "Apne naam ke pehle letter se shuru hone wale 5 shabd jitna jaldi ho sake likho.",
        "Group ki sabse funny baat jo aaj tak hui, ek line me likho.",
        "Group me 'Boss mode on' likho aur agle 5 minute boss ki tarah baat karo.",
        "Kisi member ko tag karke usse ek dare do.",
        "Apni sabse achi (clean) pick-up line group me sunao.",
        "Ek horror kahani sirf 2 line me likho.",
        "Group ke liye ek motivational quote filmy style me likho.",
        "Apni subah ki routine 3 emojis me batao.",
        "Kisi member ke style me group me 'Good night' likho.",
        "Apne phone ki battery % batao aur uska funny reason likho.",
        "Apne favourite movie ka dialogue kisi dost ke naam ke saath badal ke likho.",
        "3 line ka 'thank you' speech do jaise award jeet liya ho.",
        "Ek riddle banao jiska jawab 'phone' ho.",
        "Apne bachpan ki sabse funny yaad group me likho.",
        "Group me sabse pehle 'Hello' likhne wale ko 'Hero of the Day' bolo.",
        "Agle 3 minute sabko 'Sir' ya 'Madam' lagake bulao.",
        "Kisi member ko 'Employee of the Month' award do aur reason batao.",
        "Apna sabse purana song jo aapne suna ho uska naam batao.",
        "Group me ek funny 'Wanted' poster ka description likho (kisi dost ka).",
        "5 second me apni sabse acchi smile wali photo ya selfie bhejo.",
        "Aaj ki date ko ek filmy dialogue ke saath likho.",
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
        "Make up a tiny story using your last 5 emojis.",
        "Write 'Please forgive me' in 3 different styles.",
        "Make up a short jingle for one member and send it as a voice note.",
        "Use a movie name in every message for the next 5 minutes.",
        "Send your current wallpaper to the group (if it's shareable).",
        "Describe a group member using only 3 emojis.",
        "Send the oldest meme saved on your phone.",
        "Make as many animal sounds as you can in 30 seconds (voice note).",
        "Write your name backwards and ask the group to read it out.",
        "Write a tongue twister and see who in the group says it fastest.",
        "Send your next 3 messages as poetry or rhymes.",
        "Review your favourite food like a news anchor (voice note).",
        "Tag someone and give them one compliment and one insult-free roast.",
        "Describe your 'movie hero entry' in a few lines.",
        "Write a funny 'Breaking News' headline about your life.",
        "React with an emoji to every group message for the next 10 minutes.",
        "Sing two lines of your favourite song (voice note).",
        "Make a funny acronym out of a member's name.",
        "Describe your dream vacation using 5 emojis.",
        "Create a superhero identity for a member: name and power.",
        "Say 'Hello friends!' in 3 moods: happy, angry and crying (voice note).",
        "Show your mood today with a meme or GIF.",
        "End every sentence with 'sir' for the next 5 minutes.",
        "Ask the group a quiz question and see who answers first.",
        "Write 5 words that start with the first letter of your name as fast as you can.",
        "Write the funniest thing that ever happened in this group in one line.",
        "Type 'Boss mode on' and talk like a boss for the next 5 minutes.",
        "Tag a member and give them a dare.",
        "Share your best (clean) pick-up line with the group.",
        "Write a horror story in just 2 lines.",
        "Write a motivational quote in a dramatic movie style.",
        "Describe your morning routine using 3 emojis.",
        "Write 'Good night' in the style of another member.",
        "Tell the group your phone battery % and a funny reason for it.",
        "Rewrite your favourite movie dialogue with a friend's name in it.",
        "Give a 3-line 'thank you' speech as if you just won an award.",
        "Make up a riddle whose answer is 'phone'.",
        "Share the funniest memory from your childhood.",
        "Call the first person who types 'Hello' the 'Hero of the Day'.",
        "Address everyone as 'Sir' or 'Madam' for the next 3 minutes.",
        "Give a member the 'Employee of the Month' award and explain why.",
        "Name the oldest song you remember listening to.",
        "Write a funny 'WANTED' poster description for a friend.",
        "Send your best smiling selfie within 5 seconds.",
        "Write today's date along with a filmy dialogue.",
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
        ("Hamesha 1 ghanta jaldi uthna", "Hamesha 1 ghanta late sona"),
        ("Bina AC ke garmi me rehna", "Bina heater ke sardi me rehna"),
        ("Har din same khana khana", "Har din alag par bekar khana"),
        ("Kabhi galti na karna", "Kabhi bimar na padna"),
        ("Sirf gaane sun pana", "Sirf movies dekh pana"),
        ("1 lakh abhi lena", "50% chance me 5 lakh milna"),
        ("Hamesha train me safar", "Hamesha flight me safar"),
        ("Har kisi ka naam yaad rakhna", "Har joke ka punchline yaad rakhna"),
        ("Kabhi line me khade na hona", "Kabhi traffic me na phasna"),
        ("Phone hamesha 100% charged", "Internet hamesha super fast"),
        ("Roz masala chai", "Roz cold coffee"),
        ("Ek din ke liye raja banna", "Ek din ke liye filmy hero banna"),
        ("Ek hafte bina phone ke jungle me", "Ek din bina khane ke ghar par"),
        ("Hamesha sahi time pe pahunchna", "Hamesha sahi jawab dena"),
        ("Past ki ek galti theek karna", "Future ki ek baat jaan lena"),
        ("Sabko bina bole samajh jana", "Sabko bolke samjha pana"),
        ("Hamesha mithaai khana", "Hamesha chaat khana"),
        ("Roz subah dance karna", "Roz raat ko gaana gaana"),
        ("Sirf ek bhasha me baat karna", "Roz nayi bhasha ke 5 shabd seekhna"),
        ("Ghar se door bade shehar me rehna", "Chhote shehar me family ke paas rehna"),
        ("Bina sabun ke nahana", "Bina brush ke daant saaf karna"),
        ("Hamesha sabse aage baithna", "Hamesha sabse peeche baithna"),
        ("Duniya ka sabse bada mall", "Duniya ki sabse badi library"),
        ("Time ko rok pana", "Time ko tez kar pana"),
        ("Har raat 12 ghante sona", "Sirf 4 ghante sona par fresh rehna"),
        ("Apni photo sabse acchi aana", "Apni awaaz sabse achi hona"),
        ("Hamesha khud khana banana", "Hamesha bahar ka khana khana"),
        ("Ek din ke liye gayab hona", "Ek din ke liye sabki baat sun lena"),
        ("Free movie tickets for life", "Free pizza for life"),
        ("Bike par lamba safar", "Car me lamba safar"),
        ("Sirf subah ke kaam karna", "Sirf raat ke kaam karna"),
        ("Hamesha hasi aana", "Hamesha neend aana"),
        ("Phone ki screen toot jana", "Phone ki battery bahut jaldi khatam hona"),
        ("Group me sabse funny hona", "Group me sabse smart hona"),
        ("Hamesha mausam barish ka", "Hamesha mausam suhana"),
        ("Dost ka secret rakhna", "Dost ko sach batana"),
        ("Bahut tez daudna", "Bahut oonchi kudna"),
        ("Sabke saamne gaana gaana", "Sabke saamne naachna"),
        ("Hamesha sabki help karna", "Hamesha apna kaam pehle karna"),
        ("Bachpan me wapas jana", "Seedha budhape me jana"),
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
        ("Wake up 1 hour early every day", "Sleep 1 hour late every day"),
        ("Live without AC in summer", "Live without a heater in winter"),
        ("Eat the same food every day", "Eat a different but bad meal every day"),
        ("Never make a mistake", "Never fall sick"),
        ("Only be able to listen to songs", "Only be able to watch movies"),
        ("Get 1 lakh right now", "Have a 50% chance to get 5 lakh"),
        ("Travel only by train", "Travel only by flight"),
        ("Remember everyone's name", "Remember every joke's punchline"),
        ("Never stand in a queue", "Never get stuck in traffic"),
        ("Have a phone that's always 100% charged", "Have super fast internet always"),
        ("Drink masala chai every day", "Drink cold coffee every day"),
        ("Be a king for a day", "Be a movie hero for a day"),
        ("Spend a week in a jungle without a phone", "Spend a day at home without food"),
        ("Always reach on time", "Always give the right answer"),
        ("Fix one mistake from your past", "Know one thing about your future"),
        ("Understand everyone without words", "Explain anything perfectly in words"),
        ("Eat only sweets forever", "Eat only chaat forever"),
        ("Dance every morning", "Sing every night"),
        ("Speak only one language", "Learn 5 words of a new language every day"),
        ("Live in a big city far from home", "Live in a small town near your family"),
        ("Take a bath without soap", "Brush without a toothbrush"),
        ("Always sit in the front row", "Always sit in the last row"),
        ("The biggest mall in the world", "The biggest library in the world"),
        ("Be able to pause time", "Be able to speed up time"),
        ("Sleep 12 hours every night", "Sleep only 4 hours but feel fresh"),
        ("Always look great in photos", "Always sound great when you sing"),
        ("Always cook for yourself", "Always eat outside"),
        ("Disappear for a day", "Hear everyone's thoughts for a day"),
        ("Free movie tickets for life", "Free pizza for life"),
        ("Take a long ride on a bike", "Take a long ride in a car"),
        ("Do all your work in the morning", "Do all your work at night"),
        ("Always feel like laughing", "Always feel sleepy"),
        ("Have your phone screen crack", "Have your phone battery die very fast"),
        ("Be the funniest in the group", "Be the smartest in the group"),
        ("Have rainy weather forever", "Have pleasant weather forever"),
        ("Keep a friend's secret", "Tell a friend the truth"),
        ("Run very fast", "Jump very high"),
        ("Sing in front of everyone", "Dance in front of everyone"),
        ("Always help everyone", "Always finish your own work first"),
        ("Go back to your childhood", "Jump straight to old age"),
    ],
}

WYR18 = {      # 🔞 /wyr18plus (sirf adults ke liye: romantic, thoda suggestive aur dark; koi explicit baat nahi)
    "hi": [
        ("Ex ka raat 2 baje 'hi' message", "Crush ka raat 2 baje 'hi' message"),
        ("Partner ke phone me raaz mil jana", "Partner ko aapke phone me raaz mil jana"),
        ("Hamesha single par bilkul free", "Committed par thoda control me"),
        ("Crush aapko friend zone kar de", "Aap kisi pyaare insaan ko friend zone karo"),
        ("Pehli date pe bill aap bharo", "Pehli date pe bill partner bhare"),
        ("Partner ka ex aapke group me", "Aapka ex partner ke group me"),
        ("Relationship me zyada jealousy", "Relationship me kam attention"),
        ("Surprise romantic dinner", "Surprise romantic trip"),
        ("Ek hi insaan se zindagi bhar pyaar", "Har saal naya pyaar, naya mazaa"),
        ("Partner ke ghar walon ko pehle impress karna", "Partner aapke ghar walon ko pehle impress kare"),
        ("Open relationship", "Strictly committed relationship"),
        ("Partner ka poora past jaan lena", "Partner ko aapka poora past pata chal jana"),
        ("Pehle kiss me awkward ho jana", "Pehle kiss se pehle nervous hokar bhaag jana"),
        ("Intimate mood me phone ring ho jana", "Intimate mood me koi room me aa jana"),
        ("Lights off wala romantic mood", "Candle light wala romantic mood"),
        ("Partner ke saath har raat cuddle", "Partner ke saath har subah chai date"),
        ("Partner aapse zyada kamaye", "Aap partner se zyada kamao"),
        ("Partner ko aapka sabse embarrassing raaz pata chale", "Partner ke dost ko aapka embarrassing raaz pata chale"),
        ("Partner ke liye chupke se trip plan karna", "Partner ke liye chupke se surprise party plan karna"),
        ("Lambe pyaar ke baad love marriage", "Arranged marriage aur baad me pyaar"),
        ("Party me drink karke funny ban jana", "Party me sober rehkar sabko sambhalna"),
        ("Har weekend raat bhar party", "Har weekend ghar pe cozy date night"),
        ("Weekend sirf partner ke saath", "Weekend sirf doston ke saath"),
        ("Partner ke saath 24 ghante ek kamre me", "Partner se 1 hafte door par roz video call"),
        ("Long distance par 100% loyal", "Paas rehkar par thoda confusing"),
        ("Pehli nazar ka pyaar", "Dosti se hua pyaar"),
        ("Partner ki har baat pe jealous hona", "Partner ke jealous hone par chill rehna"),
        ("Hamesha pehle message karne wala", "Hamesha message ka intezaar karne wala"),
        ("Apni maut ki date jaanna", "Apni maut ka tareeka jaanna"),
        ("Ek raaz jaan lena jo sab badal de", "Ek raaz se hamesha anjaan rehna"),
        ("Sab kuch hamesha yaad rakhna", "Sab kuch ek din me bhool jana"),
        ("Hamesha sach bolkar logon ko dukh dena", "Hamesha jhooth bolkar sabko khush rakhna"),
        ("Sabko aapki sabse buri adat pata ho", "Sabko aapka sabse bada raaz pata ho"),
        ("Ek din ke liye sabke mann ki baat sun pana", "Ek din ke liye kisi ki bhi aankhon se duniya dekhna"),
        ("Doston ke saamne search history khul jana", "Ghar walon ke saamne gallery khul jana"),
        ("Pyaar me dhokha khana par bahut seekhna", "Kabhi pyaar na milna par shanti se rehna"),
        ("Ek baar dil tootna par lesson milna", "Dil tootne se bachna par kuch na seekhna"),
        ("Kisi ko dhokha dena par kabhi pakde na jana", "Dhokha khana aur poora sach pata chal jana"),
        ("Crush ko aapka guilty secret pata chale", "Boss ko aapka guilty secret pata chale"),
        ("Pyaari par boring zindagi", "Risky par exciting zindagi"),
    ],
    "en": [
        ("Get a 2 AM 'hi' from your ex", "Get a 2 AM 'hi' from your crush"),
        ("Find secrets on your partner's phone", "Your partner finds secrets on your phone"),
        ("Stay single but totally free", "Be committed but a little controlled"),
        ("Your crush friend-zones you", "You friend-zone someone sweet"),
        ("Pay the bill on the first date", "Your partner pays on the first date"),
        ("Your partner's ex is in your friend group", "Your ex is in your partner's friend group"),
        ("A relationship with more jealousy", "A relationship with less attention"),
        ("A surprise romantic dinner", "A surprise romantic trip"),
        ("One true love for your whole life", "A new love every year"),
        ("Impress your partner's family first", "Your partner impresses your family first"),
        ("An open relationship", "A strictly committed relationship"),
        ("Know your partner's entire past", "Your partner knows your entire past"),
        ("Be awkward at your first kiss", "Get too nervous and run away before your first kiss"),
        ("Your phone rings during an intimate moment", "Someone walks in during an intimate moment"),
        ("Romantic mood with lights off", "Romantic mood with candle light"),
        ("Cuddle with your partner every night", "Have a chai date with your partner every morning"),
        ("Your partner earns more than you", "You earn more than your partner"),
        ("Your partner learns your most embarrassing secret", "Your partner's friend learns your embarrassing secret"),
        ("Secretly plan a trip for your partner", "Secretly plan a surprise party for your partner"),
        ("Love marriage after a long romance", "Arranged marriage with love coming later"),
        ("Get drunk and become the funny one at a party", "Stay sober and take care of everyone at a party"),
        ("Party all night every weekend", "A cozy date night at home every weekend"),
        ("Spend the weekend only with your partner", "Spend the weekend only with your friends"),
        ("Spend 24 hours in one room with your partner", "Stay apart for a week with daily video calls"),
        ("Long distance but 100% loyal", "Living close but a little confusing"),
        ("Love at first sight", "Love that grows from friendship"),
        ("Be jealous about everything your partner does", "Stay chill when your partner is jealous"),
        ("Always be the one who texts first", "Always be the one who waits for the text"),
        ("Know the date you'll die", "Know how you'll die"),
        ("Know one secret that changes everything", "Stay clueless about it forever"),
        ("Remember everything forever", "Forget everything in a day"),
        ("Always tell the truth and hurt people", "Always lie and keep everyone happy"),
        ("Everyone knows your worst habit", "Everyone knows your biggest secret"),
        ("Hear everyone's thoughts for a day", "See the world through anyone's eyes for a day"),
        ("Your search history gets exposed to friends", "Your gallery gets exposed to your family"),
        ("Get cheated on but learn a lot", "Never find love but live in peace"),
        ("Have your heart broken once but learn a lesson", "Stay safe from heartbreak but learn nothing"),
        ("Cheat and never get caught", "Be cheated on and learn the whole truth"),
        ("Your crush learns your guilty secret", "Your boss learns your guilty secret"),
        ("A sweet but boring life", "A risky but exciting life"),
    ],
}

RATE_THINGS = {
    "hi": ["🔥 Swag", "🧠 Dimaag", "😎 Attitude", "🤝 Dosti", "👗 Style", "😂 Humor", "🎮 Gaming skills",
           "🍔 Khaane ka shauk", "😴 Neend", "🤳 Selfie game", "🌀 Overthinking", "💃 Dance skills",
           "🎤 Singing", "📱 Phone addiction", "⏰ Punctuality", "🧘 Chill level"],
    "en": ["🔥 Swag", "🧠 Brain power", "😎 Attitude", "🤝 Friendship", "👗 Style", "😂 Humor", "🎮 Gaming skills",
           "🍔 Love for food", "😴 Sleeping skills", "🤳 Selfie game", "🌀 Overthinking", "💃 Dance skills",
           "🎤 Singing", "📱 Phone addiction", "⏰ Punctuality", "🧘 Chill level"],
}
RATE_TITLES = {
    "hi": [
        ["Chhota Packet", "Newbie Warrior", "Abhi Seekh Raha Hai"],
        ["Chalta Phirta Banda", "Timepass Champion", "Average Joe"],
        ["Mast Mauli", "Chhupa Rustam", "Rangbaaz Player"],
        ["Legend Of The Group", "Full Power Hero", "Boss Level Insaan"],
    ],
    "en": [
        ["Rookie Mode", "Work In Progress", "Beginner Vibes"],
        ["Certified Average", "Chill Citizen", "Solid Mid"],
        ["Hidden Gem", "Main Character", "Smooth Operator"],
        ["Group Legend", "Absolute Boss", "Top-Tier Icon"],
    ],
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
    sent = []
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) + 2 > 3800:
            sent.append(await say(bot, chat_id, chunk))
            chunk = b
        else:
            chunk = f"{chunk}\n\n{b}" if chunk else b
    if chunk:
        sent.append(await say(bot, chat_id, chunk))
    return sent


def stmt_done(g, uid):
    """Is giver ne apni statement(s) de di hain? (/hardgame me 2 chahiye)"""
    if g.get("hard"):
        return len(g["statements"].get(uid, [])) >= 2
    return uid in g["statements"]


def stmts_complete(g):
    return all(stmt_done(g, u) for u in g["givers"])


def mix_items(items):
    """/hardgame: statements ko ek dam mix karo, ek hi bande ki statements pass-pass na aayein (jahan tak ho sake)."""
    items = list(items)
    for _ in range(300):
        random.shuffle(items)
        if all(items[i][0] != items[i + 1][0] for i in range(len(items) - 1)):
            break
    return items


def bump(g, uid, field, n=1):
    d = g["pstats"].setdefault(uid, {})
    d[field] = d.get(field, 0) + n


def gm(n):
    return f"{n} game" + ("" if n == 1 else "s")


def medal(i):
    return ["🥇", "🥈", "🥉"][i] if i < 3 else f"{i + 1}."


LINE = "━━━━━━━━━━━━━━━━"


def bar(pct, n=10):
    filled = max(0, min(n, round(pct / 100 * n)))
    return "▰" * filled + "▱" * (n - filled)


# =====================================================================
#                           GENERAL COMMANDS
# =====================================================================
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def help_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/start ke 'How To Play' button se /help wala text bhejta hai."""
    await update.callback_query.answer()
    await context.bot.send_message(update.effective_chat.id, HELP_TEXT, parse_mode=ParseMode.HTML)


GROUP_INTRO = (
    "🎯 <b>Guess The Statement</b>\n"
    "━━━━━━━━━━━━━━━━\n"
    "A fun group game where friends write <b>anonymous statements</b> about one player, "
    "and that player has to guess who wrote what!\n\n"
    "👥 Minimum 3 players\n"
    "🎯 Everyone becomes the target once\n"
    "❤️ Vote the best statement of every round\n"
    "🏆 Points, badges and leaderboards\n\n"
    "Tap <b>Play Game</b> below or send /game to start!\n"
    "Need the rules? Send /help 📖"
)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        if update.effective_chat.type in ("group", "supergroup") and not on_cooldown(update.effective_user.id, "gstart", 10):
            await update.message.reply_text(
                GROUP_INTRO, parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("▶️ Play Game", callback_data="again")]]),
            )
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
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Me To Your Group", url=f"https://t.me/{context.bot.username}?startgroup=true",
                                  api_kwargs={"style": "success"})],  # success = green button
            [
                InlineKeyboardButton("📢 Updates", url="https://t.me/OfficialCodingExpert"),
                InlineKeyboardButton("💬 Group", url="https://t.me/+b-OqgOZDmyUzODY1"),
            ],
            [InlineKeyboardButton("🤔 How To Play", callback_data="howto")],
        ])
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
    if stmt_done(g, user.id):
        await update.message.reply_text(tr(L, "dm_already"))
        return
    dm_map[user.id] = chat_id
    label, desc, example = STYPE_INFO[L][g["stype"]]
    if g.get("hard"):
        prompt = tr(L, "dm_prompt_hard", n=g["round"], target=html.escape(g["players"][g["target"]]),
                    k=len(g["statements"].get(user.id, [])) + 1, stype=label, desc=desc,
                    secs=HARD_STATEMENT_TIME, example=example)
    else:
        prompt = tr(L, "dm_prompt", n=g["round"], target=html.escape(g["players"][g["target"]]),
                    stype=label, desc=desc, secs=g["cfg"]["stime"], example=example)
    await update.message.reply_text(prompt, parse_mode=ParseMode.HTML)


async def dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = dm_map.get(user.id)
    g = games.get(chat_id) if chat_id else None
    if not g:
        await update.message.reply_text(
            "No game is waiting for your statement right now. Send /help to see how to play. 🎮"
        )
        return
    if g["phase"] != "statements" or user.id not in g["givers"]:
        return
    if not g.get("hard") and user.id in g["statements"]:
        return
    L = g["lang"]
    text = update.message.text.strip()[:300]
    if g["cfg"]["filter"] and has_bad_word(text):
        await update.message.reply_text(tr(L, "stmt_bad"))
        return
    if g.get("hard"):      # /hardgame: ek giver 2 statements deta hai
        lst = g["statements"].setdefault(user.id, [])
        if len(lst) >= 2:
            return
        lst.append(text)
        if len(lst) == 1:
            await update.message.reply_text(tr(L, "stmt_got_1"))
        else:
            await update.message.reply_text(tr(L, "stmt_got_2"))
            if stmts_complete(g):
                g["all_in"].set()
        return
    g["statements"][user.id] = text
    await update.message.reply_text(tr(L, "stmt_got"))
    if len(g["statements"]) == len(g["givers"]):
        g["all_in"].set()


# =====================================================================
#                        LEADERBOARD & STATS COMMANDS
# =====================================================================
PERIOD_TITLES = {"all": "Over All", "today": "Today", "week": "This Week"}


def lb_markup(period, page, pages):
    rows = [[
        InlineKeyboardButton("🏆 Over All", callback_data="lb:all:0"),
        InlineKeyboardButton("📅 Today", callback_data="lb:today:0"),
    ]]
    row2 = [InlineKeyboardButton("🗓 This Week", callback_data="lb:week:0")]
    if page > 0:
        row2.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"lb:{period}:{page - 1}"))
    if page < pages - 1:
        row2.append(InlineKeyboardButton("Next ➡️", callback_data=f"lb:{period}:{page + 1}"))
    rows.append(row2)
    return InlineKeyboardMarkup(rows)


def lb_text(rows, period, page=0, group_name=None):
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    start = page * PAGE_SIZE
    gname = f"{html.escape(group_name.upper())} " if group_name else ""
    title = (
        f"🏆 <b>{gname}GROUP LEADERBOARD</b>\n🗓 <i>{PERIOD_TITLES[period]}</i>"
        + (f"  ·  📄 Page {page + 1}/{pages}" if pages > 1 else "")
        + f"\n{LINE}\n\n"
    )
    if not rows:
        return title + "😴 No points scored in this period yet.\n\nPlay a game with /game!", page, pages
    lines = [
        f"{medal(start + i)} <b>{html.escape(r['name'])}</b>\n"
        f"      ⭐ <b>{r['points']}</b> pts  ·  🎮 {gm(r['games'])}"
        for i, r in enumerate(rows[start:start + PAGE_SIZE])
    ]
    return title + "\n".join(lines) + f"\n\n{LINE}\n👥 Players: <b>{len(rows)}</b>", page, pages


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
    text, page, pages = lb_text(rows, "all", 0, chat.title)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=lb_markup("all", page, pages))


async def lb_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    parts = q.data.split(":")
    period = parts[1] if len(parts) > 1 else ""
    if period not in PERIOD_TITLES:
        await q.answer()
        return
    try:
        page = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        page = 0
    chat = update.effective_chat
    try:
        rows = await asyncio.to_thread(_leaderboard_rows_sync, chat.id, period)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    await q.answer()
    text, page, pages = lb_text(rows, period, page, chat.title)
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=lb_markup(period, page, pages))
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
    await update.message.reply_text(
        stats_text(name_of(user), st), parse_mode=ParseMode.HTML, reply_markup=stats_markup(user.id)
    )


def stats_markup(uid):
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Refresh", callback_data=f"ms:{uid}")]])


def stats_text(name, st):
    games_n = max(st["games"], 1)
    win_pct = st["wins"] * 100 / games_n
    acc = st["right"] * 100 / st["asked"] if st["asked"] else 0
    badges = badges_of(st)
    badge_txt = "\n".join(badges) if badges else "None yet — keep playing! 💪"
    return (
        f"📊 <b>PLAYER STATS</b>\n"
        f"👤 <b>{html.escape(name)}</b>\n"
        f"{LINE}\n"
        f"⭐ Total Points: <b>{st['points']}</b>\n"
        f"🎮 Games Played: <b>{st['games']}</b>\n"
        f"🏘 Groups: <b>{st['groups']}</b>\n"
        f"{LINE}\n"
        f"👑 Wins: <b>{st['wins']}</b>  ({win_pct:.0f}% win rate)\n"
        f"<code>{bar(win_pct)}</code>\n"
        f"🎯 Correct Guesses: <b>{st['right']}/{st['asked']}</b>  ({acc:.0f}% accuracy)\n"
        f"<code>{bar(acc)}</code>\n"
        f"{LINE}\n"
        f"🔍 Perfect Rounds: <b>{st['perfect']}</b>\n"
        f"🦊 Fooled The Target: <b>{st['fooled']}</b>\n"
        f"😂 Statement Awards: <b>{st['funny']}</b>\n"
        f"{LINE}\n"
        f"🏅 <b>Badges ({len(badges)}/{len(BADGES)})</b>\n<blockquote expandable>{badge_txt}</blockquote>"
    )


async def mystats_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        owner = int(q.data.split(":")[1])
    except (ValueError, IndexError):
        await q.answer()
        return
    if q.from_user.id != owner:
        await q.answer("This is not your stats card. Send /mystats to get yours! 📊", show_alert=True)
        return
    if on_cooldown(owner, "statsr", 3):
        await q.answer("Wait a moment… ⏳")
        return
    await q.answer("🔄 Refreshing…")
    for frame in ("▰▱▱▱▱▱▱▱▱▱", "▰▰▰▰▱▱▱▱▱▱", "▰▰▰▰▰▰▰▱▱▱", "▰▰▰▰▰▰▰▰▰▰"):   # loading animation
        try:
            await q.edit_message_text(
                f"🔄 <b>Refreshing your stats…</b>\n\n<code>{frame}</code>", parse_mode=ParseMode.HTML
            )
        except Exception:
            pass
        await asyncio.sleep(0.4)
    try:
        st = await asyncio.to_thread(_user_stats_sync, owner)
    except Exception:
        logging.exception("mystats refresh failed")
        st = None
    if not st:
        try:
            await q.edit_message_text(
                "⚠️ Couldn't refresh right now. Try again!", reply_markup=stats_markup(owner)
            )
        except Exception:
            pass
        return
    try:
        await q.edit_message_text(
            stats_text(name_of(q.from_user), st), parse_mode=ParseMode.HTML, reply_markup=stats_markup(owner)
        )
    except Exception:
        pass


PAGE_SIZE = 10


def page_markup(prefix, page, pages, home=False):
    if pages <= 1:
        return None
    row = []
    if page > 0:
        row.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"{prefix}:{page - 1}"))
    if page < pages - 1:
        row.append(InlineKeyboardButton("Next ➡️", callback_data=f"{prefix}:{page + 1}"))
    rows = [row]
    if home and page > 0:   # 2nd page se aage: seedha pehle page par wapas
        rows.append([InlineKeyboardButton("🏠 Main Page", callback_data=f"{prefix}:0")])
    return InlineKeyboardMarkup(rows)


def tp_text(rows, page):
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    start = page * PAGE_SIZE
    lines = [
        f"{medal(start + i)} <b>{html.escape(r['name'])}</b>\n      ⭐ <b>{r['points']}</b> points"
        for i, r in enumerate(rows[start:start + PAGE_SIZE])
    ]
    head = "🌟 <b>TOP PLAYERS</b>\n🌍 <i>All Groups</i>" + (f"  ·  📄 Page {page + 1}/{pages}" if pages > 1 else "")
    return head + f"\n{LINE}\n\n" + "\n".join(lines), page, pages


def tg_text(rows, page):
    pages = max(1, -(-len(rows) // PAGE_SIZE))
    page = min(max(page, 0), pages - 1)
    start = page * PAGE_SIZE
    lines = []
    for i, r in enumerate(rows[start:start + PAGE_SIZE]):
        p = r["players"]
        lines.append(
            f"{medal(start + i)} <b>{html.escape(r['title'])}</b>\n"
            f"      🎮 {gm(r['games'])}  ·  👥 {p} player" + ("" if p == 1 else "s")
        )
    head = "🏘 <b>TOP GROUPS</b>\n🎮 <i>Most Games Played</i>" + (f"  ·  📄 Page {page + 1}/{pages}" if pages > 1 else "")
    return head + f"\n{LINE}\n\n" + "\n".join(lines), page, pages


async def topplayers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_players_sync, None)
    except Exception:
        logging.exception("topplayers failed")
        await update.message.reply_text("⚠️ Couldn't load top players right now, please try again later.")
        return
    rows = [r for r in rows if r["points"] > 0]
    if not rows:
        await update.message.reply_text("No points have been scored yet. Play a game with /game! 🎮")
        return
    text, page, pages = tp_text(rows, 0)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=page_markup("tp", page, pages, home=True))


async def topplayers_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        page = int(q.data.split(":")[1])
        rows = await asyncio.to_thread(_top_players_sync, None)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    rows = [r for r in rows if r["points"] > 0]
    if not rows:
        await q.answer()
        return
    text, page, pages = tp_text(rows, page)
    await q.answer()
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=page_markup("tp", page, pages, home=True))
    except Exception:
        pass


async def topgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "top", 5):
        return
    try:
        rows = await asyncio.to_thread(_top_groups_sync, None)
    except Exception:
        logging.exception("topgroup failed")
        await update.message.reply_text("⚠️ Couldn't load top groups right now, please try again later.")
        return
    if not rows:
        await update.message.reply_text("No games have been completed yet. Start with /game! 🎮")
        return
    text, page, pages = tg_text(rows, 0)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=page_markup("tg", page, pages))


async def topgroup_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        page = int(q.data.split(":")[1])
        rows = await asyncio.to_thread(_top_groups_sync, None)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    if not rows:
        await q.answer()
        return
    text, page, pages = tg_text(rows, page)
    await q.answer()
    try:
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=page_markup("tg", page, pages))
    except Exception:
        pass


async def dicebonus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if chat.type == "private":
        await update.message.reply_text("🎲 Free points are given inside groups. Send /dicebonus in your group!")
        return
    if on_cooldown(user.id, "dice", 3):
        return
    try:
        left = await asyncio.to_thread(_dice_claim_sync, user.id)
    except Exception:
        logging.exception("dice claim failed")
        await update.message.reply_text("⚠️ Couldn't check your bonus right now, please try again later.")
        return
    if left > 0:
        await update.message.reply_text(
            f"⏳ You already took your free points!\nCome back in <b>{left // 3600}h {(left % 3600) // 60}m</b> 🎲",
            parse_mode=ParseMode.HTML,
        )
        return
    await touch_group(chat)
    msg = await update.message.reply_dice(emoji="🎲")
    value = msg.dice.value
    await asyncio.sleep(4)   # dice ka animation khatam hone do
    try:
        new_badges = await asyncio.to_thread(_add_bonus_sync, chat.id, user.id, name_of(user), value)
    except Exception:
        logging.exception("dice bonus failed")
        try:
            await asyncio.to_thread(_dice_release_sync, user.id)
        except Exception:
            pass
        await update.message.reply_text("⚠️ Couldn't add your points. Please try again!")
        return
    text = (
        f"🎁 <b>FREE POINTS</b>\n{LINE}\n"
        f"🎲 {mention(user.id, name_of(user))} rolled a <b>{value}</b>!\n"
        f"⭐ <b>+{value} points</b> added to your score\n"
        f"⏳ Next free roll in 24 hours"
    )
    if new_badges:
        text += f"\n\n🏅 New badge: {', '.join(new_badges)}"
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


# =====================================================================
#                          ADMIN-ONLY COMMANDS
# =====================================================================
async def refresh_group_info(bot):
    """Jin groups ka username abhi tak save nahi hua unka title/username Telegram se le aata hai (public group link ke liye)."""
    try:
        groups = await asyncio.to_thread(_load_chat, GROUPS_KEY)
    except Exception:
        return
    for cid, meta in groups.items():
        if "username" in meta or not meta.get("active", True):
            continue
        try:
            c = await bot.get_chat(int(cid))
            await asyncio.to_thread(_touch_group_sync, int(cid), c.title, None, False, c.username or "")
        except Exception:
            pass


def admin_markup(flt, page, pages):
    rows = [
        [
            InlineKeyboardButton("✅ Active Groups", callback_data="ad:active:0"),
            InlineKeyboardButton("🚫 Removed Groups", callback_data="ad:removed:0"),
        ],
        [InlineKeyboardButton("📋 All Groups", callback_data="ad:all:0")],
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"ad:{flt}:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"ad:{flt}:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        return  # baaki logon ko kuch nahi dikhega
    if update.effective_chat.type != "private":
        await update.message.reply_text("Use /admin in my DM (private chat).")
        return
    await refresh_group_info(context.bot)
    try:
        text, page, pages = await asyncio.to_thread(_admin_report_sync, 0)
    except Exception:
        logging.exception("admin report failed")
        await update.message.reply_text("⚠️ Couldn't build the report. Check the logs.")
        return
    await update.message.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=admin_markup("all", page, pages),
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )


async def admin_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if q.from_user.id != ADMIN_ID:
        await q.answer("Only the bot admin can use this.", show_alert=True)
        return
    try:
        parts = q.data.split(":")
        if len(parts) == 2:           # purana format "ad:<page>"
            flt, page = "all", int(parts[1])
        else:
            flt, page = parts[1], int(parts[2])
        text, page, pages = await asyncio.to_thread(_admin_report_sync, page, flt)
    except Exception:
        await q.answer("Couldn't load, try again.", show_alert=True)
        return
    if flt not in ADMIN_VIEWS:
        flt = "all"
    await q.answer()
    try:
        await q.edit_message_text(
            text, parse_mode=ParseMode.HTML, reply_markup=admin_markup(flt, page, pages),
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except Exception:
        pass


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


async def wyr_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    a, b = _pick(WYR[L], ("w", L))
    await update.message.reply_poll(question=tr(L, "wyr_q"), options=[a, b], is_anonymous=False)


async def wyr18plus_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    a, b = _pick(WYR18[L], ("w18", L))
    await update.message.reply_poll(question=tr(L, "wyr18_q"), options=[a, b], is_anonymous=False)


RATE_STAT_NAMES = {
    "hi": {"iq": "🧠 Detective IQ", "win": "🏆 Jeet Ki Taaqat", "trick": "🦊 Chaalbaazi",
           "comedy": "😂 Comedy Power", "luck": "🍀 Kismat"},
    "en": {"iq": "🧠 Detective IQ", "win": "🏆 Winning Power", "trick": "🦊 Trickster Level",
           "comedy": "😂 Comedy Power", "luck": "🍀 Luck Factor"},
}


def _clamp10(v):
    return max(1, min(10, int(round(v))))


def rate_stat_scores(st):
    """Real game stats se logical scores (1-10). Data na ho to wo category nahi aati."""
    out = {}
    if not st:
        return out
    if st["asked"] > 0:
        out["iq"] = _clamp10(st["right"] * 10 / st["asked"])          # sahi guess %
    if st["games"] > 0:
        out["win"] = _clamp10(st["wins"] * 10 / st["games"])          # jeet ka %
        out["trick"] = _clamp10(st["fooled"] * 3.3 / st["games"])     # ~3 chakma per game = 10
        out["comedy"] = _clamp10(st["funny"] * 10 / st["games"])      # awards per game
    if st["dice"] > 0:
        out["luck"] = _clamp10(st["sixes"] * 20 / st["dice"])         # dice me 6 aane ka %
    return out


async def rate_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if on_cooldown(update.effective_user.id, "fun", 4):
        return
    L = await chat_lang(update.effective_chat)
    msg = update.message
    target = update.effective_user
    if msg.reply_to_message and msg.reply_to_message.from_user and not msg.reply_to_message.from_user.is_bot:
        target = msg.reply_to_message.from_user
    who = mention(target.id, name_of(target))
    wait = await msg.reply_text(tr(L, "rate_f1", name=who), parse_mode=ParseMode.HTML)

    try:
        st = await asyncio.to_thread(_user_stats_sync, target.id)
    except Exception:
        st = None
    rng = random.Random(f"{target.id}-{day_id()}")      # ek din me ek hi insaan ka rating stable rahe
    stat_sc = rate_stat_scores(st)
    keys = rng.sample(sorted(stat_sc), min(3, len(stat_sc)))
    names = RATE_STAT_NAMES[L]
    cats = [(names[k], stat_sc[k]) for k in keys]
    cats += [(t, rng.randint(1, 10)) for t in rng.sample(RATE_THINGS[L], 6 - len(cats))]
    scores = [sc for _, sc in cats]
    avg = round(sum(scores) / len(scores), 1)
    band = 0 if avg <= 3 else 1 if avg <= 6 else 2 if avg <= 8 else 3
    best = max(cats, key=lambda c: c[1])
    worst = min(cats, key=lambda c: c[1])
    insights = tr(L, "rate_best", t=best[0], s=best[1])
    if worst[1] != best[1]:
        insights += "\n" + tr(L, "rate_weak", t=worst[0], s=worst[1])
    lines = "\n".join(f"{t}\n<code>{bar(sc * 10)}</code>  <b>{sc}/10</b>" for t, sc in cats)
    note = (tr(L, "rate_note_stats") + "\n" if keys else "") + tr(L, "rate_note_daily")
    text = tr(L, "rate", name=who, rid=rng.randint(1000, 9999), line=LINE, lines=lines, avg=avg,
              aura=round(avg * 10), abar=bar(avg * 10, 15), title=rng.choice(RATE_TITLES[L][band]),
              insights=insights, comment=rng.choice(RATE_COMMENTS[L][band]), note=note,
              time=datetime.now(IST).strftime("%I:%M %p"))

    for key in ("rate_f2", "rate_f3", "rate_f4"):          # live report generate hone ka animation
        await asyncio.sleep(0.8)
        try:
            await wait.edit_text(tr(L, key), parse_mode=ParseMode.HTML)
        except Exception:
            pass
    await asyncio.sleep(0.8)
    try:
        await wait.edit_text(text, parse_mode=ParseMode.HTML)
    except Exception:
        await msg.reply_text(text, parse_mode=ParseMode.HTML)


# =====================================================================
#                              GAME COMMANDS
# =====================================================================
async def start_lobby(app, chat_id, title, starter_id, hard=False):
    g = {
        "phase": "join",
        "players": {},
        "starter": starter_id,
        "bot_username": app.bot.username,
        "title": title,
        "cfg": dict(DEFAULT_CFG),
        "lang": DEFAULT_CFG["lang"],
        "pstats": {},
        "left": set(),       # jo players /fee ya /out se game chhod chuke hain
        "usernames": {},     # /out @username ke liye
        "hard": hard,        # True => /hardgame
    }
    games[chat_id] = g  # pehle register, taaki double /game na ho
    try:
        cfg = await asyncio.to_thread(_get_settings_sync, chat_id)
    except Exception:
        logging.exception("settings load failed")
        cfg = dict(DEFAULT_CFG)
    g["cfg"], g["lang"] = cfg, cfg["lang"]
    if hard:
        await say(app.bot, chat_id, tr(g["lang"], "lobby_hard", join=cfg["join"], minp=cfg["minp"], hsecs=HARD_STATEMENT_TIME))
    else:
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


async def hardgame_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /hardgame")
        return
    g = games.get(chat.id)
    if g:
        if not on_cooldown(update.effective_user.id, "game", 10):
            await update.message.reply_text(tr(g["lang"], "running"))
        return
    await touch_group(chat)
    await start_lobby(context.application, chat.id, chat.title, update.effective_user.id, hard=True)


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
    await start_lobby(context.application, chat.id, chat.title, q.from_user.id, hard=(q.data == "againh"))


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
    g["usernames"][user.id] = (user.username or "").lower()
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


async def remove_player(bot, chat_id, g, uid, by=None):
    """Player ko game se hatata hai (/fee: khud nikla, /out: creator/admin ne nikala)."""
    L = g["lang"]
    name = g["players"].get(uid, "Player")
    if g["phase"] == "join":
        g["players"].pop(uid, None)
        g["usernames"].pop(uid, None)
        n = len(g["players"])
    else:
        g["left"].add(uid)
        dm_map.pop(uid, None)
        if g["phase"] == "statements":
            if uid == g.get("target"):
                g["all_in"].set()
            elif uid in g.get("givers", []):
                g["givers"].remove(uid)
                g["statements"].pop(uid, None)
                if stmts_complete(g):
                    g["all_in"].set()
        elif g["phase"] == "guess" and uid == g.get("target"):
            g["done"].set()
        n = len([u for u in g["players"] if u not in g["left"]])
    if by is None:
        text = tr(L, "fee_done", name=html.escape(name), n=n)
    else:
        text = tr(L, "out_done", name=html.escape(name), by=html.escape(name_of(by)), n=n)
    await say(bot, chat_id, text)
    if g["phase"] != "join" and n < 3:      # round chalane ke liye kam se kam 3 active player chahiye
        await say(bot, chat_id, tr(L, "few_left"))
        g["task"].cancel()


async def fee_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if chat.type == "private":
        return
    if on_cooldown(user.id, "fee", 3):
        return
    g = games.get(chat.id)
    if not g:
        await update.message.reply_text(tr(await chat_lang(chat), "fee_none"))
        return
    if user.id not in g["players"] or user.id in g["left"]:
        await update.message.reply_text(tr(g["lang"], "fee_notin"))
        return
    await remove_player(context.bot, chat.id, g, user.id)


async def out_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    if chat.type == "private":
        return
    g = games.get(chat.id)
    if not g:
        await update.message.reply_text(tr(await chat_lang(chat), "fee_none"))
        return
    L = g["lang"]
    if user.id != g["starter"] and not await is_group_admin(context.bot, chat.id, user.id):
        await update.message.reply_text(tr(L, "out_denied"))
        return
    target_id = None
    reply = update.message.reply_to_message
    if context.args:                                   # /out @username (ya naam)
        key = " ".join(context.args).lstrip("@").strip().lower()
        for uid, uname in g["usernames"].items():
            if uname and uname == key:
                target_id = uid
                break
        if target_id is None:
            for uid, nm in g["players"].items():
                if nm.lower() == key:
                    target_id = uid
                    break
        if target_id is None:
            await update.message.reply_text(tr(L, "out_notfound"))
            return
    elif reply and reply.from_user:                    # player ke message pe reply
        target_id = reply.from_user.id
    else:
        await update.message.reply_text(tr(L, "out_usage"))
        return
    if target_id not in g["players"] or target_id in g["left"]:
        await update.message.reply_text(tr(L, "out_notfound"))
        return
    await remove_player(context.bot, chat.id, g, target_id, by=user)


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
        rn = 0
        for idx, target in enumerate(order):
            if target in g["left"]:        # jo player game chhod chuka hai uski baari skip
                continue
            rn += 1
            total_now = rn + len([t for t in order[idx + 1:] if t not in g["left"]])
            played = await play_round(bot, chat_id, g, rn, total_now, target)
            gap = NEXT_ROUND_DELAY
            if played:
                await open_reactions(bot, chat_id, g, rn)
            g["phase"] = "between"
            more = any(t not in g["left"] for t in order[idx + 1:])
            if more:
                await say(bot, chat_id, tr(L, "next_round", n=rn, nxt=rn + 1, secs=NEXT_ROUND_DELAY))
            if played:
                await asyncio.sleep(REACTION_WINDOW)
                await close_reactions(bot, chat_id, g)
                gap = max(NEXT_ROUND_DELAY - REACTION_WINDOW, 0)
            if more:
                await asyncio.sleep(gap)

        # 3) FINAL
        await send_final(bot, chat_id, g)

    except asyncio.CancelledError:
        await say(bot, chat_id, tr(L, "cancelled"))
    except Exception:
        logging.exception("game error")
        await say(bot, chat_id, tr(L, "error"))
    finally:
        if g.get("pinned"):  # game beech me band hua to bhi pin hata do
            try:
                await bot.unpin_chat_message(chat_id, g["pinned"])
            except Exception:
                pass
        for u in g.get("players", {}):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def play_round(bot, chat_id, g, n, total, target):
    L, cfg, players = g["lang"], g["cfg"], g["players"]
    givers = [u for u in players if u != target and u not in g["left"]]
    stype = cfg["stype"]
    if stype == "mix":
        stype = random.choice(["roast", "compliment", "secret"])
    secs = HARD_STATEMENT_TIME if g.get("hard") else cfg["stime"]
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
        tr(L, "round_ann_hard" if g.get("hard") else "round_ann", n=n, total=total,
           stype=STYPE_INFO[L][stype][0], tags=tags, secs=secs),
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(tr(L, "btn_dm"), url=link)]]),
    )

    first = max(secs - 30, secs / 2)
    try:
        await asyncio.wait_for(g["all_in"].wait(), timeout=first)
    except asyncio.TimeoutError:
        for u in givers:  # reminder sirf unko jinhone abhi tak statement nahi di
            if not stmt_done(g, u):
                try:
                    await bot.send_message(u, tr(L, "dm_remind"))
                except Exception:
                    pass
        try:
            await asyncio.wait_for(g["all_in"].wait(), timeout=secs - first)
        except asyncio.TimeoutError:
            pass

    statements = g["statements"]
    if target in g["left"]:   # target statements ke time hi game chhod gaya
        g["phase"] = "reveal"
        await say(bot, chat_id, tr(L, "target_left", name=html.escape(players[target])))
        return False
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
    if g.get("hard"):     # har giver ki 2 statements, sab ek dam mix
        items = mix_items([(u, t) for u, lst in statements.items() for t in lst])
    else:
        items = list(statements.items())
        random.shuffle(items)
    quota = {}            # kis author ki kitni statements hain (hard me naam tab hatega jab itni baar choose ho jaye)
    for u, _ in items:
        quota[u] = quota.get(u, 0) + 1
    g.update(phase="guess", items=items, idx=0, guesses=[], used=set(), picks={}, quota=quota,
             options=list(dict.fromkeys(u for u, _ in items)))
    blocks = [tr(L, "stmts_header", n=n)]
    blocks.append("\n".join(f"<b>{i + 1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items)))
    blocks.append(tr(L, "guess_prompt", target=mention(target, players[target])))
    sent = await send_blocks(bot, chat_id, blocks)
    g["pinned"] = None
    try:  # bot admin hai aur pin ki permission hai to pin hoga, warna game normal chalta rahega
        await bot.pin_chat_message(chat_id, sent[0].message_id, disable_notification=True)
        g["pinned"] = sent[0].message_id
    except Exception:
        pass
    await ask_question(bot, chat_id, g)

    try:
        await asyncio.wait_for(g["done"].wait(), timeout=GUESS_TIME_PER_STATEMENT * len(items) + 30)
    except asyncio.TimeoutError:
        await say(bot, chat_id, tr(L, "timeup"))

    g["phase"] = "reveal"
    if target in g["left"]:   # target guess ke time chhod gaya: round bina points ke band
        if g.get("pinned"):
            try:
                await bot.unpin_chat_message(chat_id, g["pinned"])
            except Exception:
                pass
            g["pinned"] = None
        await say(bot, chat_id, tr(L, "target_left", name=html.escape(players[target])))
        return False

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
    bonus = (POINTS_HARD_BONUS if g.get("hard") else POINTS_PERFECT_BONUS) if right == len(items) and len(items) >= 2 else 0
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
    if g.get("pinned"):  # round khatam: pin hata do
        try:
            await bot.unpin_chat_message(chat_id, g["pinned"])
        except Exception:
            pass
        g["pinned"] = None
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
    if g.get("hard"):     # naam tab hatega jab us par uski statements jitni baar click ho jaye (2 baar)
        g["picks"][uid] = g["picks"].get(uid, 0) + 1
        if g["picks"][uid] >= g["quota"].get(uid, 2):
            g["used"].add(uid)
    else:
        g["used"].add(uid)
    await q.answer(tr(L, "locked_alert"))
    await q.edit_message_text(tr(L, "locked", i=i + 1))

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id, g)


# ---------------- statement voting (❤️) ----------------
def short(text, n=40):
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def react_markup(chat_id, g):
    r = g["react"]
    rows = []
    for i, v in enumerate(r["votes"]):
        rows.append([
            InlineKeyboardButton(f"❤️ {len(v)} · {short(g['items'][i][1])}",
                                 callback_data=f"rx:{chat_id}:{r['round']}:{i}"),
        ])
    return InlineKeyboardMarkup(rows)


async def open_reactions(bot, chat_id, g, n):
    g["react"] = {"round": n, "open": True, "votes": [set() for _ in g["items"]]}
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
    totals = [len(v) for v in r["votes"]]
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
        _, chat_id, rnd, i = q.data.split(":")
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
    if uid in v:
        v.discard(uid)         # dobara dabane par vote hat jata hai
    else:
        for other in r["votes"]:   # ek user ka ek hi vote (naya vote purana hata deta hai)
            other.discard(uid)
        v.add(uid)
    await q.answer("❤️")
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
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton(tr(L, "btn_again"), callback_data="againh" if g.get("hard") else "again")]]
        ),
    )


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
        BotCommand("hardgame", "Start a HARD mode game (in group)"),
        BotCommand("join", "Join the running game"),
        BotCommand("leaderboard", "Group leaderboard"),
        BotCommand("mystats", "Your stats and badges"),
        BotCommand("dicebonus", "Free points - roll the dice (once in 24h)"),
        BotCommand("topplayers", "Highest scorers across all groups"),
        BotCommand("topgroup", "Groups with the most games"),
        BotCommand("settings", "Group settings (admins)"),
        BotCommand("truth", "Get a random truth"),
        BotCommand("dare", "Get a random dare"),
        BotCommand("wyr", "Would you rather poll"),
        BotCommand("wyr18plus", "18+ would you rather poll"),
        BotCommand("rate", "Rate yourself or reply to rate someone"),
        BotCommand("cancel", "Cancel the game"),
        BotCommand("fee", "Quit the running game"),
        BotCommand("out", "Remove a player (creator/admin)"),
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
        ("truth", truth_cmd), ("dare", dare_cmd), ("wyr", wyr_cmd), ("wyr18plus", wyr18plus_cmd), ("rate", rate_cmd),
        ("admin", admin_cmd), ("broadcast", broadcast_cmd), ("dicebonus", dicebonus_cmd),
        ("fee", fee_cmd), ("out", out_cmd), ("hardgame", hardgame_cmd),
    ]:
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(CallbackQueryHandler(react_cb, pattern=r"^rx:"))
    app.add_handler(CallbackQueryHandler(topplayers_cb, pattern=r"^tp:"))
    app.add_handler(CallbackQueryHandler(topgroup_cb, pattern=r"^tg:"))
    app.add_handler(CallbackQueryHandler(help_cb, pattern=r"^howto$"))
    app.add_handler(CallbackQueryHandler(admin_cb, pattern=r"^ad:"))
    app.add_handler(CallbackQueryHandler(lb_cb, pattern=r"^lb:"))
    app.add_handler(CallbackQueryHandler(mystats_cb, pattern=r"^ms:"))
    app.add_handler(CallbackQueryHandler(set_cb, pattern=r"^set:"))
    app.add_handler(CallbackQueryHandler(again_cb, pattern=r"^again(h)?$"))
    app.add_handler(ChatMemberHandler(my_chat_member_cb, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
