"""Names for Apple Pay taps, which arrive without a shop name: guessed from the amount, then the time of day.

history is the user's own (note, amount) pairs, recurring payments left out.
"""

from collections import Counter
from datetime import time

from expense_bot.money import round2

PLACEHOLDER = "Apple Pay"
AMOUNT_MIN_COUNT = 3
AMOUNT_MIN_SHARE = 0.75
SMALL = 4.0   # below this it is never a meal: Brian's dinners are all £7+, lunches £5.50+
BIG = 25.0    # above this it is not a meal either: his largest lunch was £23.57
BUTTON_COUNT = 5


def guess_name(amount: float, at: time, history: list[tuple[str, float]]) -> str | None:
    """A name that owns this exact amount wins (£1.92 = Coffee); otherwise guessed from the size and the time."""
    same = Counter(note for note, a in history if note != PLACEHOLDER and round2(a) == round2(amount))
    if same:
        name, count = same.most_common(1)[0]
        if count >= AMOUNT_MIN_COUNT and count >= AMOUNT_MIN_SHARE * sum(same.values()):
            return name
    if amount < SMALL:
        return "Coffee" if time(5) <= at < time(17) else "Snacks"
    if amount > BIG:
        return None
    if time(5) <= at < time(11):
        return "Breakfast"
    if time(11) <= at < time(16):
        return "Lunch"
    if at >= time(17):
        return "Dinner"
    return None  # 16:00 to 17:00 and the small hours: no honest guess


def top_names(history: list[tuple[str, float]], exclude: str) -> list[str]:
    """The user's most used names, for one-tap renaming; most used first."""
    counts = Counter(note for note, _ in history if note not in (PLACEHOLDER, exclude))
    return [name for name, _ in counts.most_common(BUTTON_COUNT)]
