"""
Guess The Statement - Telegram Group Game Bot
Run: BOT_TOKEN=xxxx python bot.py
"""
import asyncio
import html
import logging
import os
import random
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

TOKEN = os.environ["BOT_TOKEN"]

JOIN_TIME = 120        # /join ke liye 2 minute
STATEMENT_TIME = 90    # DM me statement dene ke liye 1 min 30 sec
GUESS_TIME = 240       # guess karne ke liye total time
MIN_PLAYERS = 3
POINTS_PER_RIGHT = 2

logging.basicConfig(level=logging.INFO)

games = {}   # chat_id -> game dict
dm_map = {}  # user_id -> chat_id (kis game ke liye statement de raha hai)


def mention(uid, name):
    return f'<a href="tg://user?id={uid}">{html.escape(name)}</a>'


def name_of(user):
    return user.full_name or user.first_name or "Player"


# ---------------- GROUP COMMANDS ----------------
async def game_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type == "private":
        await update.message.reply_text("Ye game group me khelte hain. Mujhe group me add karke /game likho.")
        return
    if chat.id in games:
        await update.message.reply_text("Is group me game pehle se chal raha hai!")
        return

    g = {
        "phase": "join",
        "players": {},
        "starter": update.effective_user.id,
        "bot_username": context.bot.username,
        "all_in": asyncio.Event(),
        "done": asyncio.Event(),
    }
    games[chat.id] = g
    await update.message.reply_text(
        f"🎮 <b>Guess The Statement</b> shuru!\n\n"
        f"Join karne ke liye /join dabao. Time: {JOIN_TIME // 60} minute.\n"
        f"Minimum {MIN_PLAYERS} players chahiye.",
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
    if not payload.startswith("g"):
        await update.message.reply_text(
            "Hi! Mujhe group me add karo aur /game likho. 🎮\n"
            "Jab game me statement dena hoga to group se button dabana."
        )
        return
    try:
        chat_id = int(payload[1:])
    except ValueError:
        return
    g = games.get(chat_id)
    if not g or g["phase"] != "statements" or user.id not in g["givers"]:
        await update.message.reply_text("Abhi tumhare liye koi game statement nahi maang raha.")
        return
    if user.id in g["statements"]:
        await update.message.reply_text("Tum statement de chuke ho. Group me wapas jao ✅")
        return
    dm_map[user.id] = chat_id
    target_name = g["players"][g["target"]]
    await update.message.reply_text(
        f"🎯 Target hai: <b>{html.escape(target_name)}</b>\n\n"
        f"Uske baare me ek statement likh ke bhejo (1 message, 1 min 30 sec ke andar).\n"
        f"Example: 'Ye banda raat ko 3 baje tak jagta hai'",
        parse_mode=ParseMode.HTML,
    )


async def dm_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    chat_id = dm_map.get(user.id)
    g = games.get(chat_id) if chat_id else None
    if not g or g["phase"] != "statements" or user.id in g["statements"]:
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
        # 1) JOIN PHASE
        await asyncio.sleep(JOIN_TIME - 30)
        await bot.send_message(chat_id, "⏳ Sirf 30 second bache hain! Jaldi /join karo.")
        await asyncio.sleep(30)

        players = g["players"]
        if len(players) < MIN_PLAYERS:
            await bot.send_message(
                chat_id, f"❌ Sirf {len(players)} player join hue. Minimum {MIN_PLAYERS} chahiye. Game cancel."
            )
            return

        # 2) TARGET SELECT
        target = random.choice(list(players))
        givers = [u for u in players if u != target]
        g.update(phase="statements", target=target, givers=givers, statements={})

        tags = " ".join(mention(u, players[u]) for u in givers)
        link = f"https://t.me/{g['bot_username']}?start=g{chat_id}"
        from telegram import InlineKeyboardButton as B
        await bot.send_message(
            chat_id,
            f"🎯 Target select ho gaya! (kaun hai ye abhi secret hai 🤫)\n\n"
            f"{tags}\n\n"
            f"Neeche button dabake mere DM me aao aur target ke liye statement do.\n"
            f"⏱ Tumhare paas {STATEMENT_TIME} second hain.",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[B("✍️ DM me statement do", url=link)]]),
        )

        # 3) STATEMENTS WAIT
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
            await bot.send_message(chat_id, "❌ Kaafi statements nahi aaye. Game cancel.")
            return

        # 4) GUESS PHASE
        items = list(statements.items())
        random.shuffle(items)
        g.update(
            phase="guess",
            items=items,
            idx=0,
            score=0,
            results=[],
            options=[u for u, _ in items],
        )
        lines = "\n".join(f"<b>{i+1}.</b> {html.escape(t)}" for i, (_, t) in enumerate(items))
        await bot.send_message(
            chat_id,
            f"📜 <b>Statements:</b>\n\n{lines}\n\n"
            f"{mention(target, players[target])}, ab guess karo ki kaun si statement kisne boli! 👇",
            parse_mode=ParseMode.HTML,
        )
        await ask_question(bot, chat_id)

        try:
            await asyncio.wait_for(g["done"].wait(), timeout=GUESS_TIME)
        except asyncio.TimeoutError:
            await bot.send_message(chat_id, "⌛ Time khatam!")

        # 5) RESULT
        out = []
        for i, (uid, text) in enumerate(items):
            res = g["results"][i] if i < len(g["results"]) else None
            mark = "✅" if res is True else ("❌" if res is False else "⏭")
            out.append(f"{mark} <b>{i+1}.</b> {html.escape(text)}\n    ➜ boli thi: {mention(uid, players[uid])}")
        await bot.send_message(
            chat_id,
            "🏁 <b>Game Over!</b>\n\n" + "\n\n".join(out)
            + f"\n\n🎯 Target: {mention(target, players[target])}\n"
              f"⭐ Score: <b>{g['score']}</b> point",
            parse_mode=ParseMode.HTML,
        )
    except asyncio.CancelledError:
        await bot.send_message(chat_id, "🛑 Game cancel ho gaya.")
    except Exception:
        logging.exception("game error")
        await bot.send_message(chat_id, "⚠️ Kuch error aaya, game band.")
    finally:
        for u in g.get("givers", []):
            dm_map.pop(u, None)
        games.pop(chat_id, None)


