"""Apple Pay endpoint: owner only, token-gated, logs amount + merchant and messages the owner."""

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from expense_bot import db, handlers, wallet
from expense_bot.ratelimit import RateLimiter

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
TODAY = date(2026, 12, 1)
OWNER = 99
TOKEN = "t0ken-for-tests"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(wallet, "utc_now", lambda: NOW)


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.ensure_user(c, OWNER, TODAY)
    db.ensure_user(c, 1, TODAY)
    db.set_wallet_token(c, OWNER, TOKEN)
    return c


def post(conn, body, token=TOKEN, bot=None, limiter=None, raw=None):
    """Sends one request; returns (status, bot mock)."""
    bot = bot or SimpleNamespace(send_message=AsyncMock())

    async def go():
        client = TestClient(TestServer(wallet.make_app(conn, bot, OWNER, limiter)))
        await client.start_server()
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            if raw is not None:
                resp = await client.post(wallet.PATH, data=raw, headers=headers)
            else:
                resp = await client.post(wallet.PATH, json=body, headers=headers)
            return resp.status
        finally:
            await client.close()

    return asyncio.run(go()), bot


@pytest.mark.parametrize("raw, expected", [
    ("£4.20", (4.2, False)),
    ("4.20", (4.2, False)),
    (4.2, (4.2, False)),
    (12, (12.0, False)),
    ("£1,234.50", (1234.5, False)),
    ("GBP 4.20", (4.2, False)),
    (" £4.20 ", (4.2, False)),
    ("€12.00", (12.0, True)),
    ("12.00 EUR", (12.0, True)),
    ("$3", (3.0, True)),
])
def test_read_amount(raw, expected):
    assert wallet.read_amount(raw, "GBP") == expected


@pytest.mark.parametrize("raw", ["-£4.20", "£-4.20", "4,20", "0", "£0.00", "abc", "", None, True, [4.2], "4.2.1",
                                 "4.205"])
def test_read_amount_rejects(raw):
    assert wallet.read_amount(raw, "GBP") is None


def test_read_merchant():
    assert wallet.read_merchant("  pret   a manger ") == "Pret a manger"
    assert wallet.read_merchant("") == "Apple Pay"
    assert wallet.read_merchant(None) == "Apple Pay"
    assert len(wallet.read_merchant("x" * 500)) == 200


def test_logs_payment_and_tells_owner(conn):
    status, bot = post(conn, {"amount": "£4.20", "merchant": "Pret A Manger"})
    assert status == 200
    [entry] = db.all_entries(conn, OWNER)
    assert (entry.amount, entry.category, entry.note, entry.date) == (4.2, "Eating Out", "Pret A Manger", TODAY)
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == OWNER
    assert kwargs["text"] == "Apple Pay: Logged £4.20 · Eating Out · Pret A Manger · today"
    assert [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row] == ["Other...", "Undo",
                                                                                        "Change category"]


def buttons(bot):
    return [b.text for row in bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard for b in row]


def test_blank_merchant_is_named_by_time_with_usual_names_offered(conn):
    for note in ("Coffee", "Coffee", "Dinner", "Lunch"):
        db.add_entry(conn, OWNER, 3.5, "Eating Out", note, TODAY, TODAY)
    status, bot = post(conn, {"amount": "£7.33", "merchant": ""})  # 12:00 in London
    assert status == 200
    entry = db.all_entries(conn, OWNER)[-1]
    assert (entry.note, entry.category) == ("Lunch", "Eating Out")
    assert bot.send_message.call_args.kwargs["text"] == "Apple Pay: Logged £7.33 · Eating Out · Lunch · today"
    assert buttons(bot) == ["Coffee", "Dinner", "Other...", "Undo", "Change category"]


def test_blank_merchant_named_by_a_repeated_amount(conn):
    for _ in range(3):
        db.add_entry(conn, OWNER, 1.92, "Eating Out", "Coffee", TODAY, TODAY)
    post(conn, {"amount": "£1.92", "merchant": ""})
    assert db.all_entries(conn, OWNER)[-1].note == "Coffee"


def test_blank_merchant_without_a_guess_asks(conn, monkeypatch):
    monkeypatch.setattr(wallet, "utc_now", lambda: datetime(2026, 12, 1, 16, 30, tzinfo=timezone.utc))
    db.add_entry(conn, OWNER, 2, "Transport", "Bike", TODAY, TODAY)
    status, bot = post(conn, {"amount": "£7.33", "merchant": ""})
    assert db.all_entries(conn, OWNER)[-1].note == "Apple Pay"
    assert bot.send_message.call_args.kwargs["text"].endswith("\nWhat was it?")
    assert buttons(bot) == ["Bike", "Other...", "Undo", "Change category"]


def test_unknown_merchant_asks_for_category(conn):
    status, bot = post(conn, {"amount": "9.99", "merchant": "Zzqx Ltd"})
    assert status == 200
    assert db.all_entries(conn, OWNER)[0].category == "Other"
    assert bot.send_message.call_args.kwargs["text"].endswith("Pick a category:")


def test_learned_word_sets_category(conn):
    db.learn_word(conn, OWNER, "zzqx", "Gifts")
    post(conn, {"amount": "9.99", "merchant": "Zzqx Ltd"})
    assert db.all_entries(conn, OWNER)[0].category == "Gifts"


