"""
Guess The Statement - Telegram Group Game Bot (v2)
Run: BOT_TOKEN=xxxx python bot.py
"""
import asyncio
import html
import json
import logging
import os
import random
import threading
import urllib.request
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

JOIN_TIME = 120                 # /join ke liye 2 minute
STATEMENT_TIME = 120            # DM me statement dene ke liye 2 minute
GUESS_TIME_PER_STATEMENT = 45   # har statement ke guess ke liye seconds
NEXT_ROUND_DELAY = 30           # round ke beech ka gap
MIN_PLAYERS = 3
ADMIN_ID = int(os.environ.get("ADMIN_ID", "1474104920"))  # sirf ye user /admin dekh sakta hai
POINTS_PER_RIGHT = 2

logging.basicConfig(level=logging.INFO)

games = {}   # chat_id -> game dict
dm_map = {}  # user_id -> chat_id (kis game ke liye statement de raha hai)

# ---------------- LEADERBOARD STORAGE ----------------
# Default: JSON file. Agar UPSTASH_REDIS_REST_URL aur UPSTASH_REDIS_REST_TOKEN set hain
# to free Upstash Redis use hoga (data restart/redeploy pe bhi bacha rehta hai).
DATA_FILE = os.environ.get("DATA_FILE", "leaderboard.json")
REDIS_URL = os.environ.get("UPSTASH_REDIS_REST_URL")
REDIS_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN")
_file_lock = threading.RLock()
GROUPS_KEY = "__groups__"  # groups ki info (title, games, active) yaha save hoti hai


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
    """Saare keys (har group ka data + groups info) ek dict me."""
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


def _record_game_sync(chat_id, players, scores, title=None):
    with _file_lock:
        data = _load_chat(chat_id)
        for u, name in players.items():
            e = data.setdefault(str(u), {"name": name, "points": 0, "games": 0})
            e["name"] = name
            e["points"] += scores.get(u, 0)
            e["games"] += 1
        _save_chat(chat_id, data)
        _touch_group_sync(chat_id, title, add_game=True)


async def record_game(chat_id, players, scores, title=None):
    try:
        await asyncio.to_thread(_record_game_sync, chat_id, players, scores, title)
    except Exception:
        logging.exception("leaderboard save failed")


def _chat_keys(allk):
    return [k for k in allk if k != GROUPS_KEY]


def _top_players_sync(limit=15):
    allk = _load_all()
    total = {}
    for k in _chat_keys(allk):
        for uid, e in allk[k].items():
            t = total.setdefault(uid, {"name": e["name"], "points": 0})
            t["name"] = e["name"]
            t["points"] += e["points"]
    return sorted(total.values(), key=lambda x: -x["points"])[:limit]


def _top_groups_sync(limit=10):
    groups = _load_all().get(GROUPS_KEY, {})
    rows = [g for g in groups.values() if g.get("games", 0) > 0]
    return sorted(rows, key=lambda g: -g["games"])[:limit]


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
        rows = sorted(players.items(), key=lambda kv: -kv[1]["points"])
        lines = [
            f"{html.escape(e['name'][:40])} — <code>{uid}</code> — {e['points']} pts"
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


HELP_TEXT = (
    "🎮 <b>Guess The Statement — How to Play</b>\n\n"
    "A fun group game where friends write anonymous statements about one player, "
    "and that player must guess who wrote what!\n\n"
    "<b>Steps</b>\n"
    "1️⃣ Add me to your group and send /game\n"
    "2️⃣ Everyone who wants to play sends /join within 2 minutes (minimum 3 players)\n"
    "3️⃣ Each round, one player becomes the 🎯 <b>target</b>\n"
    "4️⃣ All other players tap the button, open my DM and send <b>one statement</b> "
    "about the target (you get 120 seconds)\n"
    "5️⃣ Back in the group, I post all statements (numbered, anonymous). "
    "The target guesses who wrote each one by tapping a name.\n "
    "6️⃣ Every correct guess gives the target <b>+2 points</b>. "
    "Results are revealed only after the round ends\n"
    "7️⃣ After 30 seconds the next round starts. "
    "Every player becomes the target once\n"
    "8️⃣ At the end I show the full leaderboard 🏆\n\n"
    "<b>Commands</b>\n"
    "/game — start a new game (in a group)\n"
    "/join — join the game\n"
    "/leaderboard — total points of this group (all games)\n"
    "/topplayers — highest scorers across all groups\n"
    "/topgroup — groups with the most games played\n"
    "/truth — get a random truth question\n"
    "/dare — get a random dare\n"
    "/cancel — stop the game (starter or admin)\n"
    "/help — show this message"
)


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def name_of(user):
    return user.full_name or user.first_name or "Player"


async def send_blocks(bot, chat_id, blocks):
    """Lambe message ko 4096 limit se bachane ke liye chunks me bhejta hai."""
    chunk = ""
    for b in blocks:
        if chunk and len(chunk) + len(b) + 2 > 3800:
            await bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML)
            chunk = b
        else:
            chunk = f"{chunk}\n\n{b}" if chunk else b
    if chunk:
        await bot.send_message(chat_id, chunk, parse_mode=ParseMode.HTML)


