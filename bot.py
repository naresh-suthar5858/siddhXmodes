"""
Telegram Panel-rental bot
- Users browse Panel, buy a time-limited license key (Telegram Stars or manual payment)
- Admins manage products / plans / prices / payment info from inside Telegram
- Built-in HTTP endpoint /verify so your Panel can check keys
"""
import asyncio
import html
import io
import logging
import os
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, LabeledPrice, Message,
                           PreCheckoutQuery)
from aiohttp import web
from dotenv import load_dotenv
import qrcode
from urllib.parse import quote

load_dotenv()
TOKEN = os.environ["BOT_TOKEN"]
ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DB_PATH", "rental.db")
API_HOST = os.getenv("API_HOST", "0.0.0.0")
API_PORT = int(os.getenv("API_PORT", "8080"))

logging.basicConfig(level=logging.INFO)
bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
admin = Router()
user = Router()
admin.message.filter(F.from_user.id.in_(ADMIN_IDS))
admin.callback_query.filter(F.from_user.id.in_(ADMIN_IDS))


# ───────────────────────── database ─────────────────────────
def _conn():
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def run(sql, args=()):
    with closing(_conn()) as c:
        cur = c.execute(sql, args)
        c.commit()
        return cur.lastrowid


def one(sql, args=()):
    with closing(_conn()) as c:
        return c.execute(sql, args).fetchone()


def many(sql, args=()):
    with closing(_conn()) as c:
        return c.execute(sql, args).fetchall()


def init_db():
    with closing(_conn()) as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS products(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL, description TEXT DEFAULT '', image TEXT, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS plans(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL, name TEXT NOT NULL,
            days INTEGER NOT NULL, price_stars INTEGER DEFAULT 0,
            price_inr REAL DEFAULT 0, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER, plan_id INTEGER, method TEXT, status TEXT,
            amount TEXT, charge_id TEXT, note TEXT, created_at TEXT);
        CREATE TABLE IF NOT EXISTS license_keys(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE, product_id INTEGER, plan_id INTEGER, user_id INTEGER,
            order_id INTEGER, created_at TEXT, expires_at TEXT, revoked INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        INSERT OR IGNORE INTO settings VALUES('upi_id', '');
        INSERT OR IGNORE INTO settings VALUES('upi_name', 'Panel Rental');
        INSERT OR IGNORE INTO settings VALUES('upi_enabled', '1');
        """)
        # migrations for databases created by the previous version
        for stmt in ("ALTER TABLE plans ADD COLUMN price_inr REAL DEFAULT 0",
                     "ALTER TABLE orders ADD COLUMN note TEXT",
                     "ALTER TABLE products ADD COLUMN image TEXT"):
            try:
                c.execute(stmt)
            except sqlite3.OperationalError:
                pass
        c.commit()


# ───────────────────────── helpers ─────────────────────────
def e(x):
    return html.escape(str(x))


def now():
    return datetime.now(timezone.utc)


def fmt(iso):
    return datetime.fromisoformat(iso).strftime("%d %b %Y %H:%M UTC")


def upi_on():
    return one("SELECT value FROM settings WHERE key='upi_enabled'")["value"] == "1"


def inr(x):
    x = float(x or 0)
    return f"₹{int(x)}" if x == int(x) else f"₹{x:.2f}"


def upi_qr(upi_id, payee, amount, note):
    """PNG bytes of a UPI QR with the amount locked in."""
    link = (f"upi://pay?pa={quote(upi_id, safe='@')}&pn={quote(payee)}"
            f"&am={float(amount):.2f}&cu=INR&tn={quote(note)}")
    img = qrcode.make(link, box_size=10, border=4)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


async def show(c: CallbackQuery, text, reply_markup=None):
    """Edit the current message, or replace it if it is a photo (photos can't become text)."""
    try:
        if c.message.photo:
            raise ValueError("photo message")
        await c.message.edit_text(text, reply_markup=reply_markup)
    except Exception:
        try:
            await c.message.delete()
        except Exception:
            pass
        await c.message.answer(text, reply_markup=reply_markup)


# IMAGE_SIZE = int(os.getenv("IMAGE_SIZE", "128"))  # longest side of Panel images, in pixels


# def _make_thumb(data: bytes) -> bytes:
#     from PIL import Image
#     im = Image.open(io.BytesIO(data))
#     im.load()
#     if im.mode in ("RGBA", "LA", "P"):  # Telegram photos have no transparency: put it on white
#         im = im.convert("RGBA")
#         bg = Image.new("RGB", im.size, "white")
#         bg.paste(im, mask=im.split()[-1])
#         im = bg
#     else:
#         im = im.convert("RGB")
#     im.thumbnail((IMAGE_SIZE, IMAGE_SIZE), Image.LANCZOS)
#     out = io.BytesIO()
#     im.save(out, format="PNG")
#     return out.getvalue()


# async def get_image_file_id(m: Message):
#     """Small Telegram photo file_id from a photo, PNG/JPG file or SVG file. Raises ValueError with a message."""
#     buf = io.BytesIO()
#     if m.photo:
#         await bot.download(m.photo[-1], destination=buf)
#         data = buf.getvalue()
#     else:
#         d = m.document
#         if not d:
#             raise ValueError("Please send an image (photo, PNG, JPG or SVG).")
#         await bot.download(d, destination=buf)
#         data = buf.getvalue()
#         name = (d.file_name or "").lower()
#         if name.endswith(".svg") or d.mime_type == "image/svg+xml":
#             try:
#                 import cairosvg
#                 data = cairosvg.svg2png(bytestring=data, output_width=512)
#             except Exception as ex:
#                 logging.warning("svg convert failed: %s", ex)
#                 raise ValueError("SVG conversion isn't available on this server. "
#                                  "Please send a PNG or JPG instead.")
#         elif not (d.mime_type or "").startswith("image/"):
#             raise ValueError("Please send a PNG, JPG or SVG image.")
#     try:
#         data = _make_thumb(data)
#     except Exception as ex:
#         logging.warning("thumbnail failed: %s", ex)
#         raise ValueError("Couldn't read that image. Please send a PNG, JPG or SVG.")
#     sent = await m.answer_photo(BufferedInputFile(data, "image.png"), caption="✅ Image saved (small size)")
#     return sent.photo[-1].file_id


def kb(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows])


def new_key():
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        k = "-".join("".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4))
        if not one("SELECT 1 FROM license_keys WHERE key=?", (k,)):
            return k


def issue_key(user_id, plan_id, order_id=None, days=None):
    plan = one("SELECT * FROM plans WHERE id=?", (plan_id,))
    d = days or plan["days"]
    key = new_key()
    run("INSERT INTO license_keys(key,product_id,plan_id,user_id,order_id,created_at,expires_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (key, plan["product_id"], plan_id, user_id, order_id,
         now().isoformat(), (now() + timedelta(days=d)).isoformat()))
    return one("SELECT k.*, p.name AS pname FROM license_keys k "
               "JOIN products p ON p.id=k.product_id WHERE k.key=?", (key,))


