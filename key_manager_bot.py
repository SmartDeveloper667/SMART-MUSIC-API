import os
import logging
import html
import httpx
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

BOT_TOKEN = os.getenv("KEY_MANAGER_BOT_TOKEN", "").strip()
API_BASE_URL = os.getenv("API_BASE_URL", "https://smart-music-api-production.up.railway.app").rstrip("/")
ADMIN_TOKEN = os.getenv("KEY_MANAGER_ADMIN_TOKEN", "").strip()
OWNER_ID = int(os.getenv("KEY_MANAGER_OWNER_ID", "9256807263"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("smart-key-manager")


def owner_only(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == OWNER_ID)


async def api(method: str, path: str, **kwargs):
    headers = {"X-Key-Manager-Token": ADMIN_TOKEN}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.request(method, API_BASE_URL + path, headers=headers, **kwargs)
        response.raise_for_status()
        return response.json()


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    await update.effective_message.reply_text(
        "🔐 SMART API KEY MANAGER\n\n"
        "/generate - New API key\n/mykeys - List keys\n"
        "/delete KEY_ID - Revoke one key\n/deleteall - Revoke all generated keys\n"
        "/status - API status"
    )


async def generate(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    label = " ".join(context.args)[:80] if context.args else "Telegram key"
    try:
        data = await api("POST", "/admin/keys", json={"label": label})
        await update.effective_message.reply_text(
            "✅ API key created. Save it now; it is shown only once.\n"
            f"ID: {data['id']}\nLabel: {html.escape(data['label'])}\n\n"
            f"<code>{data['api_key']}</code>",
            parse_mode="HTML"
        )
    except Exception:
        log.exception("Key generation failed")
        await update.effective_message.reply_text("❌ Could not generate key. Check API URL and admin token.")


async def mykeys(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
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
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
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
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
    try:
        data = await api("DELETE", "/admin/keys")
        await update.effective_message.reply_text(f"✅ Revoked {data['revoked_count']} generated key(s).")
    except Exception:
        log.exception("Bulk revoke failed")
        await update.effective_message.reply_text("❌ Could not revoke keys.")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not owner_only(update):
        return await update.effective_message.reply_text("⛔ Owner only.")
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
