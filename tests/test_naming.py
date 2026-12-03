"""Naming Apple Pay taps: guess from the amount, then the time; one-tap rename to the user's usual names."""

import asyncio
import time as monotonic
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from expense_bot import db, handlers
from expense_bot.naming import guess_name, top_names

COFFEES = [("Coffee", 1.92)] * 3


def test_amount_used_three_times_wins_over_time():
    assert guess_name(1.92, time(12, 23), COFFEES) == "Coffee"


def test_amount_used_twice_is_not_enough():
    assert guess_name(7.0, time(12, 23), [("Dinner", 7.0)] * 2) == "Lunch"


def test_amount_shared_by_several_names_does_not_decide():
    # Brian's £10.00: Dinner 3 times, Lunch once, Nasal spray once. 3 of 5 is under 75%.
    history = [("Dinner", 10.0)] * 3 + [("Lunch", 10.0), ("Nasal spray", 10.0)]
    assert guess_name(10.0, time(12, 30), history) == "Lunch"
    assert guess_name(10.0, time(12, 30), history[:4]) == "Dinner"  # 3 of 4 is enough


@pytest.mark.parametrize("amount, at, expected", [
    (1.35, time(21, 34), "Snacks"), (3.99, time(12), "Coffee"), (2.5, time(4), "Snacks"), (4.0, time(12), "Lunch"),
    (25.0, time(19), "Dinner"), (25.01, time(19), None), (60.0, time(13), None),
])
def test_size_overrides_meal_time(amount, at, expected):
    assert guess_name(amount, at, []) == expected


def test_placeholder_never_counts_as_a_name():
    assert guess_name(5.0, time(16, 30), [("Apple Pay", 5.0)] * 5) is None


@pytest.mark.parametrize("at, expected", [
    (time(4, 59), None), (time(5), "Breakfast"), (time(10, 59), "Breakfast"), (time(11), "Lunch"),
    (time(15, 59), "Lunch"), (time(16, 30), None), (time(17), "Dinner"), (time(23, 59), "Dinner"),
])
def test_time_windows(at, expected):
    assert guess_name(7.33, at, []) == expected


def test_top_names_most_used_first_without_placeholder_or_current():
    history = ([("Lunch", 9.0)] * 4 + [("Coffee", 1.92)] * 3 + [("Bike", 1.0)] * 2 + [("Apple Pay", 3.0)] * 9
               + [("Gym", 30.0)])
    assert top_names(history, "Coffee") == ["Lunch", "Bike", "Gym"]


def test_top_names_caps_at_five():
    history = [(f"Name {i}", 1.0) for i in range(8)]
    assert len(top_names(history, "")) == 5


def test_name_history_skips_recurring_and_other_users():
    conn = db.connect(":memory:")
    today = date(2026, 12, 3)
    for uid in (1, 2):
        db.ensure_user(conn, uid, today)
    db.add_entry(conn, 1, 1.92, "Eating Out", "Coffee", today, today)
    db.add_entry(conn, 1, 12, "Other", "Gomo", today, today, recurring_id=None)
    rid = db.add_recurring(conn, 1, 15.36, "Other", "Netcup VM", "monthly", today)
    db.add_entry(conn, 1, 15.36, "Other", "Netcup VM", today, today, recurring_id=rid)
    db.add_entry(conn, 2, 3, "Eating Out", "Tea", today, today)
    assert sorted(db.name_history(conn, 1)) == [("Coffee", 1.92), ("Gomo", 12.0)]


# --- rename buttons ---

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
TODAY = date(2026, 12, 3)


@pytest.fixture
def conn(monkeypatch):
    monkeypatch.setattr(handlers, "utc_now", lambda: NOW)
    c = db.connect(":memory:")
    db.ensure_user(c, 1, TODAY)
    return c


def fake(conn, data=None, text=None, user_data=None):
    query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_text=AsyncMock(),
                            message=SimpleNamespace(reply_text=AsyncMock()))
    message = SimpleNamespace(text=text, reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=message, update_id=7,
                             callback_query=query)
    context = SimpleNamespace(bot_data={"conn": conn}, user_data={} if user_data is None else user_data)
    return update, context


