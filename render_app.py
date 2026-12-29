"""Render/Gunicorn entrypoint. Run exactly one worker/instance for this starter app."""
import logging
import threading

from bot import app, bot, client, ensure_indexes, kick_expired_users, run_bot_polling, scheduler

log = logging.getLogger("subscription_bot.render")
client.admin.command("ping")
ensure_indexes()
if not scheduler.running:
    scheduler.add_job(
        kick_expired_users,
        "interval",
        minutes=1,
        id="expiry_job",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
        replace_existing=True,
    )
    scheduler.start()

threading.Thread(target=run_bot_polling, daemon=True, name="telegram-polling").start()
log.info("Render application initialized")
