import asyncio
import os
import sqlite3
from html import escape

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, FSInputFile, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup)
from aiohttp import web

# Barcha maxfiy ma'lumotlar Render -> Environment bo'limidan olinadi
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
ADMIN_USER = os.environ["ADMIN_USER"]
CARD = os.environ["CARD_NUMBER"]
MAIN_LINK = os.environ["MAIN_CHANNEL_LINK"]
# Ochiq kanalda ID shart emas: @username linkdan olinadi
MAIN_ID = os.getenv("MAIN_CHANNEL_ID") or "@" + MAIN_LINK.rstrip("/").split("/")[-1].lstrip("@")
if MAIN_ID.startswith("@+"):
    raise SystemExit("Asosiy kanal yopiq: MAIN_CHANNEL_ID kiriting yoki kanalni ochiq qiling")
if MAIN_ID.startswith("-"):
    MAIN_ID = int(MAIN_ID)
DB_PATH = os.getenv("DB_PATH", "bot.db")
# 4 ta zayavkali kanal: faqat CH1_LINK ... CH4_LINK (a'zolik tekshirilmaydi)
CHANNELS = [os.environ[f"CH{i}_LINK"] for i in range(1, 5) if os.getenv(f"CH{i}_LINK")]

PRODUCTS = {  # narxlarni o'zingizga moslang
    "stars": ("⭐ 50 Stars", 15000),
    "premium": ("💎 Premium 3 oy", 170000),
    "gift": ("🎁 Gift", 10000),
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
    clip = State()


class Order(StatesGroup):
    target = State()
    receipt = State()


menu = ReplyKeyboardMarkup(resize_keyboard=True, keyboard=[
    [KeyboardButton(text="🎬 Kino qidirish"), KeyboardButton(text="🛒 Do'kon")],
    [KeyboardButton(text="📞 Yordam")],
])


def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[[b] for b in rows])


def btn(text, data=None, url=None):
    return InlineKeyboardButton(text=text, callback_data=data, url=url)


