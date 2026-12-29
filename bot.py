"""Subscription Management Bot 2.0

Render Web Service entrypoint. Configure environment variables as documented in README.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import razorpay
import telebot
from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, abort, jsonify, request
from pymongo import ASCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup

# -----------------------------------------------------------------------------
# Configuration
# -----------------------------------------------------------------------------

def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value

BOT_TOKEN = required_env("BOT_TOKEN")
MONGO_URI = required_env("MONGO_URI")
ADMIN_ID = int(required_env("ADMIN_ID"))
UPI_ID = os.getenv("UPI_ID", "").strip()
CONTACT_USERNAME = os.getenv("CONTACT_USERNAME", "").strip().lstrip("@")
CURRENCY = os.getenv("CURRENCY", "INR")
RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID", "0").strip()
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET", "0").strip()
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "0").strip()
PORT = int(os.getenv("PORT", "10000"))

AUTO_PAYMENT_ENABLED = bool(RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET and RAZORPAY_WEBHOOK_SECRET)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("subscription_bot")

bot = telebot.TeleBot(BOT_TOKEN, threaded=True)
app = Flask(__name__)
client = MongoClient(MONGO_URI, serverSelectionTimeoutMS=10000, connectTimeoutMS=10000)
db = client[os.getenv("MONGO_DB", "sub_management")]
channels_col = db["channels"]
users_col = db["users"]
payments_col = db["payments"]
states_col = db["user_states"]

razorpay_client = None
if AUTO_PAYMENT_ENABLED:
    razorpay_client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

# -----------------------------------------------------------------------------
# Database indexes / helpers
# -----------------------------------------------------------------------------

def ensure_indexes() -> None:
    channels_col.create_index([("channel_id", ASCENDING)], unique=True)
    users_col.create_index([("user_id", ASCENDING), ("channel_id", ASCENDING)], unique=True)
    users_col.create_index([("status", ASCENDING), ("expiry", ASCENDING)])
    payments_col.create_index([("payment_id", ASCENDING)], unique=True)
    payments_col.create_index([("user_id", ASCENDING), ("created_at", ASCENDING)])
    payments_col.create_index([("razorpay_payment_link_id", ASCENDING)], sparse=True)
    payments_col.create_index([("utr", ASCENDING)], sparse=True)
    states_col.create_index([("user_id", ASCENDING)], unique=True)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def is_admin(user_id: int) -> bool:
    return int(user_id) == ADMIN_ID


def admin_only(call) -> bool:
    if not is_admin(call.from_user.id):
        bot.answer_callback_query(call.id, "You are not authorized.", show_alert=True)
        return False
    return True


def contact_url() -> str:
    return f"https://t.me/{CONTACT_USERNAME}" if CONTACT_USERNAME else "https://t.me/"


def money(value) -> str:
    return f"₹{Decimal(str(value)):.2f}".rstrip("0").rstrip(".")


def duration_label(minutes: int) -> str:
    if minutes % 43200 == 0:
        n = minutes // 43200
        return f"{n} month{'s' if n != 1 else ''}"
    if minutes % 1440 == 0:
        n = minutes // 1440
        return f"{n} day{'s' if n != 1 else ''}"
    if minutes % 60 == 0:
        n = minutes // 60
        return f"{n} hour{'s' if n != 1 else ''}"
    return f"{minutes} minutes"


def parse_plans(raw: str) -> dict:
    plans = {}
    for item in raw.split(","):
        parts = item.strip().split(":")
        if len(parts) != 2:
            raise ValueError("Each plan must use MINUTES:PRICE format.")
        mins = int(parts[0].strip())
        price = Decimal(parts[1].strip())
        if mins <= 0 or price <= 0 or price > Decimal("1000000"):
            raise ValueError("Minutes and price must be positive and within allowed limits.")
        if price.as_tuple().exponent < -2:
            raise ValueError("Price can have at most two decimal places.")
        plans[str(mins)] = float(price)
    if not plans:
        raise ValueError("At least one plan is required.")
    return plans


def main_menu_markup(ch_id: int, plans: dict) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup(row_width=1)
    for mins, price in sorted(plans.items(), key=lambda x: int(x[0])):
        markup.add(InlineKeyboardButton(
            f"💳 {duration_label(int(mins))} — {money(price)}",
            callback_data=f"plan:{ch_id}:{mins}",
        ))
    markup.add(InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
    return markup


def safe_send(user_id: int, text: str, **kwargs) -> None:
    try:
        bot.send_message(user_id, text, **kwargs)
    except Exception:
        log.exception("Could not send Telegram message to %s", user_id)


def get_channel(ch_id: int):
    return channels_col.find_one({"channel_id": int(ch_id), "admin_id": ADMIN_ID})

# -----------------------------------------------------------------------------
# Subscription activation / expiry
# -----------------------------------------------------------------------------

def activate_subscription(user_id: int, ch_id: int, mins: int, payment_id: str, notify: bool = True):
    """Activate/extend a paid subscription exactly once per payment."""
    payment = payments_col.find_one({"payment_id": payment_id})
    if not payment or payment.get("status") != "approved":
        raise ValueError("Payment is not approved.")

    # Optimistic update + applied_payment_ids makes repeated webhook deliveries or
    # an admin retry idempotent: one payment can extend a subscription only once.
    new_expiry = None
    for _attempt in range(8):
        existing = users_col.find_one({"user_id": user_id, "channel_id": ch_id})
        if existing and payment_id in existing.get("applied_payment_ids", []):
            new_expiry = existing.get("expiry")
            break
        current_time = now_utc()
        base = existing.get("expiry") if existing else current_time
        if not isinstance(base, datetime) or base < current_time:
            base = current_time
        candidate_expiry = base + timedelta(minutes=mins)
        if existing:
            result = users_col.update_one(
                {"_id": existing["_id"], "applied_payment_ids": {"$ne": payment_id},
                 "expiry": existing.get("expiry")},
                {"$set": {"expiry": candidate_expiry, "status": "active", "updated_at": current_time},
                 "$addToSet": {"applied_payment_ids": payment_id}},
            )
            if result.modified_count == 1:
                new_expiry = candidate_expiry
                break
        else:
            try:
                users_col.insert_one({
                    "user_id": user_id, "channel_id": ch_id, "expiry": candidate_expiry,
                    "status": "active", "created_at": current_time, "updated_at": current_time,
                    "applied_payment_ids": [payment_id],
                })
                new_expiry = candidate_expiry
                break
            except DuplicateKeyError:
                continue
    if new_expiry is None:
        raise RuntimeError("Could not safely update subscription after concurrent changes.")
    payments_col.update_one({"payment_id": payment_id}, {"$set": {"subscription_activated": True}})

    invite_url = None
    try:
        invite = bot.create_chat_invite_link(
            ch_id,
            expire_date=int(new_expiry.timestamp()),
            creates_join_request=True,
            name=f"sub-{user_id}-{payment_id[:8]}",
        )
        invite_url = invite.invite_link
    except Exception:
        log.exception("Could not create join-request invite link for channel %s", ch_id)
        # Fallback link still has one-use limit, but should be treated as less secure.
        try:
            invite = bot.create_chat_invite_link(
                ch_id, expire_date=int(new_expiry.timestamp()), member_limit=1
            )
            invite_url = invite.invite_link
        except Exception:
            log.exception("Fallback invite creation also failed")

    if notify:
        channel = channels_col.find_one({"channel_id": ch_id}) or {}
        msg = (
            "🎉 *Payment approved!*\n\n"
            f"Channel: {channel.get('name', ch_id)}\n"
            f"Added time: {duration_label(mins)}\n"
            f"Valid until: `{new_expiry.strftime('%d %b %Y, %I:%M %p UTC')}`\n"
        )
        if invite_url:
            msg += f"\nJoin channel: {invite_url}"
        else:
            msg += "\nPlease contact the admin for your channel access link."
        safe_send(user_id, msg, parse_mode="Markdown", disable_web_page_preview=True)
    return new_expiry


def approve_payment(payment_id: str, admin_id: int) -> bool:
    if not is_admin(admin_id):
        return False
    payment = payments_col.find_one_and_update(
        {"payment_id": payment_id, "status": "pending", "method": "manual"},
        {"$set": {"status": "approved", "approved_by": admin_id, "approved_at": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not payment:
        # Allow an admin to retry activation if approval was saved but Telegram/API
        # activation failed before the completion flag was written.
        payment = payments_col.find_one({
            "payment_id": payment_id, "status": "approved", "method": "manual",
            "subscription_activated": {"$ne": True},
        })
        if not payment:
            return False
    activate_subscription(
        int(payment["user_id"]), int(payment["channel_id"]),
        int(payment["minutes"]), payment_id,
    )
    return True


def reject_payment(payment_id: str, admin_id: int) -> bool:
    if not is_admin(admin_id):
        return False
    payment = payments_col.find_one_and_update(
        {"payment_id": payment_id, "status": "pending", "method": "manual"},
        {"$set": {"status": "rejected", "rejected_by": admin_id, "rejected_at": now_utc()}},
        return_document=ReturnDocument.AFTER,
    )
    if not payment:
        return False
    safe_send(int(payment["user_id"]),
              f"❌ Your payment request `{payment_id}` was rejected. Please contact admin.",
              parse_mode="Markdown")
    return True


def kick_expired_users() -> None:
    now = now_utc()
    cursor = users_col.find({"status": "active", "expiry": {"$lte": now}})
    for sub in cursor:
        claimed = users_col.update_one(
            {"_id": sub["_id"], "status": "active", "expiry": {"$lte": now}},
            {"$set": {"status": "expiring", "expiry_checked_at": now}},
        )
        if claimed.modified_count != 1:
            continue
        try:
            bot.ban_chat_member(int(sub["channel_id"]), int(sub["user_id"]))
            bot.unban_chat_member(int(sub["channel_id"]), int(sub["user_id"]))
            users_col.update_one({"_id": sub["_id"]}, {"$set": {"status": "expired", "expired_at": now_utc()}})
            safe_send(int(sub["user_id"]),
                      "⌛ Your subscription has expired. Use the button below to renew.",
                      reply_markup=InlineKeyboardMarkup().add(
                          InlineKeyboardButton("🔄 Renew subscription", url=f"https://t.me/{bot.get_me().username}?start={sub['channel_id']}")
                      ))
        except Exception:
            log.exception("Expiry processing failed for user=%s channel=%s", sub["user_id"], sub["channel_id"])
            users_col.update_one({"_id": sub["_id"]}, {"$set": {"status": "active", "last_expiry_error_at": now_utc()}})

# -----------------------------------------------------------------------------
# Payment creation
# -----------------------------------------------------------------------------

def create_payment_doc(user_id: int, ch_id: int, mins: int, price: float, method: str) -> str:
    payment_id = uuid.uuid4().hex
    payments_col.insert_one({
        "payment_id": payment_id,
        "user_id": user_id,
        "channel_id": ch_id,
        "minutes": mins,
        "amount": float(price),
        "currency": CURRENCY,
        "method": method,
        "status": "pending",
        "created_at": now_utc(),
        "subscription_activated": False,
    })
    return payment_id


def create_razorpay_link(payment_id: str, user_id: int, ch_id: int, mins: int, price: float):
    if not razorpay_client:
        raise RuntimeError("Automatic payment is not configured. Admin must add Razorpay credentials.")
    channel = channels_col.find_one({"channel_id": ch_id}) or {}
    link = razorpay_client.payment_link.create({
        "amount": int(Decimal(str(price)) * 100),
        "currency": CURRENCY,
        "accept_partial": False,
        "reference_id": payment_id,
        "description": f"Subscription: {channel.get('name', ch_id)} - {duration_label(mins)}",
        "notify": {"sms": False, "email": False},
        "reminder_enable": False,
        "notes": {"payment_id": payment_id, "telegram_user_id": str(user_id), "channel_id": str(ch_id), "minutes": str(mins)},
    })
    payments_col.update_one({"payment_id": payment_id}, {"$set": {
        "razorpay_payment_link_id": link["id"],
        "razorpay_short_url": link["short_url"],
    }})
    return link["short_url"]

# -----------------------------------------------------------------------------
# User commands and plan selection
# -----------------------------------------------------------------------------

@bot.message_handler(commands=["start"])
def start_handler(message):
    user_id = message.from_user.id
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and re.fullmatch(r"-?\d+", parts[1]):
        ch_id = int(parts[1])
        channel = get_channel(ch_id)
        if channel:
            bot.send_message(
                message.chat.id,
                f"Welcome!\n\nChannel: *{channel['name']}*\nSelect a subscription plan:",
                reply_markup=main_menu_markup(ch_id, channel.get("plans", {})),
                parse_mode="Markdown",
            )
            return
    if is_admin(user_id):
        bot.send_message(message.chat.id,
            "🛠 *Subscription Bot Admin Panel*\n\n"
            "/add — Add or update a channel\n"
            "/channels — Manage channels\n"
            "/pending — Pending manual payments\n"
            "/users — Recent subscriptions\n"
            "/stats — Bot statistics\n/cancel — Cancel current input",
            parse_mode="Markdown")
    else:
        bot.send_message(message.chat.id,
            "Welcome! Please open the subscription link shared by the channel admin.",
            reply_markup=InlineKeyboardMarkup().add(InlineKeyboardButton("📞 Contact Admin", url=contact_url())))


@bot.callback_query_handler(func=lambda c: c.data.startswith("plan:"))
def select_plan(call):
    try:
        _, ch_raw, mins_raw = call.data.split(":")
        ch_id, mins = int(ch_raw), int(mins_raw)
        channel = get_channel(ch_id)
        if not channel or mins_raw not in channel.get("plans", {}):
            raise ValueError("This plan is no longer available.")
        price = float(channel["plans"][mins_raw])
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("📷 Manual UPI payment", callback_data=f"manual:{ch_id}:{mins}"))
        if AUTO_PAYMENT_ENABLED:
            markup.add(InlineKeyboardButton("⚡ Pay online (automatic)", callback_data=f"auto:{ch_id}:{mins}"))
        markup.add(InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id,
            f"*{channel['name']}*\nPlan: {duration_label(mins)}\nAmount: *{money(price)}*\n\nChoose payment method:",
            reply_markup=markup, parse_mode="Markdown")
    except Exception as exc:
        log.exception("Plan selection failed")
        bot.answer_callback_query(call.id, str(exc)[:180], show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("manual:"))
def manual_payment_start(call):
    try:
        _, ch_raw, mins_raw = call.data.split(":")
        ch_id, mins = int(ch_raw), int(mins_raw)
        channel = get_channel(ch_id)
        if not channel or mins_raw not in channel.get("plans", {}) or not UPI_ID:
            raise ValueError("Manual UPI payment is not available. Contact admin.")
        price = float(channel["plans"][mins_raw])
        payment_id = create_payment_doc(call.from_user.id, ch_id, mins, price, "manual")
        upi_uri = f"upi://pay?pa={quote(UPI_ID)}&am={price:.2f}&cu={CURRENCY}&tn={quote('Subscription ' + payment_id[:10])}"
        qr_url = "https://api.qrserver.com/v1/create-qr-code/?size=320x320&data=" + quote(upi_uri, safe="")
        states_col.update_one({"user_id": call.from_user.id}, {"$set": {
            "user_id": call.from_user.id, "state": "awaiting_screenshot", "payment_id": payment_id,
            "updated_at": now_utc()}, "$setOnInsert": {"created_at": now_utc()}}, upsert=True)
        markup = InlineKeyboardMarkup().add(InlineKeyboardButton("📞 Contact Admin", url=contact_url()))
        bot.answer_callback_query(call.id)
        bot.send_photo(call.message.chat.id, qr_url,
            caption=(f"*Manual UPI Payment*\nPlan: {duration_label(mins)}\nAmount: {money(price)}\n"
                     f"UPI ID: `{UPI_ID}`\nReference: `{payment_id[:12]}`\n\n"
                     "Pay using the QR, then send your payment screenshot here. Do not send card PIN or OTP."),
            reply_markup=markup, parse_mode="Markdown")
    except Exception as exc:
        log.exception("Manual payment start failed")
        bot.answer_callback_query(call.id, str(exc)[:180], show_alert=True)


@bot.message_handler(content_types=["photo"])
def receive_payment_screenshot(message):
    state = states_col.find_one({"user_id": message.from_user.id, "state": "awaiting_screenshot"})
    if not state:
        return
    payment = payments_col.find_one({"payment_id": state["payment_id"], "status": "pending"})
    if not payment:
        states_col.delete_one({"user_id": message.from_user.id})
        bot.reply_to(message, "This payment request is no longer pending. Please start again.")
        return
    file_id = message.photo[-1].file_id
    states_col.update_one({"user_id": message.from_user.id}, {"$set": {"state": "awaiting_utr", "screenshot_file_id": file_id}})
    bot.reply_to(message, "Screenshot received. Now send the 12-digit UTR / transaction reference ID as text.")


@bot.message_handler(content_types=["text"], func=lambda m: bool(states_col.find_one({"user_id": m.from_user.id, "state": "awaiting_utr"})))
def receive_utr(message):
    utr = (message.text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9]{8,30}", utr):
        bot.reply_to(message, "Please send a valid UTR/reference ID (8–30 letters or digits).")
        return
    state = states_col.find_one({"user_id": message.from_user.id, "state": "awaiting_utr"})
    if not state:
        return
    payment_id = state["payment_id"]
    try:
        payments_col.update_one({"payment_id": payment_id, "status": "pending"}, {"$set": {
            "utr": utr, "screenshot_file_id": state.get("screenshot_file_id"), "submitted_at": now_utc()}})
        states_col.delete_one({"user_id": message.from_user.id})
        payment = payments_col.find_one({"payment_id": payment_id})
        user = message.from_user
        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(InlineKeyboardButton("✅ Approve", callback_data=f"approve:{payment_id}"),
                   InlineKeyboardButton("❌ Reject", callback_data=f"reject:{payment_id}"))
        bot.send_photo(ADMIN_ID, state["screenshot_file_id"],
            caption=(f"🔔 *Manual payment review*\nPayment: `{payment_id}`\nUser: {user.first_name} (`{user.id}`)\n"
                     f"Channel ID: `{payment['channel_id']}`\nPlan: {duration_label(payment['minutes'])}\n"
                     f"Amount: {money(payment['amount'])}\nUTR: `{utr}`"),
            reply_markup=markup, parse_mode="Markdown")
        bot.reply_to(message, "✅ Payment details submitted. Your subscription will activate after admin verification.")
    except Exception:
        log.exception("Could not submit manual payment")
        bot.reply_to(message, "Could not submit the request. Please contact admin.")


@bot.callback_query_handler(func=lambda c: c.data.startswith("auto:"))
def automatic_payment(call):
    try:
        _, ch_raw, mins_raw = call.data.split(":")
        ch_id, mins = int(ch_raw), int(mins_raw)
        channel = get_channel(ch_id)
        if not AUTO_PAYMENT_ENABLED or not channel or mins_raw not in channel.get("plans", {}):
            raise ValueError("Automatic payment is currently unavailable.")
        price = float(channel["plans"][mins_raw])
        payment_id = create_payment_doc(call.from_user.id, ch_id, mins, price, "razorpay")
        try:
            payment_url = create_razorpay_link(payment_id, call.from_user.id, ch_id, mins, price)
        except Exception:
            payments_col.update_one({"payment_id": payment_id}, {"$set": {"status": "failed", "failure_at": now_utc()}})
            raise
        bot.answer_callback_query(call.id)
        bot.send_message(call.message.chat.id,
            f"⚡ *Automatic payment*\nAmount: {money(price)}\n\nComplete payment using this secure payment link:\n{payment_url}\n\nYour access will be activated after the payment gateway confirms payment.",
            parse_mode="Markdown", disable_web_page_preview=True)
    except Exception as exc:
        log.exception("Automatic payment creation failed")
        bot.answer_callback_query(call.id, str(exc)[:180], show_alert=True)

# -----------------------------------------------------------------------------
# Admin panel
# -----------------------------------------------------------------------------

@bot.message_handler(commands=["add"], func=lambda m: is_admin(m.from_user.id))
def add_channel(message):
    prompt = bot.send_message(ADMIN_ID,
        "Forward a message from the channel where this bot is an administrator.\n/cancel to stop.")
    bot.register_next_step_handler(prompt, receive_channel_forward)


def receive_channel_forward(message):
    if (message.text or "").strip() == "/cancel":
        bot.send_message(ADMIN_ID, "Cancelled.")
        return
    forwarded = getattr(message, "forward_from_chat", None)
    if not forwarded or forwarded.type != "channel":
        bot.send_message(ADMIN_ID, "Please forward a message directly from a channel, then run /add again.")
        return
    try:
        member = bot.get_chat_member(forwarded.id, bot.get_me().id)
        if member.status not in ("administrator", "creator"):
            raise ValueError("Bot is not an administrator in that channel.")
    except Exception as exc:
        bot.send_message(ADMIN_ID, f"Could not verify bot permissions: {exc}")
        return
    prompt = bot.send_message(ADMIN_ID,
        f"Channel detected: *{forwarded.title}*\nSend plans as `MINUTES:PRICE, MINUTES:PRICE`\nExample: `1440:99, 43200:199`",
        parse_mode="Markdown")
    bot.register_next_step_handler(prompt, save_channel, forwarded.id, forwarded.title)


def save_channel(message, ch_id: int, ch_name: str):
    try:
        if (message.text or "").strip() == "/cancel":
            bot.send_message(ADMIN_ID, "Cancelled.")
            return
        plans = parse_plans(message.text or "")
        channels_col.update_one({"channel_id": ch_id}, {"$set": {
            "channel_id": ch_id, "name": ch_name, "plans": plans, "admin_id": ADMIN_ID,
            "updated_at": now_utc()}, "$setOnInsert": {"created_at": now_utc()}}, upsert=True)
        username = bot.get_me().username
        bot.send_message(ADMIN_ID,
            f"✅ Channel saved.\n\nInvite users with:\n`https://t.me/{username}?start={ch_id}`",
            parse_mode="Markdown")
    except Exception as exc:
        log.exception("Channel save failed")
        bot.send_message(ADMIN_ID, f"Invalid plans or database error: {exc}\nRun /add to retry.")


@bot.message_handler(commands=["channels"], func=lambda m: is_admin(m.from_user.id))
def list_channels(message):
    markup = InlineKeyboardMarkup(row_width=1)
    channels = list(channels_col.find({"admin_id": ADMIN_ID}).limit(100))
    for channel in channels:
        markup.add(InlineKeyboardButton(channel["name"], callback_data=f"manage:{channel['channel_id']}"))
    markup.add(InlineKeyboardButton("➕ Add channel", callback_data="admin:add"))
    bot.send_message(message.chat.id, "Managed channels:", reply_markup=markup)


@bot.callback_query_handler(func=lambda c: c.data == "admin:add")
def callback_add(call):
    if not admin_only(call):
        return
    bot.answer_callback_query(call.id)
    prompt = bot.send_message(ADMIN_ID, "Forward a message from the channel to add it.")
    bot.register_next_step_handler(prompt, receive_channel_forward)


@bot.callback_query_handler(func=lambda c: c.data.startswith("manage:"))
def manage_channel(call):
    if not admin_only(call):
        return
    try:
        ch_id = int(call.data.split(":")[1])
        channel = get_channel(ch_id)
        if not channel:
            raise ValueError("Channel not found.")
        markup = InlineKeyboardMarkup(row_width=1)
        markup.add(InlineKeyboardButton("✏️ Update plans / details", callback_data=f"edit:{ch_id}"))
        markup.add(InlineKeyboardButton("🗑 Delete channel", callback_data=f"delete:{ch_id}"))
        username = bot.get_me().username
        bot.answer_callback_query(call.id)
        bot.edit_message_text(
            f"*{channel['name']}*\nChannel ID: `{ch_id}`\nPlans: `{json.dumps(channel.get('plans', {}))}`\n\nLink: `https://t.me/{username}?start={ch_id}`",
            call.message.chat.id, call.message.message_id, parse_mode="Markdown", reply_markup=markup)
    except Exception as exc:
        bot.answer_callback_query(call.id, str(exc)[:180], show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("edit:"))
def edit_channel(call):
    if not admin_only(call):
        return
    ch_id = int(call.data.split(":")[1])
    channel = get_channel(ch_id)
    if not channel:
        bot.answer_callback_query(call.id, "Channel not found.", show_alert=True)
        return
    bot.answer_callback_query(call.id)
    prompt = bot.send_message(ADMIN_ID,
        f"Send new plans for *{channel['name']}* in `MINUTES:PRICE, MINUTES:PRICE` format.", parse_mode="Markdown")
    bot.register_next_step_handler(prompt, update_channel_plans, ch_id)


def update_channel_plans(message, ch_id: int):
    try:
        plans = parse_plans(message.text or "")
        result = channels_col.update_one({"channel_id": ch_id, "admin_id": ADMIN_ID}, {"$set": {"plans": plans, "updated_at": now_utc()}})
        bot.send_message(ADMIN_ID, "✅ Plans updated." if result.modified_count else "No changes made.")
    except Exception as exc:
        bot.send_message(ADMIN_ID, f"Could not update plans: {exc}")


@bot.callback_query_handler(func=lambda c: c.data.startswith("delete:"))
def delete_channel(call):
    if not admin_only(call):
        return
    ch_id = int(call.data.split(":")[1])
    channel = get_channel(ch_id)
    if not channel:
        bot.answer_callback_query(call.id, "Channel not found.", show_alert=True)
        return
    markup = InlineKeyboardMarkup(row_width=2)
    markup.add(InlineKeyboardButton("Confirm delete", callback_data=f"delconfirm:{ch_id}"),
               InlineKeyboardButton("Cancel", callback_data=f"manage:{ch_id}"))
    bot.answer_callback_query(call.id)
    bot.send_message(ADMIN_ID, f"Delete *{channel['name']}* from bot management? Existing subscriptions are retained.",
                     parse_mode="Markdown", reply_markup=markup)


@bot.callback_query_handler(func=lambda c: c.data.startswith("delconfirm:"))
def confirm_delete_channel(call):
    if not admin_only(call):
        return
    ch_id = int(call.data.split(":")[1])
    channels_col.delete_one({"channel_id": ch_id, "admin_id": ADMIN_ID})
    bot.answer_callback_query(call.id, "Channel removed from management.")
    bot.edit_message_text("Channel removed. Existing subscription records were retained.", call.message.chat.id, call.message.message_id)


@bot.message_handler(commands=["pending"], func=lambda m: is_admin(m.from_user.id))
def pending_payments(message):
    items = list(payments_col.find({"status": "pending", "method": "manual"}).sort("created_at", ASCENDING).limit(20))
    if not items:
        bot.send_message(message.chat.id, "No pending manual payments.")
        return
    bot.send_message(message.chat.id, f"Pending manual payments: {len(items)} (showing up to 20)")
    for p in items:
        markup = InlineKeyboardMarkup(row_width=2)
        markup.add(InlineKeyboardButton("✅ Approve", callback_data=f"approve:{p['payment_id']}"),
                   InlineKeyboardButton("❌ Reject", callback_data=f"reject:{p['payment_id']}"))
        text = (f"Payment: `{p['payment_id']}`\nUser: `{p['user_id']}`\nChannel: `{p['channel_id']}`\n"
                f"Plan: {duration_label(p['minutes'])}\nAmount: {money(p['amount'])}\nUTR: `{p.get('utr', 'Not submitted')}`")
        if p.get("screenshot_file_id"):
            bot.send_photo(message.chat.id, p["screenshot_file_id"], caption=text, reply_markup=markup, parse_mode="Markdown")
        else:
            bot.send_message(message.chat.id, text, reply_markup=markup, parse_mode="Markdown")


@bot.callback_query_handler(func=lambda c: c.data.startswith("approve:"))
def approve_callback(call):
    if not admin_only(call):
        return
    payment_id = call.data.split(":", 1)[1]
    try:
        if approve_payment(payment_id, call.from_user.id):
            bot.answer_callback_query(call.id, "Payment approved.")
            bot.edit_message_caption("✅ Payment approved.", call.message.chat.id, call.message.message_id)
        else:
            bot.answer_callback_query(call.id, "Already processed or not found.", show_alert=True)
    except Exception:
        log.exception("Approval failed for %s", payment_id)
        bot.answer_callback_query(call.id, "Approval failed. Check server logs.", show_alert=True)


@bot.callback_query_handler(func=lambda c: c.data.startswith("reject:"))
def reject_callback(call):
    if not admin_only(call):
        return
    payment_id = call.data.split(":", 1)[1]
    if reject_payment(payment_id, call.from_user.id):
        bot.answer_callback_query(call.id, "Payment rejected.")
        try:
            bot.edit_message_caption("❌ Payment rejected.", call.message.chat.id, call.message.message_id)
        except Exception:
            pass
    else:
        bot.answer_callback_query(call.id, "Already processed or not found.", show_alert=True)


@bot.message_handler(commands=["users"], func=lambda m: is_admin(m.from_user.id))
def list_users(message):
    records = list(users_col.find({}).sort("updated_at", -1).limit(20))
    if not records:
        bot.send_message(message.chat.id, "No subscriptions yet.")
        return
    lines = ["*Recent subscriptions*"]
    for item in records:
        expiry = item.get("expiry")
        exp_text = expiry.strftime("%d %b %Y %H:%M UTC") if isinstance(expiry, datetime) else "Unknown"
        lines.append(f"User `{item['user_id']}` · Channel `{item['channel_id']}` · {item.get('status')} · {exp_text}")
    bot.send_message(message.chat.id, "\n".join(lines), parse_mode="Markdown")


@bot.message_handler(commands=["stats"], func=lambda m: is_admin(m.from_user.id))
def stats(message):
    total_channels = channels_col.count_documents({"admin_id": ADMIN_ID})
    active = users_col.count_documents({"status": "active"})
    pending = payments_col.count_documents({"status": "pending"})
    approved = payments_col.count_documents({"status": "approved"})
    revenue_pipeline = list(payments_col.aggregate([
        {"$match": {"status": "approved"}},
        {"$group": {"_id": None, "total": {"$sum": "$amount"}}},
    ]))
    revenue = revenue_pipeline[0]["total"] if revenue_pipeline else 0
    bot.send_message(message.chat.id,
        f"📊 *Bot statistics*\nChannels: {total_channels}\nActive subscriptions: {active}\n"
        f"Pending payments: {pending}\nApproved payments: {approved}\nRecorded revenue: {money(revenue)}",
        parse_mode="Markdown")


@bot.message_handler(commands=["cancel"])
def cancel_state(message):
    states_col.delete_one({"user_id": message.from_user.id})
    bot.send_message(message.chat.id, "Current payment input cancelled.")

# -----------------------------------------------------------------------------
# Join request enforcement: only active subscribers are admitted
# -----------------------------------------------------------------------------

@bot.chat_join_request_handler()
def handle_join_request(join_request):
    user_id = join_request.from_user.id
    ch_id = join_request.chat.id
    subscription = users_col.find_one({"user_id": user_id, "channel_id": ch_id, "status": "active", "expiry": {"$gt": now_utc()}})
    try:
        if subscription:
            bot.approve_chat_join_request(ch_id, user_id)
            safe_send(user_id, "✅ Your channel join request has been approved.")
        else:
            bot.decline_chat_join_request(ch_id, user_id)
            safe_send(user_id, "Your subscription is not active. Please purchase or renew access.")
    except Exception:
        log.exception("Could not process join request for user=%s channel=%s", user_id, ch_id)

# -----------------------------------------------------------------------------
# Razorpay webhook
# -----------------------------------------------------------------------------

@app.get("/")
def health():
    return jsonify({"status": "ok", "service": "subscription-bot", "time": now_utc().isoformat()})


@app.post("/razorpay/webhook")
def razorpay_webhook():
    if not RAZORPAY_WEBHOOK_SECRET:
        abort(503)
    raw_body = request.get_data()
    received_signature = request.headers.get("X-Razorpay-Signature", "")
    expected_signature = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(received_signature, expected_signature):
        log.warning("Rejected webhook with invalid signature")
        abort(400)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        event = payload.get("event")
        if event != "payment_link.paid":
            return jsonify({"received": True, "ignored": event}), 200
        entity = payload["payload"]["payment_link"]["entity"]
        payment_id = entity.get("reference_id")
        if not payment_id:
            return jsonify({"received": True, "ignored": "missing reference_id"}), 200
        payment = payments_col.find_one({"payment_id": payment_id, "method": "razorpay"})
        if not payment:
            log.error("Webhook refers to unknown payment %s", payment_id)
            return jsonify({"received": True, "unknown_payment": True}), 200
        expected_amount = int(Decimal(str(payment["amount"])) * 100)
        if int(entity.get("amount", -1)) != expected_amount or entity.get("currency") != CURRENCY:
            log.error("Webhook amount/currency mismatch for %s", payment_id)
            return jsonify({"error": "amount mismatch"}), 400
        claimed = payments_col.find_one_and_update(
            {"payment_id": payment_id, "status": "pending"},
            {"$set": {"status": "approved", "approved_at": now_utc(), "gateway_event": event,
                      "razorpay_payment_link_status": entity.get("status")}},
            return_document=ReturnDocument.AFTER,
        )
        if claimed or (payment.get("status") == "approved" and not payment.get("subscription_activated")):
            activate_subscription(int(payment["user_id"]), int(payment["channel_id"]),
                                  int(payment["minutes"]), payment_id)
        return jsonify({"received": True}), 200
    except Exception:
        log.exception("Razorpay webhook processing failed")
        return jsonify({"error": "processing failed"}), 500

# -----------------------------------------------------------------------------
# Startup
# -----------------------------------------------------------------------------

scheduler = BackgroundScheduler(timezone="UTC")


def run_bot_polling():
    try:
        bot.remove_webhook()
        bot.infinity_polling(timeout=25, long_polling_timeout=20, skip_pending=True)
    except Exception:
        log.exception("Telegram polling stopped")


def main():
    client.admin.command("ping")
    ensure_indexes()
    log.info("MongoDB connected. Automatic payment enabled=%s", AUTO_PAYMENT_ENABLED)
    scheduler.add_job(kick_expired_users, "interval", minutes=1, id="expiry_job",
                      max_instances=1, coalesce=True, misfire_grace_time=60)
    scheduler.start()
    threading.Thread(target=run_bot_polling, daemon=True, name="telegram-polling").start()
    app.run(host="0.0.0.0", port=PORT, threaded=True)


if __name__ == "__main__":
    main()
