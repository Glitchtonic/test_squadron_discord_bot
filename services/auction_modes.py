"""Bid settings for DKP auctions: the presets and the Custom option.

Every auction carries a :class:`BidSettings`. A preset is a named set of
settings; the person running an auction session picks one from a dropdown
(or builds a Custom one), and every item in the session uses it.

The settings are independent choices:

* ``sealed``: bids (or entries) are hidden until the auction closes.
* ``winner``: how the winner is picked.
    - ``high_bid``: members enter amounts; the highest bid wins.
    - ``first_claim``: the first member to press Claim wins at once.
    - ``high_balance``: members press Interested; the highest pool balance wins.
    - ``roll``: members press Need or Greed; Need beats Greed, then the
      highest roll, and ties go to the higher balance.
    - ``council``: members press Interested; an officer picks the winner.
* ``price``: what the winner pays.
    - ``own_bid`` / ``second_bid``: only with ``high_bid`` (second is Vickrey).
    - ``fixed``: the auction's set price (stored in ``min_bid``).
    - ``free``: nothing.
* ``eligibility``: who may take part (the pool, this op's attendees, members
  with N ops in the last 30 days, or members who joined in the last N days).
* ``anti_snipe``: late bids push the end time back (open ``high_bid`` only).

Everything here is pure, so winner picking is easy to test.
"""

from __future__ import annotations

import json
import random
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

WINNER_HIGH_BID = "high_bid"
WINNER_FIRST_CLAIM = "first_claim"
WINNER_HIGH_BALANCE = "high_balance"
WINNER_ROLL = "roll"
WINNER_COUNCIL = "council"
WINNERS = (
    WINNER_HIGH_BID,
    WINNER_FIRST_CLAIM,
    WINNER_HIGH_BALANCE,
    WINNER_ROLL,
    WINNER_COUNCIL,
)

PRICE_OWN = "own_bid"
PRICE_SECOND = "second_bid"
PRICE_FIXED = "fixed"
PRICE_FREE = "free"
PRICES = (PRICE_OWN, PRICE_SECOND, PRICE_FIXED, PRICE_FREE)

ELIGIBLE_POOL = "pool"
ELIGIBLE_OP = "op"
ELIGIBLE_RECENT = "recent"
ELIGIBLE_NEW = "new"
ELIGIBILITY = (ELIGIBLE_POOL, ELIGIBLE_OP, ELIGIBLE_RECENT, ELIGIBLE_NEW)

KIND_BID = "bid"
KIND_CLAIM = "claim"
KIND_NEED = "need"
KIND_GREED = "greed"
KIND_INTEREST = "interest"

RECENT_WINDOW_DAYS = 30
MAX_PRESET_NAME = 40
MAX_SAVED_PRESETS = 15

WINNER_LABELS = {
    WINNER_HIGH_BID: "Highest bid",
    WINNER_FIRST_CLAIM: "First to claim",
    WINNER_HIGH_BALANCE: "Highest balance",
    WINNER_ROLL: "Roll (Need before Greed, DKP breaks ties)",
    WINNER_COUNCIL: "Officers pick",
}
PRICE_LABELS = {
    PRICE_OWN: "Own bid",
    PRICE_SECOND: "Second-highest bid",
    PRICE_FIXED: "Set price",
    PRICE_FREE: "Free",
}


class SettingsError(ValueError):
    """A combination of settings that can't work."""