# ---------------- GENERAL COMMANDS ----------------
async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT, parse_mode=ParseMode.HTML)


async def leaderboard_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("You can only view the leaderboard in a group. Type /leaderboard in the group 🏆")
        return
    await touch_group(chat)
    try:
        data = await asyncio.to_thread(_load_chat, chat.id)
    except Exception:
        logging.exception("leaderboard load failed")
        await update.message.reply_text("⚠️ Couldn't load the leaderboard right now, please try again after a little while")
        return
    if not data:
        await update.message.reply_text("No games have been completed in this group yet. Start with /game! 🎮")
        return
    ranking = sorted(data.values(), key=lambda e: (-e["points"], -e["games"]))
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, e in enumerate(ranking[:25]):
        icon = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{icon} <b>{html.escape(e['name'])}</b> — {e['points']} pts ({e['games']} games)")
    extra = f"\n\n...aur {len(ranking) - 25} players" if len(ranking) > 25 else ""
    await update.message.reply_text(
        "🏆 <b>Group Leaderboard (All Games)</b>\n\n" + "\n".join(lines) + extra,
        parse_mode=ParseMode.HTML,
    )


TRUTHS = [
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
    "Kabhi kisi se darr ke kaaran school ya college bunk kiya hai?",
    "Aap kis cheez me sabse zyada paisa waste kar chuke ho?",
    "Aapke phone me sabse embarrassing app kaun si hai?",
    "Raat ko sabse late kitne baje tak jage ho aur kyun?",
    "Aapko kis celebrity pe sabse zyada crush raha hai?",
    "Aapne kabhi gift ko re-gift kiya hai?",
    "Aapki sabse buri adat kya hai jo aap chhodna chahte ho?",
    "Aapne last time kab roya tha aur kyun?",
    "Kabhi kisi ko block kiya hai? Kyun?",
    "Agar aapko ek superpower mile to kaun si chahoge aur kyun?",
    "Aapke dost ne kabhi aapko kisi baat pe ladte-ladte maaf kiya hai? Kya baat thi?",
    "Aapki ek aisi baat batao jisse aapke ghar waale abhi tak anjaan hain (mild wali!).",
    "Aap kaun sa bada kaam sirf dikhane ke liye karte ho?",
    "Aapka sabse bura pehla impression kisko diya tha?",
    "Is group me kisko aap sabse zyada miss karte ho?",
    "Kya aap kabhi kisi ke saamne bahut buri tarah gir gaye ho (literally ya figuratively)?",
    "Aapki favourite jagah kaun si hai jahan aap akele jana pasand karte ho?",
    "Aap kis cheez ke liye sabse zyada jaane jaate ho apne doston me?",
    "Aapne kabhi apna phone zor se gira diya hai gusse me? Kya hua?",
    "Agar kal aapka naam badal sakte to kya rakhoge?",
    "Aapki life ka sabse accha din kaun sa tha?",
    "Aap kis group member ko sabse zyada tease karna pasand karte ho?",
    "Kabhi kisi se jaan-boojh ke late pahunche ho? Kyun?",
]

