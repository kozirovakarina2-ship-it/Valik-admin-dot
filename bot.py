import asyncio
import os
import re
import sqlite3
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ChatPermissions, BotCommand, BotCommandScopeAllGroupChats,
)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable first.")

DB = "bot_data.sqlite3"
dp = Dispatcher()
# Anti-flood: keep recent message timestamps per user in each chat.
recent_messages = defaultdict(deque)
last_flood_warning = {}
FLOOD_LIMIT = 5       # 5 messages
FLOOD_WINDOW = 8      # within 8 seconds
WARN_LIMIT = 3
AUTO_MUTE_MINUTES = 10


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
        c.execute("""CREATE TABLE IF NOT EXISTS moderation_log(
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER,
            user_id INTEGER, reason TEXT, created_at INTEGER)""")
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


async def add_warning(bot: Bot, chat_id: int, user_id: int, mention: str, reason: str):
    with db() as c:
        c.execute("""INSERT INTO warnings(chat_id,user_id,count) VALUES(?,?,1)
                     ON CONFLICT(chat_id,user_id) DO UPDATE SET count=count+1""",
                  (chat_id, user_id))
        count = c.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?",
                          (chat_id, user_id)).fetchone()["count"]
        c.execute("INSERT INTO moderation_log(chat_id,user_id,reason,created_at) VALUES(?,?,?,?)",
                  (chat_id, user_id, reason, int(time.time())))

    if count >= WARN_LIMIT:
        try:
            until = datetime.now(timezone.utc) + timedelta(minutes=AUTO_MUTE_MINUTES)
            await bot.restrict_chat_member(
                chat_id, user_id,
                permissions=ChatPermissions(can_send_messages=False),
                until_date=until,
            )
            with db() as c:
                c.execute("UPDATE warnings SET count=0 WHERE chat_id=? AND user_id=?", (chat_id, user_id))
            await bot.send_message(
                chat_id,
                f"🔇 {mention} отримує мут на {AUTO_MUTE_MINUTES} хвилин за {WARN_LIMIT} попередження. Лічильник скинуто.",
                parse_mode="HTML",
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            await bot.send_message(chat_id, "Не вдалося видати мут. Перевір права Валика: обмежувати учасників.")
    else:
        await bot.send_message(
            chat_id, f"⚠️ {mention}, попередження {count}/{WARN_LIMIT}. Причина: {reason}.",
            parse_mode="HTML",
        )


@dp.message(Command("start"))
async def start(message: Message):
    await message.answer(
        "Привіт! Я Валик — бот-модератор і організатор розіграшів.\n"
        "Додай мене в групу, надай права адміністратора та напиши /help."
    )


@dp.message(Command("help"))
async def help_cmd(message: Message):
    await message.answer(
        "🤖 ВАЛИК — КОМАНДИ\n\n"
        "Для адміністраторів:\n"
        "/rule_add фраза | warn — попередження за фразу\n"
        "/rule_add фраза | mute 10 — мут на 10 хвилин\n"
        "/rule_add фраза | ban — бан за фразу\n"
        "/rule_list — список правил\n"
        "/rule_del фраза — видалити правило\n"
        "/warn — попередити (відповіддю на повідомлення)\n"
        "/warnings — попередження учасника (відповіддю)\n"
        "/resetwarns — скинути попередження (відповіддю)\n"
        "/stats — статистика порушень\n"
        "/giveaway 60 | Приз — розіграш на 60 секунд\n"
        "/giveaway_end — завершити розіграш\n"
        "/rules — правила для всіх\n\n"
        "Автоматично: захист від флуду, блокування запрошень в інші Telegram-чати, 3 попередження = мут на 10 хв."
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
    action, minutes = bits[0], 10
    if action == "mute":
        try: minutes = max(1, min(10080, int(bits[1])))
        except (IndexError, ValueError):
            await message.reply("Для муту вкажи хвилини: mute 10")
            return
    with db() as c:
        c.execute("INSERT OR REPLACE INTO rules(chat_id,phrase,action,minutes) VALUES(?,?,?,?)",
                  (message.chat.id, phrase.lower(), action, minutes))
    await message.reply(f"✅ Правило додано: «{phrase}» → {action}" + (f" на {minutes} хв." if action == "mute" else ""))


@dp.message(Command("rule_list"))
async def rule_list(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    with db() as c:
        rows = c.execute("SELECT phrase,action,minutes FROM rules WHERE chat_id=? ORDER BY phrase",
                         (message.chat.id,)).fetchall()
    if not rows:
        await message.reply("Правил поки немає.")
    else:
        lines = [f"• {r['phrase']} → {r['action']}" + (f" {r['minutes']} хв." if r['action'] == "mute" else "") for r in rows]
        await message.reply("Правила чату:\n" + "\n".join(lines))


@dp.message(Command("rule_del"))
async def rule_del(message: Message, bot: Bot, command: CommandObject):
    if not await require_admin(message, bot): return
    phrase = (command.args or "").strip().lower()
    if not phrase:
        await message.reply("Формат: /rule_del фраза")
        return
    with db() as c:
        cur = c.execute("DELETE FROM rules WHERE chat_id=? AND phrase=?", (message.chat.id, phrase))
    await message.reply("Правило видалено." if cur.rowcount else "Такого правила не знайшов.")


def build_public_rules(chat_id: int) -> str:
    # Keep all custom phrase rules created by admins with /rule_add.
    with db() as c:
        rows = c.execute(
            "SELECT phrase, action, minutes FROM rules WHERE chat_id=? ORDER BY phrase",
            (chat_id,),
        ).fetchall()

    lines = [
        "📜 ПРАВИЛА ЧАТУ",
        "",
        "1. Поважайте інших учасників. Не цькуйте та не принижуйте людей.",
        "2. Не погрожуйте учасникам чату.",
        "3. Не флудіть і не надсилайте багато однакових повідомлень.",
        "4. Не надсилайте запрошення в сторонні Telegram-чати.",
        "5. Дотримуйтеся додаткових правил, встановлених адміністраторами.",
        "",
        "⚖️ ЯК ПРАЦЮЄ МОДЕРАЦІЯ",
        f"• За порушення правил можуть видаватися попередження. Після {WARN_LIMIT} попереджень — мут на {AUTO_MUTE_MINUTES} хвилин.",
        "• За серйозні порушення адміністрація може видати мут або бан.",
        "• Легкі слова та дружні жарти самі по собі не є порушенням.",
        "",
        "🚫 ДОДАТКОВІ ПРАВИЛА, ДОДАНІ АДМІНАМИ",
    ]

    if rows:
        for row in rows:
            action = row["action"]
            if action == "warn":
                consequence = "попередження"
            elif action == "mute":
                consequence = f"мут на {row['minutes']} хв."
            else:
                consequence = "бан"
            lines.append(f"• Не використовувати «{row['phrase']}» — {consequence}")
    else:
        lines.append("Поки додаткових заборонених фраз немає.")

    lines += [
        "",
        "Якщо ви не згодні з покаранням або маєте питання — зверніться до адміністратора.",
        "Переглянути правила можна командою /rules.",
    ]
    return "\\n".join(lines)


@dp.message(Command("rules"))
async def public_rules(message: Message):
    await message.answer(build_public_rules(message.chat.id))


@dp.message(Command("warn"))
async def manual_warn(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    target = message.reply_to_message.from_user if message.reply_to_message else None
    if not target:
        await message.reply("Використай /warn відповіддю на повідомлення учасника.")
        return
    if await is_admin(bot, message.chat.id, target.id):
        await message.reply("Адміністраторів не можна попереджати цією командою.")
        return
    await add_warning(bot, message.chat.id, target.id, target.mention_html(), "попередження від адміністратора")


@dp.message(Command("warnings"))
async def warnings_cmd(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    target = message.reply_to_message.from_user if message.reply_to_message else None
    if not target:
        await message.reply("Використай /warnings відповіддю на повідомлення учасника.")
        return
    with db() as c:
        row = c.execute("SELECT count FROM warnings WHERE chat_id=? AND user_id=?", (message.chat.id, target.id)).fetchone()
    await message.reply(f"⚠️ {target.mention_html()}: {row['count'] if row else 0}/{WARN_LIMIT} активних попереджень.", parse_mode="HTML")


@dp.message(Command("resetwarns"))
async def reset_warns(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    target = message.reply_to_message.from_user if message.reply_to_message else None
    if not target:
        await message.reply("Використай /resetwarns відповіддю на повідомлення учасника.")
        return
    with db() as c:
        c.execute("DELETE FROM warnings WHERE chat_id=? AND user_id=?", (message.chat.id, target.id))
    await message.reply("Лічильник попереджень скинуто.")


@dp.message(Command("stats"))
async def stats(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    with db() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM moderation_log WHERE chat_id=?", (message.chat.id,)).fetchone()["n"]
        warned = c.execute("SELECT COUNT(*) AS n FROM warnings WHERE chat_id=? AND count>0", (message.chat.id,)).fetchone()["n"]
        rules = c.execute("SELECT COUNT(*) AS n FROM rules WHERE chat_id=?", (message.chat.id,)).fetchone()["n"]
    await message.reply(f"📊 Статистика Валика\nПорушень зафіксовано: {total}\nУчасників з активними попередженнями: {warned}\nПравил-фраз: {rules}")


@dp.message(Command("giveaway"))
async def giveaway(message: Message, bot: Bot, command: CommandObject):
    if not await require_admin(message, bot): return
    raw = (command.args or "").strip()
    if "|" not in raw:
        await message.reply("Формат: /giveaway 60 | 5 USDT")
        return
    seconds_s, prize = [x.strip() for x in raw.split("|", 1)]
    try: seconds = max(30, min(604800, int(seconds_s)))
    except ValueError:
        await message.reply("Вкажи тривалість у секундах, мінімум 30.")
        return
    if not prize:
        await message.reply("Вкажи приз.")
        return
    ends = int(time.time()) + seconds
    with db() as c:
        active = c.execute("SELECT id FROM giveaways WHERE chat_id=? AND active=1", (message.chat.id,)).fetchone()
        if active:
            await message.reply("У цьому чаті вже є активний розіграш. Заверши його командою /giveaway_end.")
            return
        cur = c.execute("INSERT INTO giveaways(chat_id,prize,ends_at,active) VALUES(?,?,?,1)",
                        (message.chat.id, prize, ends))
        gid = cur.lastrowid
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🎟 Взяти участь", callback_data=f"join:{gid}")]])
    await message.answer(f"🎉 РОЗІГРАШ!\nПриз: {prize}\nНатискай кнопку, щоб узяти участь.\nТривалість: {seconds} секунд.", reply_markup=kb)
    asyncio.create_task(finish_giveaway(bot, gid, message.chat.id, seconds))


@dp.callback_query(F.data.startswith("join:"))
async def join_giveaway(callback: CallbackQuery):
    gid = int(callback.data.split(":")[1])
    with db() as c:
        g = c.execute("SELECT * FROM giveaways WHERE id=? AND active=1", (gid,)).fetchone()
        if not g or g["ends_at"] <= int(time.time()):
            await callback.answer("Цей розіграш уже завершено.", show_alert=True)
            return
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
        await bot.send_message(chat_id, f"🏆 РОЗІГРАШ ЗАВЕРШЕНО!\nПриз: {g['prize']}\nПереможець: {mention}", parse_mode="HTML")
    else:
        await bot.send_message(chat_id, "Розіграш завершено, але учасників не було.")


@dp.message(Command("giveaway_end"))
async def giveaway_end(message: Message, bot: Bot):
    if not await require_admin(message, bot): return
    with db() as c:
        g = c.execute("SELECT id FROM giveaways WHERE chat_id=? AND active=1 ORDER BY id DESC LIMIT 1", (message.chat.id,)).fetchone()
        if not g:
            await message.reply("Активного розіграшу немає.")
            return
        c.execute("UPDATE giveaways SET ends_at=? WHERE id=?", (int(time.time()), g["id"]))
    await message.reply("Завершую розіграш. Зачекай кілька секунд.")


@dp.message(F.new_chat_members)
async def welcome_new_members(message: Message):
    for member in message.new_chat_members:
        if member.is_bot:
            continue
        await message.answer(
            f"👋 Ласкаво просимо, {member.mention_html()}!\\n"
            "Раді бачити тебе в нашому чаті 💛\\n\\n"
            + build_public_rules(message.chat.id),
            parse_mode="HTML",
        )


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def moderate(message: Message, bot: Bot):
    user = message.from_user
    if not user or user.is_bot:
        return
    try:
        if await is_admin(bot, message.chat.id, user.id):
            return
    except Exception:
        pass

    # Anti-flood: 5 messages in 8 seconds.
    key = (message.chat.id, user.id)
    now = time.monotonic()
    queue = recent_messages[key]
    queue.append(now)
    while queue and now - queue[0] > FLOOD_WINDOW:
        queue.popleft()
    if len(queue) >= FLOOD_LIMIT:
        try:
            await message.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        last = last_flood_warning.get(key, 0)
        if now - last > FLOOD_WINDOW:
            last_flood_warning[key] = now
            await add_warning(bot, message.chat.id, user.id, user.mention_html(), "флуд")
        queue.clear()
        return

    text = (message.text or message.caption or "").lower()
    if not text:
        return

    # Delete Telegram group/channel invite links (not ordinary website links).
    invite_pattern = r"(?:https?://)?(?:www\.)?(?:t\.me/\+|t\.me/joinchat/|telegram\.me/joinchat/)"
    if re.search(invite_pattern, text):
        try:
            await message.delete()
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
        await add_warning(bot, message.chat.id, user.id, user.mention_html(), "запрошення в сторонній Telegram-чат")
        return

    with db() as c:
        rules = c.execute("SELECT phrase,action,minutes FROM rules WHERE chat_id=?", (message.chat.id,)).fetchall()
    for rule in rules:
        if rule["phrase"] in text:
            try:
                await message.delete()
            except (TelegramBadRequest, TelegramForbiddenError):
                pass
            if rule["action"] == "warn":
                await add_warning(bot, message.chat.id, user.id, user.mention_html(), f"заборонена фраза «{rule['phrase']}»")
            elif rule["action"] == "mute":
                try:
                    until = datetime.now(timezone.utc) + timedelta(minutes=int(rule["minutes"]))
                    await bot.restrict_chat_member(message.chat.id, user.id,
                        permissions=ChatPermissions(can_send_messages=False), until_date=until)
                    await bot.send_message(message.chat.id,
                        f"🔇 {user.mention_html()} отримав(ла) мут на {rule['minutes']} хв.", parse_mode="HTML")
                except (TelegramBadRequest, TelegramForbiddenError):
                    await bot.send_message(message.chat.id, "Не вдалося видати мут. Перевір права Валика.")
            elif rule["action"] == "ban":
                try:
                    await bot.ban_chat_member(message.chat.id, user.id)
                    await bot.send_message(message.chat.id, f"⛔ {user.mention_html()} заблокований(а) за порушення.", parse_mode="HTML")
                except (TelegramBadRequest, TelegramForbiddenError):
                    await bot.send_message(message.chat.id, "Не вдалося заблокувати учасника. Перевір права Валика.")
            break


async def main():
    init_db()
    bot = Bot(TOKEN)
    # Show the full command list to every group member.
    # Admin-only handlers still enforce permissions with require_admin().
    await bot.set_my_commands(
        [
            BotCommand(command="help", description="Показати список команд"),
            BotCommand(command="rules", description="Правила чату"),
            BotCommand(command="rule_add", description="Додати правило (адміни)"),
            BotCommand(command="rule_list", description="Список правил (адміни)"),
            BotCommand(command="rule_del", description="Видалити правило (адміни)"),
            BotCommand(command="warn", description="Видати попередження (адміни)"),
            BotCommand(command="warnings", description="Переглянути попередження (адміни)"),
            BotCommand(command="resetwarns", description="Скинути попередження (адміни)"),
            BotCommand(command="stats", description="Статистика (адміни)"),
            BotCommand(command="giveaway", description="Запустити розіграш (адміни)"),
            BotCommand(command="giveaway_end", description="Завершити розіграш (адміни)"),
        ],
        scope=BotCommandScopeAllGroupChats(),
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())