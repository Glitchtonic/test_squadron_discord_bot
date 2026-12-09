"""Tests for the pure bid-mode logic: settings, presets, holds and winners."""

from __future__ import annotations

import random

import pytest

from services import auction_modes as modes
from services.auction_modes import BidSettings, Entry


def _e(user: int, amount: int = 0, order: int = 0, kind: str = "bid") -> Entry:
    return Entry(user_id=user, kind=kind, amount=amount, order=order or user)


def test_every_builtin_preset_is_valid_and_unique() -> None:
    seen = set()
    for preset in modes.BUILTIN_PRESETS:
        preset.settings.validate()
        assert preset.settings not in seen
        seen.add(preset.settings)
    assert modes.DEFAULT_PRESET in modes.BUILTIN_BY_KEY


@pytest.mark.parametrize(
    "settings",
    [
        BidSettings(winner="high_bid", price="fixed"),
        BidSettings(winner="roll", price="own_bid"),
        BidSettings(winner="nonsense"),
        BidSettings(eligibility="everyone"),
        BidSettings(recent_ops=0),
    ],
)
def test_bad_combinations_are_rejected(settings: BidSettings) -> None:
    with pytest.raises(modes.SettingsError):
        settings.validate()


def test_round_trip_and_bad_json_falls_back() -> None:
    settings = BidSettings(
        sealed=True, winner="roll", price="free", eligibility="new", new_days=30
    )
    assert BidSettings.from_json(settings.to_json()) == settings
    assert BidSettings.from_json("not json") == BidSettings()
    assert BidSettings.from_json('{"winner": "roll", "price": "own_bid"}') == (
        BidSettings()
    )
    assert BidSettings.from_json('{"sealed": "yes", "extra": 1}') == BidSettings()


def test_resolve_and_match_presets() -> None:
    saved = {"Ironclad night": BidSettings(sealed=True, eligibility="op")}
    assert modes.resolve_preset("vickrey", saved).price == modes.PRICE_SECOND
    assert modes.resolve_preset("custom:ironclad NIGHT", saved).eligibility == "op"
    with pytest.raises(modes.SettingsError):
        modes.resolve_preset("custom:missing", saved)
    assert modes.matching_preset(BidSettings(), saved) == "open"
    assert modes.matching_preset(saved["Ironclad night"], saved) == (
        "custom:Ironclad night"
    )
    assert modes.matching_preset(
        BidSettings(winner="council", price="free"), saved
    ) == ("custom")


def test_preset_names_cannot_shadow_builtins() -> None:
    assert modes.clean_preset_name("  Loot   night ") == "Loot night"
    for bad in ("", "open", "Silent bids", "x" * 41):
        with pytest.raises(modes.SettingsError):
            modes.clean_preset_name(bad)


def test_holds_per_mode() -> None:
    mine = _e(1, 40)
    open_bid = BidSettings()
    assert (
        modes.hold_for(open_bid, min_bid=10, my_entry=mine, leader_id=1, user_id=1)
        == 40
    )
    assert (
        modes.hold_for(open_bid, min_bid=10, my_entry=mine, leader_id=2, user_id=1) == 0
    )
    sealed = BidSettings(sealed=True)
    assert (
        modes.hold_for(sealed, min_bid=10, my_entry=mine, leader_id=2, user_id=1) == 40
    )
    fixed = BidSettings(winner="high_balance", price="fixed")
    assert (
        modes.hold_for(fixed, min_bid=25, my_entry=mine, leader_id=None, user_id=1)
        == 25
    )
    free = BidSettings(winner="roll", price="free")
    assert (
        modes.hold_for(free, min_bid=25, my_entry=mine, leader_id=None, user_id=1) == 0
    )
    assert (
        modes.hold_for(fixed, min_bid=25, my_entry=None, leader_id=None, user_id=1) == 0
    )


def test_highest_bid_pays_own_bid_and_skips_broke_winner() -> None:
    entries = [_e(1, 50, 1), _e(2, 70, 2), _e(3, 60, 3)]
    pick = modes.pick_winner(
        BidSettings(), entries, {1: 100, 2: 10, 3: 100}, min_bid=10
    )
    assert (pick.winner_id, pick.price, pick.skipped) == (3, 60, (2,))


def test_vickrey_pays_second_highest_or_minimum() -> None:
    vickrey = modes.BUILTIN_BY_KEY["vickrey"].settings
    entries = [_e(1, 50, 1), _e(2, 90, 2), _e(3, 60, 3)]
    pick = modes.pick_winner(vickrey, entries, {1: 99, 2: 99, 3: 99}, min_bid=10)
    assert (pick.winner_id, pick.price) == (2, 60)
    alone = modes.pick_winner(vickrey, [_e(4, 80)], {4: 99}, min_bid=15)
    assert (alone.winner_id, alone.price) == (4, 15)


def test_ties_go_to_the_earlier_bid() -> None:
    pick = modes.pick_winner(
        BidSettings(), [_e(1, 50, 5), _e(2, 50, 3)], {1: 99, 2: 99}, min_bid=1
    )
    assert pick.winner_id == 2


def test_priority_by_balance() -> None:
    settings = modes.BUILTIN_BY_KEY["priority"].settings
    entries = [_e(1, 30, 1, "interest"), _e(2, 30, 2, "interest")]
    pick = modes.pick_winner(settings, entries, {1: 80, 2: 200}, min_bid=30)
    assert (pick.winner_id, pick.price) == (2, 30)


def test_roll_need_beats_greed_and_balance_breaks_ties() -> None:
    settings = modes.BUILTIN_BY_KEY["roll"].settings
    entries = [
        _e(1, 0, 1, "greed"),
        _e(2, 0, 2, "need"),
        _e(3, 0, 3, "need"),
    ]
    rolls = {1: 100, 2: 40, 3: 40}
    pick = modes.pick_winner(
        settings, entries, {1: 50, 2: 20, 3: 90}, min_bid=10, rolls=rolls
    )
    assert pick.winner_id == 3


def test_roll_dice_range() -> None:
    rolls = modes.roll_dice([3, 1, 2], random.Random(4))
    assert sorted(rolls) == [1, 2, 3]
    assert all(1 <= r <= 100 for r in rolls.values())


def test_council_never_auto_picks() -> None:
    settings = modes.BUILTIN_BY_KEY["council"].settings
    pick = modes.pick_winner(settings, [_e(1, 0, 1, "interest")], {1: 99}, min_bid=5)
    assert pick.winner_id is None


def test_entry_kinds() -> None:
    assert modes.entry_kinds(BidSettings()) == ("bid",)
    assert modes.entry_kinds(modes.BUILTIN_BY_KEY["fixed"].settings) == ("claim",)
    assert modes.entry_kinds(modes.BUILTIN_BY_KEY["roll"].settings) == (
        "need",
        "greed",
    )
    assert modes.entry_kinds(modes.BUILTIN_BY_KEY["council"].settings) == ("interest",)