async def deliver_key(user_id, row):
    await bot.send_message(
        user_id,
        f"✅ <b>Payment confirmed!</b>\n\nPanel: <b>{e(row['pname'])}</b>\n"
        f"Your key: <code>{row['key']}</code>\nValid until: {fmt(row['expires_at'])}")


def plan_label(p):
    return f"{p['pname']} — {p['name']} ({p['days']}d)"


def all_plans(only_active=False):
    sql = ("SELECT pl.*, pr.name AS pname, pr.active AS pactive FROM plans pl "
           "JOIN products pr ON pr.id=pl.product_id")
    if only_active:
        sql += " WHERE pl.active=1 AND pr.active=1"
    return many(sql + " ORDER BY pr.id, pl.days")


# ───────────────────────── user side ─────────────────────────
class Proof(StatesGroup):
    wait = State()


def main_menu():
    return kb([("🛒 Rent Panel", "cat")], [("🔑 My keys", "mykeys")])


@user.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    await clear_catalog(m.chat.id, m.from_user.id)
    await m.answer("👋 Welcome! Rent Panel by the Hour, day, week or month.", reply_markup=main_menu())


@user.callback_query(F.data == "home")
async def home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await clear_catalog(c.message.chat.id, c.from_user.id)
    await show(c, "Main menu:", reply_markup=main_menu())


catalog_msgs = {}  # user_id -> ids of the catalog messages currently on screen


async def clear_catalog(chat_id, uid):
    for mid in catalog_msgs.pop(uid, []):
        try:
            await bot.delete_message(chat_id, mid)
        except Exception:
            pass