@dataclass(slots=True, frozen=True)
class BidSettings:
    """How one auction takes bids and picks its winner."""

    sealed: bool = False
    winner: str = WINNER_HIGH_BID
    price: str = PRICE_OWN
    eligibility: str = ELIGIBLE_POOL
    recent_ops: int = 2
    new_days: int = 60
    anti_snipe: bool = True

    # -- Derived ---------------------------------------------------------

    @property
    def takes_amounts(self) -> bool:
        """Members type a DKP amount (only the highest-bid winner)."""
        return self.winner == WINNER_HIGH_BID

    @property
    def uses_set_price(self) -> bool:
        return self.price == PRICE_FIXED

    @property
    def extends_on_late_bids(self) -> bool:
        return self.anti_snipe and self.takes_amounts and not self.sealed

    def validate(self) -> BidSettings:
        """Return self if the combination works.

        Raises:
            SettingsError: Unknown value or a price that can't go with the winner.
        """
        if self.winner not in WINNERS:
            raise SettingsError(f"Unknown winner rule '{self.winner}'.")
        if self.price not in PRICES:
            raise SettingsError(f"Unknown price rule '{self.price}'.")
        if self.eligibility not in ELIGIBILITY:
            raise SettingsError(f"Unknown bidder rule '{self.eligibility}'.")
        if self.takes_amounts and self.price not in (PRICE_OWN, PRICE_SECOND):
            raise SettingsError(
                "With highest bid wins, the winner pays their own bid or the "
                "second-highest bid."
            )
        if not self.takes_amounts and self.price in (PRICE_OWN, PRICE_SECOND):
            raise SettingsError(
                f"'{WINNER_LABELS[self.winner]}' has no bids to pay, so the "
                "price must be a set price or free."
            )
        if not 1 <= self.recent_ops <= 50:
            raise SettingsError("Recent ops must be between 1 and 50.")
        if not 1 <= self.new_days <= 365:
            raise SettingsError("New-member days must be between 1 and 365.")
        return self

    # -- Storage ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> BidSettings:
        """Build settings from stored data, ignoring unknown or mistyped keys.

        Falls back to the open-auction defaults if the result doesn't validate.
        """
        settings = cls()
        if not isinstance(data, dict):
            return settings
        values: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in data:
                continue
            current = getattr(settings, f.name)
            value = data[f.name]
            if isinstance(current, bool):
                if isinstance(value, bool):
                    values[f.name] = value
            elif isinstance(current, int):
                if isinstance(value, int) and not isinstance(value, bool):
                    values[f.name] = value
            elif isinstance(value, str):
                values[f.name] = value
        candidate = replace(settings, **values)
        try:
            return candidate.validate()
        except SettingsError:
            return settings

    @classmethod
    def from_json(cls, raw: str | None) -> BidSettings:
        try:
            data = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            data = None
        return cls.from_dict(data)

    # -- Text ------------------------------------------------------------

    def summary(self, set_price: int | None = None) -> str:
        """One line for embeds: 'Sealed bids · Highest bid · Pays second-highest'."""
        parts = ["Sealed" if self.sealed else "Open"]
        parts.append(WINNER_LABELS[self.winner])
        if self.price == PRICE_FIXED and set_price is not None:
            parts.append(f"Price {set_price:,} DKP")
        else:
            parts.append(f"Pays: {PRICE_LABELS[self.price].lower()}")
        parts.append(eligibility_label(self))
        return " · ".join(parts)


def eligibility_label(settings: BidSettings) -> str:
    if settings.eligibility == ELIGIBLE_OP:
        return "This op's attendees"
    if settings.eligibility == ELIGIBLE_RECENT:
        return f"{settings.recent_ops}+ ops in {RECENT_WINDOW_DAYS} days"
    if settings.eligibility == ELIGIBLE_NEW:
        return f"Joined in the last {settings.new_days} days"
    return "Anyone in the pool"


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Preset:
    key: str
    label: str
    describe: str
    settings: BidSettings


BUILTIN_PRESETS: tuple[Preset, ...] = (
    Preset(
        "open",
        "Open auction",
        "Everyone sees the bids; highest bid wins and pays it",
        BidSettings(),
    ),
    Preset(
        "silent",
        "Silent bids",
        "Bids hidden until close; highest bid wins and pays it",
        BidSettings(sealed=True, anti_snipe=False),
    ),
    Preset(
        "vickrey",
        "Second-price (Vickrey)",
        "Bids hidden; highest bid wins but pays the second-highest",
        BidSettings(sealed=True, price=PRICE_SECOND, anti_snipe=False),
    ),
    Preset(
        "fixed",
        "Fixed price",
        "Set price; the first member to claim it wins",
        BidSettings(winner=WINNER_FIRST_CLAIM, price=PRICE_FIXED),
    ),
    Preset(
        "priority",
        "Priority by balance",
        "Set price; of everyone interested, the highest balance wins",
        BidSettings(winner=WINNER_HIGH_BALANCE, price=PRICE_FIXED),
    ),
    Preset(
        "roll",
        "Need/Greed roll",
        "Need beats Greed, highest roll wins, DKP breaks ties",
        BidSettings(winner=WINNER_ROLL, price=PRICE_FIXED),
    ),
    Preset(
        "council",
        "Loot council",
        "Members say they're interested; officers pick the winner",
        BidSettings(winner=WINNER_COUNCIL, price=PRICE_FIXED),
    ),
)
BUILTIN_BY_KEY = {p.key: p for p in BUILTIN_PRESETS}
DEFAULT_PRESET = "open"


def clean_preset_name(name: str) -> str:
    """Tidy a custom preset name.

    Raises:
        SettingsError: Empty, too long, or the name of a built-in preset.
    """
    cleaned = " ".join(name.split())
    if not cleaned:
        raise SettingsError("The preset needs a name.")
    if len(cleaned) > MAX_PRESET_NAME:
        raise SettingsError(f"Preset names are at most {MAX_PRESET_NAME} characters.")
    lowered = cleaned.casefold()
    for preset in BUILTIN_PRESETS:
        if lowered in (preset.key, preset.label.casefold()):
            raise SettingsError(f"'{cleaned}' is a built-in preset name.")
    return cleaned


def preset_label(key: str, saved: dict[str, BidSettings] | None = None) -> str:
    """Display name for a preset key ('open' or 'custom:<name>')."""
    if key in BUILTIN_BY_KEY:
        return BUILTIN_BY_KEY[key].label
    if key.startswith("custom:"):
        return key.removeprefix("custom:")
    return key


