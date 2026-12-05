import asyncio
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

TOKEN = os.getenv("BOT_TOKEN")
if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable first.")

DB = "bot_data.sqlite3"
dp = Dispatcher()

def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS rules(
            chat_id INTEGER, phrase TEXT, action TEXT, minutes INTEGER DEFAULT 10,
            PRIMARY KEY(chat_id, phrase))""")
        c.execute("""CREATE TABLE IF NOT EXISTS warnings(
            chat_id INTEGER, user_id INTEGER, count INTEGER DEFAULT 0,
            PRIMARY KEY(chat_id, user_id))""")
        c.execute("""CREATE TABLE IF NOT EXISTS giveaways(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, prize TEXT,
            ends_at INTEGER, active INTEGER DEFAULT 1, winner_id INTEGER)""")
        c.execute("""CREATE TABLE IF NOT EXISTS entries(
            giveaway_id INTEGER, user_id INTEGER, username TEXT,
            PRIMARY KEY(giveaway_id, user_id))""")

async def is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    member = await bot.get_chat_member(chat_id, user_id)
    return member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR)

async def require_admin(message: Message, bot: Bot) -> bool:
    if not message.from_user or not await is_admin(bot, message.chat.id, message.from_user.id):
        await message.reply("Ця команда доступна лише адміністраторам чату.")
        return False
    return True

@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Привіт! Я бот-модератор і організатор розіграшів.\\n"
        "Додай мене в групу та надай права адміністратора.\\n"
        "Команди: /help"
    )

@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "КОМАНДИ АДМІНІСТРАТОРА\\n"
        "/rule_add фраза | warn — попередження за фразу\\n"
        "/rule_add фраза | mute 10 — мут на 10 хвилин\\n"
        "/rule_add фраза | ban — бан за фразу\\n"
        "/rule_list — показати правила\\n"
        "/rule_del фраза — видалити правило\\n"
        "/giveaway 60 | Приз — розіграш на 60 секунд\\n"
        "/giveaway_end — завершити активний розіграш\\n"
        "/warn — попередити користувача (відповіддю на його повідомлення)\\n"
        "/rules — показати правила учасникам\\n\\n"
        "Додай бота в групу й надай права видаляти повідомлення, "
        "обмежувати учасників і блокувати користувачів."
    )

@dp.message(Command("rule_add"))
async def rule_add(message: Message, bot: Bot, command: CommandObject):
    if not await require_admin(message, bot): return
    raw = (command.args or "").strip()
    if "|" not in raw:
        await message.reply("Формат: /rule_add фраза | warn або mute 10 або ban")
        return
    phrase, spec = [x.strip() for x in raw.split("|", 1)]
    bits = spec.lower().split()
    if not phrase or not bits or bits[0] not in {"warn", "mute", "ban"}:
        await message.reply("Дія має бути warn, mute 10 або ban.")
        return
    action = bits[0]
    minutes = 10
    if action == "mute":
        try: minutes = max(1, min(10080, int(bits[1])))
        except (IndexError, ValueError):
            await message.reply("Для муту вкажи хвилини: mute 10")
            return
    with db() as c:
        c.execute("INSERT OR REPLACE INTO rules(chat_id,phrase,action,minutes) VALUES(?,?,?,?)",
                  (message.chat.id, phrase.lower(), action, minutes))
    await message.reply(f"Правило додано: «{phrase}» → {action}" + (f" на {minutes} хв." if action == "mute" else ""))

@dp.message(Command("rule_list"))
async def rule_list(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    with db() as c:
        rows = c.execute("SELECT phrase,action,minutes FROM rules WHERE chat_id=? ORDER BY phrase",
                         (message.chat.id,)).fetchall()
    if not rows:
        await message.reply("Правил поки немає.")
    else:
        lines = [f"• {r['phrase']} → {r['action']}" + (f" {r['minutes']} хв." if r['action']=="mute" else "") for r in rows]
        await message.reply("Правила чату:\\n" + "\\n".join(lines))

@dp.message(Command("rule_del"))
async def rule_del(message: Message, bot: Bot, command: CommandObject):
    if not await require_admin(message, bot): return
    phrase = (command.args or "").strip().lower()
    if not phrase:
        await message.reply("Формат: /rule_del фраза"); return
    with db() as c:
        cur = c.execute("DELETE FROM rules WHERE chat_id=? AND phrase=?", (message.chat.id, phrase))
    await message.reply("Правило видалено." if cur.rowcount else "Такого правила не знайшов.")

@dp.message(Command("rules"))
async def public_rules(message: Message):
    with db() as c:
        rows = c.execute("SELECT phrase,action,minutes FROM rules WHERE chat_id=? ORDER BY phrase",
                         (message.chat.id,)).fetchall()
    if not rows:
        await message.answer("Правила модерації ще не налаштовані.")
    else:
        await message.answer("Автоматичні правила чату:\\n" + "\\n".join(
            f"• Не писати «{r['phrase']}»" for r in rows))

@dp.message(Command("warn"))
async def manual_warn(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    if not message.reply_to_message or not message.reply_to_message.from_user:
        await message.reply("Використай /warn відповіддю на повідомлення учасника."); return
    user = message.reply_to_message.from_user
    await message.reply(f"⚠️ Попередження для {user.mention_html()} (видане адміністратором).",
                        parse_mode="HTML")

@dp.message(Command("giveaway"))
async def giveaway(message: Message, bot: Bot, command: CommandObject):
    if not await require_admin(message, bot): return
    raw = (command.args or "").strip()
    if "|" not in raw:
        await message.reply("Формат: /giveaway 60 | 5 USDT"); return
    seconds_s, prize = [x.strip() for x in raw.split("|", 1)]
    try: seconds = max(30, min(604800, int(seconds_s)))
    except ValueError:
        await message.reply("Вкажи тривалість у секундах, мінімум 30."); return
    if not prize:
        await message.reply("Вкажи приз."); return
    ends = int(time.time()) + seconds
    with db() as c:
        active = c.execute("SELECT id FROM giveaways WHERE chat_id=? AND active=1", (message.chat.id,)).fetchone()
        if active:
            await message.reply("У цьому чаті вже є активний розіграш. Заверши його командою /giveaway_end.")
            return
        cur = c.execute("INSERT INTO giveaways(chat_id,prize,ends_at,active) VALUES(?,?,?,1)",
                        (message.chat.id, prize, ends))
        gid = cur.lastrowid
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🎟 Взяти участь", callback_data=f"join:{gid}")
    ]])
    await message.answer(f"🎉 РОЗІГРАШ!\\nПриз: {prize}\\nНатискай кнопку, щоб узяти участь.\\n"
                         f"Тривалість: {seconds} секунд.", reply_markup=kb)
    asyncio.create_task(finish_giveaway(bot, gid, message.chat.id, seconds))

@dp.callback_query(F.data.startswith("join:"))
async def join_giveaway(callback: CallbackQuery, bot: Bot):
    gid = int(callback.data.split(":")[1])
    with db() as c:
        g = c.execute("SELECT * FROM giveaways WHERE id=? AND active=1", (gid,)).fetchone()
        if not g or g["ends_at"] <= int(time.time()):
            await callback.answer("Цей розіграш уже завершено.", show_alert=True); return
        c.execute("INSERT OR IGNORE INTO entries(giveaway_id,user_id,username) VALUES(?,?,?)",
                  (gid, callback.from_user.id, callback.from_user.username or callback.from_user.full_name))
    await callback.answer("Ти береш участь! 🍀", show_alert=True)

async def finish_giveaway(bot: Bot, gid: int, chat_id: int, delay: int):
    await asyncio.sleep(delay)
    with db() as c:
        g = c.execute("SELECT * FROM giveaways WHERE id=? AND active=1", (gid,)).fetchone()
        if not g: return
        entries = c.execute("SELECT user_id,username FROM entries WHERE giveaway_id=?", (gid,)).fetchall()
        if entries:
            import random
            winner = random.choice(entries)
            c.execute("UPDATE giveaways SET active=0,winner_id=? WHERE id=?", (winner["user_id"], gid))
        else:
            winner = None
            c.execute("UPDATE giveaways SET active=0 WHERE id=?", (gid,))
    if winner:
        try:
            member = await bot.get_chat_member(chat_id, winner["user_id"])
            mention = member.user.mention_html()
        except Exception:
            mention = winner["username"]
        await bot.send_message(chat_id, f"🏆 РОЗІГРАШ ЗАВЕРШЕНО!\\nПриз: {g['prize']}\\nПереможець: {mention}",
                               parse_mode="HTML")
    else:
        await bot.send_message(chat_id, "Розіграш завершено, але учасників не було.")

@dp.message(Command("giveaway_end"))
async def giveaway_end(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    with db() as c:
        g = c.execute("SELECT id FROM giveaways WHERE chat_id=? AND active=1 ORDER BY id DESC LIMIT 1",
                      (message.chat.id,)).fetchone()
        if not g:
            await message.reply("Активного розіграшу немає."); return
        c.execute("UPDATE giveaways SET ends_at=? WHERE id=?", (int(time.time()), g["id"]))
    await message.reply("Завершую розіграш. Зачекай кілька секунд.")

@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message, bot: Bot):
    if not message.from_user or message.from_user.is_bot:
        return
    try:
        if await is_admin(bot, message.chat.id, message.from_user.id):
            return
    except Exception:
        pass
    text = (message.text or message.caption or "").lower()
    if not text: return
    with db() as c:
        rules = c.execute("SELECT phrase,action,minutes FROM rules WHERE chat_id=?", (message.chat.id,)).fetchall()
    for r in rules:
        if r["phrase"] in text:
            try:
                await message.delete()
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
            if r["action"] == "warn":
                with db() as c:
                    c.execute("""INSERT INTO warnings(chat_id,user_id,count) VALUES(?,?,1)
                                 ON CONFLICT(chat_id,user_id) DO UPDATE SET count=count+1""",
                              (message.chat.id, message.from_user.id))
                    count = c.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
                                      (message.chat.id, message.from_user.id)).fetchone()["count"]
                await bot.send_message(message.chat.id,
                    f"⚠️ {message.from_user.mention_html()}, попередження {count}: заборонена фраза.",
                    parse_mode="HTML")
            elif r["action"] == "mute":
                from datetime import timedelta
                until = datetime.now(timezone.utc).timestamp() + int(r["minutes"]) * 60
                try:
                    await bot.restrict_chat_member(message.chat.id, message.from_user.id,
                        permissions={"can_send_messages": False}, until_date=int(until))
                    await bot.send_message(message.chat.id,
                        f"🔇 {message.from_user.mention_html()} отримав(ла) мут на {r['minutes']} хв.",
                        parse_mode="HTML")
                except Exception:
                    await bot.send_message(message.chat.id, "Не вдалося видати мут. Перевір права бота.")
            elif r["action"] == "ban":
                try:
                    await bot.ban_chat_member(message.chat.id, message.from_user.id)
                    await bot.send_message(message.chat.id,
                        f"⛔ {message.from_user.mention_html()} заблокований(а) за порушення.",
                        parse_mode="HTML")
                except Exception:
                    await bot.send_message(message.chat.id, "Не вдалося заблокувати учасника. Перевір права бота.")
            break

async def main():
    init_db()
    bot = Bot(TOKEN)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())