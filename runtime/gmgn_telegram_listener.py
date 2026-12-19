import asyncio
import logging
import os
import re
import time
from datetime import timezone

import aiohttp
from telethon import TelegramClient, events
from telethon.sessions import StringSession

logging.basicConfig(
    level=os.getenv("GMGN_TG_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s - GMGN Telegram listener - %(levelname)s - %(message)s",
)
log = logging.getLogger("gmgn_telegram_listener")

API_ID = int(os.getenv("GMGN_TG_API_ID", "0") or 0)
API_HASH = os.getenv("GMGN_TG_API_HASH", "").strip()
SESSION = os.getenv("GMGN_TG_SESSION", "").strip()
CHANNELS = [x.strip() for x in os.getenv("GMGN_TG_CHANNELS", "@gmgnsignals").split(",") if x.strip()]
API_URL = os.getenv(
    "GMGN_TG_API_URL",
    "https://zombcash-bot.fadehost.app/api/sniper/gmgn-event",
).strip()
API_STATUS_URL = os.getenv(
    "GMGN_TG_STATUS_URL",
    API_URL.rsplit("/api/sniper/gmgn-event", 1)[0].rstrip("/") + "/api/sniper/gmgn-status",
).strip()
API_TOKEN = os.getenv("NEWS_PUBLISH_TOKEN", "").strip()
CA_RE = re.compile(r"(?<![1-9A-HJ-NP-Za-km-z])[1-9A-HJ-NP-Za-km-z]{32,44}(?![1-9A-HJ-NP-Za-km-z])")
SIGNAL_TERMS = (
    "smart money", "kol fomo", "kol buy", "heavy bought", "large buy",
    "fdv surge", "pump alert", "pump completed", "dexscreener",
    "dev burnt", "dev burn", "cto", "all time high", "ath",
    "price up", "volume surge", "txs/vol", "trade burst", "buy alert",
)

def _scaled_metric(pattern, raw, *, integer=False):
    match = re.search(pattern, raw, re.IGNORECASE)
    if not match:
        return None
    value = float(match.group(1).replace(",", ""))
    suffix = (match.group(2) or "").upper() if match.lastindex and match.lastindex >= 2 else ""
    value *= {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(suffix, 1)
    return int(value) if integer else value

def parse_signal(message, chat):
    raw = str(message.message or "").strip()
    if not raw:
        return None
    signal_body = re.split(r"\n\s*(?:🔥\s*)?NEW:", raw, maxsplit=1, flags=re.IGNORECASE)[0]
    lowered = signal_body.lower()
    if not any(term in lowered for term in SIGNAL_TERMS):
        return None

    mint_match = CA_RE.search(signal_body)
    if not mint_match:
        return None

    categories = (
        ("smart_money_fomo", ("smart money fomo", "smart money")),
        ("kol_fomo", ("kol fomo",)),
        ("kol_buy", ("kol buy", "kol inflow")),
        ("heavy_bought", ("heavy bought", "large buy", "large buys")),
        ("fdv_surge", ("fdv surge",)),
        ("dev_burn", ("dev burnt", "dev burn")),
        ("pump_completed", ("pump completed",)),
        ("pump_alert", ("pump alert",)),
        ("cto", ("cto",)),
        ("dex_social_update", ("update dexscreener", "dexscreener: ad", "spent $")),
        ("ath", ("all time high", "ath")),
        ("price_spike", ("price up", "price surge")),
        ("volume_burst", ("volume surge", "volume burst", "txs/vol")),
        ("trade_burst", ("trade burst", "transactions burst")),
        ("buy_alert", ("buy alert", "heavy buy")),
    )
    event_types = [name for name, terms in categories if any(term in lowered for term in terms)]
    if not event_types:
        event_types = ["gmgn_other"]

    metrics = {
        "price_change_5m_pct": _scaled_metric(r"5m[^\n]*?([+-]?\d+(?:\.\d+)?)\s*%", signal_body),
        "volume_5m_usd": _scaled_metric(r"5m\s*TXs/Vol\s*:?\s*[\d,]+\s*/\s*\$?([\d,.]+)\s*([KMB]?)", signal_body),
        "market_cap_usd": _scaled_metric(r"(?:MCP|MC|Market Cap)\s*:?\s*\$?([\d,.]+)\s*([KMB]?)", signal_body),
        "holders": _scaled_metric(r"(?:Holder|Holders)\s*:?\s*([\d,]+)", signal_body, integer=True),
        "top10_pct": _scaled_metric(r"TOP\s*10\s*:?\s*([\d.]+)\s*%", signal_body),
        "telegram_views": int(message.views) if getattr(message, "views", None) is not None else None,
        "telegram_forwards": int(message.forwards) if getattr(message, "forwards", None) is not None else None,
    }
    source_name = (
        getattr(chat, "title", None)
        or getattr(chat, "username", None)
        or str(getattr(chat, "id", "GMGN Telegram"))
    )
    source_username = getattr(chat, "username", None)
    return {
        "schema_version": 1,
        "event_source": "gmgn_telegram_mtproto",
        "event_types": event_types,
        "mint": mint_match.group(0),
        "source_name": str(source_name)[:180],
        "source_message_at": message.date.astimezone(timezone.utc).isoformat() if message.date else None,
        "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "telegram_chat_id": int(message.chat_id),
        "telegram_message_id": int(message.id),
        "forwarded_from_user": ("@" + source_username) if source_username else None,
        "metrics": metrics,
        "raw_text": raw[:12000],
    }

async def _monitoring_enabled(http):
    """Fail closed unless the API confirms at least one enabled Auto Sniper user."""
    try:
        headers = {"Authorization": "Bearer " + API_TOKEN}
        async with http.get(API_STATUS_URL, headers=headers) as response:
            if response.status != 200:
                return None
            payload = await response.json(content_type=None)
            if not isinstance(payload, dict) or payload.get("available") is not True:
                return None
            return payload.get("enabled") if isinstance(payload.get("enabled"), bool) else None
    except Exception as exc:
        log.warning("Auto Sniper status check unavailable (%s)", type(exc).__name__)
        return None


async def main():
    missing = []
    if not API_ID: missing.append("GMGN_TG_API_ID")
    if not API_HASH: missing.append("GMGN_TG_API_HASH")
    if not SESSION: missing.append("GMGN_TG_SESSION")
    if not API_TOKEN: missing.append("NEWS_PUBLISH_TOKEN")
    if not CHANNELS: missing.append("GMGN_TG_CHANNELS")
    if missing:
        log.warning("Listener disabled; missing environment variable names: %s", ", ".join(missing))
        return

    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH)
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as http:
        handler = None
        pause_guard = None
        while True:
            try:
                enabled = await _monitoring_enabled(http)
                if enabled is not True:
                    reason = "paused" if enabled is False else "status unavailable"
                    log.info("Auto Sniper %s; GMGN Telegram collection remains disconnected", reason)
                    await asyncio.sleep(20)
                    continue

                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("Telegram session is not authorized; regenerate it locally")
                entities = []
                for channel in CHANNELS:
                    entities.append(await client.get_entity(channel))
                log.info("Authorized; listening to %d explicitly configured GMGN channel(s)", len(entities))

                @client.on(events.NewMessage(chats=entities))
                async def on_new_message(event):
                    try:
                        # Re-check immediately before forwarding to avoid storing
                        # events that arrive just as the user presses PAUSE.
                        if await _monitoring_enabled(http) is not True:
                            return
                        chat = await event.get_chat()
                        item = parse_signal(event.message, chat)
                        if not item:
                            return
                        headers = {
                            "Authorization": "Bearer " + API_TOKEN,
                            "Content-Type": "application/json",
                            "User-Agent": "ZombieCash-GMGN-MTProto-Shadow/1.0",
                        }
                        async with http.post(API_URL, json=item, headers=headers) as response:
                            if response.status not in (200, 201, 202):
                                log.warning("Event API rejected message chat=%s message=%s status=%s",
                                            item["telegram_chat_id"], item["telegram_message_id"], response.status)
                                return
                            log.info("Stored GMGN event types=%s mint=%s source=%s",
                                     ",".join(item["event_types"]), item["mint"], item["source_name"])
                    except Exception as exc:
                        log.warning("Signal handling failed (%s)", type(exc).__name__)

                async def pause_guard_worker():
                    while client.is_connected():
                        await asyncio.sleep(15)
                        if await _monitoring_enabled(http) is not True:
                            log.info("Auto Sniper paused or status unavailable; disconnecting GMGN Telegram feed")
                            await client.disconnect()
                            return

                handler = on_new_message
                pause_guard = asyncio.create_task(pause_guard_worker(), name="gmgn-pause-guard")
                await client.run_until_disconnected()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.error("Telegram listener disconnected (%s); retrying in 20 seconds", type(exc).__name__)
                await asyncio.sleep(20)
            finally:
                if pause_guard is not None:
                    pause_guard.cancel()
                    await asyncio.gather(pause_guard, return_exceptions=True)
                    pause_guard = None
                if handler is not None:
                    client.remove_event_handler(handler)
                    handler = None
                if client.is_connected():
                    await client.disconnect()

if __name__ == "__main__":
    asyncio.run(main())