@user.callback_query(F.data == "cat")
async def catalog(c: CallbackQuery):
    chat, uid = c.message.chat.id, c.from_user.id
    await clear_catalog(chat, uid)
    try:
        await c.message.delete()
    except Exception:
        pass
    prods = many("SELECT * FROM products WHERE active=1 ORDER BY id LIMIT 10")
    ids = []
    if not prods:
        m = await bot.send_message(chat, "No Panel available yet.", reply_markup=kb([("⬅️ Back", "home")]))
        catalog_msgs[uid] = [m.message_id]
        catalog_msgs[uid] = [m.message_id]
        return await c.answer()
    m = await bot.send_message(chat, "🛒 <b>Choose Panel:</b>")
    ids.append(m.message_id)
    for pr in prods:
        markup = kb([(f"View plans · {pr['name']}", f"pr:{pr['id']}")])
        caption = f"<b>{e(pr['name'])}</b>"
        sent = None
        if pr["image"]:
            try:
                sent = await bot.send_photo(chat, pr["image"], caption=caption, reply_markup=markup)
            except Exception as ex:
                logging.warning("catalog image failed: %s", ex)
        if sent is None:
            sent = await bot.send_message(chat, caption, reply_markup=markup)
        ids.append(sent.message_id)
    m = await bot.send_message(chat, "Tap a Panel to see its plans.", reply_markup=kb([("⬅️ Back", "home")]))
    ids.append(m.message_id)
    catalog_msgs[uid] = ids
    await c.answer()


@user.callback_query(F.data.startswith("pr:"))
async def product(c: CallbackQuery):
    await clear_catalog(c.message.chat.id, c.from_user.id)
    pid = int(c.data[3:])
    p = one("SELECT * FROM products WHERE id=?", (pid,))
    plans = many("SELECT * FROM plans WHERE product_id=? AND active=1 ORDER BY days", (pid,))
    rows = []
    for pl in plans:
        price = []
        if pl["price_stars"]:
            price.append(f"{pl['price_stars']}⭐")
        if pl["price_inr"] and upi_on():
            price.append(inr(pl["price_inr"]))
        rows.append([(f"{pl['name']} · {pl['days']}d · {' / '.join(price)}", f"pl:{pl['id']}")])
    rows.append([("⬅️ Back", "cat")])
    text = f"<b>{e(p['name'])}</b>\n\nChoose a plan:"
    markup = kb(*rows)
    # if p["image"]:
    #     try:
    #         await c.message.answer_photo(p["image"], caption=text, reply_markup=markup)
    #         try:
    #             await c.message.delete()
    #         except Exception:
    #             pass
    #         return
    #     except Exception as ex:
    #         logging.warning("product image failed: %s", ex)
    await show(c, text, reply_markup=markup)


@user.callback_query(F.data.startswith("pl:"))
async def choose_method(c: CallbackQuery):
    plid = int(c.data[3:])
    pl = one("SELECT * FROM plans WHERE id=?", (plid,))
    rows = []
    if pl["price_stars"]:
        rows.append([(f"⭐ Pay {pl['price_stars']} Stars (instant)", f"stars:{plid}")])
    if pl["price_inr"] and upi_on():
        rows.append([(f"📱 Pay {inr(pl['price_inr'])} via UPI (QR)", f"upi:{plid}")])
    rows.append([("⬅️ Back", f"pr:{pl['product_id']}")])
    await show(c, "Choose payment method:", reply_markup=kb(*rows))


@user.callback_query(F.data.startswith("stars:"))
async def pay_stars(c: CallbackQuery):
    plid = int(c.data[6:])
    pl = one("SELECT pl.*, pr.name AS pname FROM plans pl JOIN products pr ON pr.id=pl.product_id "
             "WHERE pl.id=?", (plid,))
    await c.message.answer_invoice(
        title=f"{pl['pname']} — {pl['name']}",
        description=f"{pl['days']}-day license key",
        payload=f"plan:{plid}", currency="XTR", provider_token="",
        prices=[LabeledPrice(label=pl["name"], amount=pl["price_stars"])])
    await c.answer()


@user.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery):
    await q.answer(ok=True)


@user.message(F.successful_payment)
async def paid(m: Message):
    sp = m.successful_payment
    plid = int(sp.invoice_payload.split(":")[1])
    oid = run("INSERT INTO orders(user_id,plan_id,method,status,amount,charge_id,created_at) "
              "VALUES(?,?,?,?,?,?,?)",
              (m.from_user.id, plid, "stars", "paid", f"{sp.total_amount} XTR",
               sp.telegram_payment_charge_id, now().isoformat()))
    await deliver_key(m.from_user.id, issue_key(m.from_user.id, plid, oid))


