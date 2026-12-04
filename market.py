"""Foydalanuvchilar bozori: e'lon, moderatsiya, bitim, 5% komissiya, reyting."""
import base64
import json
from html import escape
from urllib.parse import parse_qsl

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery, Message
from aiohttp import web

FEE = 5  # platforma komissiyasi, %
GUIDE = (
    "📘 <b>Bozor qo'llanmasi</b>\n\n"
    "<b>Sotuvchi:</b> ilovada Bozor → E'lon berish. Admin tasdiqlagach e'lon chiqadi.\n"
    "<b>Xaridor:</b> Sotib olish → platforma kartasiga to'lov → chek yuborish.\n"
    "Admin pul kelganini tasdiqlaydi → sotuvchi mahsulotni topshiradi → "
    "xaridor «Oldim» tugmasini bosadi → admin sotuvchiga pul o'tkazadi.\n\n"
    f"💼 Platforma komissiyasi: <b>{FEE}%</b>, faqat sotilganda. "
    "Masalan 100 000 so'mlik savdoda sotuvchi 95 000 so'm oladi.\n\n"
    "🚫 Taqiqlanadi: akkauntlar, virtual raqamlar, o'g'irlangan yoki soxta narsalar, "
    "qonunga zid mahsulotlar.\n"
    "⚠️ Mahsulotni olmaguningizcha «Oldim» tugmasini bosmang."
)

CATS = ("nft", "gift", "username", "other")

TABLES = """
CREATE TABLE IF NOT EXISTS cats(listing INTEGER PRIMARY KEY, cat TEXT);
CREATE TABLE IF NOT EXISTS media(kind TEXT, ref TEXT, file_id TEXT, type TEXT, PRIMARY KEY(kind, ref));
CREATE TABLE IF NOT EXISTS profiles(id BIGINT PRIMARY KEY, name TEXT, username TEXT);
CREATE TABLE IF NOT EXISTS listings(id INTEGER PRIMARY KEY AUTOINCREMENT, seller BIGINT,
    title TEXT, info TEXT, price BIGINT, photo TEXT, status TEXT DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS deals(id INTEGER PRIMARY KEY AUTOINCREMENT, listing BIGINT,
    buyer BIGINT, seller BIGINT, price BIGINT, fee BIGINT, status TEXT DEFAULT 'new', stars INTEGER);
"""


def money(n):
    return f"{n:,}".replace(",", " ") + " so'm"