async def ask_question(bot, chat_id):
    g = games[chat_id]
    i = g["idx"]
    rows = []
    for uid in g["options"]:
        rows.append([InlineKeyboardButton(g["players"][uid], callback_data=f"gs:{chat_id}:{i}:{uid}")])
    await bot.send_message(
        chat_id,
        f"❓ Statement <b>#{i+1}</b> kisne boli?",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(rows),
    )


async def guess_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        _, chat_id, i, uid = q.data.split(":")
        chat_id, i, uid = int(chat_id), int(i), int(uid)
    except ValueError:
        return
    g = games.get(chat_id)
    if not g or g["phase"] != "guess":
        await q.answer("Game khatam ho chuka hai.", show_alert=True)
        return
    if q.from_user.id != g["target"]:
        await q.answer("Sirf target guess kar sakta hai! 🎯", show_alert=True)
        return
    if i != g["idx"]:
        await q.answer("Ye question ho chuka hai.")
        return

    correct = g["items"][i][0] == uid
    g["results"].append(correct)
    if correct:
        g["score"] += POINTS_PER_RIGHT
        msg = f"✅ Statement #{i+1}: Sahi guess! +{POINTS_PER_RIGHT} point"
    else:
        msg = f"❌ Statement #{i+1}: Galat guess!"
    await q.answer()
    await q.edit_message_text(msg)

    g["idx"] += 1
    if g["idx"] >= len(g["items"]):
        g["done"].set()
    else:
        await ask_question(context.bot, chat_id)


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


def main():
    keep_alive()
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("game", game_cmd))
    app.add_handler(CommandHandler("join", join_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CallbackQueryHandler(guess_cb, pattern=r"^gs:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, dm_text))
    app.run_polling()


if __name__ == "__main__":
    main()