DARES = [
    "Group me apni sabse funny voice note bhejo. 🎤",
    "Agle 3 messages sirf emojis me bhejo.",
    "Kisi bhi gaane ki 2 line gaake voice note bhejo. 🎶",
    "Group ke kisi bhi ek member ki ek line me tareef karo.",
    "Apne naam ke har letter se ek compliment likho.",
    "Tongue twister: 'Kachcha papad pakka papad' 5 baar tez bolke voice note bhejo.",
    "10 minute ke liye apna profile photo kisi meme se badal do.",
    "Group me 5 minute tak sirf shayari me baat karo.",
    "Apni gallery ki koi funny photo (jo share karne layak ho) group me bhejo.",
    "Kisi ek member ko 'Aap meri life ke hero ho' bolke tag karo.",
    "Apne phone ki sabse purani selfie group me bhejo.",
    "Jaanwar ki awaaz nikalke voice note bhejo (kutta, billi, sher kuch bhi).",
    "Agle 10 minute tak har message ke end me '😎' lagao.",
    "Group ke kisi member ki mimicry karke voice note bhejo.",
    "Apna favourite dialogue filmy style me bolke voice note bhejo. 🎬",
    "Ek chhoti si kavita 4 line me abhi likho aur bhejo.",
    "Apne aas-paas ki koi cheez ko dekh ke usse ek funny naam do aur batao.",
    "Group me 'Main sabse bada champion hoon!' likho aur 3 emojis lagao.",
    "Kisi bhi ek member ko mazedaar sa nickname do.",
    "30 second tak bina ruke apne baare me bolo aur voice note bhejo.",
    "Alphabet A se Z tak ek ek jaanwar ka naam likho jitna jaldi ho sake.",
    "Apna sabse accha joke sunao. Agar kisi ko hansi na aaye to 2nd joke bhi sunao!",
    "Group ke kisi member ko dance challenge do aur khud bhi ek dance step ka description likho.",
    "Aaj ka sabse accha ya funny moment likhke bhejo.",
    "Apna favourite emoji aur uska reason batao.",
    "Agle 5 minute tak apni sab baatein Hindi-English mix kiye bina sirf English me likho.",
    "Group ke kisi member ke liye ek 2 line ka funny insult-free roast likho. 😄",
    "Apna favourite ice-cream flavour batao aur kisi aur ko wahi try karne ko bolo.",
    "Apni sabse achi smile wali selfie bhejo. 😁",
    "Ek line me batao ki aap aaj kya khaoge aur kisse share karoge.",
    "Apne dost ko tag karke bolo: 'Tu meri zindagi ka sabse bada support hai!'",
    "Mirror ke saamne 10 second tak funny face banao aur uska photo bhejo.",
    "Agle 3 minute tak har sentence ke baad 'Boss!' bolo.",
    "Group me ek riddle (paheli) poochho jiska jawab koi guess kare.",
    "Group me 'Good morning' ko filmy style me likho.",
    "Aaj raat ka plan 3 emojis me batao.",
    "Group ke kisi bhi ek member ko 'Player of the Day' award do aur reason batao. 🏆",
    "Apni sabse purani yaad ek line me group ke saath share karo.",
    "Voice note me 'Main hoon don!' filmy style me bolo. 😎",
    "Apne naam ka ek funny rap 2 line me banake bhejo. 🎤",
]
_bags = {"truth": [], "dare": []}


def _pick(kind):
    pool = TRUTHS if kind == "truth" else DARES
    if not _bags[kind]:
        _bags[kind] = random.sample(pool, len(pool))
    return _bags[kind].pop()


async def truth_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(
        f"🤔 <b>TRUTH</b> for {mention(user.id, name_of(user))}:\n\n{html.escape(_pick('truth'))}\n\n"
        f"Sach sach batana! 😏",
        parse_mode=ParseMode.HTML,
    )


async def dare_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(
        f"🔥 <b>DARE</b> for {mention(user.id, name_of(user))}:\n\n{html.escape(_pick('dare'))}\n\n"
        f"Himmat hai to karke dikhao! 💪",
        parse_mode=ParseMode.HTML,
    )