async def init_db():
    await db.execute("""
    CREATE TABLE IF NOT EXISTS users(id BIGINT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS movies(code TEXT PRIMARY KEY, file_id TEXT, title TEXT, info TEXT);
    CREATE TABLE IF NOT EXISTS passed(user_id BIGINT PRIMARY KEY);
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


async def animate(m: Message):
    frames = ["🎬", "🍿 Zal tayyorlanmoqda...\n▰▱▱▱▱ 20%",
              "🎞 Plyonka qo'yilmoqda...\n▰▰▰▱▱ 60%",
              "💡 Chiroqlar o'chyapti...\n▰▰▰▰▱ 80%",
              "✨ Tayyor!\n▰▰▰▰▰ 100%"]
    msg = await m.answer(frames[0])
    try:
        for frame in frames[1:]:
            await asyncio.sleep(0.7)
            await msg.edit_text(frame)
        await asyncio.sleep(0.5)
        await msg.edit_text(f"🌟 <b>Xush kelibsiz, {escape(m.from_user.first_name)}!</b>\n"
                            "🎥 Kinolar olamiga marhamat.")
    except TelegramAPIError:
        pass


@dp.message(CommandStart())
async def start(m: Message, state: FSMContext, bot: Bot):
    await state.clear()
    await db.execute("INSERT INTO users VALUES($1) ON CONFLICT DO NOTHING", m.from_user.id)
    await animate(m)
    await m.answer("👇 Bo'limni tanlang yoki kino kodini yuboring.", reply_markup=menu)
    await gate(bot, m.from_user.id)


@dp.callback_query(F.data == "check")
async def check(c: CallbackQuery, bot: Bot):
    if not await main_joined(bot, c.from_user.id):
        return await c.answer("❗ Avval asosiy kanalga a'zo bo'ling", show_alert=True)
    await db.execute("INSERT INTO passed VALUES($1) ON CONFLICT DO NOTHING", c.from_user.id)
    await c.answer("✅ Tasdiqlandi")
    await bot.send_message(c.from_user.id, "🎉 Rahmat! Endi kino kodini yuboring.")


# ADMIN: to'liq videoga izoh:  /add 101 | Kino nomi | Qisqacha mazmuni
@dp.message(F.video, Command("add"), F.from_user.id == ADMIN_ID)
async def add_movie(m: Message, command: CommandObject, state: FSMContext):
    parts = [p.strip() for p in (command.args or "").split("|", 2)]
    if len(parts) != 3 or not all(parts):
        return await m.answer("Format: /add 101 | Kino nomi | Qisqacha mazmuni")
    code, title, info = parts
    await state.set_state(Add.clip)
    await state.update_data(code=code, file_id=m.video.file_id,
                            title=title[:100], info=info[:600])
    await m.answer("✂️ Endi qisqa parcha (video) yuboring. Bekor qilish: /cancel")


@dp.message(Command("cancel"))
async def cancel(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("Bekor qilindi.", reply_markup=menu)


@dp.message(Add.clip, F.video)
async def add_clip(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    await db.execute(
        "INSERT INTO movies VALUES($1,$2,$3,$4) ON CONFLICT(code) "
        "DO UPDATE SET file_id=$2, title=$3, info=$4",
        d["code"], d["file_id"], d["title"], d["info"])
    await state.clear()
    me = await bot.me()
    try:
        await bot.send_video(
            MAIN_ID, m.video.file_id,
            caption=f"🎬 <b>{escape(d['title'])}</b>\n\n📝 {escape(d['info'])}\n\n"
                    f"🔑 Kino kodi: <code>{escape(d['code'])}</code>",
            reply_markup=kb([btn("🍿 Kinoni ko'rish", url=f"https://t.me/{me.username}")]))
        await m.answer("✅ Kino saqlandi va asosiy kanalga joylandi.")
    except TelegramAPIError as e:
        await m.answer(f"Kino saqlandi, lekin kanalga chiqmadi: {escape(str(e))}")


@dp.message(Command("del"), F.from_user.id == ADMIN_ID)
async def del_movie(m: Message, command: CommandObject):
    res = await db.execute("DELETE FROM movies WHERE code=$1", (command.args or "").strip())
    await m.answer("🗑 O'chirildi" if res != "DELETE 0" else "Bunday kod yo'q")


@dp.message(Command("stat"), F.from_user.id == ADMIN_ID)
async def stat(m: Message):
    u = await db.fetchval("SELECT COUNT(*) FROM users")
    k = await db.fetchval("SELECT COUNT(*) FROM movies")
    o = await db.fetchval("SELECT COUNT(*) FROM orders")
    await m.answer(f"👥 Foydalanuvchi: {u}\n🎬 Kino: {k}\n🧾 Buyurtma: {o}")


@dp.message(Command("backup"), F.from_user.id == ADMIN_ID)
async def backup(m: Message):
    await m.answer_document(FSInputFile(DB_PATH), caption="💾 Zaxira. Tiklash: shu faylga /restore izohi")


@dp.message(F.document, Command("restore"), F.from_user.id == ADMIN_ID)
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


@dp.message(F.text == "🎬 Kino qidirish")
async def search(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🔎 Kino kodini yuboring:")


@dp.message(F.text == "📞 Yordam")
async def help_(m: Message, state: FSMContext):
    await state.clear()
    await m.answer(f"👨‍💻 Admin: {escape(ADMIN_USER)}")


@dp.message(F.text == "🛒 Do'kon")
async def shop(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛍 Mahsulotni tanlang:", reply_markup=kb(
        [btn(f"{n} - {p} so'm", f"buy:{key}") for key, (n, p) in PRODUCTS.items()]))


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, state: FSMContext, bot: Bot):
    key = c.data.split(":")[1]
    if key not in PRODUCTS:
        return await c.answer("Mahsulot topilmadi")
    await state.set_state(Order.target)
    await state.update_data(product=key)
    await bot.send_message(c.from_user.id, "👤 Kimga olinadi? @username yuboring:")
    await c.answer()


@dp.message(Order.target, F.text)
async def target(m: Message, state: FSMContext):
    d = await state.update_data(target=m.text[:64])
    name, price = PRODUCTS[d["product"]]
    await state.set_state(Order.receipt)
    await m.answer(f"{name} → {escape(d['target'])}\n💰 {price} so'm\n"
                   f"💳 <code>{escape(CARD)}</code>\n\n📸 To'lab, chek rasmini yuboring.")


@dp.message(Order.receipt, F.photo)
async def receipt(m: Message, state: FSMContext, bot: Bot):
    d = await state.get_data()
    name, price = PRODUCTS[d["product"]]
    oid = await db.fetchval(
        "INSERT INTO orders(user_id,product,target) VALUES($1,$2,$3) RETURNING id",
        m.from_user.id, name, d["target"])
    await bot.send_photo(
        ADMIN_ID, m.photo[-1].file_id,
        caption=f"🧾 Buyurtma #{oid}\n{name} - {price} so'm\nKimga: {escape(d['target'])}",
        reply_markup=kb([btn("✅ Bajarildi", f"ok:{oid}"), btn("❌ Rad etish", f"no:{oid}")]))
    await state.clear()
    await m.answer(f"✅ Buyurtma #{oid} qabul qilindi. Admin tekshiradi.")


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
    text = "✅ bajarildi" if action == "ok" else f"❌ rad etildi. Admin: {escape(ADMIN_USER)}"
    await bot.send_message(user_id, f"Buyurtma #{oid} {text}")


@dp.message(Order.receipt)
async def need_photo(m: Message):
    await m.answer("📸 Chekni rasm qilib yuboring yoki /cancel bosing.")


@dp.message(Add.clip)
async def need_clip(m: Message):
    await m.answer("✂️ Parchani video qilib yuboring yoki /cancel bosing.")


@dp.message(F.text)
async def get_movie(m: Message, bot: Bot):
    if not await gate(bot, m.from_user.id):
        return
    row = await db.fetchrow("SELECT * FROM movies WHERE code=$1", m.text.strip())
    if not row:
        return await m.answer("❌ Bunday kodli kino topilmadi.")
    await m.answer_video(row["file_id"],
                         caption=f"🎬 <b>{escape(row['title'])}</b>\n\n📝 {escape(row['info'])}")


async def health(request):
    return web.Response(text="OK")


async def main():
    await init_db()

    # Render Web Service port ochiq bo'lishini talab qiladi
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    await bot.delete_webhook()
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


if __name__ == "__main__":
    asyncio.run(main())
