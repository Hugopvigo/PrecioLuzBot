import asyncio
import logging
import os
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pytz import timezone

from bot.esios import fetch_pvpc_prices
from bot.formatter import format_rich_message, _build_notification_keyboard
from bot.db import get_all_subscribers, remove_subscriber, save_daily_avg
from bot.rich import is_blocked_response, send_rich_message, send_photo
from bot.chart import generate_price_chart

logger = logging.getLogger("bot.scheduler")
# Pausa entre envíos: Telegram limita a ~30 mensajes por segundo.
SEND_PAUSE_S = 0.1

MADRID_TZ = timezone("Europe/Madrid")

RETRY_DELAYS = {1: 60, 2: 30}
MAX_ATTEMPTS = 3

_scheduler_instance: AsyncIOScheduler | None = None


def _yesterday_date(date_str: str) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return (dt - timedelta(days=1)).strftime("%Y-%m-%d")


async def _notify_job(app, attempt: int = 1):
    now = datetime.now(MADRID_TZ)
    target_date = now.strftime("%Y-%m-%d")

    if now.hour >= 20:
        target_date = (now + timedelta(days=1)).strftime("%Y-%m-%d")

    try:
        prices = await fetch_pvpc_prices(target_date)
    except Exception:
        logger.exception("Failed to fetch prices for %s (attempt %d)", target_date, attempt)
        await _handle_no_prices(app, attempt)
        return

    if not prices:
        logger.warning("No prices available yet for %s (attempt %d)", target_date, attempt)
        await _handle_no_prices(app, attempt)
        return

    # ── Save daily average for trend comparison ──
    avg_price = sum(p["price_kwh"] for p in prices) / len(prices)
    await save_daily_avg(target_date, avg_price)

    yesterday_avg = await _get_yesterday_avg(target_date)

    # ── Build message and chart ──
    markdown = format_rich_message(prices, target_date, yesterday_avg=yesterday_avg)
    chart_buf = generate_price_chart(prices, target_date)
    keyboard = _build_notification_keyboard()

    subscribers = await get_all_subscribers()
    for chat_id, _ in subscribers:
        try:
            photo_res = await send_photo(chat_id, chart_buf)
            if is_blocked_response(photo_res):
                logger.info("Removing blocked subscriber %s", chat_id)
                await remove_subscriber(chat_id)
                continue
            if photo_res is None or not photo_res.get("ok"):
                logger.warning("Photo send failed for %s (transient), message still sent", chat_id)

            msg_res = await send_rich_message(chat_id, markdown, reply_markup=keyboard)
            if is_blocked_response(msg_res):
                logger.info("Removing blocked subscriber %s", chat_id)
                await remove_subscriber(chat_id)
            elif msg_res is None or not msg_res.get("ok"):
                logger.warning("Message send failed for %s (transient)", chat_id)
        except Exception:
            logger.exception("Failed to send to %s", chat_id)
        await asyncio.sleep(SEND_PAUSE_S)


async def _get_yesterday_avg(date_str: str) -> float | None:
    """Get yesterday's average price from DB."""
    from bot.db import get_daily_avg
    yesterday = _yesterday_date(date_str)
    return await get_daily_avg(yesterday)


async def _handle_no_prices(app, attempt: int):
    if attempt >= MAX_ATTEMPTS:
        logger.error("All %d attempts failed, notifying subscribers", MAX_ATTEMPTS)
        await _broadcast(
            app,
            "## ⚡ Precios no publicados\n\n"
            "Esta noche REE no ha publicado los precios de mañana a tiempo.\n\n"
            "Puedes consultarlos mañana con `/precio` o en la app de tu comercializadora.\n\n"
            "¡Hasta mañana! 👋",
        )
        return

    delay = RETRY_DELAYS[attempt]
    next_attempt = attempt + 1

    if attempt == 2:
        await _broadcast(
            app,
            "## ⏳ Precios pendientes\n\n"
            "Los precios de mañana todavía no se han publicado, pero no te preocupes.\n\n"
            "Haré un **último intento** pronto y te aviso en cuanto aparezcan. 🤞",
        )

    _schedule_retry(app, attempt=next_attempt, minutes=delay)
    logger.info("Retry #%d scheduled in %d min", next_attempt, delay)


async def _broadcast(app, markdown: str):
    for chat_id, _ in await get_all_subscribers():
        try:
            await send_rich_message(chat_id, markdown)
        except Exception:
            logger.exception("Failed to broadcast to %s", chat_id)
        await asyncio.sleep(SEND_PAUSE_S)


def _schedule_retry(app, attempt: int, minutes: int):
    scheduler = _get_scheduler()
    if not scheduler:
        return
    run_date = datetime.now(MADRID_TZ) + timedelta(minutes=minutes)
    job_id = f"retry_notify_{attempt}"
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)
    scheduler.add_job(
        _notify_job,
        "date",
        run_date=run_date,
        args=[app, attempt],
        id=job_id,
    )
    logger.info("Retry #%d scheduled at %s", attempt, run_date.strftime("%H:%M"))


def _get_scheduler() -> AsyncIOScheduler | None:
    return _scheduler_instance


def setup_scheduler(app) -> AsyncIOScheduler:
    global _scheduler_instance

    hour = int(os.getenv("NOTIFY_HOUR", "20"))
    minute = int(os.getenv("NOTIFY_MINUTE", "30"))

    scheduler = AsyncIOScheduler(timezone=MADRID_TZ)
    scheduler.add_job(
        _notify_job,
        "cron",
        hour=hour,
        minute=minute,
        args=[app, 1],
        id="daily_notify",
    )

    _scheduler_instance = scheduler
    return scheduler