def test_name_keyboard_layout():
    markup = handlers.name_keyboard(5, ["Coffee", "Dinner", "Snacks", "Groceries", "x" * 80])
    texts = [[b.text for b in row] for row in markup.inline_keyboard]
    # The name too long for Telegram's 64-byte callback data is left out.
    assert texts == [["Coffee", "Dinner", "Snacks"], ["Groceries", "Other..."], ["Undo", "Change category"]]
    assert markup.inline_keyboard[0][0].callback_data == "nm:5:Coffee"


def test_name_button_renames_and_category_follows(conn):
    entry_id = db.add_entry(conn, 1, 7.33, "Eating Out", "Lunch", TODAY, TODAY)
    update, context = fake(conn, data=f"nm:{entry_id}:Groceries")
    asyncio.run(handlers.on_name(update, context))
    entry = db.get_entry(conn, 1, entry_id)
    assert (entry.note, entry.category) == ("Groceries", "Groceries")
    edited = update.callback_query.edit_message_text.call_args
    assert edited.args[0] == "Apple Pay: Logged £7.33 · Groceries · Groceries · today"


def test_unknown_name_keeps_category(conn):
    entry_id = db.add_entry(conn, 1, 7.33, "Eating Out", "Lunch", TODAY, TODAY)
    update, context = fake(conn, data=f"nm:{entry_id}:Zzqx: the place")
    asyncio.run(handlers.on_name(update, context))
    entry = db.get_entry(conn, 1, entry_id)
    assert (entry.note, entry.category) == ("Zzqx: the place", "Eating Out")


def test_name_button_on_someone_elses_entry_is_stale(conn):
    db.ensure_user(conn, 2, TODAY)
    other = db.add_entry(conn, 2, 3, "Eating Out", "Tea", TODAY, TODAY)
    update, context = fake(conn, data=f"nm:{other}:Coffee")
    asyncio.run(handlers.on_name(update, context))
    assert db.get_entry(conn, 2, other).note == "Tea"
    assert update.callback_query.edit_message_text.call_args.args[0] == handlers.STALE


def test_other_button_then_typed_name(conn):
    entry_id = db.add_entry(conn, 1, 14, "Eating Out", "Dinner", TODAY, TODAY)
    update, context = fake(conn, data=f"nmo:{entry_id}")
    asyncio.run(handlers.on_name_other(update, context))
    assert "Send the name" in update.callback_query.message.reply_text.call_args.args[0]

    update, context = fake(conn, text="sushi with Tom 2", user_data=context.user_data)
    asyncio.run(handlers.on_text(update, context))
    entry = db.get_entry(conn, 1, entry_id)
    assert (entry.note, entry.amount, entry.category) == ("Sushi with Tom 2", 14.0, "Eating Out")
    assert update.message.reply_text.call_args.args[0] == "Updated £14.00 · Eating Out · Sushi with Tom 2 · today"
    assert len(db.all_entries(conn, 1)) == 1
    assert "editing_name" not in context.user_data


def test_expired_other_falls_back_to_a_new_entry(conn):
    entry_id = db.add_entry(conn, 1, 14, "Eating Out", "Dinner", TODAY, TODAY)
    stale = {"editing": entry_id, "editing_name": True,
             "editing_at": monotonic.monotonic() - handlers.EDIT_TIMEOUT_SECONDS - 1}
    update, context = fake(conn, text="4 coffee", user_data=stale)
    asyncio.run(handlers.on_text(update, context))
    assert db.get_entry(conn, 1, entry_id).note == "Dinner"
    assert len(db.all_entries(conn, 1)) == 2


def test_edit_button_after_other_is_a_normal_edit(conn):
    entry_id = db.add_entry(conn, 1, 14, "Eating Out", "Dinner", TODAY, TODAY)
    user_data = {"editing": entry_id, "editing_name": True, "editing_at": monotonic.monotonic()}
    update, context = fake(conn, data=f"edit:{entry_id}", user_data=user_data)
    asyncio.run(handlers.on_edit(update, context))
    update, context = fake(conn, text="16 lunch", user_data=context.user_data)
    asyncio.run(handlers.on_text(update, context))
    entry = db.get_entry(conn, 1, entry_id)
    assert (entry.amount, entry.note) == (16.0, "Lunch")