async def topplayers_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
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
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else f'{i + 1}.'} <b>{html.escape(r['name'])}</b> — {r['points']} pts"
        for i, r in enumerate(rows)
    ]
    await update.message.reply_text(
        "🌟 <b>Top Players (All Groups)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


async def topgroup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        rows = await asyncio.to_thread(_top_groups_sync, 10)
    except Exception:
        logging.exception("topgroup failed")
        await update.message.reply_text("⚠️ Couldn't load top groups right now, please try again later.")
        return
    if not rows:
        await update.message.reply_text("No games have been completed yet. Start with /game! 🎮")
        return
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else f'{i + 1}.'} <b>{html.escape(r['title'])}</b> — {r['games']} games"
        for i, r in enumerate(rows)
    ]
    await update.message.reply_text(
        "🏘 <b>Top Groups (Most Games Played)</b>\n\n" + "\n".join(lines), parse_mode=ParseMode.HTML
    )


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


async def my_chat_member_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    m = update.my_chat_member
    if m.chat.type not in ("group", "supergroup"):
        return
    active = m.new_chat_member.status in ("member", "administrator")
    await touch_group(m.chat, active=active)


# ---------------- GROUP COMMANDS ----------------
async def game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("This game is played in a group. Add me to a group and type /game")
        return
    if chat.id in games:
        await update.message.reply_text("game is already in progress in this group!")
        return

    g = {
        "phase": "join",
        "players": {},
        "starter": update.effective_user.id,
        "bot_username": context.bot.username,
        "title": chat.title,
    }
    games[chat.id] = g
    await touch_group(chat)
    await update.message.reply_text(
        f"🎮 <b>Guess The Statement</b> shuru!\n\n"
        f"Join karne ke liye /join dabao. Time: {JOIN_TIME // 60} minute.\n"
        f"Minimum {MIN_PLAYERS} players chahiye.\n\n"
        f"Har player ek baar target banega, to sabki baari aayegi! 🔥",
        parse_mode=ParseMode.HTML,
    )
    g["task"] = asyncio.create_task(run_game(context.application, chat.id))


