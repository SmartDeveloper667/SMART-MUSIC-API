import json
import os
import logging
import html
import tempfile
from pathlib import Path

import httpx
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, ContextTypes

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


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if await deny_if_not_admin(update):
        return
    role = "OWNER" if is_owner(update) else "ADMIN"
    help_text = (
        f"🔐 SMART API KEY MANAGER [{role}]\n\n"
        "/generate music - Generate Music Bot key\n"
        "/generate chat - Generate Chat Bot key\n"
        "/generate [label] - Generate custom key\n"
        "/mykeys - List all keys\n"
        "/delete KEY_ID - Revoke one key\n"
        "/status - API status\n"
    )
    if is_owner(update):
        help_text += (
            "\n👑 OWNER COMMANDS\n"
            "/addadmin USER_ID - Add an admin\n"
            "/removeadmin USER_ID - Remove an admin\n"
            "/admins - List admins\n"
            "/deleteall - Revoke ALL generated keys"
        )
    else:
        help_text += "\n⚠️ /deleteall and admin controls are Owner-only."
    help_text += (
        "\n\n👑 OWNER ID: 9256807263"
        "\n👤 OWNER: @SMART_OPll"
        "\n🌸 SMART BOY • SMART MUSIC"
    )
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("👑 OWNER @SMART_OPll", url="https://t.me/SMART_OPll")],
        [InlineKeyboardButton("💬 SUPPORT GROUP", url="https://t.me/SMART_MUSIC_SUPPORT")],
        [InlineKeyboardButton("📢 OFFICIAL CHANNEL", url="https://t.me/GIRLS_BOYS_DP_STYLISH")],
    ])
    await update.effective_message.reply_text(help_text, reply_markup=keyboard)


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
        data = await api("POST", "/admin/keys", json={"label": label})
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
            lines.append(f"{item['id']} | {state} | {item['label']} | {item['created_at']}")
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
    return application


def main():
    application = build_application()
    log.info("SMART API KEY MANAGER starting")
    application.run_polling()


if __name__ == "__main__":
    main()
