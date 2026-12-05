import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from html import escape
from urllib.parse import parse_qsl, quote

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup, MenuButtonWebApp, WebAppInfo)
from aiohttp import web

import market

# Barcha maxfiy ma'lumotlar Render -> Environment bo'limidan olinadi
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
ADMIN_USER = os.environ["ADMIN_USER"]
CARD = os.environ["CARD_NUMBER"]


def to_url(value):
    """@kanal, t.me/kanal yoki to'liq link -> to'g'ri havola."""
    v = value.strip().strip("\"'")
    if v.startswith(("https://", "http://")):
        return v
    if v.startswith("t.me/"):
        return "https://" + v
    return "https://t.me/" + v.lstrip("@")


MAIN_LINK = to_url(os.environ["MAIN_CHANNEL_LINK"])
# Ochiq kanalda ID shart emas: @username linkdan olinadi
MAIN_ID = os.getenv("MAIN_CHANNEL_ID") or "@" + MAIN_LINK.rstrip("/").split("/")[-1].lstrip("@")
if MAIN_ID.startswith("@+"):
    raise SystemExit("Asosiy kanal yopiq: MAIN_CHANNEL_ID kiriting yoki kanalni ochiq qiling")
if MAIN_ID.startswith("-"):
    MAIN_ID = int(MAIN_ID)
DB_PATH = os.getenv("DB_PATH", "bot.db")
# To'liq kinolar saqlanadigan yopiq kanal (ixtiyoriy). Bot unda admin bo'lishi kerak.
def parse_channel(v):
    """ID, @nom, t.me/nom yoki t.me/c/123/5 (yopiq kanal post linki) -> ID yoki @nom."""
    v = v.strip().strip("\"'")
    if not v:
        return None
    if re.fullmatch(r"-\d+", v):
        return int(v)
    if v.isdigit():
        return int("-100" + v)
    m = re.search(r"t\.me/c/(\d+)", v)
    if m:
        return int("-100" + m.group(1))
    if "t.me/+" in v or "joinchat" in v or v.startswith("+"):
        raise ValueError("Taklif linkidan kanal ID si aniqlanmaydi. Kanaldagi biror postning linkini "
                         "(t.me/c/123.../5) yoki -100... ID ni kiriting")
    return "@" + v.rstrip("/").split("/")[-1].lstrip("@")


try:
    STORAGE_REF = parse_channel(os.getenv("STORAGE_CHANNEL_ID", ""))
except ValueError as e:
    print("OGOHLANTIRISH, ombor kanali o'chirildi:", e)  # bot to'xtamaydi
    STORAGE_REF = None
STORAGE_ID = STORAGE_REF if isinstance(STORAGE_REF, int) else None
# Render bu manzilni o'zi beradi
APP_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
APP_URL = APP_URL + "/app" if APP_URL else ""
# 4 ta zayavkali kanal: faqat CH1_LINK ... CH4_LINK (a'zolik tekshirilmaydi)
CHANNELS = [to_url(os.environ[f"CH{i}_LINK"]) for i in range(1, 5) if os.getenv(f"CH{i}_LINK")]

# Narx 0 bo'lsa mahsulot sotilmaydi. Narxni admin panelda yoki shu yerda kiriting.
CATEGORIES = {"stars": "⭐ Stars", "premium": "💎 Premium", "gift": "🎁 Gift"}
PRODUCTS = {
    **{f"s{n}": ("stars", f"⭐ {n} Stars", 0) for n in (50, 75, 100, 500, 1000)},
    **{f"p{n}": ("premium", f"💎 Premium {t}", 0)
       for n, t in ((3, "3 oy"), (6, "6 oy"), (12, "1 yil"))},
    **{f"g{n}": ("gift", f"🎁 {n} Stars lik Gift", 0) for n in (15, 25, 50, 100)},
}

dp = Dispatcher()


class DB:
    def __init__(self, path):
        self.con = sqlite3.connect(path, isolation_level=None)
        self.con.row_factory = sqlite3.Row

    def _run(self, sql, args):
        return self.con.execute(sql, {str(i): a for i, a in enumerate(args, 1)})

    async def execute(self, sql, *args):
        if not args:
            return self.con.executescript(sql)
        cur = self._run(sql, args)
        return f"{sql.split()[0]} {cur.rowcount}"

    async def fetchrow(self, sql, *args):
        rows = self._run(sql, args).fetchall()
        return rows[0] if rows else None

    async def fetchval(self, sql, *args):
        row = await self.fetchrow(sql, *args)
        return row[0] if row else None


db = DB(DB_PATH)
dp.message.filter(F.chat.type == "private")


class Add(StatesGroup):
    video = State()
    code = State()
    title = State()
    info = State()
    clip = State()


class Post(StatesGroup):
    content = State()
    confirm = State()


class Admin(StatesGroup):
    delete = State()
    price = State()


class Order(StatesGroup):
    target = State()
    receipt = State()


B_SEARCH, B_SHOP, B_HELP, B_PANEL = "🎬 Kino qidirish", "🛒 Do'kon", "📞 Yordam", "⚙️ Admin panel"
A_ADD, A_POST, A_DEL, A_PRICE = "➕ Kino qo'shish", "📤 Kanalga post", "🗑 Kino o'chirish", "💰 Narxlar"
A_STAT, A_BACKUP, A_TEST, A_BACK = "📊 Statistika", "💾 Zaxira", "🔍 Kanal tekshiruvi", "⬅️ Orqaga"


def reply(*rows):
    return ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
        [KeyboardButton(text=t) for t in row] for row in rows])


def menu(user_id):
    rows = [[B_SEARCH, B_SHOP], [B_HELP]]
    if user_id == ADMIN_ID:
        rows.append([B_PANEL])
    return reply(*rows)


