"""Apple Pay logging for the owner only: an iPhone Shortcuts "Transaction" automation POSTs each tap here.

Listens on 127.0.0.1; Tailscale Funnel carries HTTPS to it. A request needs the bearer token /link issued.
The body is {"amount": "£4.20", "merchant": "Pret A Manger"}; nothing else is read or stored.
"""

import logging
import re
import sqlite3
import time
from dataclasses import dataclass

from aiohttp import web

from expense_bot import db
from expense_bot.categories import resolve
from expense_bot.clock import local_now, utc_now
from expense_bot.formatting import format_wallet_logged, format_wallet_unreadable
from expense_bot.handlers import category_keyboard, entry_keyboard, name_keyboard
from expense_bot.money import symbol
from expense_bot.naming import PLACEHOLDER, guess_name, top_names
from expense_bot.parser import MAX_NOTE_LENGTH, parse_amount, tidy_note
from expense_bot.ratelimit import RateLimiter

log = logging.getLogger(__name__)

PATH = "/wallet"
MAX_BODY_BYTES = 4096
# An optional currency symbol or code before or after the number: "£4.20", "4.20", "EUR 12.00", "12.00 EUR".
_AMOUNT_RE = re.compile(r"^(?P<pre>[A-Z]{3}|[^\d\s.,-]{1,3})?\s*(?P<num>[\d.,]+)\s*(?P<post>[A-Z]{3})?$")


def read_amount(raw: object, currency: str) -> tuple[float, bool] | None:
    """The amount and whether it was in another currency; None unless it is one positive amount."""
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
        return None
    match = _AMOUNT_RE.match(str(raw).strip().upper())
    amount = parse_amount(match["num"]) if match else None
    if not isinstance(amount, float):
        return None
    marker = match["pre"] or match["post"]
    return amount, marker not in (None, currency, symbol(currency))


def read_merchant(raw: object) -> str:
    words = raw.split() if isinstance(raw, str) else []
    return tidy_note(words)[:MAX_NOTE_LENGTH] if words else PLACEHOLDER


@dataclass
class _State:
    conn: sqlite3.Connection
    bot: object
    owner_id: int
    limiter: RateLimiter


_STATE = web.AppKey("state", _State)


async def receive(request: web.Request) -> web.Response:
    state = request.app[_STATE]
    # One shared limit: the owner never taps faster than this, and it caps any abuse of a leaked token.
    if state.limiter.check(0, time.monotonic()) != "ok":
        return web.json_response({"ok": False}, status=429)
    auth = request.headers.get("Authorization", "")
    user_id = db.wallet_token_user(state.conn, auth[7:].strip()) if auth.startswith("Bearer ") else None
    if user_id is None or user_id != state.owner_id:
        return web.json_response({"ok": False}, status=401)
    user = db.get_user(state.conn, user_id)
    try:
        body = await request.json()
    except ValueError:
        body = None
    body = body if isinstance(body, dict) else {}

    read = read_amount(body.get("amount"), user.currency)
    if read is None:
        await _send(state, format_wallet_unreadable(body.get("amount")), None)
        return web.json_response({"ok": False}, status=400)
    amount, foreign = read
    now = local_now(user.timezone, utc_now())
    today = now.date()
    history = db.name_history(state.conn, user_id)
    note = read_merchant(body.get("merchant"))
    if note == PLACEHOLDER:
        note = guess_name(amount, now.time(), history) or PLACEHOLDER
    category = resolve(note, db.learned_words(state.conn, user_id))
    entry_id = db.add_entry(state.conn, user_id, amount, category or "Other", note, today, today)
    entry = db.get_entry(state.conn, user_id, entry_id)

    text = format_wallet_logged(entry, user.currency, today, str(body["amount"]) if foreign else None)
    if foreign:
        markup = entry_keyboard(entry_id)
    elif note == PLACEHOLDER:
        text += "\nWhat was it?"
        markup = name_keyboard(entry_id, top_names(history, note))
    elif category is None:
        text += "\nPick a category:"
        markup = category_keyboard(entry_id)
    else:
        markup = name_keyboard(entry_id, top_names(history, note))
    await _send(state, text, markup)
    return web.json_response({"ok": True})


async def _send(state: _State, text: str, markup) -> None:
    # The entry is already saved: a failed message must not turn into an error the shortcut retries.
    try:
        await state.bot.send_message(chat_id=state.owner_id, text=text, reply_markup=markup)
    except Exception:
        log.warning("could not send the Apple Pay message", exc_info=True)


@web.middleware
async def _log_request(request: web.Request, handler):
    # One line per request so a tap that never saved can be traced; never the token or the body.
    start = time.monotonic()
    status = 500
    try:
        response = await handler(request)
        status = response.status
        return response
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        log.info("Apple Pay request %s %s -> %s in %.0f ms", request.method, request.path, status,
                 (time.monotonic() - start) * 1000)


def make_app(conn: sqlite3.Connection, bot, owner_id: int, limiter: RateLimiter | None = None) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY_BYTES, middlewares=[_log_request])
    app[_STATE] = _State(conn, bot, owner_id, limiter or RateLimiter(limit=20, window=60.0))
    app.router.add_post(PATH, receive)
    return app


async def start(conn: sqlite3.Connection, bot, owner_id: int, port: int) -> web.AppRunner:
    runner = web.AppRunner(make_app(conn, bot, owner_id), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    log.info("Apple Pay endpoint listening on 127.0.0.1:%s%s", port, PATH)
    return runner