@user.callback_query(F.data.startswith("upi:"))
async def pay_upi(c: CallbackQuery, state: FSMContext):
    plid = int(c.data[4:])
    pl = one("SELECT pl.*, pr.name AS pname FROM plans pl JOIN products pr ON pr.id=pl.product_id "
             "WHERE pl.id=?", (plid,))
    upi_id = one("SELECT value FROM settings WHERE key='upi_id'")["value"]
    payee = one("SELECT value FROM settings WHERE key='upi_name'")["value"]
    if not upi_on() or not upi_id or not pl["price_inr"]:
        return await c.answer("UPI payments are temporarily unavailable.", show_alert=True)
    run("UPDATE orders SET status='cancelled' WHERE user_id=? AND status='awaiting'", (c.from_user.id,))
    oid = run("INSERT INTO orders(user_id,plan_id,method,status,amount,created_at) VALUES(?,?,?,?,?,?)",
              (c.from_user.id, plid, "upi", "awaiting", inr(pl["price_inr"]), now().isoformat()))
    png = upi_qr(upi_id, payee, pl["price_inr"], f"Order{oid}")
    await state.set_state(Proof.wait)
    await state.update_data(oid=oid)
    await c.message.answer_photo(
        BufferedInputFile(png, "upi_qr.png"),
        caption=(f"<b>{e(pl['pname'])} — {e(pl['name'])}</b>\n"
                 f"Amount: <b>{inr(pl['price_inr'])}</b> (fixed)\n"
                 f"UPI ID: <code>{e(upi_id)}</code>\nRef: <code>Order{oid}</code>\n\n"
                 "Scan with any UPI app (GPay, PhonePe, Paytm...) and pay the exact amount.\n"
                 "Then send a <b>screenshot</b> or the <b>UTR / transaction ID</b> here."),
        reply_markup=kb([("❌ Cancel", "home")]))
    await c.answer()


@user.message(F.photo | F.document | F.text)
async def got_proof(m: Message, state: FSMContext):
    if m.text and m.text.startswith("/"):
        return
    o = one("SELECT * FROM orders WHERE user_id=? AND status='awaiting' ORDER BY id DESC LIMIT 1",
            (m.from_user.id,))
    if not o:
        if m.text:
            await m.answer("Send /start to open the menu.")
        return
    if m.text and not (8 <= len(m.text.strip()) <= 30):
        return await m.answer("Send a payment screenshot or your UTR / transaction ID.")
    oid = o["id"]
    pl = one("SELECT pl.*, pr.name AS pname FROM plans pl JOIN products pr ON pr.id=pl.product_id "
             "WHERE pl.id=?", (o["plan_id"],))
    note = m.text.strip() if m.text else "screenshot"
    run("UPDATE orders SET status='pending', note=? WHERE id=?", (note, oid))
    await state.clear()
    await m.answer("⏳ Received! An admin will verify your payment shortly.")
    for aid in ADMIN_IDS:
        try:
            if not m.text:
                await m.forward(aid)
            await bot.send_message(
                aid,
                f"🧾 Order #{oid} (Ref Order{oid})\n"
                f"User: <a href='tg://user?id={m.from_user.id}'>{e(m.from_user.full_name)}</a>"
                f" (<code>{m.from_user.id}</code>)\n{e(plan_label(pl))}\n"
                f"Expected: <b>{e(o['amount'])}</b>\nProof: {e(note)}",
                reply_markup=kb([("✅ Approve", f"ok:{oid}"), ("❌ Reject", f"no:{oid}")]))
        except Exception as ex:
            logging.warning("notify admin failed: %s", ex)


@user.message(Proof.wait)
async def proof_wrong(m: Message):
    await m.answer("Please send a screenshot or the UTR / transaction ID.")


@user.callback_query(F.data == "mykeys")
async def my_keys(c: CallbackQuery):
    rows = many("SELECT k.*, COALESCE(p.name, 'Deleted Panel') AS pname FROM license_keys k "
            "LEFT JOIN products p ON p.id=k.product_id "
                "WHERE k.user_id=? ORDER BY k.id DESC LIMIT 15", (c.from_user.id,))
    if not rows:
        text = "You have no keys yet."
    else:
        lines = []
        for r in rows:
            active = (not r["revoked"]) and datetime.fromisoformat(r["expires_at"]) > now()
            state = "🟢 active" if active else "🔴 expired/revoked"
            lines.append(f"<b>{e(r['pname'])}</b> — {state}\n<code>{r['key']}</code>\nUntil: {fmt(r['expires_at'])}")
        text = "\n\n".join(lines)
    await show(c, text, reply_markup=kb([("⬅️ Back", "home")]))


# ───────────────────────── admin side ─────────────────────────
class AddProd(StatesGroup):
    name = State(); desc = State(); image = State()
class SetImg(StatesGroup):
    img = State()
class AddPlan(StatesGroup):
    name = State(); days = State(); stars = State(); manual = State()
class EditF(StatesGroup):
    value = State()
class GenK(StatesGroup):
    uid = State()
class Rev(StatesGroup):
    key = State()
class SetPay(StatesGroup):
    upi = State(); name = State()