async def join_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    user = update.effective_user
    g = games.get(chat.id)
    if not g or g["phase"] != "join":
        await update.message.reply_text("Abhi koi game join ke liye open nahi hai. /game se start karo.")
        return
    if user.id in g["players"]:
        await update.message.reply_text("Tum pehle se join ho 👍")
        return
    g["players"][user.id] = name_of(user)
    await update.message.reply_text(
        f"✅ {name_of(user)} join ho gaya! Total players: {len(g['players'])}"
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    g = games.get(chat.id)
    if not g:
        return
    member = await context.bot.get_chat_member(chat.id, update.effective_user.id)
    if update.effective_user.id != g["starter"] and member.status not in ("administrator", "creator"):
        await update.message.reply_text("Sirf game starter ya admin cancel kar sakta hai.")
        return
    g["task"].cancel()


# ---------------- DM HANDLERS ----------------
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
    if not g or g["phase"] != "statements" or user.id not in g["givers"]:
        await update.message.reply_text("You don't need to submit a statement right now because you are the target..")
        return
    if user.id in g["statements"]:
        await update.message.reply_text("Tum statement de chuke ho. Group me wapas jao ✅")
        return
    dm_map[user.id] = chat_id
    target_name = g["players"][g["target"]]
    await update.message.reply_text(
        f"🎯 Round {g['round']} ka target hai: <b>{html.escape(target_name)}</b>\n\n"
        f"Uske baare me ek statement likh ke bhejo (1 message, {STATEMENT_TIME} sec ke andar).\n"
        f"Example: 'Ye banda raat ko 3 baje tak jagta hai'",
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
    text = update.message.text.strip()[:300]
    g["statements"][user.id] = text
    await update.message.reply_text("✅ Statement mil gaya! Ab group me wapas jao.")
    if len(g["statements"]) == len(g["givers"]):
        g["all_in"].set()


# ---------------- GAME FLOW ----------------
async def run_game(app, chat_id):
    bot = app.bot
    g = games[chat_id]
    try:
        # JOIN PHASE
        await asyncio.sleep(JOIN_TIME - 30)
        await bot.send_message(chat_id, "⏳ Only 30 seconds left! Type /join quickly.")
        await asyncio.sleep(30)

        players = g["players"]
        if len(players) < MIN_PLAYERS:
            await bot.send_message(
                chat_id, f"❌ Sirf {len(players)} player join hue. Minimum {MIN_PLAYERS} chahiye. Game cancel."
            )
            return

        g["scores"] = {u: 0 for u in players}
        order = list(players)
        random.shuffle(order)
        total = len(order)
        plist = "\n".join(f"• {html.escape(players[u])}" for u in players)
        await bot.send_message(
            chat_id,
            f"🚀 <b>Game shuru!</b>\n\nPlayers ({total}):\n{plist}\n\n"
            f"Total <b>{total} rounds</b> honge — har player ek baar target banega.",
            parse_mode=ParseMode.HTML,
        )
        await asyncio.sleep(3)

        for n, target in enumerate(order, start=1):
            await play_round(bot, chat_id, g, n, total, target)
            if n < total:
                g["phase"] = "between"
                await bot.send_message(
                    chat_id,
                    f"⏳ Round {n} khatam! <b>Round {n + 1}</b> {NEXT_ROUND_DELAY} second me shuru hoga...",
                    parse_mode=ParseMode.HTML,
                )
                await asyncio.sleep(NEXT_ROUND_DELAY)

        await send_final(bot, chat_id, g)

    except asyncio.CancelledError:
        await bot.send_message(chat_id, "🛑 Game cancel ho gaya.")
    except Exception:
        logging.exception("game error")
        await bot.send_message(chat_id, "⚠️ Kuch error aaya, game band.")
    finally:
        for u in g.get("players", {}):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def play_round(bot, chat_id, g, n, total, target):
    players = g["players"]
    givers = [u for u in players if u != target]
    g.update(
        phase="statements",
        round=n,
        target=target,
        givers=givers,
        statements={},
        all_in=asyncio.Event(),
        done=asyncio.Event(),
    )
    for u in players:
        dm_map.pop(u, None)

    # ---- statements collect ----
    tags = " ".join(mention(u, players[u]) for u in givers)
    link = f"https://t.me/{g['bot_username']}?start=g{chat_id}"
    await bot.send_message(
        chat_id,
        f"🎯 <b>Round {n}/{total}</b> — target select ho gaya! (naam sirf DM me dikhega 🤫)\n\n"
        f"{tags}\n\n"
        f"Neeche button dabake mere DM me aao aur target ke liye statement do.\n"
        f"⏱ Tumhare paas {STATEMENT_TIME} second hain.",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("✍️ DM me statement do", url=link)]]
        ),
    )

    try:
        await asyncio.wait_for(g["all_in"].wait(), timeout=STATEMENT_TIME)
    except asyncio.TimeoutError:
        pass

    statements = g["statements"]
    for u in givers:
        if u in statements:
            try:
                await bot.send_message(u, "👍 Ab group me wapas jao, guess shuru ho raha hai!")
            except Exception:
                pass

    if len(statements) < 2:
        g["phase"] = "reveal"
        await bot.send_message(chat_id, f"❌ Round {n}: kaafi statements nahi aaye. Ye round skip.")
        return

    # ---- guess phase ----
    items = list(statements.items())
    random.shuffle(items)
    g.update(
        phase="guess",
        items=items,
        idx=0,
        guesses=[],
        used=set(),
        options=[u for u, _ in items],
    )
    blocks = [f"📜 <b>Round {n} — Statements:</b>"]
    blocks.append("\n".join(f"<b>{i + 1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items)))
    blocks.append(
        f"{mention(target, players[target])}, ab guess karo ki kaun si statement kisne boli! 👇\n"
        f"(Result round khatam hone ke baad milega 🤐)"
    )
    await send_blocks(bot, chat_id, blocks)
    await ask_question(bot, chat_id, g)

    try:
        await asyncio.wait_for(
            g["done"].wait(), timeout=GUESS_TIME_PER_STATEMENT * len(items) + 30
        )
    except asyncio.TimeoutError:
        await bot.send_message(chat_id, "⌛ Time khatam!")

    g["phase"] = "reveal"

    # ---- round result ----
    right = 0
    blocks = [f"🏁 <b>Round {n}/{total} — Result</b>\n🎯 Target: <b>{html.escape(players[target])}</b>"]
    for i, (author, text) in enumerate(items):
        guess = g["guesses"][i] if i < len(g["guesses"]) else None
        if guess is None:
            mark, gtxt = "⏭", "koi guess nahi"
        elif guess == author:
            mark, gtxt = "✅", f"<b>{html.escape(players[guess])}</b>"
            right += 1
        else:
            mark, gtxt = "❌", f"<b>{html.escape(players[guess])}</b>"
        blocks.append(
            f"{mark} <b>#{i + 1}</b> {html.escape(text)}\n"
            f"✍️ Likha tha: <b>{html.escape(players[author])}</b>\n"
            f"🎯 Guess: {gtxt}"
        )
    pts = right * POINTS_PER_RIGHT
    g["scores"][target] += pts
    blocks.append(f"⭐ {html.escape(players[target])} ne <b>{right}/{len(items)}</b> sahi kiye → <b>+{pts} points</b>")
    await send_blocks(bot, chat_id, blocks)


async def send_final(bot, chat_id, g):
    players = g["players"]
    await record_game(chat_id, players, g["scores"], g.get("title"))
    ranking = sorted(g["scores"].items(), key=lambda x: -x[1])
    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (u, p) in enumerate(ranking):
        icon = medals[i] if i < 3 else f"{i + 1}."
        lines.append(f"{icon} {mention(u, players[u])} — <b>{p}</b> points")

    top = ranking[0][1]
    if top == 0:
        winner = "Kisi ke point nahi bane 😅"
    else:
        names = ", ".join(html.escape(players[u]) for u, p in ranking if p == top)
        winner = f"👑 Winner: <b>{names}</b> ({top} points)"

    await bot.send_message(
        chat_id,
        "🏆 <b>GAME OVER — Final Leaderboard</b>\n\n" + "\n".join(lines) + f"\n\n{winner}\n\n"
        "Dobara khelne ke liye /game likho! 🎮",
        parse_mode=ParseMode.HTML,
    )


async def ask_question(bot, chat_id, g):
    i = g["idx"]
    avail = [u for u in g["options"] if u not in g["used"]]
    random.shuffle(avail)  # buttons ka order random, taaki statement order se answer leak na ho
    rows = [
        [InlineKeyboardButton(g["players"][u], callback_data=f"gs:{chat_id}:{g['round']}:{i}:{u}")]
        for u in avail
    ]
    await bot.send_message(
        chat_id,
        f"❓ Statement <b>#{i + 1}</b> kisne boli?",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def guess_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, rnd, i, uid = q.data.split(":")
        chat_id, rnd, i, uid = int(chat_id), int(rnd), int(i), int(uid)
    except ValueError:
        return
    g = games.get(chat_id)
    if not g or g.get("phase") != "guess" or g.get("round") != rnd:
        await q.answer("Ye round khatam ho chuka hai.", show_alert=True)
        return
    if q.from_user.id != g["target"]:
        await q.answer("Sirf target guess kar sakta hai! 🎯", show_alert=True)
        return
    if i != g["idx"] or uid in g["used"]:
        await q.answer("Ye option ab available nahi hai.")
        return

    # guess save karo (sahi/galat abhi nahi batana)
    g["guesses"].append(uid)
    g["used"].add(uid)
    await q.answer("Jawab lock ho gaya 🔒")
    await q.edit_message_text(
        f"🔒 Statement #{i + 1}: jawab lock ho gaya. Result round ke baad milega!"
    )

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id, g)


# ---------------- tiny web server (Render jaise hosts ke liye, optional) ----------------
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
        BotCommand("leaderboard", "Group leaderboard (all games)"),
        BotCommand("topplayers", "Highest scorers across all groups"),
        BotCommand("topgroup", "Groups with the most games"),
        BotCommand("truth", "Get a random truth"),
        BotCommand("dare", "Get a random dare"),
        BotCommand("cancel", "Cancel the game"),
    ])


def main():
    keep_alive()
    # naye Python (3.14) me event loop khud banana padta hai
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        asyncio.set_event_loop(asyncio.new_event_loop())

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("game", game_cmd))
    app.add_handler(CommandHandler("join", join_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("leaderboard", leaderboard_cmd))
    app.add_handler(CommandHandler("topplayers", topplayers_cmd))
    app.add_handler(CommandHandler("topgroup", topgroup_cmd))
    app.add_handler(CommandHandler("truth", truth_cmd))
    app.add_handler(CommandHandler("dare", dare_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(ChatMemberHandler(my_chat_member_cb, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
