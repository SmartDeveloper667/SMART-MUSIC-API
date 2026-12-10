import json
import os
import logging
import html
import tempfile
from pathlib import Path

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.getenv("KEY_MANAGER_BOT_TOKEN", "").strip()
API_BASE_URL = os.getenv("API_BASE_URL", "https://smart-music-api-production.up.railway.app").rstrip("/")
ADMIN_TOKEN = os.getenv("KEY_MANAGER_ADMIN_TOKEN", "").strip()
OWNER_ID = int(os.getenv("KEY_MANAGER_OWNER_ID", "9256807263"))
ADMINS_FILE = Path(os.getenv("KEY_MANAGER_ADMINS_FILE", "/app/data/key_manager_admins.json"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smart-key-manager")


def load_admins() -> set[int]:
    try:
        data = json.loads(ADMINS_FILE.read_text(encoding="utf-8"))
        return {int(value) for value in data if str(value).isdigit()}
    except FileNotFoundError:
        return set()
    except Exception:
        log.exception("Could not read admin list; using empty list")
        return set()


def save_admins(admins: set[int]) -> None:
    ADMINS_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="admins-", dir=str(ADMINS_FILE.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(sorted(admins), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, ADMINS_FILE)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def is_owner(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


def is_admin(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id in load_admins())


def is_authorized(update: Update) -> bool:
    return is_owner(update) or is_admin(update)


async def deny_if_not_admin(update: Update) -> bool:
    if not is_authorized(update):
        await update.effective_message.reply_text("⛔ Access denied. Owner/Admin only.")
        return True
    return False


async def api(method: str, path: str, **kwargs):
    headers = {"X-Key-Manager-Token": ADMIN_TOKEN}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.request(method, API_BASE_URL + path, headers=headers, **kwargs)
        response.raise_for_status()
        return response.json()


def dashboard_keyboard(owner: bool = False):
    rows = [
        [InlineKeyboardButton("🎵 Generate Music Key", callback_data="gen:music", style="success"),
         InlineKeyboardButton("💬 Generate Chat Key", callback_data="gen:chat", style="primary")],
        [InlineKeyboardButton("🔑 My Keys", callback_data="mykeys", style="primary"),
         InlineKeyboardButton("📡 API Status", callback_data="status", style="success")],
        [InlineKeyboardButton("🗑️ Delete a Key", callback_data="delete", style="danger")],
    ]
    rows.extend([
        [InlineKeyboardButton("➕ Add Admin", callback_data="addadmin", style="success"),
         InlineKeyboardButton("➖ Remove Admin", callback_data="removeadmin", style="danger")],
        [InlineKeyboardButton("👥 Admin List", callback_data="admins", style="primary")],
        [InlineKeyboardButton("⚠️ Revoke ALL Keys", callback_data="deleteall_confirm", style="danger")],
    ])
    rows.extend([
        [InlineKeyboardButton("⚡ POWERED BY SMART BOY", url="https://t.me/SMART_OPll", style="success")],
        [InlineKeyboardButton("👑 OWNER @SMART_OPll", url="https://t.me/SMART_OPll", style="primary")],
        [InlineKeyboardButton("💬 SUPPORT GROUP", url="https://t.me/SMART_MUSIC_SUPPORT", style="success")],
        [InlineKeyboardButton("📢 OFFICIAL CHANNEL", url="https://t.me/GIRLS_BOYS_DP_STYLISH", style="primary")],
    ])
    return InlineKeyboardMarkup(rows)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    role = "OWNER" if is_owner(update) else ("ADMIN" if is_admin(update) else "PUBLIC")
    help_text = (
        f"🔐 SMART API KEY MANAGER [{role}]\n\n"
        "👇 Neeche buttons se sabhi kaam karein.\n"
        "Music key media endpoints par aur Chat key /v1/chat/completions par chalegi.\\n\\n"
        "⚡ Powered by SMART BOY • @SMART_OPll"
    )
    await update.effective_message.reply_text(
        help_text, reply_markup=dashboard_keyboard(True)
    )


async def button_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not is_authorized(update):
        return await query.message.reply_text("⛔ Access denied. Owner/Admin only.")
    action = query.data or ""
    if action in {"gen:music", "gen:chat"}:
        label = "MUSIC BOT" if action.endswith("music") else "CHAT BOT"
        try:
            key_type = "music" if action.endswith("music") else "chat"
            data = await api("POST", "/admin/keys", json={"label": label, "key_type": key_type})
            await query.message.reply_text(
                f"✅ {label} API key created. Save it now; it is shown only once.\n"
                f"ID: {data['id']}\nLabel: {html.escape(data['label'])}\n\n"
                f"<code>{html.escape(data['api_key'])}</code>",
                parse_mode="HTML"
            )
        except Exception:
            log.exception("Key generation failed")
            await query.message.reply_text("❌ Could not generate key. Check API URL and admin token.")
    elif action == "mykeys":
        await mykeys(update, context)
    elif action == "status":
        await status(update, context)
    elif action == "delete":
        context.user_data["pending_action"] = "delete"
        await query.message.reply_text("🗑️ Revoke karne wali key ka KEY_ID bhejein.")
    elif action in {"addadmin", "removeadmin"}:
        if not is_owner(update):
            return await query.message.reply_text("⛔ Owner only.")
        context.user_data["pending_action"] = action
        await query.message.reply_text("User ka Telegram numeric ID bhejein.")
    elif action == "admins":
        await list_admins(update, context)
    elif action == "deleteall_confirm":
        if not is_owner(update):
            return await query.message.reply_text("⛔ Owner only.")
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Yes, revoke all", callback_data="deleteall_yes", style="danger"),
            InlineKeyboardButton("❌ Cancel", callback_data="home", style="primary"),
        ]])
        await query.message.reply_text("⚠️ Sabhi generated keys revoke kar dein?", reply_markup=keyboard)
    elif action == "deleteall_yes":
        await delete_all(update, context)
    elif action == "home":
        await query.message.reply_text("🔐 SMART API KEY MANAGER", reply_markup=dashboard_keyboard(is_owner(update)))


async def pending_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.pop("pending_action", None)
    if not action or not update.effective_message:
        return
    value = (update.effective_message.text or "").strip()
    if action == "delete":
        try:
            data = await api("DELETE", "/admin/keys/" + value)
            await update.effective_message.reply_text(f"✅ Key revoked: {data['revoked']}")
        except httpx.HTTPStatusError as exc:
            msg = "Key ID not found." if exc.response.status_code == 404 else "Request rejected."
            await update.effective_message.reply_text("❌ " + msg)
        except Exception:
            log.exception("Key revoke failed")
            await update.effective_message.reply_text("❌ Could not revoke key.")
    elif action == "addadmin":
        if not value.isdigit():
            return await update.effective_message.reply_text("❌ Numeric Telegram ID bhejein.")
        user_id = int(value)
        if user_id == OWNER_ID:
            return await update.effective_message.reply_text("Owner is already the highest role.")
        admins = load_admins()
        admins.add(user_id)
        save_admins(admins)
        await update.effective_message.reply_text(f"✅ Admin added: {user_id}")
    elif action == "removeadmin":
        if not value.isdigit():
            return await update.effective_message.reply_text("❌ Numeric Telegram ID bhejein.")
        user_id = int(value)
        admins = load_admins()
        if user_id not in admins:
            return await update.effective_message.reply_text("Admin ID not found.")
        admins.remove(user_id)
        save_admins(admins)
        await update.effective_message.reply_text(f"✅ Admin removed: {user_id}")


async def add_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    if not context.args or not context.args[0].isdigit():
        return await update.effective_message.reply_text("Use: /addadmin USER_ID")
    user_id = int(context.args[0])
    if user_id == OWNER_ID:
        return await update.effective_message.reply_text("Owner is already the highest role.")
    admins = load_admins()
    admins.add(user_id)
    save_admins(admins)
    await update.effective_message.reply_text(f"✅ Admin added: {user_id}")


async def remove_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    if not context.args or not context.args[0].isdigit():
        return await update.effective_message.reply_text("Use: /removeadmin USER_ID")
    user_id = int(context.args[0])
    admins = load_admins()
    if user_id not in admins:
        return await update.effective_message.reply_text("Admin ID not found.")
    admins.remove(user_id)
    save_admins(admins)
    await update.effective_message.reply_text(f"✅ Admin removed: {user_id}")


async def list_admins(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    admins = sorted(load_admins())
    lines = ["👑 Owner: " + str(OWNER_ID), "🛡️ Admins:"]
    lines.extend(str(user_id) for user_id in admins)
    if not admins:
        lines.append("No admins added.")
    await update.effective_message.reply_text("\n".join(lines))


async def generate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_not_admin(update):
        return
    requested = context.args[0].lower() if context.args else ""
    if requested in {"music", "chat"}:
        key_type = "MUSIC BOT" if requested == "music" else "CHAT BOT"
        label = key_type
    else:
        label = " ".join(context.args)[:80] if context.args else "Telegram key"
        key_type = "CUSTOM"
    try:
        data = await api("POST", "/admin/keys", json={"label": label, "key_type": requested if requested in {"music", "chat"} else "music"})
        await update.effective_message.reply_text(
            f"✅ {key_type} API key created. Save it now; it is shown only once.\n"
            f"ID: {data['id']}\nLabel: {html.escape(data['label'])}\n\n"
            f"<code>{html.escape(data['api_key'])}</code>",
            parse_mode="HTML"
        )
    except Exception:
        log.exception("Key generation failed")
        await update.effective_message.reply_text("❌ Could not generate key. Check API URL and admin token.")


async def mykeys(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_not_admin(update):
        return
    try:
        data = await api("GET", "/admin/keys")
        rows = data.get("keys", [])
        if not rows:
            return await update.effective_message.reply_text("No generated keys yet.")
        lines = ["🔑 API keys (plaintext is never stored):"]
        for item in rows:
            state = "REVOKED" if item["revoked"] else "ACTIVE"
            lines.append(f"{item['id']} | {state} | {item.get('key_type', 'music').upper()} | {item['label']} | {item['created_at']}")
        await update.effective_message.reply_text("\n".join(lines))
    except Exception:
        log.exception("Key listing failed")
        await update.effective_message.reply_text("❌ Could not fetch keys. Check API connection.")


async def delete_key(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_not_admin(update):
        return
    if not context.args:
        return await update.effective_message.reply_text("Use: /delete KEY_ID")
    try:
        data = await api("DELETE", "/admin/keys/" + context.args[0].strip())
        await update.effective_message.reply_text(f"✅ Key revoked: {data['revoked']}")
    except httpx.HTTPStatusError as exc:
        msg = "Key ID not found." if exc.response.status_code == 404 else "Request rejected."
        await update.effective_message.reply_text("❌ " + msg)
    except Exception:
        log.exception("Key revoke failed")
        await update.effective_message.reply_text("❌ Could not revoke key.")


async def delete_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    try:
        data = await api("DELETE", "/admin/keys")
        await update.effective_message.reply_text(f"✅ Revoked {data['revoked_count']} generated key(s).")
    except Exception:
        log.exception("Bulk revoke failed")
        await update.effective_message.reply_text("❌ Could not revoke keys.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_not_admin(update):
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(API_BASE_URL + "/health")
            response.raise_for_status()
            data = response.json()
        await update.effective_message.reply_text(
            f"✅ API: {data.get('status')}\nyt-dlp: {data.get('yt_dlp_version')}\n"
            f"PO-token provider reachable: {data.get('pot_provider', {}).get('reachable')}"
        )
    except Exception:
        await update.effective_message.reply_text("❌ API is unreachable.")


def build_application():
    if not BOT_TOKEN or not ADMIN_TOKEN:
        raise RuntimeError("Set KEY_MANAGER_BOT_TOKEN and KEY_MANAGER_ADMIN_TOKEN")
    application = Application.builder().token(BOT_TOKEN).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("addadmin", add_admin))
    application.add_handler(CommandHandler("removeadmin", remove_admin))
    application.add_handler(CommandHandler("admins", list_admins))
    application.add_handler(CommandHandler("generate", generate))
    application.add_handler(CommandHandler("mykeys", mykeys))
    application.add_handler(CommandHandler("delete", delete_key))
    application.add_handler(CommandHandler("deleteall", delete_all))
    application.add_handler(CommandHandler("status", status))
    application.add_handler(CallbackQueryHandler(button_handler))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, pending_text))
    return application


def main():
    application = build_application()
    log.info("SMART API KEY MANAGER starting")
    application.run_polling()


if __name__ == "__main__":
    main()