def admin_menu():
    return kb([("➕ Add Panel", "adm:addprod"), ("➕ Add plan", "adm:addplan")],
              [("✏️ Edit plan / price", "adm:edit"), ("🔁 Enable/Disable", "adm:toggle")],
              [("🔑 Generate key", "adm:genkey"), ("🚫 Revoke key", "adm:revoke")],
              [("📋 Orders & stats", "adm:orders"), ("💳 UPI settings", "adm:setpay")],
              [("🖼 Panel image", "adm:img"), ("🗑 Delete Panel", "adm:delprod")],
              [(f"📱 UPI payments: {'ON ✅' if upi_on() else 'OFF ⛔'} (tap to switch)", "adm:upitoggle")])


@admin.message(Command("admin"))
async def admin_cmd(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("🛠 <b>Admin panel</b>", reply_markup=admin_menu())


@admin.callback_query(F.data == "adm")
async def admin_home(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.message.edit_text("🛠 <b>Admin panel</b>", reply_markup=admin_menu())


# --- add product
@admin.callback_query(F.data == "adm:addprod")
async def ap1(c: CallbackQuery, state: FSMContext):
    await state.set_state(AddProd.name)
    await c.message.answer("Panel name?")
    await c.answer()


@admin.message(AddProd.name)
async def ap2(m: Message, state: FSMContext):
    await state.update_data(name=m.text)
    await state.set_state(AddProd.desc)
    await m.answer("Short description?")


@admin.message(AddProd.desc)
async def ap3(m: Message, state: FSMContext):
    await state.update_data(desc=m.text)
    await state.set_state(AddProd.image)
    await m.answer("Send an image/logo (photo, PNG/JPG or SVG file), or send - to skip.")


@admin.message(AddProd.image)
async def ap4(m: Message, state: FSMContext):
    d = await state.get_data()
    img = None
    if not (m.text and m.text.strip() == "-"):
        try:
            img = await get_image_file_id(m)
        except ValueError as ex:
            return await m.answer(f"{e(ex)}\nTry again, or send - to skip.")
    pid = run("INSERT INTO products(name,description,image) VALUES(?,?,?)", (d["name"], d["desc"], img))
    await state.clear()
    await m.answer(f"✅ Panel added (id {pid}). Now add a plan for it.", reply_markup=admin_menu())


# --- add plan
@admin.callback_query(F.data == "adm:addplan")
async def apl1(c: CallbackQuery):
    prods = many("SELECT * FROM products")
    if not prods:
        return await c.answer("Add Panel first", show_alert=True)
    await c.message.edit_text("Plan for which Panel?",
                              reply_markup=kb(*[[(p["name"], f"apl:{p['id']}")] for p in prods]))


@admin.callback_query(F.data.startswith("apl:"))
async def apl2(c: CallbackQuery, state: FSMContext):
    await state.update_data(pid=int(c.data[4:]))
    await state.set_state(AddPlan.name)
    await c.message.answer("Plan name? (e.g. Weekly)")
    await c.answer()


@admin.message(AddPlan.name)
async def apl3(m: Message, state: FSMContext):
    await state.update_data(name=m.text)
    await state.set_state(AddPlan.days)
    await m.answer("Duration in days? (number)")


@admin.message(AddPlan.days)
async def apl4(m: Message, state: FSMContext):
    if not m.text.isdigit() or int(m.text) < 1:
        return await m.answer("Send a whole number ≥ 1.")
    await state.update_data(days=int(m.text))
    await state.set_state(AddPlan.stars)
    await m.answer("Price in Telegram Stars? (number, 0 = disable Stars)")


@admin.message(AddPlan.stars)
async def apl5(m: Message, state: FSMContext):
    if not m.text.isdigit():
        return await m.answer("Send a whole number.")
    await state.update_data(stars=int(m.text))
    await state.set_state(AddPlan.manual)
    await m.answer("Price in INR for UPI? (number like 499 or 49.50, 0 = disable UPI)")


@admin.message(AddPlan.manual)
async def apl6(m: Message, state: FSMContext):
    try:
        price = float(m.text.strip())
        assert price >= 0
    except (ValueError, AssertionError):
        return await m.answer("Send a number like 499 or 49.50")
    d = await state.get_data()
    run("INSERT INTO plans(product_id,name,days,price_stars,price_inr) VALUES(?,?,?,?,?)",
        (d["pid"], d["name"], d["days"], d["stars"], price))
    await state.clear()
    await m.answer("✅ Plan added.", reply_markup=admin_menu())


# --- edit plan
@admin.callback_query(F.data == "adm:edit")
async def ed1(c: CallbackQuery):
    rows = [[(plan_label(p), f"ed:{p['id']}")] for p in all_plans()]
    rows.append([("⬅️ Back", "adm")])
    await c.message.edit_text("Edit which plan?", reply_markup=kb(*rows))


@admin.callback_query(F.data.startswith("ed:"))
async def ed2(c: CallbackQuery):
    i = int(c.data[3:])
    p = one("SELECT * FROM plans WHERE id=?", (i,))
    await c.message.edit_text(
        f"<b>{e(p['name'])}</b>\nDays: {p['days']}\nStars: {p['price_stars']}\nUPI: {inr(p['price_inr'])}",
        reply_markup=kb([("Name", f"ef:{i}:name"), ("Days", f"ef:{i}:days")],
                        [("Stars price", f"ef:{i}:price_stars"), ("UPI price (₹)", f"ef:{i}:price_inr")],
                        [("🗑 Delete plan", f"del:{i}")], [("⬅️ Back", "adm:edit")]))


@admin.callback_query(F.data.startswith("ef:"))
async def ed3(c: CallbackQuery, state: FSMContext):
    _, i, field = c.data.split(":")
    await state.set_state(EditF.value)
    await state.update_data(i=int(i), field=field)
    await c.message.answer(f"New value for <b>{field}</b>?")
    await c.answer()


@admin.message(EditF.value)
async def ed4(m: Message, state: FSMContext):
    d = await state.get_data()
    val = m.text.strip()
    if d["field"] not in ("name", "days", "price_stars", "price_inr"):
        return await state.clear()
    if d["field"] in ("days", "price_stars"):
        if not val.isdigit():
            return await m.answer("Send a whole number.")
        val = int(val)
    elif d["field"] == "price_inr":
        try:
            val = float(val)
            assert val >= 0
        except (ValueError, AssertionError):
            return await m.answer("Send a number like 499 or 49.50")
    run(f"UPDATE plans SET {d['field']}=? WHERE id=?", (val, d["i"]))
    await state.clear()
    await m.answer("✅ Updated.", reply_markup=admin_menu())


@admin.callback_query(F.data.startswith("del:"))
async def ed5(c: CallbackQuery):
    plid = int(c.data[4:])
    n = one("SELECT COUNT(*) AS n FROM orders WHERE plan_id=? AND status='pending'", (plid,))["n"]
    if n:
        return await c.answer(f"{n} payment(s) are waiting for approval on this plan. "
                              "Approve or reject them first.", show_alert=True)
    run("UPDATE orders SET status='cancelled' WHERE plan_id=? AND status='awaiting'", (plid,))
    run("DELETE FROM plans WHERE id=?", (plid,))
    await c.message.edit_text("🗑 Plan deleted (existing keys stay valid).", reply_markup=admin_menu())


# --- enable / disable
@admin.callback_query(F.data == "adm:toggle")
async def tg1(c: CallbackQuery):
    rows = []
    for p in many("SELECT * FROM products"):
        rows.append([(f"{'✅' if p['active'] else '⛔'} {p['name']} (software)", f"tp:{p['id']}")])
    for p in all_plans():
        rows.append([(f"{'✅' if p['active'] else '⛔'} {plan_label(p)}", f"tg:{p['id']}")])
    rows.append([("⬅️ Back", "adm")])
    await c.message.edit_text("Tap to toggle:", reply_markup=kb(*rows))


@admin.callback_query(F.data.startswith(("tp:", "tg:")))
async def tg2(c: CallbackQuery):
    kind, i = c.data.split(":")
    table = "products" if kind == "tp" else "plans"
    run(f"UPDATE {table} SET active=1-active WHERE id=?", (int(i),))
    await tg1(c)


# --- manual key generation
@admin.callback_query(F.data == "adm:genkey")
async def gk1(c: CallbackQuery):
    rows = [[(plan_label(p), f"gk:{p['id']}")] for p in all_plans()] + [[("⬅️ Back", "adm")]]
    await c.message.edit_text("Generate key for which plan?", reply_markup=kb(*rows))


@admin.callback_query(F.data.startswith("gk:"))
async def gk2(c: CallbackQuery, state: FSMContext):
    await state.set_state(GenK.uid)
    await state.update_data(plid=int(c.data[3:]))
    await c.message.answer("Send the user's Telegram ID to deliver it to, or 0 to just show the key here.")
    await c.answer()


@admin.message(GenK.uid)
async def gk3(m: Message, state: FSMContext):
    if not m.text.lstrip("-").isdigit():
        return await m.answer("Send a numeric ID or 0.")
    uid = int(m.text)
    plid = (await state.get_data())["plid"]
    row = issue_key(uid, plid)
    await state.clear()
    await m.answer(f"🔑 <code>{row['key']}</code>\nValid until {fmt(row['expires_at'])}", reply_markup=admin_menu())
    if uid:
        try:
            await deliver_key(uid, row)
        except Exception:
            await m.answer("⚠️ Couldn't message that user (they must /start the bot first).")


# --- revoke
@admin.callback_query(F.data == "adm:revoke")
async def rv1(c: CallbackQuery, state: FSMContext):
    await state.set_state(Rev.key)
    await c.message.answer("Send the key to revoke.")
    await c.answer()


@admin.message(Rev.key)
async def rv2(m: Message, state: FSMContext):
    run("UPDATE license_keys SET revoked=1 WHERE key=?", (m.text.strip().upper(),))
    await state.clear()
    await m.answer("🚫 Revoked (if it existed).", reply_markup=admin_menu())


# --- orders / stats
@admin.callback_query(F.data == "adm:orders")
async def orders(c: CallbackQuery):
    s = one("SELECT COUNT(*) AS t, SUM(expires_at>? AND revoked=0) AS a FROM license_keys", (now().isoformat(),))
    pend = one("SELECT COUNT(*) AS n FROM orders WHERE status='pending'")["n"]
    last = many("SELECT * FROM orders ORDER BY id DESC LIMIT 10")
    lines = [f"#{o['id']} · user {o['user_id']} · {o['method']} · {o['amount']} · {o['status']}" for o in last]
    await c.message.edit_text(
        f"Keys issued: {s['t']} · Active: {s['a'] or 0} · Pending orders: {pend}\n\n" + "\n".join(lines),
        reply_markup=kb([("⬅️ Back", "adm")]))


@admin.callback_query(F.data.startswith(("ok:", "no:")))
async def decide(c: CallbackQuery):
    act, oid = c.data.split(":")
    o = one("SELECT * FROM orders WHERE id=?", (int(oid),))
    if not o or o["status"] != "pending":
        return await c.answer("Already handled", show_alert=True)
    if act == "ok":
        run("UPDATE orders SET status='paid' WHERE id=?", (o["id"],))
        await deliver_key(o["user_id"], issue_key(o["user_id"], o["plan_id"], o["id"]))
        await c.message.edit_text(c.message.html_text + "\n\n✅ Approved, key sent.")
    else:
        run("UPDATE orders SET status='rejected' WHERE id=?", (o["id"],))
        await bot.send_message(o["user_id"], "❌ Your payment could not be verified. Contact support.")
        await c.message.edit_text(c.message.html_text + "\n\n❌ Rejected.")


# --- Panel image
# @admin.callback_query(F.data == "adm:img")
# async def im1(c: CallbackQuery):
#     prods = many("SELECT * FROM products")
#     if not prods:
#         return await c.answer("Add Panel first", show_alert=True)
#     rows = [[(p["name"], f"si:{p['id']}")] for p in prods] + [[("⬅️ Back", "adm")]]
#     await c.message.edit_text("Set image for which Panel?", reply_markup=kb(*rows))


# @admin.callback_query(F.data.startswith("si:"))
# async def im2(c: CallbackQuery, state: FSMContext):
#     await state.set_state(SetImg.img)
#     await state.update_data(pid=int(c.data[3:]))
#     await c.message.answer("Send the image (photo, PNG/JPG or SVG file). Send - to remove the current image.")
#     await c.answer()


# @admin.message(SetImg.img)
# async def im3(m: Message, state: FSMContext):
#     pid = (await state.get_data())["pid"]
#     img = None
#     if not (m.text and m.text.strip() == "-"):
#         try:
#             img = await get_image_file_id(m)
#         except ValueError as ex:
#             return await m.answer(f"{e(ex)}\nTry again, or send - to remove the image.")
#     run("UPDATE products SET image=? WHERE id=?", (img, pid))
#     await state.clear()
#     await m.answer("✅ Image updated.", reply_markup=admin_menu())


# --- delete Panel permanently
@admin.callback_query(F.data == "adm:delprod")
async def dp1(c: CallbackQuery):
    prods = many("SELECT * FROM products")
    if not prods:
        return await c.answer("No Panel to delete", show_alert=True)
    rows = [[(f"🗑 {p['name']}", f"dp:{p['id']}")] for p in prods] + [[("⬅️ Back", "adm")]]
    await c.message.edit_text("Delete which Panel?", reply_markup=kb(*rows))


@admin.callback_query(F.data.startswith("dp:"))
async def dp2(c: CallbackQuery):
    pid = int(c.data[3:])
    p = one("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        return await c.answer("Already deleted", show_alert=True)
    pending = one("SELECT COUNT(*) AS n FROM orders WHERE status='pending' AND plan_id IN "
                  "(SELECT id FROM plans WHERE product_id=?)", (pid,))["n"]
    if pending:
        return await c.answer(f"{pending} payment(s) are waiting for approval on this Panel. "
                              "Approve or reject them first.", show_alert=True)
    plans = one("SELECT COUNT(*) AS n FROM plans WHERE product_id=?", (pid,))["n"]
    await c.message.edit_text(
        f"⚠️ Permanently delete <b>{e(p['name'])}</b> and its {plans} plan(s)?\n\n"
        "Keys already sold stay valid until they expire. This cannot be undone.\n"
        "(To only hide it for a while, use Enable/Disable instead.)",
        reply_markup=kb([("✅ Yes, delete forever", f"dpy:{pid}")], [("❌ Cancel", "adm")]))


@admin.callback_query(F.data.startswith("dpy:"))
async def dp3(c: CallbackQuery):
    pid = int(c.data[4:])
    pending = one("SELECT COUNT(*) AS n FROM orders WHERE status='pending' AND plan_id IN "
                  "(SELECT id FROM plans WHERE product_id=?)", (pid,))["n"]
    if pending:
        return await c.answer("Payments are waiting for approval. Handle them first.", show_alert=True)
    run("UPDATE orders SET status='cancelled' WHERE status='awaiting' AND plan_id IN "
        "(SELECT id FROM plans WHERE product_id=?)", (pid,))
    run("DELETE FROM plans WHERE product_id=?", (pid,))
    run("DELETE FROM products WHERE id=?", (pid,))
    await c.message.edit_text("🗑 Panel deleted permanently.", reply_markup=admin_menu())


# --- UPI on/off switch
@admin.callback_query(F.data == "adm:upitoggle")
async def upi_toggle(c: CallbackQuery):
    run("UPDATE settings SET value=? WHERE key='upi_enabled'", ("0" if upi_on() else "1",))
    await c.message.edit_text("🛠 <b>Admin panel</b>", reply_markup=admin_menu())
    await c.answer("UPI is now " + ("ON" if upi_on() else "OFF"))


# --- UPI settings
@admin.callback_query(F.data == "adm:setpay")
async def sp1(c: CallbackQuery, state: FSMContext):
    cur_id = one("SELECT value FROM settings WHERE key='upi_id'")["value"]
    cur_name = one("SELECT value FROM settings WHERE key='upi_name'")["value"]
    await state.set_state(SetPay.upi)
    await c.message.answer(f"Current UPI ID: <code>{e(cur_id) or 'not set'}</code>\n"
                           f"Payee name: {e(cur_name)}\n\nSend your new UPI ID (e.g. name@okbank):")
    await c.answer()


@admin.message(SetPay.upi)
async def sp2(m: Message, state: FSMContext):
    v = (m.text or "").strip()
    if "@" not in v or " " in v:
        return await m.answer("That doesn't look like a UPI ID (name@bank). Try again.")
    await state.update_data(upi=v)
    await state.set_state(SetPay.name)
    await m.answer("Payee name shown in the payer's UPI app?")


@admin.message(SetPay.name)
async def sp3(m: Message, state: FSMContext):
    d = await state.get_data()
    run("INSERT OR REPLACE INTO settings VALUES('upi_id',?)", (d["upi"],))
    run("INSERT OR REPLACE INTO settings VALUES('upi_name',?)", (m.text.strip(),))
    await state.clear()
    await m.answer("✅ UPI settings saved.", reply_markup=admin_menu())


# ───────────────────────── verification API ─────────────────────────
async def verify(request: web.Request):
    key = request.query.get("key", "").strip().upper()
    prod = request.query.get("product")
    r = one("SELECT k.*, COALESCE(p.name, 'Deleted Panel') AS pname FROM license_keys k "
            "LEFT JOIN products p ON p.id=k.product_id "
            "WHERE k.key=?", (key,))
    if not r or (prod and str(r["product_id"]) != prod):
        return web.json_response({"valid": False, "reason": "not_found"})
    if r["revoked"]:
        return web.json_response({"valid": False, "reason": "revoked"})
    exp = datetime.fromisoformat(r["expires_at"])
    if exp <= now():
        return web.json_response({"valid": False, "reason": "expired", "expires_at": r["expires_at"]})
    return web.json_response({"valid": True, "product": r["pname"], "expires_at": r["expires_at"],
                              "seconds_left": int((exp - now()).total_seconds())})


async def main():
    init_db()
    dp.include_routers(admin, user)
    app = web.Application()
    app.add_routes([web.get("/verify", verify)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, API_HOST, API_PORT).start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
    asyncio.run(main())