panel = reply([A_ADD, A_POST], [A_DEL, A_PRICE], [A_STAT, A_BACKUP], [A_TEST, A_BACK])


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in rows])


def btn(text, data=None, url=None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


async def init_db():
    await db.execute(market.TABLES)
    await db.execute("""
    CREATE TABLE IF NOT EXISTS users(id BIGINT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS movies(code TEXT PRIMARY KEY, file_id TEXT, title TEXT, info TEXT);
    CREATE TABLE IF NOT EXISTS passed(user_id BIGINT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS posters(code TEXT PRIMARY KEY, file_id TEXT);
    CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
    CREATE TABLE IF NOT EXISTS prices(key TEXT PRIMARY KEY, price BIGINT);
    CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY AUTOINCREMENT, user_id BIGINT,
        product TEXT, target TEXT, status TEXT DEFAULT 'new');
    """)


async def main_joined(bot: Bot, user_id: int):
    try:
        member = await bot.get_chat_member(MAIN_ID, user_id)
    except TelegramAPIError as e:
        print(f"Asosiy kanal tekshirilmadi: {e}")
        return False
    return member.status in ("creator", "administrator", "member") or (
        member.status == "restricted" and member.is_member)


async def gate(bot: Bot, user_id: int):
    seen = not CHANNELS or await db.fetchval(
        "SELECT 1 FROM passed WHERE user_id=$1", user_id)
    if seen and await main_joined(bot, user_id):
        return True
    rows = [btn(f"➕ {n}-kanal", url=l) for n, l in enumerate(CHANNELS, 1)]
    await bot.send_message(
        user_id, "🔐 Kino olish uchun kanallarga a'zo bo'ling yoki zayavka yuboring:",
        reply_markup=kb(rows + [btn("📢 Asosiy kanal", url=MAIN_LINK),
                                btn("✅ Tekshirish", "check")]))
    return False


# Telegram xabar effektlari (faqat shaxsiy chatda ishlaydi)
FIRE, PARTY, HEART = "5104841245755180586", "5046509860389126442", "5159385139981059251"


async def boom(bot: Bot, chat_id: int, text: str, effect=PARTY, markup=None):
    """Bayram effekti bilan xabar; effekt ishlamasa oddiy xabar."""
    try:
        await bot.send_message(chat_id, text, message_effect_id=effect, reply_markup=markup)
    except TelegramAPIError:
        await bot.send_message(chat_id, text, reply_markup=markup)


async def play(bot: Bot, chat_id: int, frames, delay=0.5, effect=None):
    """Bitta xabarni kadrma-kadr o'zgartiradi; oxirgi kadr albatta yetib boradi."""
    msg = None
    try:
        msg = await bot.send_message(chat_id, frames[0])
        for frame in frames[1:-1] if effect else frames[1:]:
            await asyncio.sleep(delay)
            await msg.edit_text(frame)
        if not effect:
            return
        await asyncio.sleep(delay)
        await msg.delete()
    except TelegramAPIError as e:
        print(f"Animatsiya: {e}")
        if msg:
            try:
                await msg.delete()
            except TelegramAPIError:
                pass
    await boom(bot, chat_id, frames[-1], effect or PARTY)


def bar(title, icons="🎞🍿🎬✨"):
    return [f"{icon} <b>{title}</b>\n\n{'🟥' * n}{'⬛' * (4 - n)}  {n * 25}%"
            for n, icon in enumerate(icons, 1)]


def intro(name):
    curtain = "🟥" * 9
    screen = lambda middle: f"{curtain}\n\n{middle}\n\n{curtain}"
    return [
        "🎬",
        screen("⬛⬛⬛⬛⬛⬛⬛⬛⬛"),
        screen("⬛⬛⬛  3️⃣  ⬛⬛⬛"),
        screen("⬛⬛⬛  2️⃣  ⬛⬛⬛"),
        screen("⬛⬛⬛  1️⃣  ⬛⬛⬛"),
        screen("💥 <b>MOTOR! KAMERA!</b> 💥"),
        screen("🎥 <b>K I N O</b>"),
        screen("🎥 <b>K I N O   B O T</b> 🍿"),
        screen("✨🌟 <b>K I N O   B O T</b> 🌟✨"),
        f"🎆🎇✨🎉✨🎇🎆\n\n👑 <b>Xush kelibsiz, {name}!</b>\n\n"
        "🎬 Eng sara kinolar\n⭐ Telegram Stars\n💎 Telegram Premium\n🎁 Giftlar\n\n"
        "🍿 <i>Yoqimli tomosha!</i>",
    ]


@dp.message(CommandStart())
async def start(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await db.execute("INSERT INTO users VALUES($1) ON CONFLICT DO NOTHING", m.from_user.id)
    name = escape(m.from_user.first_name)
    gif = await db.fetchval("SELECT value FROM settings WHERE key=$1", "gif")
    if gif:
        try:
            await m.answer_animation(gif)
        except TelegramAPIError as e:
            print(f"GIF: {e}")
    await play(bot, m.chat.id, intro(name), 0.55, FIRE)
    await m.answer("👇 Bo'limni tanlang yoki kino kodini yuboring.", reply_markup=menu(m.from_user.id))
    if APP_URL:
        await m.answer("✨ Yangi: ilova rejimi!", reply_markup=kb([InlineKeyboardButton(
            text="🚀 Kino va Do'kon", web_app=WebAppInfo(url=APP_URL))]))
    await gate(bot, m.from_user.id)


@dp.callback_query(F.data == "check")
async def check(c: CallbackQuery, bot: Bot):
    if not await main_joined(bot, c.from_user.id):
        return await c.answer("❗ Avval asosiy kanalga a'zo bo'ling", show_alert=True)
    await db.execute("INSERT INTO passed VALUES($1) ON CONFLICT DO NOTHING", c.from_user.id)
    await c.answer("✅ Tasdiqlandi")
    await play(bot, c.from_user.id, ["🔐", "🛰 <b>Tekshirilmoqda...</b>", "🔓 <b>Qulf ochildi!</b>",
                                     "🎉 Rahmat! Endi kino kodini yuboring."], effect=PARTY)


# ---------- Umumiy ----------
@dp.message(Command("cancel"))
@dp.message(F.text == A_BACK)
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🏠 Bosh menyu", reply_markup=menu(m.from_user.id))


@dp.message(F.text == B_SEARCH)
async def search(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await play(bot, m.chat.id, ["🔍", "🔎 <b>Arxiv ochilmoqda...</b>\n📼▫️▫️▫️", "📼📼▫️▫️\n🔎 <b>Javonlar titilmoqda...</b>",
                                 "📼📼📼📼\n✨ <b>Tayyor!</b>", "🎯 <b>Kino kodini yuboring:</b>"], 0.4)


@dp.message(F.text == B_HELP)
async def help_(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await play(bot, m.chat.id, ["📞", "📲 Bog'lanmoqda...", f"👨‍💻 Admin: {escape(ADMIN_USER)}"])


# ---------- Do'kon ----------
async def price_of(key):
    value = await db.fetchval("SELECT price FROM prices WHERE key=$1", key)
    return value if value is not None else PRODUCTS[key][2]


def categories():
    return kb([btn(title, f"cat:{key}") for key, title in CATEGORIES.items()])


@dp.message(F.text == B_SHOP)
async def shop(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await play(bot, m.chat.id, ["🛒", "🔒 <b>VIP do'kon</b>", "🔓 <b>Eshiklar ochilmoqda...</b>",
                                 "⭐ 💎 🎁", "✨⭐✨💎✨🎁✨", "👑 <b>VIP do'konga xush kelibsiz!</b>"], 0.4, HEART)
    await m.answer("👇 Bo'limni tanlang:", reply_markup=categories())


@dp.callback_query(F.data.startswith("cat:"))
async def category(c: CallbackQuery):
    cat = c.data.split(":")[1]
    rows = []
    for key, (group, name, _) in PRODUCTS.items():
        if group == cat:
            price = await price_of(key)
            label = f"{price:,} so'm".replace(",", " ") if price else "tez orada"
            rows.append(btn(f"{name} — {label}", f"buy:{key}"))
    await c.answer()
    await c.message.edit_text(f"{CATEGORIES.get(cat, '')} bo'limi:",
                              reply_markup=kb(rows + [btn("⬅️ Orqaga", "shop")]))


@dp.callback_query(F.data == "shop")
async def back_shop(c: CallbackQuery):
    await c.answer()
    await c.message.edit_text("👇 Bo'limni tanlang:", reply_markup=categories())


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, state: FSMContext, bot: Bot):
    key = c.data.split(":")[1]
    if key not in PRODUCTS or not await price_of(key):
        return await c.answer("⏳ Bu mahsulot tez orada sotuvga chiqadi", show_alert=True)
    await c.answer()
    await state.set_state(Order.target)
    await state.update_data(product=key, price=await price_of(key))
    await play(bot, c.from_user.id, ["📝", "✍️ Buyurtma ochilmoqda...",
                                     "👤 <b>Kimga olinadi? @username yuboring:</b>"])


@dp.message(Order.target, F.text)
async def target(m: Message, state: FSMContext, bot: Bot):
    d = await state.update_data(target=m.text[:64])
    await state.set_state(Order.receipt)
    await play(bot, m.chat.id, bar("To'lov ma'lumoti tayyorlanmoqda...", "🧾💳💰✅") + [
        f"{PRODUCTS[d['product']][1]} → {escape(d['target'])}\n💰 {d['price']} so'm\n"
        f"💳 <code>{escape(CARD)}</code>\n\n📸 To'lab, chek rasmini yuboring."], 0.4)


@dp.message(Order.receipt, F.photo)
async def receipt(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    name = PRODUCTS[d["product"]][1]
    oid = await db.fetchval(
        "INSERT INTO orders(user_id,product,target) VALUES($1,$2,$3) RETURNING id",
        m.from_user.id, name, d["target"])
    await bot.send_photo(
        ADMIN_ID, m.photo[-1].file_id,
        caption=f"🧾 Buyurtma #{oid}\n{name} - {d['price']} so'm\nKimga: {escape(d['target'])}",
        reply_markup=kb([btn("✅ Bajarildi", f"ok:{oid}"), btn("❌ Rad etish", f"no:{oid}")]))
    await play(bot, m.chat.id, ["📤", "📨 Chek yuborilmoqda...",
                                f"🎉 Buyurtma #{oid} qabul qilindi. Admin tekshiradi."], effect=PARTY)


@dp.callback_query(F.data.regexp(r"^(ok|no):\d+$"), F.from_user.id == ADMIN_ID)
async def decide(c: CallbackQuery, bot: Bot):
    action, oid = c.data.split(":")
    user_id = await db.fetchval(
        "UPDATE orders SET status=$1 WHERE id=$2 AND status='new' RETURNING user_id",
        action, int(oid))
    if not user_id:
        return await c.answer("Allaqachon ko'rilgan")
    await c.answer("Tayyor")
    await c.message.edit_reply_markup(reply_markup=None)
    text = "✅ bajarildi 🎊" if action == "ok" else f"❌ rad etildi. Admin: {escape(ADMIN_USER)}"
    await play(bot, user_id, ["📦", "⏳ Buyurtma holati yangilanmoqda...", f"Buyurtma #{oid} {text}"])


# ---------- Admin panel ----------
admin = F.from_user.id == ADMIN_ID


@dp.message(F.text == B_PANEL, admin)
@dp.message(Command("admin"), admin)
async def open_panel(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await play(bot, m.chat.id, ["🔐", "🔓 Panel ochilmoqda...", "👑 Xush kelibsiz, admin!"], 0.4)
    await m.answer("👇 Amalni tanlang:", reply_markup=panel)


@dp.message(F.text == A_ADD, admin)
async def add_begin(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Add.video)
    await m.answer("1/5 🎬 To'liq kinoni yuboring (video yoki fayl). Bekor qilish: /cancel", reply_markup=panel)


@dp.message(F.text == A_POST, admin)
async def post_begin(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Post.content)
    await m.answer("📤 Kanalga chiqadigan postni yuboring: video parcha, rasm yoki matn. "
                   "Izohiga mazmuni va kino kodini yozing.", reply_markup=panel)


@dp.message(F.text == A_DEL, admin)
async def del_begin(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Admin.delete)
    await m.answer("🗑 O'chiriladigan kino kodini yuboring:")


@dp.message(F.text == A_PRICE, admin)
async def price_begin(m: Message, state: FSMContext):
    await state.clear()
    await state.set_state(Admin.price)
    lines = [f"<code>{k}</code>  {v[1]}: {await price_of(k)}" for k, v in PRODUCTS.items()]
    await m.answer("💰 Narxlar:\n" + "\n".join(lines) +
                   "\n\nO'zgartirish uchun yozing (har qatorda bittadan):\n<code>kod narx</code>\n"
                   "Tugatish: /cancel")


@dp.message(F.text == A_STAT, admin)
async def stat(m: Message):
    u = await db.fetchval("SELECT COUNT(*) FROM users")
    k = await db.fetchval("SELECT COUNT(*) FROM movies")
    o = await db.fetchval("SELECT COUNT(*) FROM orders")
    await m.answer(f"📊 Statistika\n👥 Foydalanuvchi: {u}\n🎬 Kino: {k}\n🧾 Buyurtma: {o}")


@dp.message(F.text == A_BACKUP, admin)
@dp.message(Command("backup"), admin)
async def backup(m: Message, bot: Bot):
    global _last_hash
    _last_hash = None  # qo'lda bosilganda har doim yangi zaxira yuboriladi va yopishtiriladi
    await do_backup(bot)
    await m.answer("💾 Zaxira yuborildi va yopishtirildi. Qo'lda tiklash: shu faylga /restore izohi")


@dp.message(F.document, Command("restore"), admin)
async def restore(m: Message, bot: Bot):
    tmp = DB_PATH + ".new"
    await bot.download(m.document, tmp)
    try:
        src = sqlite3.connect(tmp)
        src.execute("SELECT COUNT(*) FROM movies")
        src.backup(db.con)
        src.close()
        await init_db()
        await m.answer("✅ Baza tiklandi.")
    except sqlite3.Error:
        await m.answer("❌ Bu to'g'ri zaxira fayli emas.")
    finally:
        os.remove(tmp)


@dp.message(F.text == A_TEST, admin)
async def diagnose(m: Message, bot: Bot):
    me = await bot.me()
    try:
        member = await bot.get_chat_member(MAIN_ID, me.id)
        main = "✅ bot admin" if member.status == "administrator" else "❌ bot admin emas"
    except TelegramAPIError as e:
        main = f"❌ {escape(str(e))}"
    if STORAGE_ID:
        try:
            st = await bot.get_chat_member(STORAGE_ID, me.id)
            store = "✅ bot admin" if st.status == "administrator" else "❌ bot admin emas"
        except TelegramAPIError as e:
            store = f"❌ {escape(str(e))}"
        store = f"{STORAGE_ID}: {store}"
    else:
        store = "❌ o'rnatilmagan (STORAGE_CHANNEL_ID)"
    await db.execute("DELETE FROM passed WHERE user_id=$1", m.from_user.id)
    await m.answer(f"📢 Asosiy kanal {escape(str(MAIN_ID))}: {main}\n"
                   f"🗄 Ombor kanali {store}\n"
                   f"➕ Zayavka linklari: {len(CHANNELS)} ta\n\n"
                   "🔄 Obunangiz qayta tiklandi, /start bosib sinang.")


@dp.message(F.animation, Command("gif"), admin)
async def set_gif(m: Message):
    await db.execute("INSERT INTO settings VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=$2",
                     "gif", m.animation.file_id)
    await m.answer("✅ Start GIF saqlandi. /start bilan ko'ring.")


# --- ilova uchun rasmlar ---
def poster_id(m: Message):
    if m.photo:
        return m.photo[-1].file_id
    if m.video and m.video.thumbnail:
        return m.video.thumbnail.file_id
    if m.document and m.document.thumbnail:
        return m.document.thumbnail.file_id
    return None


def caption_code(text):
    """'Kino kodi: 101' ko'rinishidagi yozuvdan kodni oladi."""
    found = re.search(r"(?i)\bkod(?:i)?\b\s*[:#\-]?\s*(\w+)", text or "")
    return found.group(1) if found else None


async def save_poster(code, file_id, force=False):
    if not (code and file_id):
        return False
    if not force and not await db.fetchval("SELECT 1 FROM movies WHERE code=$1", code):
        return False
    await db.execute("INSERT INTO posters VALUES($1,$2) ON CONFLICT(code) DO UPDATE SET file_id=$2",
                     code, file_id)
    return True


CODE_LINE = re.compile(r"(?i)\bkod(?:i)?\b\s*[:#\-]?\s*\w+")
PROMO_LINE = re.compile(r"(?i)@\w{3,}|t\.me/|telegram\.me/|bizning\s+(?:bot|kanal|sahifa)"
                        r"|^\W*yuklash\s*:\s*\d+\s*$")
MOVIE_FOOTER = os.getenv("MOVIE_FOOTER", "").strip()  # ixtiyoriy: o'zingizning bot/kanal manzilingiz


def clean_info(text):
    """Boshqa bot/kanal manzillari, havolalari va ularning statistikasi yozilgan qatorlarni olib tashlaydi."""
    lines = [ln for ln in (text or "").split("\n") if not PROMO_LINE.search(ln)]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def parse_caption(caption):
    """Izohdan (kod, nom, mazmun) ajratadi. Kod qatori va boshqa bot reklamasi olib tashlanadi.
    Namuna: '#Kino kodi 4646 / O'q o'tmas / Armor (2024) / Video: 1080p ...'"""
    lines = (caption or "").replace("\r", "").split("\n")
    code, kept, found = caption_code(caption), [], False
    for ln in lines:
        if not found and code and CODE_LINE.search(ln):
            found = True
            continue
        if PROMO_LINE.search(ln):
            continue
        kept.append(ln.strip())
    paras, cur = [], []
    for ln in kept + [""]:
        if ln:
            cur.append(ln)
        elif cur:
            paras.append(cur)
            cur = []
    if not paras:
        return code, "", ""
    if len(paras) == 1:  # bo'sh qator yo'q: birinchi qator nom, qolgani mazmun
        return code, paras[0][0], "\n".join(paras[0][1:])
    head = paras[0]
    title, first_rest = (" · ".join(head), []) if len(head) <= 2 else (head[0], head[1:])
    info = "\n\n".join("\n".join(x) for x in ([first_rest] if first_rest else []) + paras[1:])
    return code, title, info


async def register_storage_movie(bot: Bot, m: Message):
    """Ombor kanaliga tashlangan kino. Izohda "Kod 1" bo'lsa shu kod, bo'lmasa post raqami kod bo'ladi."""
    file_id = m.video.file_id if m.video else "doc:" + m.document.file_id
    media = m.video or m.document
    custom, title, info = parse_caption(m.caption)
    code = custom or str(m.message_id)
    title = (title or getattr(media, "file_name", None) or "Kino")[:100]
    info = info[:600]
    if await db.fetchval("SELECT 1 FROM movies WHERE code=$1", code):
        return await bot.send_message(
            ADMIN_ID, f"⚠️ Omborga tushdi, lekin <code>{escape(code)}</code> kodi band. "
                      "Izohga boshqa kod yozib, kinoni qayta tashlang.")
    await db.execute("INSERT INTO movies VALUES($1,$2,$3,$4)", code, file_id, title, info)
    await save_poster(code, poster_id(m))  # videoning muqovasi ilovada rasm bo'lib chiqadi
    cleaned = "\n".join(ln for ln in (m.caption or "").split("\n") if not PROMO_LINE.search(ln)).strip()
    if m.caption and cleaned != m.caption.strip():
        try:  # ombor kanalidagi postdan ham boshqa bot reklamasini olib tashlaymiz (bot admin bo'lsa)
            await bot.edit_message_caption(chat_id=m.chat.id, message_id=m.message_id, caption=cleaned)
        except TelegramAPIError:
            pass
    await do_backup(bot)
    note = ("" if custom else "\n(Bu kod post raqami: baza butunlay o'chsa ham ishlaydi.)")
    await bot.send_message(
        ADMIN_ID, f"🎬 <b>{escape(title)}</b> omborga saqlandi.\n"
                  f"🔑 Kino kodi: <code>{escape(code)}</code>{note}\n\n"
                  "Asosiy kanal postiga shu kodni yozing.")


@dp.channel_post(lambda m: STORAGE_ID is not None and m.chat.id == STORAGE_ID, F.video | F.document)
async def storage_post(m: Message, bot: Bot):
    await register_storage_movie(bot, m)


# Kanalga o'zingiz to'g'ridan-to'g'ri post tashlasangiz ham rasm ilovaga tushadi
@dp.channel_post(F.photo | F.video)
@dp.edited_channel_post(F.photo | F.video)
async def channel_poster(m: Message):
    if m.chat.id == MAIN_ID or (m.chat.username and f"@{m.chat.username}".lower() == str(MAIN_ID).lower()):
        # force: asosiy kanal posti kinodan oldin tushgan bo'lsa ham rasm saqlanadi
        await save_poster(caption_code(m.caption), poster_id(m), force=True)


# --- kino qo'shish ---
@dp.message(Add.video, F.video | F.document)
async def add_video(m: Message, state: FSMContext):
    file_id = m.video.file_id if m.video else "doc:" + m.document.file_id
    await state.update_data(file_id=file_id)
    await state.set_state(Add.code)
    await m.answer("2/5 🔑 Kino kodini yozing (masalan 101):")


@dp.message(Add.code, F.text)
async def add_code(m: Message, state: FSMContext):
    code = m.text.strip()[:20]
    old = await db.fetchval("SELECT title FROM movies WHERE code=$1", code)
    if old:
        return await m.answer(f"⚠️ Bu kod band: {escape(old)}. Boshqa kod yozing:")
    await state.update_data(code=code)
    await state.set_state(Add.title)
    await m.answer("3/5 🏷 Kino nomini yozing:")


@dp.message(Add.title, F.text)
async def add_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text[:100])
    await state.set_state(Add.info)
    await m.answer("4/5 📝 Qisqacha mazmunini yozing:")


@dp.message(Add.info, F.text)
async def add_info(m: Message, state: FSMContext):
    await state.update_data(info=m.text[:600])
    await state.set_state(Add.clip)
    await m.answer("5/5 ✂️ Kanal uchun qisqa parcha (video) yuboring:")


@dp.message(Add.clip, F.video)
async def add_clip(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await db.execute("INSERT INTO movies VALUES($1,$2,$3,$4)",
                     d["code"], d["file_id"], d["title"], d["info"])
    await save_poster(d["code"], poster_id(m))
    await do_backup(bot)  # yangi kino darhol zaxiraga tushadi
    await play(bot, m.chat.id, bar("Kino saqlanmoqda...") + ["✅ Kino saqlandi!"], 0.4)
    caption = (f"🎬 <b>{escape(d['title'])}</b>\n\n📝 {escape(d['info'])}\n\n"
               f"🔑 Kino kodi: <code>{escape(d['code'])}</code>")
    await m.answer_video(m.video.file_id, caption=caption)
    await state.set_state(Post.confirm)
    await state.set_data({"clip": m.video.file_id, "caption": caption})
    await m.answer("👆 Kanalga joylaymizmi?", reply_markup=kb(
        [btn("📤 Joylash", "post:yes"), btn("❌ Yo'q", "post:no")]))


# --- kanalga post ---
@dp.message(Post.content, F.video | F.photo | F.text)
async def post_preview(m: Message, state: FSMContext):
    await state.set_state(Post.confirm)
    await state.set_data({"message_id": m.message_id, "poster": poster_id(m),
                          "code": caption_code(m.caption)})
    await m.answer("Shu post kanalga joylansinmi?", reply_markup=kb(
        [btn("📤 Joylash", "post:yes"), btn("❌ Yo'q", "post:no")]))


@dp.callback_query(Post.confirm, F.data.startswith("post:"), admin)
async def post_send(c: CallbackQuery, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await state.clear()
    await c.answer()
    await c.message.edit_reply_markup(reply_markup=None)
    if c.data == "post:no":
        return await c.message.edit_text("❌ Bekor qilindi.")
    me = await bot.me()
    button = kb([btn("🍿 Kinoni ko'rish", url=f"https://t.me/{me.username}")])
    try:
        if "clip" in d:
            await bot.send_video(MAIN_ID, d["clip"], caption=d["caption"], reply_markup=button)
        else:
            await bot.copy_message(MAIN_ID, c.from_user.id, d["message_id"], reply_markup=button)
    except TelegramAPIError as e:
        return await c.message.answer(f"❌ Kanalga chiqmadi: {escape(str(e))}")
    await save_poster(d.get("code"), d.get("poster"))
    await play(bot, c.from_user.id, ["📡", "🚀 Kanalga uchyapti...", "🎉 Post kanalga joylandi!"])


@dp.message(Admin.delete, F.text)
async def del_movie(m: Message, state: FSMContext, bot: Bot):
    res = await db.execute("DELETE FROM movies WHERE code=$1", m.text.strip())
    await db.execute("DELETE FROM posters WHERE code=$1", m.text.strip())
    await db.execute("DELETE FROM media WHERE kind='m' AND ref=$1", m.text.strip())
    await do_backup(bot)
    await state.clear()
    await m.answer("🗑 O'chirildi" if res != "DELETE 0" else "Bunday kod yo'q")


@dp.message(Admin.price, F.text)
async def set_price(m: Message):
    done = []
    for line in m.text.splitlines():
        parts = line.split(maxsplit=1)
        value = parts[1].replace(" ", "") if len(parts) == 2 else ""
        if parts and parts[0] in PRODUCTS and value.isdecimal() and len(value) < 12:
            await db.execute("INSERT INTO prices VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET price=$2",
                             parts[0], int(value))
            done.append(f"{PRODUCTS[parts[0]][1]}: {value}")
    await m.answer("✅ Saqlandi:\n" + "\n".join(done) if done else "Format: s50 12000")


# ---------- Kino berish ----------
async def deliver(bot: Bot, user_id: int, code: str):
    row = await db.fetchrow("SELECT * FROM movies WHERE code=$1", code)
    if not row:
        # Baza o'chib ketgan bo'lsa ham: kod = ombor kanalidagi post raqami
        if STORAGE_ID and code.isdigit():
            try:
                await bot.copy_message(user_id, STORAGE_ID, int(code))
                return True
            except TelegramAPIError:
                pass
        return False
    await play(bot, user_id, bar("Kino yuklanmoqda...") + ["🍿 <b>Chiroqlar o'chdi...</b> 🌑",
                                                          "🎉 Marhamat, yoqimli tomosha! 🍿"], 0.4, FIRE)
    info = clean_info(row["info"])
    caption = f"🎬 <b>{escape(row['title'])}</b>" + (f"\n\n📝 {escape(info)}" if info else "")
    if MOVIE_FOOTER:
        caption += f"\n\n{escape(MOVIE_FOOTER)}"
    if row["file_id"].startswith("doc:"):
        await bot.send_document(user_id, row["file_id"][4:], caption=caption)
    else:
        await bot.send_video(user_id, row["file_id"], caption=caption)
    return True


@dp.message(StateFilter(None), F.text, ~F.text.startswith("/qollanma"))
async def get_movie(m: Message, bot: Bot):
    if not await gate(bot, m.from_user.id):
        return
    if not await deliver(bot, m.from_user.id, m.text.strip()):
        await play(bot, m.chat.id, ["🔎", "🕵️ <b>Qidirilmoqda...</b>", "🌪 <b>Arxiv titildi...</b>",
                                   "😕 Bunday kodli kino topilmadi."], 0.4)


@dp.message(~F.text.startswith("/qollanma"), ~F.sticker, ~F.animation)
async def fallback(m: Message):
    await m.answer("🤔 Hozir boshqa narsa kutilyapti. Bekor qilish: /cancel")


# ---------- Mini App ----------
def check_init_data(init_data: str):
    """Telegram imzosini tekshiradi, to'g'ri bo'lsa user_id qaytaradi."""
    try:
        data = dict(parse_qsl(init_data, strict_parsing=True))
        received = data.pop("hash")
        text = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
        good = hmac.new(secret, text.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good.encode(), received.encode()):
            return None
        if time.time() - int(data["auth_date"]) > 86400:
            return None
        return int(json.loads(data["user"])["id"])
    except (ValueError, KeyError, TypeError):
        return None


async def app_page(request):
    return web.FileResponse(os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.html"))


async def api_catalog(request):
    rows = db.con.execute(
        "SELECT m.code, m.title, m.info, p.file_id AS poster, a.type AS anim, "
        "substr(a.file_id, -10) AS v FROM movies m LEFT JOIN posters p ON p.code=m.code "
        "LEFT JOIN media a ON a.kind='m' AND a.ref=m.code ORDER BY m.rowid DESC").fetchall()
    products = [{"key": k, "name": v[1], "price": await price_of(k)} for k, v in PRODUCTS.items()]
    movies = [{**dict(r), "poster": f"/poster/{quote(r['code'], safe='')}?v={r['poster'][-12:]}"
               if r["poster"] else None} for r in rows]
    return web.json_response({"movies": movies, "products": products})


posters_cache = {}


async def api_poster(request):
    file_id = await db.fetchval("SELECT file_id FROM posters WHERE code=$1", request.match_info["code"])
    if not file_id:
        raise web.HTTPNotFound()
    if file_id not in posters_cache:
        try:
            data = await request.app["bot"].download(file_id)
        except TelegramAPIError:
            raise web.HTTPNotFound()
        if len(posters_cache) >= 100:
            posters_cache.clear()
        posters_cache[file_id] = data.read()
    return web.Response(body=posters_cache[file_id], content_type="image/jpeg",
                        headers={"Cache-Control": "max-age=86400"})


def answer(ok, message):
    return web.json_response({"ok": ok, "message": message})


async def api_action(request):
    try:
        body = await request.json()
        user_id = check_init_data(str(body["initData"]))
        value = str(body["value"])
    except (ValueError, KeyError, TypeError):
        return answer(False, "⚠️ Noto'g'ri so'rov")
    if not user_id:
        return answer(False, "🔒 Ilovani bot ichidan qayta oching")
    bot = request.app["bot"]
    try:
        if request.match_info["kind"] == "get":
            if not await gate(bot, user_id):
                return answer(False, "🔐 Avval chatdagi kanallarga a'zo bo'ling")
            if not await deliver(bot, user_id, value):
                return answer(False, "😕 Kino topilmadi")
            return answer(True, "✅ Kino chatga yuborildi!")
        price = await price_of(value) if value in PRODUCTS else 0
        if not price:
            return answer(False, "⏳ Tez orada")
        if request.match_info["kind"] == "pay":
            return web.json_response({"ok": True, "card": CARD, "price": price})
        target = str(body.get("target", "")).strip()[:64]
        try:
            photo = base64.b64decode(str(body.get("receipt", "")), validate=True)
        except ValueError:
            photo = b""
        if not target or not photo.startswith(b"\xff\xd8"):
            return answer(False, "⚠️ Username va chek rasmini kiriting")
        name = PRODUCTS[value][1]
        oid = await db.fetchval(
            "INSERT INTO orders(user_id,product,target) VALUES($1,$2,$3) RETURNING id",
            user_id, name, target)
        try:
            await bot.send_photo(
                ADMIN_ID, BufferedInputFile(photo, "chek.jpg"),
                caption=f"🧾 Buyurtma #{oid}\n{name} - {price} so'm\nKimga: {escape(target)}",
                reply_markup=kb([btn("✅ Bajarildi", f"ok:{oid}"), btn("❌ Rad etish", f"no:{oid}")]))
        except TelegramAPIError:
            await db.execute("DELETE FROM orders WHERE id=$1", oid)
            raise
        return answer(True, f"🎉 Buyurtma #{oid} qabul qilindi!")
    except TelegramAPIError as e:
        print(f"Mini App: {e}")
        return answer(False, "⚠️ Yuborilmadi, qayta urinib ko'ring")


# ---- Eski kinolarni tuzatish: nom va rasm ----
OLD_TITLE = re.compile(r"(?i)^\s*#?\s*(?:kino\s+)?kod(?:i)?\b")
_tasks: list = []


async def fix_old_titles():
    """Nomi "#Kino kodi 4646" bo'lib qolgan eski kinolarni to'g'ri nomga o'tkazadi."""
    for r in db.con.execute("SELECT code, title, info FROM movies").fetchall():
        if not OLD_TITLE.match(r["title"] or ""):
            continue
        _, title, info = parse_caption((r["title"] or "") + "\n" + (r["info"] or ""))
        if title:
            await db.execute("UPDATE movies SET title=$1, info=$2 WHERE code=$3",
                             title[:100], info[:600], r["code"])


async def clean_all_info():
    """Bazadagi eski kinolarning mazmunidan boshqa bot reklamasini o'chiradi."""
    for r in db.con.execute("SELECT code, info FROM movies").fetchall():
        new = clean_info(r["info"])
        if new != (r["info"] or ""):
            await db.execute("UPDATE movies SET info=$1 WHERE code=$2", new, r["code"])


async def thumb_of(bot: Bot, file_id: str):
    """Videoni adminga jimgina yuborib, muqovasini oladi va xabarni o'chiradi (qayta yuklanmaydi)."""
    raw = file_id[4:] if file_id.startswith("doc:") else file_id
    sends = [bot.send_document, bot.send_video] if file_id.startswith("doc:") else [bot.send_video, bot.send_document]
    for send in sends:
        try:
            msg = await send(ADMIN_ID, raw, disable_notification=True)
        except TelegramAPIError:
            continue
        media = msg.video or msg.document
        th = media.thumbnail.file_id if media and media.thumbnail else None
        try:
            await bot.delete_message(ADMIN_ID, msg.message_id)
        except TelegramAPIError:
            pass
        return th
    return None


async def backfill_posters(bot: Bot):
    """Rasmi yo'q kinolarning muqovasini topib saqlaydi. Topilmasa belgi qo'yadi, qayta urinmaydi."""
    rows = db.con.execute("SELECT m.code, m.file_id FROM movies m LEFT JOIN posters p ON p.code=m.code "
                          "WHERE p.code IS NULL").fetchall()
    found = 0
    for r in rows:
        th = await thumb_of(bot, r["file_id"])
        await db.execute("INSERT INTO posters VALUES($1,$2) ON CONFLICT(code) DO NOTHING", r["code"], th or "")
        found += bool(th)
        await asyncio.sleep(1.2)
    return found, len(rows)


@dp.message(Command("posterlar"), admin)
async def posters_cmd(m: Message, bot: Bot):
    await db.execute("DELETE FROM posters WHERE file_id=''")  # oldin topilmaganlarni qayta urinish
    await m.answer("🖼 Kino rasmlari qidirilmoqda...")
    found, total = await backfill_posters(bot)
    await m.answer(f"✅ {total} ta kinodan {found} tasining rasmi topildi.")


# ---- Avtomatik zaxira: baza Telegram orqali saqlanadi va o'zi tiklanadi ----
BACKUP_GAP = int(os.getenv("BACKUP_MINUTES", "20")) * 60
_last_hash = None
_pins: list = []


async def db_empty():
    users = await db.fetchval("SELECT COUNT(*) FROM users")
    movies = await db.fetchval("SELECT COUNT(*) FROM movies")
    return not users and not movies


async def auto_restore(bot: Bot):
    """Baza bo'sh bo'lsa (Render o'chirib yuborgan), oxirgi yopishtirilgan zaxiradan tiklaydi."""
    if not await db_empty():
        return
    tmp = DB_PATH + ".auto"
    try:
        chat = await bot.get_chat(ADMIN_ID)
        pm = chat.pinned_message
        if not pm or not pm.document:
            print("Zaxira topilmadi, bo'sh baza bilan boshlandi")
            return
        await bot.download(pm.document, tmp)
        src = sqlite3.connect(tmp)
        try:
            src.execute("SELECT COUNT(*) FROM movies")
            src.backup(db.con)
        finally:
            src.close()
        await init_db()
        _pins.append(pm.message_id)
        await bot.send_message(ADMIN_ID, "♻️ Bot qayta ishga tushdi, baza oxirgi zaxiradan tiklandi.")
    except (TelegramAPIError, sqlite3.Error, OSError) as e:
        print("Avto-tiklash xatosi:", e)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


async def do_backup(bot: Bot):
    """O'zgargan bo'lsa bazani adminga yuboradi va yopishtiradi. Bo'sh bazani hech qachon yubormaydi."""
    global _last_hash
    if await db_empty():
        return
    tmp = DB_PATH + ".snap"
    try:
        dst = sqlite3.connect(tmp)
        try:
            db.con.backup(dst)
        finally:
            dst.close()
        with open(tmp, "rb") as f:
            h = hashlib.sha256(f.read()).hexdigest()
        if h == _last_hash:
            return
        msg = await bot.send_document(
            ADMIN_ID, FSInputFile(tmp, filename=time.strftime("bot-%Y%m%d-%H%M.db")),
            caption="💾 Avto-zaxira", disable_notification=True)
        await bot.pin_chat_message(ADMIN_ID, msg.message_id, disable_notification=True)
        _last_hash = h
        _pins.append(msg.message_id)
        while len(_pins) > 3:
            await bot.unpin_chat_message(ADMIN_ID, _pins.pop(0))
    except (TelegramAPIError, sqlite3.Error, OSError) as e:
        print("Zaxira xatosi:", e)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


async def backup_loop(bot: Bot):
    await asyncio.sleep(60)
    while True:
        await do_backup(bot)
        await asyncio.sleep(BACKUP_GAP)


async def health(request):
    return web.Response(text="OK")


async def main():
    await init_db()

    # Render Web Service port ochiq bo'lishini talab qiladi
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    global STORAGE_ID
    if isinstance(STORAGE_REF, str):  # ochiq kanal: @nom -> ID
        try:
            STORAGE_ID = (await bot.get_chat(STORAGE_REF)).id
        except TelegramAPIError as e:
            print("Ombor kanali topilmadi (bot admin ekanini tekshiring):", e)
    await auto_restore(bot)
    await fix_old_titles()
    await clean_all_info()
    _tasks.append(asyncio.create_task(backfill_posters(bot)))
    app = web.Application(client_max_size=6 * 1024 * 1024)
    app["bot"] = bot
    app.router.add_get("/", health)
    app.router.add_get("/app", app_page)
    app.router.add_get("/api/catalog", api_catalog)
    app.router.add_post("/api/{kind:get|pay|buy}", api_action)
    app.router.add_get("/poster/{code}", api_poster)
    market.setup(dp, app, globals())
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()

    await bot.delete_webhook()
    if APP_URL:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text="Kino va Do'kon", web_app=WebAppInfo(url=APP_URL)))
    task = asyncio.create_task(backup_loop(bot))
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        # Render o'chirayotganda oxirgi o'zgarishlarni ham saqlab qolamiz
        task.cancel()
        last = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
        try:
            await do_backup(last)
        finally:
            await last.session.close()


if __name__ == "__main__":
    asyncio.run(main())