def setup(dp, app, core):
    """core: asosiy bot.py ichidagi nomlar."""
    kb, btn = core["kb"], core["btn"]
    admin_id, card = core["ADMIN_ID"], core["CARD"]
    check_init_data, answer = core["check_init_data"], core["answer"]

    def db():
        return core["db"]

    async def tell(bot, chat_id, text, markup=None):
        try:
            await bot.send_message(chat_id, text, reply_markup=markup)
        except TelegramAPIError as e:
            print(f"Xabar yetmadi {chat_id}: {e}")

    async def mention(user_id):
        p = await db().fetchrow("SELECT * FROM profiles WHERE id=$1", user_id)
        name = escape(p["name"] if p else str(user_id))
        user = f" @{escape(p['username'])}" if p and p["username"] else ""
        return f'<a href="tg://user?id={user_id}">{name}</a>{user} (ID {user_id})'

    async def rating(user_id):
        r = await db().fetchrow(
            "SELECT ROUND(AVG(stars),1) AS avg, COUNT(stars) AS n FROM deals WHERE seller=$1", user_id)
        return {"avg": r["avg"] or 0, "count": r["n"]}

    # ---------- API ----------
    async def api(request):
        try:
            body = await request.json()
            init = str(body["initData"])
            user_id = check_init_data(init)
        except (ValueError, KeyError, TypeError):
            return answer(False, "⚠️ Noto'g'ri so'rov")
        if not user_id:
            return answer(False, "🔒 Ilovani bot ichidan qayta oching")
        user = json.loads(dict(parse_qsl(init))["user"])
        await db().execute(
            "INSERT INTO profiles VALUES($1,$2,$3) ON CONFLICT(id) DO UPDATE SET name=$2, username=$3",
            user_id, str(user.get("first_name", "Foydalanuvchi"))[:64], user.get("username"))
        action = actions.get(request.match_info["action"])
        try:
            return await action(request.app["bot"], user_id, body)
        except (ValueError, KeyError, TypeError):
            return answer(False, "⚠️ Ma'lumot noto'g'ri")
        except TelegramAPIError as e:
            print(f"Bozor: {e}")
            return answer(False, "⚠️ Yuborilmadi, qayta urinib ko'ring")

    async def feed(bot, user_id, body):
        items = []
        for r in db().con.execute(
                "SELECT l.*, p.name, c.cat, a.type AS anim, a.file_id AS afile FROM listings l "
                "LEFT JOIN profiles p ON p.id=l.seller LEFT JOIN cats c ON c.listing=l.id "
                "LEFT JOIN media a ON a.kind='l' AND a.ref=CAST(l.id AS TEXT) "
                "WHERE l.status='active' ORDER BY l.id DESC LIMIT 100").fetchall():
            items.append({"id": r["id"], "title": r["title"], "info": r["info"], "price": r["price"],
                          "seller": r["name"], "mine": r["seller"] == user_id,
                          "rating": await rating(r["seller"]), "cat": r["cat"] or "other",
                          "anim": r["anim"], "v": (r["afile"] or "")[-10:]})
        return web.json_response({"ok": True, "items": items})

    async def profile(bot, user_id, body):
        def rows(sql):
            return [dict(r) for r in db().con.execute(sql, (user_id,)).fetchall()]
        return web.json_response({
            "ok": True, "fee": FEE, "rating": await rating(user_id),
            "sales": await db().fetchval(
                "SELECT COUNT(*) FROM deals WHERE seller=$1 AND status='done'", user_id),
            "buys": await db().fetchval(
                "SELECT COUNT(*) FROM deals WHERE buyer=$1 AND status='done'", user_id),
            "listings": rows("SELECT id, title, price, status FROM listings "
                             "WHERE seller=? AND status!='deleted' ORDER BY id DESC LIMIT 50"),
        })

    def jpeg(body, key):
        data = base64.b64decode(str(body[key]), validate=True)
        if not data.startswith(b"\xff\xd8"):
            raise ValueError("rasm emas")
        return data

    async def create(bot, user_id, body):
        title, info = str(body["title"]).strip()[:60], str(body["info"]).strip()[:400]
        price = int(body["price"])
        if not title or not info or not 1000 <= price <= 10**10:
            return answer(False, "⚠️ Nom, tavsif va narxni (kamida 1000) kiriting")
        if await db().fetchval(
                "SELECT COUNT(*) FROM listings WHERE seller=$1 AND status='pending'", user_id) >= 5:
            return answer(False, "⏳ 5 ta e'loningiz tekshiruvda, kuting")
        photo = jpeg(body, "photo")
        lid = await db().fetchval(
            "INSERT INTO listings(seller,title,info,price) VALUES($1,$2,$3,$4) RETURNING id",
            user_id, title, info, price)
        try:
            msg = await bot.send_photo(
                admin_id, BufferedInputFile(photo, "elon.jpg"),
                caption=f"🆕 E'lon #{lid}\n<b>{escape(title)}</b>\n{escape(info)}\n💰 {money(price)}\n"
                        f"👤 {await mention(user_id)}",
                reply_markup=kb([btn("✅ Tasdiqlash", f"l:ok:{lid}"), btn("❌ Rad etish", f"l:no:{lid}")]))
        except TelegramAPIError:
            await db().execute("DELETE FROM listings WHERE id=$1", lid)
            raise
        await db().execute("UPDATE listings SET photo=$1 WHERE id=$2", msg.photo[-1].file_id, lid)
        cat = body.get("cat") if body.get("cat") in CATS else "other"
        await db().execute("INSERT INTO cats VALUES($1,$2)", lid, cat)
        return answer(True, "✅ Tekshiruvga yuborildi. Harakatli qilish uchun botga GIF yoki stiker yuboring")

    async def remove(bot, user_id, body):
        done = await db().fetchval(
            "UPDATE listings SET status='deleted' WHERE id=$1 AND seller=$2 "
            "AND status IN ('active','pending') RETURNING id", int(body["id"]), user_id)
        return answer(bool(done), "🗑 O'chirildi" if done else "Hozir o'chirib bo'lmaydi")

    async def info(bot, user_id, body):
        r = await db().fetchrow("SELECT * FROM listings WHERE id=$1 AND status='active'", int(body["id"]))
        if not r or r["seller"] == user_id:
            return answer(False, "⛔ Bu e'lonni sotib olib bo'lmaydi")
        return web.json_response({"ok": True, "card": card, "price": r["price"]})

    async def purchase(bot, user_id, body):
        photo = jpeg(body, "receipt")
        # e'lonni band qilish bitta so'rovda: ikki kishi bir vaqtda ololmaydi
        lid = await db().fetchval(
            "UPDATE listings SET status='reserved' WHERE id=$1 AND status='active' "
            "AND seller!=$2 RETURNING id", int(body["id"]), user_id)
        if not lid:
            return answer(False, "⛔ E'lon band yoki sotilgan")
        r = await db().fetchrow("SELECT * FROM listings WHERE id=$1", lid)
        fee = r["price"] * FEE // 100
        did = await db().fetchval(
            "INSERT INTO deals(listing,buyer,seller,price,fee) VALUES($1,$2,$3,$4,$5) RETURNING id",
            lid, user_id, r["seller"], r["price"], fee)
        title, buyer = escape(r["title"]), await mention(user_id)
        try:
            await bot.send_photo(
                admin_id, BufferedInputFile(photo, "chek.jpg"),
                caption=f"🤝 Bitim #{did}: {title}\n💰 {money(r['price'])} (komissiya {money(fee)})\n"
                        f"🛒 Xaridor: {buyer}\n👤 Sotuvchi: {await mention(r['seller'])}",
                reply_markup=kb([btn("💵 Pul keldi", f"d:paid:{did}"), btn("❌ Bekor qilish", f"d:cancel:{did}")]))
        except TelegramAPIError:
            await db().execute("DELETE FROM deals WHERE id=$1", did)
            await db().execute("UPDATE listings SET status='active' WHERE id=$1", lid)
            raise
        await tell(bot, r["seller"], f"🔔 <b>Xaridor topildi!</b>\n📦 {title}\n🛒 {buyer}\n"
                                     f"💰 {money(r['price'])}, sizga: {money(r['price'] - fee)}\n\n"
                                     "⏳ Admin to'lovni tasdiqlamaguncha mahsulotni bermang.")
        return answer(True, f"🎉 Bitim #{did} ochildi, admin to'lovni tekshiradi")

    actions = {"feed": feed, "profile": profile, "create": create, "remove": remove,
               "info": info, "purchase": purchase}

    async def photo(request):
        file_id = await db().fetchval(
            "SELECT photo FROM listings WHERE id=$1 AND status='active'", int(request.match_info["id"]))
        if not file_id:
            raise web.HTTPNotFound()
        try:
            data = await request.app["bot"].download(file_id)
        except TelegramAPIError:
            raise web.HTTPNotFound()
        return web.Response(body=data.read(), content_type="image/jpeg",
                            headers={"Cache-Control": "max-age=3600"})

    async def media(request):
        kind, ref = request.match_info["kind"], request.match_info["ref"]
        if kind == "l" and not await db().fetchval(
                "SELECT 1 FROM listings WHERE CAST(id AS TEXT)=$1 AND status='active'", ref):
            raise web.HTTPNotFound()
        r = await db().fetchrow("SELECT * FROM media WHERE kind=$1 AND ref=$2", kind, ref)
        if not r:
            raise web.HTTPNotFound()
        try:
            data = await request.app["bot"].download(r["file_id"])
        except TelegramAPIError:
            raise web.HTTPNotFound()
        mime = {"tgs": "application/gzip", "webm": "video/webm", "mp4": "video/mp4",
                "webp": "image/webp"}[r["type"]]
        return web.Response(body=data.read(), content_type=mime,
                            headers={"Cache-Control": "max-age=3600"})

    app.router.add_get("/media/{kind:[lm]}/{ref}", media)
    app.router.add_post("/market/{action:feed|profile|create|remove|info|purchase}", api)
    app.router.add_get("/market/photo/{id:[0-9]+}", photo)

    # ---------- Bot tugmalari ----------
    @dp.message(Command("qollanma"))
    async def guide(m: Message):
        await m.answer(GUIDE)

    @dp.callback_query(F.data.regexp(r"^l:(ok|no):\d+$"), F.from_user.id == admin_id)
    async def moderate(c: CallbackQuery, bot: Bot):
        _, act, lid = c.data.split(":")
        seller = await db().fetchval(
            "UPDATE listings SET status=$1 WHERE id=$2 AND status='pending' RETURNING seller",
            "active" if act == "ok" else "rejected", int(lid))
        if not seller:
            return await c.answer("Allaqachon ko'rilgan")
        await c.answer("Tayyor")
        await c.message.edit_reply_markup(reply_markup=None)
        await tell(bot, seller, f"✅ E'lon #{lid} bozorga chiqdi!" if act == "ok"
                   else f"❌ E'lon #{lid} rad etildi.")

    async def move(did, old, new):
        ok = await db().fetchval(
            "UPDATE deals SET status=$1 WHERE id=$2 AND status=$3 RETURNING id", new, did, old)
        return await db().fetchrow("SELECT * FROM deals WHERE id=$1", did) if ok else None

    @dp.callback_query(F.data.regexp(r"^d:(paid|cancel):\d+$"), F.from_user.id == admin_id)
    async def admin_deal(c: CallbackQuery, bot: Bot):
        _, act, did = c.data.split(":")
        did = int(did)
        if act == "paid":
            d = await move(did, "new", "paid")
        else:
            d = await move(did, "new", "cancelled") or await move(did, "paid", "cancelled")
        if not d:
            return await c.answer("Bu bitim holati o'zgargan", show_alert=True)
        await c.answer("Tayyor")
        if act == "cancel":
            await db().execute("UPDATE listings SET status='active' WHERE id=$1", d["listing"])
            await c.message.edit_reply_markup(reply_markup=None)
            for uid in (d["buyer"], d["seller"]):
                await tell(bot, uid, f"❌ Bitim #{did} bekor qilindi. To'lov bo'yicha admin bog'lanadi.")
            return
        await c.message.edit_reply_markup(reply_markup=kb([btn("❌ Bekor qilish", f"d:cancel:{did}")]))
        await tell(bot, d["seller"], f"💵 Bitim #{did}: to'lov tasdiqlandi. Mahsulotni xaridorga topshiring:\n"
                                     f"{await mention(d['buyer'])}")
        await tell(bot, d["buyer"], f"💵 Bitim #{did}: to'lov tasdiqlandi. Sotuvchi:\n"
                                    f"{await mention(d['seller'])}\n\nMahsulotni olgach tugmani bosing.",
                   kb([btn("📦 Oldim", f"d:got:{did}")]))

    @dp.callback_query(F.data.regexp(r"^d:got:\d+$"))
    async def received(c: CallbackQuery, bot: Bot):
        did = int(c.data.split(":")[2])
        mine = await db().fetchval("SELECT 1 FROM deals WHERE id=$1 AND buyer=$2", did, c.from_user.id)
        d = await move(did, "paid", "done") if mine else None
        if not d:
            return await c.answer("Bu bitim yopilgan", show_alert=True)
        await db().execute("UPDATE listings SET status='sold' WHERE id=$1", d["listing"])
        await c.answer("Rahmat!")
        await c.message.edit_reply_markup(reply_markup=kb(
            [btn("⭐" * n, f"rate:{did}:{n}") for n in (5, 4, 3, 2, 1)]))
        payout = money(d["price"] - d["fee"])
        await tell(bot, d["seller"], f"🎉 Bitim #{did} yakunlandi! Sizga {payout} o'tkaziladi "
                                     f"(komissiya {FEE}%). Admin kartangizni so'raydi.")
        await tell(bot, admin_id, f"✅ Bitim #{did} yakunlandi.\n💸 Sotuvchiga o'tkazing: {payout}\n"
                                  f"👤 {await mention(d['seller'])}\n💼 Komissiya: {money(d['fee'])}")

    @dp.callback_query(F.data.regexp(r"^rate:\d+:[1-5]$"))
    async def rate(c: CallbackQuery):
        _, did, stars = c.data.split(":")
        ok = await db().fetchval(
            "UPDATE deals SET stars=$1 WHERE id=$2 AND buyer=$3 AND status='done' "
            "AND stars IS NULL RETURNING id", int(stars), int(did), c.from_user.id)
        await c.answer("⭐ Baho qabul qilindi" if ok else "Baho berilgan")
        await c.message.edit_reply_markup(reply_markup=None)

    @dp.message(StateFilter(None), F.sticker | F.animation)
    async def got_media(m: Message, state: FSMContext):
        if m.sticker:
            kind = "tgs" if m.sticker.is_animated else "webm" if m.sticker.is_video else "webp"
            file_id = m.sticker.file_id
        else:
            kind, file_id = "mp4", m.animation.file_id
        rows = db().con.execute(
            "SELECT id, title FROM listings WHERE seller=? AND status IN ('active','pending') "
            "ORDER BY id DESC LIMIT 20", (m.from_user.id,)).fetchall()
        buttons = [btn(f"📦 {r['title']}", f"m:l:{r['id']}") for r in rows]
        if m.from_user.id == admin_id:
            buttons += [btn(f"🎬 {r['title']}", f"m:m:{r['code']}") for r in db().con.execute(
                "SELECT code, title FROM movies ORDER BY rowid DESC LIMIT 20").fetchall()]
        if not buttons:
            return await m.answer("Avval ilovada e'lon bering, keyin GIF yoki stiker yuboring.")
        await state.update_data(media=file_id, media_type=kind)
        await m.answer("✨ Buni qaysi biriga qo'yamiz?", reply_markup=kb(buttons))

    @dp.callback_query(F.data.regexp(r"^m:[lm]:"))
    async def attach(c: CallbackQuery, state: FSMContext, bot: Bot):
        _, kind, ref = c.data.split(":", 2)
        d = await state.get_data()
        if "media" not in d:
            return await c.answer("GIF yoki stikerni qayta yuboring", show_alert=True)
        if kind == "m":
            allowed = c.from_user.id == admin_id
        else:
            allowed = await db().fetchval(
                "SELECT 1 FROM listings WHERE CAST(id AS TEXT)=$1 AND seller=$2 "
                "AND status IN ('active','pending')", ref, c.from_user.id)
        if not allowed:
            return await c.answer("Ruxsat yo'q", show_alert=True)
        await db().execute(
            "INSERT INTO media VALUES($1,$2,$3,$4) ON CONFLICT(kind,ref) DO UPDATE SET file_id=$3, type=$4",
            kind, ref, d["media"], d["media_type"])
        await state.set_data({})
        await c.answer("✅ Qo'yildi")
        await c.message.edit_text("✅ Ilovada endi harakatlanib turadi!")
        # sotuvchi animatsiyani almashtirsa, e'lon qayta tekshiriladi
        if kind == "l" and c.from_user.id != admin_id:
            await db().execute("UPDATE listings SET status='pending' WHERE CAST(id AS TEXT)=$1", ref)
            if d["media_type"] == "mp4":
                await bot.send_animation(admin_id, d["media"])
            else:
                await bot.send_sticker(admin_id, d["media"])
            await tell(bot, admin_id, f"🆕 E'lon #{ref} ga animatsiya qo'shildi, qayta tasdiqlang. "
                                      f"👤 {await mention(c.from_user.id)}",
                       kb([btn("✅ Tasdiqlash", f"l:ok:{ref}"), btn("❌ Rad etish", f"l:no:{ref}")]))