def resolve_preset(key: str, saved: dict[str, BidSettings]) -> BidSettings:
    """Settings for a preset key: a built-in key or 'custom:<saved name>'.

    Raises:
        SettingsError: Unknown preset.
    """
    if key in BUILTIN_BY_KEY:
        return BUILTIN_BY_KEY[key].settings
    if key.startswith("custom:"):
        name = key.removeprefix("custom:")
        for saved_name, settings in saved.items():
            if saved_name.casefold() == name.casefold():
                return settings
    raise SettingsError(f"There's no auction preset called '{preset_label(key)}'.")


def matching_preset(settings: BidSettings, saved: dict[str, BidSettings]) -> str:
    """The key of the first preset with exactly these settings, or 'custom'."""
    for preset in BUILTIN_PRESETS:
        if preset.settings == settings:
            return preset.key
    for name, saved_settings in saved.items():
        if saved_settings == settings:
            return f"custom:{name}"
    return "custom"


# ---------------------------------------------------------------------------
# Entries, holds and winners
# ---------------------------------------------------------------------------


def entry_kinds(settings: BidSettings) -> tuple[str, ...]:
    """The entry kinds members may place on an auction with these settings."""
    if settings.winner == WINNER_HIGH_BID:
        return (KIND_BID,)
    if settings.winner == WINNER_FIRST_CLAIM:
        return (KIND_CLAIM,)
    if settings.winner == WINNER_ROLL:
        return (KIND_NEED, KIND_GREED)
    return (KIND_INTEREST,)


def set_price(settings: BidSettings, min_bid: int) -> int:
    """What a set-price or free auction charges."""
    if settings.price == PRICE_FREE:
        return 0
    return min_bid


@dataclass(slots=True, frozen=True)
class Entry:
    """One member's best entry on an auction."""

    user_id: int
    kind: str
    amount: int
    order: int  # lower = earlier
    note: str = ""


def hold_for(
    settings: BidSettings,
    *,
    min_bid: int,
    my_entry: Entry | None,
    leader_id: int | None,
    user_id: int,
) -> int:
    """How much of a member's balance an open auction holds for them.

    Open highest-bid auctions hold only the bid they're leading. Sealed bids
    hold the member's bid, since nobody knows who leads. Every other mode
    holds the set price while the member is entered.
    """
    if my_entry is None:
        return 0
    if settings.takes_amounts:
        if settings.sealed:
            return my_entry.amount
        return my_entry.amount if leader_id == user_id else 0
    return set_price(settings, min_bid)


@dataclass(slots=True, frozen=True)
class Pick:
    """The winner a mode chose, and what they pay."""

    winner_id: int | None
    price: int | None
    skipped: tuple[int, ...] = ()
    rolls: dict[int, int] | None = None


def rank_entries(
    settings: BidSettings,
    entries: list[Entry],
    balances: dict[int, int],
    rolls: dict[int, int] | None = None,
) -> list[Entry]:
    """Order entries best first for the auction's winner rule."""
    if settings.winner == WINNER_HIGH_BID:
        return sorted(entries, key=lambda e: (-e.amount, e.order))
    if settings.winner == WINNER_HIGH_BALANCE:
        return sorted(entries, key=lambda e: (-balances.get(e.user_id, 0), e.order))
    if settings.winner == WINNER_ROLL:
        rolled = rolls or {}
        return sorted(
            entries,
            key=lambda e: (
                0 if e.kind == KIND_NEED else 1,
                -rolled.get(e.user_id, 0),
                -balances.get(e.user_id, 0),
                e.order,
            ),
        )
    return sorted(entries, key=lambda e: e.order)


def roll_dice(user_ids: list[int], rng: random.Random | None = None) -> dict[int, int]:
    """A 1-100 roll for each member."""
    roller = rng or random.SystemRandom()
    return {uid: roller.randint(1, 100) for uid in sorted(user_ids)}


def pick_winner(
    settings: BidSettings,
    entries: list[Entry],
    balances: dict[int, int],
    *,
    min_bid: int,
    rolls: dict[int, int] | None = None,
) -> Pick:
    """Choose the winner and price at close (not for officers-pick auctions).

    Members who can no longer pay are skipped, and the next in line wins.
    With second-price, the winner pays the next valid bid below theirs
    (or the minimum bid if nobody else bid).
    """
    if settings.winner == WINNER_COUNCIL:
        return Pick(None, None, rolls=rolls)
    ranked = rank_entries(settings, entries, balances, rolls)
    skipped: list[int] = []
    for index, entry in enumerate(ranked):
        if settings.takes_amounts:
            if settings.price == PRICE_SECOND:
                below = [e.amount for e in ranked[index + 1 :]]
                price = max(below[0] if below else min_bid, min_bid)
                price = min(price, entry.amount)
            else:
                price = entry.amount
        else:
            price = set_price(settings, min_bid)
        if balances.get(entry.user_id, 0) < price:
            skipped.append(entry.user_id)
            continue
        return Pick(entry.user_id, price, tuple(skipped), rolls)
    return Pick(None, None, tuple(skipped), rolls)