def test_foreign_currency_is_logged_and_flagged(conn):
    status, bot = post(conn, {"amount": "€12.00", "merchant": "Cafe"})
    assert status == 200
    assert db.all_entries(conn, OWNER)[0].amount == 12.0
    kwargs = bot.send_message.call_args.kwargs
    assert "another currency (€12.00)" in kwargs["text"]
    assert [b.text for row in kwargs["reply_markup"].inline_keyboard for b in row] == ["Edit", "Delete"]


@pytest.mark.parametrize("token", [None, "wrong", ""])
def test_bad_token_is_refused_and_nothing_stored(conn, token):
    status, bot = post(conn, {"amount": "4.20", "merchant": "Pret"}, token=token)
    assert status == 401
    assert db.all_entries(conn, OWNER) == []
    bot.send_message.assert_not_awaited()


def test_non_owner_token_is_refused(conn):
    db.set_wallet_token(conn, 1, "friend-token")
    status, _ = post(conn, {"amount": "4.20", "merchant": "Pret"}, token="friend-token")
    assert status == 401
    assert db.all_entries(conn, 1) == []


def test_relinking_revokes_old_token(conn):
    db.set_wallet_token(conn, OWNER, "new-token")
    assert post(conn, {"amount": "4.20", "merchant": "Pret"})[0] == 401
    assert post(conn, {"amount": "4.20", "merchant": "Pret"}, token="new-token")[0] == 200


@pytest.mark.parametrize("body", [{"amount": "-£4.20", "merchant": "Refund"}, {"merchant": "Pret"}])
def test_unreadable_amount_is_not_stored_and_owner_told(conn, body):
    status, bot = post(conn, body)
    assert status == 400
    assert db.all_entries(conn, OWNER) == []
    assert "couldn't be read" in bot.send_message.call_args.kwargs["text"]


def test_bad_json_is_unreadable(conn):
    status, _ = post(conn, None, raw="not json")
    assert status == 400
    assert db.all_entries(conn, OWNER) == []


def test_oversized_body_is_refused(conn):
    status, _ = post(conn, None, raw="x" * (wallet.MAX_BODY_BYTES + 1))
    assert status == 413
    assert db.all_entries(conn, OWNER) == []


def test_rate_limited(conn):
    limiter = RateLimiter(limit=1)
    assert post(conn, {"amount": "1", "merchant": "a"}, limiter=limiter)[0] == 200
    assert post(conn, {"amount": "1", "merchant": "a"}, limiter=limiter)[0] == 429
    assert len(db.all_entries(conn, OWNER)) == 1


@pytest.mark.parametrize("token, raw, status", [
    (TOKEN, None, 200), ("wrong", None, 401), (TOKEN, "x" * (wallet.MAX_BODY_BYTES + 1), 413),
], ids=["saved", "bad-token", "oversized"])
def test_every_request_is_logged_without_token_or_body(conn, caplog, token, raw, status):
    caplog.set_level("INFO", logger=wallet.__name__)
    assert post(conn, {"amount": "4.20", "merchant": "Pret"}, token=token, raw=raw)[0] == status
    lines = [r.getMessage() for r in caplog.records if "Apple Pay request" in r.getMessage()]
    assert len(lines) == 1 and f"-> {status}" in lines[0]
    assert token not in caplog.text and "Pret" not in caplog.text and "4.20" not in caplog.text


def test_failed_message_still_saves(conn):
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError("telegram down")))
    status, _ = post(conn, {"amount": "4.20", "merchant": "Pret"}, bot=bot)
    assert status == 200
    assert len(db.all_entries(conn, OWNER)) == 1


def test_deleting_account_removes_token(conn):
    db.delete_user(conn, OWNER)
    assert db.wallet_token_user(conn, TOKEN) is None


def test_token_is_stored_hashed(conn):
    assert db.wallet_token_user(conn, TOKEN) == OWNER
    stored = conn.execute("SELECT token_hash FROM wallet_tokens WHERE user_id = ?", (OWNER,)).fetchone()[0]
    assert TOKEN not in stored


def test_migrates_v2_database(tmp_path):
    path = tmp_path / "v2.db"
    c = db.connect(path)
    c.execute("DROP TABLE wallet_tokens")
    c.execute("PRAGMA user_version = 2")
    c.close()
    c = db.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 3
    db.ensure_user(c, OWNER, TODAY)
    db.set_wallet_token(c, OWNER, TOKEN)
    assert db.wallet_token_user(c, TOKEN) == OWNER


# --- /link ---

def link(conn, user_id, wallet_url="https://example.test/wallet"):
    message = SimpleNamespace(text="/link", reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=user_id), message=message)
    config = SimpleNamespace(owner_id=OWNER, wallet_url=wallet_url)
    context = SimpleNamespace(bot_data={"conn": conn, "config": config}, user_data={})
    asyncio.run(handlers.cmd_link(update, context))
    return message.reply_text


def test_link_answers_only_the_owner(conn):
    link(conn, 1).assert_not_awaited()
    assert db.wallet_token_user(conn, TOKEN) == OWNER  # untouched


def test_link_is_silent_when_endpoint_is_off(conn):
    link(conn, OWNER, wallet_url=None).assert_not_awaited()
    assert db.wallet_token_user(conn, TOKEN) == OWNER


def test_link_issues_a_working_token_and_revokes_the_old(conn):
    reply = link(conn, OWNER)
    text = reply.call_args.args[0]
    assert "https://example.test/wallet" in text
    new_token = text.split("<code>Bearer ")[1].split("</code>")[0]
    assert db.wallet_token_user(conn, new_token) == OWNER
    assert db.wallet_token_user(conn, TOKEN) is None
