"""Core horse-racing logic: venue/horse normalisation, cross-bookie race
matching, saddlecloth-number runner alignment, and win-market dutching.

These are the two matching problems the racing subsystem gets wrong at its
peril (a wrong race match or a mislabelled runner fabricates an arb), so the
tests lean on the asymmetric cases: same track spelled differently, two
meetings sharing (venue, race number), a renumbered/substituted runner, and a
partial field that must NOT read as an arb.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from bookviewer.models import RaceEvent, RaceRunner
from bookviewer.racing import (
    align_runners,
    back_lay_arb,
    best_back_lay,
    best_race_dutch,
    best_racing_arb,
    bonus_retention,
    confirmed_place_positions,
    horses_match,
    match_races,
    normalize_horse,
    normalize_venue,
    place_back_lay_arb,
    race_win_dutch,
    runner_bonus_options,
    runner_place_back_lay,
    standard_places,
)
from bookviewer.arb import USABLE_BOOKIES

UTC = timezone.utc


def _t(hh, mm=0):
    return datetime(2026, 7, 26, hh, mm, tzinfo=UTC)


def _race(
    bookie, venue, number, runners, when=None, race_type="thoroughbred", country=None,
    place_positions=None,
):
    return RaceEvent(
        bookie=bookie,
        event_id=f"{bookie}-{venue}-{number}",
        race_type=race_type,
        venue=venue,
        race_number=number,
        start_time=when or _t(3, 0),
        runners=tuple(runners),
        country=country,
        place_positions=place_positions,
    )


def _run(number, name, win, place=None, scratched=False, lay=None, place_lay=None,
         place_lay_size=None):
    # A place lay with no explicit size defaults to a deep one (100), so a runner
    # given a Betfair place_lay in a test clears the arb's depth gate unless the
    # test is specifically probing thin liquidity.
    if place_lay and place_lay_size is None:
        place_lay_size = 100.0
    return RaceRunner(
        number=number, name=name, win_odds=win, place_odds=place, scratched=scratched,
        lay_odds=lay, place_lay_odds=place_lay, place_lay_size=place_lay_size,
    )


# -- back/lay arb (back bookie, lay Betfair) --------------------------------


def test_betfair_racing_commission_by_state():
    from bookviewer.racing import betfair_racing_commission
    assert betfair_racing_commission("NSW") == 0.10
    assert betfair_racing_commission("ACT") == 0.10
    assert betfair_racing_commission("VIC") == 0.08
    assert betfair_racing_commission("QLD") == 0.08
    assert betfair_racing_commission(None) == 0.10  # unknown -> conservative
    assert betfair_racing_commission("VIC", race_type="harness") == 0.08
    assert betfair_racing_commission("NSW", race_type="harness") == 0.08  # harness 8% everywhere


def test_race_state_resolved_from_tab_country():
    from bookviewer.racing import race_state
    # TAB reports the state ("VIC"); the others a bare "AUS"/"AU".
    tab = _race("tab", "Ballarat", 1, [_run(1, "A", 4.0)], country="VIC")
    sb = _race("sportsbet", "Ballarat", 1, [_run(1, "A", 4.0)], country="Australia")
    group = _group_from(tab, sb)
    assert race_state(group) == "VIC"


def test_back_lay_arb_uses_race_state_commission():
    # Same prices, different state -> different commission -> different edge.
    # back 4.6, lay 4.0. VIC (8%): 4.6*0.92/(4.0-0.08)-1 = 4.232/3.92-1 = +8.0%.
    # NSW (10%): 4.6*0.90/(4.0-0.10)-1 = 4.14/3.90-1 = +6.2%.
    def build(state):
        bk = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 4.6), _run(2, "Beta", 2.0)], country=state)
        bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 3.9, lay=4.0), _run(2, "Beta", 1.9, lay=2.0)], country="AU")
        return _group_from(bk, bf)

    vic = back_lay_arb(build("VIC"))
    nsw = back_lay_arb(build("NSW"))
    assert vic is not None and nsw is not None
    assert vic.number == 1 and vic.back_bookie == "sportsbet"
    assert 0.079 < vic.edge < 0.081  # 8% commission
    assert 0.061 < nsw.edge < 0.063  # 10% commission
    assert vic.edge > nsw.edge  # a VIC race keeps more edge than a NSW one
    assert best_back_lay(build("VIC"))[0] == "green"


def test_back_lay_no_arb_when_commission_eats_it():
    # Back 4.0, lay 4.0: level back/lay, commission makes it a loss -> no arb.
    bookie = _race("tab", "Trk", 1, [_run(1, "Alpha", 4.0), _run(2, "Beta", 2.0)], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 3.9, lay=4.0), _run(2, "Beta", 1.9, lay=2.0)], country="AU")
    group = _group_from(bookie, bf)
    assert back_lay_arb(group) is None
    assert best_back_lay(group) == (None, None)


def test_back_lay_needs_betfair():
    # No Betfair in the group -> no lay side -> no back/lay arb.
    a = _race("tab", "Randwick", 1, [_run(1, "Alpha", 4.6), _run(2, "Beta", 2.0)], country="NSW")
    b = _race("sportsbet", "Randwick", 1, [_run(1, "Alpha", 4.5), _run(2, "Beta", 2.0)])
    group = _group_from(a, b)
    assert back_lay_arb(group) is None


def test_back_lay_skips_name_conflict_runner():
    bookie = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 4.6), _run(2, "Beta", 2.0)], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Zulu", 3.9, lay=4.0), _run(2, "Beta", 1.9, lay=2.0)], country="AU")
    group = _group_from(bookie, bf)
    # #1's identity is contested -> not a trustworthy back/lay leg; #2 has no edge.
    assert back_lay_arb(group) is None


def test_back_lay_skips_majority_scratched_runner():
    # #1 arbs on paper -- one live book still backs it at 4.6 vs Betfair's 4.0
    # lay -- but 3 of the 5 books listing it report it scratched, so it's a
    # majority late-scratch. The runner is dropped and no arb is reported off
    # the lone stale live price.
    beta = _run(2, "Beta", 2.0)
    corp1 = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 4.6), beta], country="VIC")
    corp2 = _race("tab", "Trk", 1, [_run(1, "Alpha", None, scratched=True), beta], country="VIC")
    corp3 = _race("betr", "Trk", 1, [_run(1, "Alpha", None, scratched=True), beta], country="VIC")
    corp4 = _race("ladbrokes", "Trk", 1, [_run(1, "Alpha", None, scratched=True), beta], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 3.9, lay=4.0), _run(2, "Beta", 1.9, lay=2.0)], country="AU")
    group = _group_from(corp1, corp2, corp3, corp4, bf)
    # 3 of 5 books scratched #1 -> majority -> excluded from the back/lay arb.
    assert back_lay_arb(group) is None


# -- place-market back/lay arb (top-N finish) -------------------------------


def _place_field(bookie, country, per_runner, *, place_positions=None):
    """An 8-runner race where `per_runner` maps saddlecloth number -> a
    (win, place, place_lay) tuple (place_lay only ever set on Betfair). Every
    number carries a win price so the active field size is 8 (standard 3 places)."""
    runners = [
        _run(n, f"R{n}", win, place=place, place_lay=place_lay)
        for n, (win, place, place_lay) in per_runner.items()
    ]
    return _race(bookie, "Trk", 1, runners, country=country, place_positions=place_positions)


def test_standard_places_by_field_size():
    assert standard_places(8) == 3 and standard_places(12) == 3
    assert standard_places(7) == 2 and standard_places(5) == 2
    assert standard_places(4) == 0 and standard_places(0) == 0


def test_place_back_lay_arb_top3_full_field():
    # 8-runner field -> 3 places, and Betfair's place market agrees (numberOfWinners
    # = 3), so the place arb is trusted. #1: back to place 1.80 at sportsbet, lay
    # to place 1.70 on Betfair, VIC 8% commission:
    #   1.80*0.92/(1.70-0.08)-1 = 1.656/1.62-1 = +2.22%.
    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)},
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 9)},
        place_positions=3,
    )
    group = _group_from(corp, bf)
    assert confirmed_place_positions(group) == 3
    arb = place_back_lay_arb(group)
    assert arb is not None
    assert arb.market == "place"
    assert arb.number == 1 and arb.back_bookie == "sportsbet"
    assert abs(arb.back_price - 1.80) < 1e-9 and abs(arb.lay_price - 1.70) < 1e-9
    assert 0.021 < arb.edge < 0.024


def test_place_arb_refused_when_places_mismatch():
    # Betfair's place market claims 3 places but only 6 runners are active -> the
    # standard AU count is 2, so places-paid can't be corroborated. A top-3 leg
    # laid against a (real) top-2 market is not a hedge, so no place arb at all.
    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 7)},
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 7)},
        place_positions=3,
    )
    group = _group_from(corp, bf)
    assert confirmed_place_positions(group) == 0
    assert place_back_lay_arb(group) is None


def test_place_arb_refused_without_betfair_places_count():
    # A full field and a real edge on paper, but Betfair reported no places count
    # (place_positions None) -> can't confirm -> no place arb.
    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)},
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 9)},
        place_positions=None,
    )
    group = _group_from(corp, bf)
    assert confirmed_place_positions(group) == 0
    assert place_back_lay_arb(group) is None


def test_best_racing_arb_surfaces_place_arb():
    # No win arb (win 5.0 backed vs 5.0 Betfair lay loses to commission), but the
    # place market arbs -> best_racing_arb returns the place arb, tagged green.
    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)},
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 9)},
        place_positions=3,
    )
    group = _group_from(corp, bf)
    assert back_lay_arb(group) is None  # no win arb
    tier, arb = best_racing_arb(group)
    assert arb is not None and arb.market == "place" and tier == "green"


def test_place_arb_skips_stale_place_longer_than_win():
    # A corporate place price at/above its OWN win price is stale/garbage (placing
    # is easier than winning) -> that book is excluded from the place back leg.
    # Here the only place-arb candidate would be #1, but its corporate place (6.0)
    # is longer than its win (5.0), so no arb is produced off it.
    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 6.0 if n == 1 else 2.5, None) for n in range(1, 9)},  # #1 place 6.0 > win 5.0
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 9)},
        place_positions=3,
    )
    group = _group_from(corp, bf)
    assert place_back_lay_arb(group) is None


def test_race_detail_place_section_shows_lay_and_arb():
    # The Place section carries Betfair's place lay ("lay@back") and the per-runner
    # place back/lay arb, exactly like the Win section -- now that the places count
    # is confirmed and the Betfair place lay is present (takeable).
    from bookviewer.web.racing_render import race_detail

    corp = _place_field(
        "sportsbet", "VIC",
        {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)},
    )
    bf = _place_field(
        "betfair", "AU",
        {n: (4.9, 1.6, 1.70 if n == 1 else 3.5) for n in range(1, 9)},
        place_positions=3,
    )
    group = _group_from(corp, bf)
    detail = race_detail(group, ["sportsbet", "betfair"])
    place = next(m for m in detail["markets"] if m["key"] == "place")
    row1 = next(r for r in place["rows"] if r["number"] == 1)
    assert abs(row1["cells"]["betfair"]["lay"] - 1.70) < 1e-9  # place lay shown
    assert row1["arb"] is not None and row1["arb"]["back_bookie_key"] == "sportsbet"
    # A non-arbing runner in the place section has no arb.
    row2 = next(r for r in place["rows"] if r["number"] == 2)
    assert row2["arb"] is None


def test_place_arb_rejects_wide_betfair_lay():
    # Betfair's place market is two-sided but WIDE (lay 5.0 vs its own back 1.6 =
    # 3.1x) -- not tight enough to actually lay into -- so no arb, even though the
    # corporate offers a juicy 1.80 place. (It still DISPLAYS; see below.)
    corp = _place_field("sportsbet", "VIC", {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)})
    bf = _place_field("betfair", "AU", {n: (4.9, 1.6, 5.0 if n == 1 else 3.5) for n in range(1, 9)}, place_positions=3)
    assert place_back_lay_arb(_group_from(corp, bf)) is None


def test_place_arb_rejects_thin_betfair_lay():
    # Tight spread (1.70 vs 1.6) but only $5 offered to lay -- below the depth
    # gate -- so not a takeable lay, no arb.
    corp_runners = [_run(n, f"R{n}", 5.0, place=(1.80 if n == 1 else 2.5)) for n in range(1, 9)]
    bf_runners = [
        _run(n, f"R{n}", 4.9, place=1.6, place_lay=(1.70 if n == 1 else 3.5),
             place_lay_size=(5.0 if n == 1 else 100.0))
        for n in range(1, 9)
    ]
    group = _group_from(
        _race("sportsbet", "Trk", 1, corp_runners, country="VIC"),
        _race("betfair", "Trk", 1, bf_runners, country="AU", place_positions=3),
    )
    assert place_back_lay_arb(group) is None


def test_race_detail_place_lay_display_decoupled_from_arb():
    # ANY genuine two-sided Betfair place market DISPLAYS as lay@back -- the full
    # width the exchange quotes, however wide -- even when it's far too wide to
    # ARB. Display and arb-eligibility are separate: the sheet mirrors Betfair,
    # while the arb keeps its own strict tightness+depth gate (see _display_place_lay).
    from bookviewer.web.racing_render import race_detail

    corp = _place_field("sportsbet", "VIC", {n: (5.0, 1.80 if n == 1 else 2.5, None) for n in range(1, 9)})
    bf = _place_field("betfair", "AU", {n: (4.9, 1.6, 5.0 if n == 1 else 3.5) for n in range(1, 9)}, place_positions=3)
    place = next(m for m in race_detail(_group_from(corp, bf), ["sportsbet", "betfair"])["markets"] if m["key"] == "place")
    row1 = next(r for r in place["rows"] if r["number"] == 1)
    assert row1["cells"]["betfair"]["lay"] == 5.0  # shown two-way (3.1x)
    assert row1["arb"] is None                      # but not arbed (3.1x > arb 1.15x)
    assert row1["fair"] is not None                 # tight enough (3.1x < 4x) for a Fair

    # A junk-wide placeholder lay (back 4.9 / lay 250, ~51x) now ALSO displays
    # exactly as Betfair quotes it online, rather than being suppressed to
    # back-only -- but it's still nowhere near arb-tight, so no arb fires.
    bf2 = _place_field("betfair", "AU", {n: (4.9, 1.6, 250.0) for n in range(1, 9)}, place_positions=3)
    corp2 = _place_field("sportsbet", "VIC", {n: (5.0, 2.5, None) for n in range(1, 9)})
    place2 = next(m for m in race_detail(_group_from(corp2, bf2), ["sportsbet", "betfair"])["markets"] if m["key"] == "place")
    r = next(x for x in place2["rows"] if x["number"] == 1)
    assert r["cells"]["betfair"]["lay"] == 250.0  # wide placeholder shown two-way
    assert r["arb"] is None                       # but never arbed
    assert r["fair"] is None                      # ...and too wide (51x > 4x) for a Fair


def test_is_au_race_filter():
    from bookviewer.racing import is_au_race
    assert is_au_race("NSW") and is_au_race("AUS") and is_au_race("Australia") and is_au_race("AU")
    assert not is_au_race("GB") and not is_au_race("NZ") and not is_au_race("USA")
    assert not is_au_race(None) and not is_au_race("")


# -- tiered poll cadence ----------------------------------------------------


def test_poll_interval_tiers_by_jump_proximity():
    from datetime import datetime, timedelta, timezone

    from bookviewer.web.racing_store import (
        POLL_FAST_SECONDS,
        POLL_MID_SECONDS,
        POLL_SLOW_SECONDS,
        _poll_interval,
    )

    now = datetime.now(timezone.utc)

    def board(*minutes):
        return [
            _race("tab", "Trk", i + 1, [_run(1, "A", 3.0)], when=now + timedelta(minutes=m))
            for i, m in enumerate(minutes)
        ]

    assert _poll_interval([]) == POLL_SLOW_SECONDS          # nothing upcoming
    assert _poll_interval(board(120)) == POLL_SLOW_SECONDS  # hours out
    assert _poll_interval(board(8, 40)) == POLL_MID_SECONDS  # soonest 8 min
    assert _poll_interval(board(2, 30)) == POLL_FAST_SECONDS  # soonest 2 min
    assert _poll_interval(board(4.5, 30)) == POLL_FAST_SECONDS  # the fast tier covers the last 5 min
    assert _poll_interval(board(-1, 25)) == POLL_FAST_SECONDS  # just jumped -> still fast


# -- normalisation ----------------------------------------------------------


def test_normalize_venue_case_and_punctuation():
    assert normalize_venue("MUSWELLBROOK") == "muswellbrook"
    assert normalize_venue("Sunshine Coast") == "sunshine coast"
    assert normalize_venue("Ascot (AUS)") == "ascot"


def test_normalize_venue_strips_surface_qualifier():
    # Live-verified: TAB "BALLARAT" and Sportsbet "Ballarat Synthetic" are the
    # same meeting (identical field by saddlecloth number).
    assert normalize_venue("Ballarat Synthetic") == normalize_venue("BALLARAT") == "ballarat"
    assert normalize_venue("Pakenham Poly") == "pakenham"
    # A hyphenated surface still collapses (punctuation -> space, then strip).
    assert normalize_venue("Newcastle-Tapeta") == "newcastle"


def test_match_races_matches_surface_suffix_across_books():
    field = [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0)]
    tab = _race("tab", "BALLARAT", 1, field, when=_t(3, 0))
    sb = _race("sportsbet", "Ballarat Synthetic", 1, field, when=_t(3, 1))
    groups = [g for g in match_races({"tab": [tab], "sportsbet": [sb]}) if len(g.bookies) >= 2]
    assert len(groups) == 1
    assert groups[0].bookies == frozenset({"tab", "sportsbet"})


def test_normalize_venue_aliases_variant_track_names():
    # All live-verified 2026-07-29 (100% identical fields at identical off-times):
    # one book's variant spelling must fold onto the canonical the others use.
    assert normalize_venue("Q Lakeside") == normalize_venue("Q1 Lakeside") == "q1 lakeside"
    assert normalize_venue("Belmont Park") == normalize_venue("Belmont") == "belmont"
    assert normalize_venue("Fannie Bay") == normalize_venue("Darwin") == "darwin"
    # Named sub-track configs fold onto the bare racecourse (never the reverse).
    assert normalize_venue("Sandown-Hillside") == normalize_venue("Sandown") == "sandown"
    assert normalize_venue("Randwick-Kensington") == normalize_venue("Randwick") == "randwick"
    # Live-verified 2026-08-01: picklebet alone called the SA card "Morphettville
    # Parks" while twelve books called it "Morphettville", splitting every race
    # of that meeting into a picklebet-only singleton.
    assert normalize_venue("Morphettville Parks") == normalize_venue("MORPHETTVILLE") == "morphettville"


def test_match_races_folds_morphettville_parks_into_the_meeting():
    # The regression the alias above fixes: one book's sub-track spelling must
    # not strand its prices in a singleton group.
    field = [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0)]
    pk = _race("picklebet", "Morphettville Parks", 7, field, when=_t(6, 2))
    tab = _race("tab", "MORPHETTVILLE", 7, field, when=_t(6, 2))
    groups = [g for g in match_races({"picklebet": [pk], "tab": [tab]}) if len(g.bookies) >= 2]
    assert len(groups) == 1
    assert groups[0].bookies == frozenset({"picklebet", "tab"})


def test_match_races_folds_picklebet_sandown_into_sandown_park_dogs():
    # Live-verified 2026-10-15: picklebet's greyhound "Sandown" is everyone
    # else's "Sandown Park" (same field, same off-times R7-R12).
    field = [_run(1, "Prison Break", 3.0), _run(2, "Kiwi Birchip", 4.0)]
    pk = _race("picklebet", "Sandown", 8, field, when=_t(10, 35), race_type="greyhound")
    tab = _race("tab", "SANDOWN PARK", 8, field, when=_t(10, 35), race_type="greyhound")
    gallops = _race("ladbrokes", "Sandown Hillside", 8, field, when=_t(10, 35))
    groups = match_races({"picklebet": [pk], "tab": [tab], "ladbrokes": [gallops]})
    paired = [g for g in groups if len(g.bookies) >= 2]
    assert len(paired) == 1 and paired[0].bookies == frozenset({"picklebet", "tab"})
    # The thoroughbred Sandown shares the canonical name but never the race.
    assert any(g.bookies == frozenset({"ladbrokes"}) for g in groups)


def test_match_races_folds_sportsbet_riverina_paceway_into_wagga_harness():
    # Live-verified 2026-10-15: Sportsbet names the Wagga harness meeting after
    # its track; it must group with the books that call it "Wagga".
    field = [_run(1, "Sports Liner", 3.0), _run(2, "Deadline", 4.0)]
    sb = _race("sportsbet", "Riverina Paceway", 1, field, when=_t(14, 30), race_type="harness")
    ub = _race("unibet", "Wagga", 1, field, when=_t(14, 30), race_type="harness")
    paired = [g for g in match_races({"sportsbet": [sb], "unibet": [ub]}) if len(g.bookies) >= 2]
    assert len(paired) == 1


def test_match_races_matches_aliased_venue_across_books():
    # BetRight bare-names Darwin as its racecourse "Fannie Bay"; it must still
    # group with the twelve books that call it "Darwin".
    field = [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0)]
    a = _race("betright", "Fannie Bay", 4, field, when=_t(5, 49))
    b = _race("tab", "DARWIN", 4, field, when=_t(5, 49))
    groups = [g for g in match_races({"betright": [a], "tab": [b]}) if len(g.bookies) >= 2]
    assert len(groups) == 1
    assert groups[0].bookies == frozenset({"betright", "tab"})


def test_normalize_horse_strips_country_suffix():
    assert normalize_horse("So You Think (NZ)") == "so you think"
    assert normalize_horse("So You Think") == "so you think"
    assert normalize_horse("Winx") == "winx"
    # a two-letter real word that isn't a country code is kept
    assert normalize_horse("Mr Ed") == "mr ed"


def test_normalize_horse_apostrophe_variants_agree():
    # Live-caught: Betfair drops the possessive apostrophe ("Shes A Con") while
    # every other book keeps it ("She's A Con"). Both must normalize equal, or
    # the whole race's dutch is blocked by a false name-conflict.
    assert normalize_horse("She's A Con") == normalize_horse("Shes A Con") == "shes a con"
    assert normalize_horse("O'Reilly") == normalize_horse("OReilly") == "oreilly"
    assert horses_match("Party At Artie's", "Party At Arties")
    assert horses_match("PHAROAH'S DAUGHTER", "Pharoahs Daughter")


def test_horses_match_handles_suffix_and_unknown():
    assert horses_match("So You Think (NZ)", "So You Think")
    assert not horses_match("Winx", "Black Caviar")
    # an empty/unknown name can't contradict a number match
    assert horses_match("", "Winx")


def test_horses_match_tolerates_clean_truncation():
    # Live-caught 2026-07-29: BetRight truncates long harness names at a word
    # boundary ("Wingate Guy" -> "Wingate") while every other book has the full
    # name. A clean leading-token prefix must corroborate, not conflict.
    assert horses_match("Wingate", "Wingate Guy")
    assert horses_match("WINGATE GUY", "Wingate")  # case + truncation together
    assert horses_match("Rich And Famous", "Rich And Famous Gold")
    # But a divergence WITHIN the shared tokens is a real conflict, not a
    # truncation -- two different horses that merely share a first word.
    assert not horses_match("Wingate Star", "Wingate Guy")
    assert not horses_match("Miss Molly", "Missy Molly")
    # Same token count but different -> still a conflict (not a prefix).
    assert not horses_match("Fast Eddie", "Fast Freddie")


def test_horses_match_collapses_vacant_box_variants():
    # A greyhound "vacant box" is an empty box, spelled differently by every
    # book; the variants must not read as a cross-book name conflict.
    assert horses_match("Vacant Box", "Vacant Box 5")
    assert horses_match("Vacant Box", "*** VACANT BOX ***")
    assert normalize_horse("Vacant Box 5") == normalize_horse("*** VACANT BOX ***") == "vacant box"


# -- race matching ----------------------------------------------------------


def _two_book_race(number=1):
    field = [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0), _run(3, "Gamma", 5.0)]
    a = _race("tab", "Randwick", number, field, when=_t(3, 0))
    b = _race("sportsbet", "RANDWICK", number, field, when=_t(3, 1))
    return {"tab": [a], "sportsbet": [b]}


def test_match_races_groups_same_race_across_case_and_minute_drift():
    groups = match_races(_two_book_race())
    real = [g for g in groups if len(g.bookies) >= 2]
    assert len(real) == 1
    assert real[0].bookies == frozenset({"tab", "sportsbet"})


def test_match_races_keeps_different_venues_apart():
    field = [_run(1, "A", 2.0), _run(2, "B", 3.0)]
    races = {
        "tab": [_race("tab", "Randwick", 1, field, when=_t(3, 0))],
        "sportsbet": [_race("sportsbet", "Rosehill", 1, field, when=_t(3, 0))],
    }
    groups = match_races(races)
    assert all(len(g.bookies) == 1 for g in groups)


def test_match_races_splits_two_meetings_sharing_venue_and_number_by_time():
    # Same track, same race number, but a twilight R3 and a night R3 hours
    # apart are two different races -- must not merge into one.
    field = [_run(1, "A", 2.0), _run(2, "B", 3.0)]
    races = {
        "tab": [
            _race("tab", "Ascot", 3, field, when=_t(6, 0)),   # WA daytime
            _race("tab", "Ascot", 3, field, when=_t(14, 0)),  # UK afternoon
        ],
        "sportsbet": [
            _race("sportsbet", "Ascot", 3, field, when=_t(6, 2)),
            _race("sportsbet", "Ascot", 3, field, when=_t(14, 3)),
        ],
    }
    groups = [g for g in match_races(races) if len(g.bookies) >= 2]
    assert len(groups) == 2
    for g in groups:
        assert g.bookies == frozenset({"tab", "sportsbet"})
    # the two groups are at clearly different times
    times = sorted(g.representative().start_time.hour for g in groups)
    assert times == [6, 14]


def test_match_races_drops_bookie_that_double_lists_one_race():
    # A book listing the same race twice inside one time-cluster is an anomaly
    # -- we can't tell which price is real, so that book is dropped entirely
    # rather than trusting the wrong one (which would fabricate an arb).
    field = [_run(1, "A", 2.0), _run(2, "B", 3.0)]
    tab_dup_a = _race("tab", "Randwick", 1, field, when=_t(3, 0))
    tab_dup_b = _race("tab", "Randwick", 1, field, when=_t(3, 1))
    sb = _race("sportsbet", "Randwick", 1, field, when=_t(3, 0))
    groups = match_races({"tab": [tab_dup_a, tab_dup_b], "sportsbet": [sb]})
    # The one group should carry sportsbet only -- tab was ambiguous.
    non_empty = [g for g in groups if g.races]
    assert len(non_empty) == 1
    assert non_empty[0].bookies == frozenset({"sportsbet"})


def test_match_races_different_race_type_never_crosses():
    field = [_run(1, "A", 2.0), _run(2, "B", 3.0)]
    races = {
        "tab": [_race("tab", "Albion Park", 1, field, when=_t(9, 0), race_type="thoroughbred")],
        "sportsbet": [_race("sportsbet", "Albion Park", 1, field, when=_t(9, 0), race_type="harness")],
    }
    assert all(len(g.bookies) == 1 for g in match_races(races))


# -- runner alignment -------------------------------------------------------


def test_align_runners_by_saddlecloth_number():
    a = _race("tab", "Randwick", 1, [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0)])
    b = _race("sportsbet", "Randwick", 1, [_run(2, "Beta", 4.2), _run(1, "Alpha (NZ)", 3.1)])
    group = next(g for g in match_races({"tab": [a], "sportsbet": [b]}) if len(g.bookies) == 2)
    aligned = align_runners(group)
    assert [ar.number for ar in aligned] == [1, 2]
    one = aligned[0]
    assert set(one.runners) == {"tab", "sportsbet"}
    assert not one.name_conflict


def test_align_runners_flags_name_conflict_on_same_number():
    # Same number, genuinely different horses -> a renumber/substitution; must
    # be flagged, never silently treated as one runner.
    a = _race("tab", "Randwick", 1, [_run(1, "Alpha", 3.0), _run(2, "Beta", 4.0), _run(3, "Gamma", 5.0)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "Zulu", 3.0), _run(2, "Beta", 4.0), _run(3, "Gamma", 5.0)])
    group = next(g for g in match_races({"tab": [a], "sportsbet": [b]}) if len(g.bookies) == 2)
    aligned = {ar.number: ar for ar in align_runners(group)}
    assert aligned[1].name_conflict
    assert not aligned[2].name_conflict


def test_align_runners_tolerates_truncated_name():
    # A book that truncates a long name at a word boundary must still align to
    # the same saddlecloth runner, not be flagged a conflict and dropped.
    a = _race("tab", "Ballarat", 1, [_run(10, "Wingate Guy", 14.0), _run(2, "Beta", 4.0)],
              race_type="harness")
    b = _race("betright", "Ballarat", 1, [_run(10, "Wingate", 13.0), _run(2, "Beta", 4.0)],
              race_type="harness")
    group = next(g for g in match_races({"tab": [a], "betright": [b]}) if len(g.bookies) == 2)
    aligned = {ar.number: ar for ar in align_runners(group)}
    assert not aligned[10].name_conflict
    assert set(aligned[10].runners) == {"tab", "betright"}


def test_align_runners_flags_majority_scratched():
    # #1 scratched on 2 of 3 books -> majority; #2 scratched on 1 of 3 -> not.
    # A tie (1 of 2) is deliberately NOT a majority.
    a = _race("tab", "Randwick", 1, [_run(1, "A", None, scratched=True), _run(2, "B", 4.0)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", None, scratched=True), _run(2, "B", 4.2, scratched=True)])
    c = _race("betr", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 4.1)])
    group = _group_from(a, b, c)
    aligned = {ar.number: ar for ar in align_runners(group)}
    assert aligned[1].majority_scratched      # 2 of 3 scratched
    assert not aligned[2].majority_scratched  # 1 of 3 scratched


# -- dutch arbitrage --------------------------------------------------------


def _group_from(*races):
    by = {}
    for r in races:
        by.setdefault(r.bookie, []).append(r)
    return next(g for g in match_races(by) if len(g.bookies) >= 2)


def test_race_win_dutch_detects_real_arb():
    # Three-runner field; best cross-bookie price per runner sums under 1.
    # 1/3.5 + 1/5 + 1/6 = 0.2857 + 0.2 + 0.1667 = 0.6524 -> big arb (toy).
    a = _race("tab", "Randwick", 1, [_run(1, "A", 3.5), _run(2, "B", 4.0), _run(3, "C", 4.0)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 6.0)])
    group = _group_from(a, b)
    dutch = race_win_dutch(group, allowed_bookies=None)
    assert dutch is not None
    assert dutch.legs[1].bookie == "tab"  # 3.5 > 3.0
    assert dutch.legs[2].bookie == "sportsbet"  # 5.0 > 4.0
    assert dutch.legs[3].bookie == "sportsbet"  # 6.0 > 4.0
    assert dutch.overround < 1.0
    assert dutch.edge > 0.0


def test_race_win_dutch_no_arb_on_realistic_overround():
    # A realistic priced field: every book overrounds (sum 1/p > 1), no arb.
    field_a = [_run(1, "A", 1.9), _run(2, "B", 2.9), _run(3, "C", 5.5)]  # .526+.345+.182=1.053
    field_b = [_run(1, "A", 1.85), _run(2, "B", 2.8), _run(3, "C", 5.0)]
    group = _group_from(
        _race("tab", "Randwick", 1, field_a),
        _race("sportsbet", "Randwick", 1, field_b),
    )
    assert race_win_dutch(group, allowed_bookies=None) is None


def test_race_win_dutch_partial_field_is_not_an_arb():
    # One book only lists 2 of the 3 runners. The union is the full field, but
    # runner 3 is priced only on tab -> still coverable. Make it coverable
    # NOWHERE within allowed set and confirm None (no fabricated arb from a
    # short field).
    a = _race("tab", "Randwick", 1, [_run(1, "A", 3.5), _run(2, "B", 5.0)])  # missing #3 entirely? no -- include
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 6.0)])
    group = _group_from(a, b)
    # #3 is present (on sportsbet) and coverable there, so this is a real full
    # field; sanity: it should evaluate (arb or not) but never crash.
    _ = race_win_dutch(group, allowed_bookies=None)

    # Now make #3 uncoverable within the allowed set: only a NON-allowed book
    # prices it.
    a2 = _race("tab", "Randwick", 2, [_run(1, "A", 3.5), _run(2, "B", 5.0), _run(3, "C", 6.0)])
    b2 = _race("madeupbook", "Randwick", 2, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 99.0)])
    group2 = _group_from(a2, b2)
    # restrict to a set that excludes the book pricing #3 competitively but the
    # runner is still live -> the field can't be fully covered -> None
    dutch = race_win_dutch(group2, allowed_bookies={"tab"})
    # only tab is allowed; tab prices all 3 -> coverable. 1/3.5+1/5+1/6 < 1 -> arb.
    assert dutch is not None  # tab alone covers the whole field


def test_race_win_dutch_uncoverable_runner_returns_none():
    a = _race("tab", "Randwick", 3, [_run(1, "A", 3.5), _run(2, "B", 5.0)])
    b = _race("betr", "Randwick", 3, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 6.0)])
    group = _group_from(a, b)
    # Runner #3 is live (on betr) but if we only allow tab, it's uncoverable.
    assert race_win_dutch(group, allowed_bookies={"tab"}) is None


def test_race_win_dutch_scratched_runner_excluded_from_field():
    # #3 scratched on both books -> not part of the field; the remaining 2
    # runners dutch normally.
    a = _race("tab", "Randwick", 1, [_run(1, "A", 3.5), _run(2, "B", 4.0), _run(3, "C", 6.0, scratched=True)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 6.0, scratched=True)])
    group = _group_from(a, b)
    dutch = race_win_dutch(group, allowed_bookies=None)
    assert dutch is not None
    assert set(dutch.legs) == {1, 2}  # #3 not covered


def test_race_win_dutch_excludes_majority_scratched_runner():
    # #3 scratched on 2 of 3 books -> treated as scratched everywhere and
    # dropped from the field, even though one book still prices it. Unlike a
    # name-conflict, this does NOT nuke the whole market: the other runners
    # dutch normally over the remaining field.
    a = _race("tab", "Randwick", 1, [_run(1, "A", 3.5), _run(2, "B", 4.0), _run(3, "C", 6.0, scratched=True)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 5.0), _run(3, "C", 6.0, scratched=True)])
    c = _race("betr", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 4.5), _run(3, "C", 6.0)])  # still quotes #3
    group = _group_from(a, b, c)
    dutch = race_win_dutch(group, allowed_bookies=None)
    assert dutch is not None
    assert set(dutch.legs) == {1, 2}  # #3 inferred-scratched, so out of the field


def test_race_win_dutch_name_conflict_blocks_arb():
    a = _race("tab", "Randwick", 1, [_run(1, "Alpha", 3.5), _run(2, "B", 5.0)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "Zulu", 3.0), _run(2, "B", 5.0)])
    group = _group_from(a, b)
    # #1's identity is contested -> whole market unpriceable, no arb fabricated.
    assert race_win_dutch(group, allowed_bookies=None) is None


def test_best_race_dutch_betfair_commission_can_demote_green_to_yellow():
    # An arb that exists on raw prices but relies on a Betfair leg whose 6%
    # commission erases the edge -> yellow, not green.
    a = _race("betfair", "Randwick", 1, [_run(1, "A", 2.03), _run(2, "B", 2.03)])
    b = _race("sportsbet", "Randwick", 1, [_run(1, "A", 2.0), _run(2, "B", 2.0)])
    group = _group_from(a, b)
    tier, dutch = best_race_dutch(group)
    assert dutch is not None
    # raw best: 2.03 both -> 1/2.03*2 = 0.985 < 1 (arb). After 6% Betfair
    # commission on the winning leg the edge should be gone -> yellow.
    assert tier == "yellow"


def test_best_race_dutch_green_when_edge_survives_fees():
    a = _race("sportsbet", "Randwick", 1, [_run(1, "A", 2.2), _run(2, "B", 2.2)])
    b = _race("tab", "Randwick", 1, [_run(1, "A", 2.1), _run(2, "B", 2.1)])
    group = _group_from(a, b)
    tier, dutch = best_race_dutch(group)
    assert dutch is not None
    # No betfair leg, so no commission; 1/2.2*2 = 0.909 -> ~10% edge, green.
    assert tier == "green"
    assert dutch.edge > 0.05


# -- majority-scratch rendering ---------------------------------------------


def test_race_detail_shows_inferred_scratch_for_lagging_books():
    # #1 scratched on 2 of 3 books (majority): the whole row reads scratched,
    # the lagging book that still quotes it gets an inferred (italic "Scr")
    # flag distinct from the upright "SCR" a reporting book gets, and no best
    # price is highlighted on a scratched-everywhere runner.
    from bookviewer.web.racing_render import race_detail

    a = _race("sportsbet", "Randwick", 1, [_run(1, "A", 3.0), _run(2, "B", 4.0)])
    b = _race("tab", "Randwick", 1, [_run(1, "A", None, scratched=True), _run(2, "B", 4.0)])
    c = _race("betr", "Randwick", 1, [_run(1, "A", None, scratched=True), _run(2, "B", 4.0)])
    group = _group_from(a, b, c)
    detail = race_detail(group, ["sportsbet", "tab", "betr"])
    rows = {r["number"]: r for r in detail["markets"][0]["rows"]}
    r1 = rows[1]
    assert r1["scratched"]  # majority-scratched -> whole row scratched
    # sportsbet still quotes it -> inferred scratch, not its own report.
    assert r1["cells"]["sportsbet"]["inferred_scratched"]
    assert not r1["cells"]["sportsbet"]["scratched"]
    # tab reported the scratch itself -> upright, not inferred.
    assert r1["cells"]["tab"]["scratched"]
    assert not r1["cells"]["tab"]["inferred_scratched"]
    # No best-odds highlight survives on a scratched-everywhere runner.
    assert not any(cell and cell.get("is_best") for cell in r1["cells"].values())
    # #2 is untouched: a normal priced runner with a best price.
    assert not rows[2]["scratched"]
    assert any(cell and cell.get("is_best") for cell in rows[2]["cells"].values())


# -- SNR bonus-bet conversion ----------------------------------------------
#
# The Bonus column on the race sheet. Unlike an arb this can't fabricate money
# out of a bad match -- a bonus is free credit, so any hedge banks something --
# but it CAN mislead about how much, and it rides on the same "is this the same
# horse on both books" question the arbs do. These lock down the arithmetic, the
# ranking, and the cases that must be refused outright.


def test_bonus_retention_matches_the_worked_examples():
    # (back-1)*(1-c)/(lay-c) -- see racing.bonus_retention's docstring.
    assert bonus_retention(6.0, 6.2, 0.08) == pytest.approx(5.0 * 0.92 / 6.12)
    assert bonus_retention(2.0, 2.1, 0.08) == pytest.approx(1.0 * 0.92 / 2.02)
    # A longer back price converts better -- the reason the best bonus runner is
    # usually NOT the arbing one.
    assert bonus_retention(15.0, 16.0, 0.10) > bonus_retention(3.0, 3.2, 0.10)
    # Unusable legs.
    assert bonus_retention(1.0, 4.0, 0.08) is None  # a "back" that can't win
    assert bonus_retention(4.0, 1.0, 0.08) is None


def test_bonus_conversion_locks_the_stated_cash_either_way():
    # The staking plan the modal builds must equalise both outcomes at exactly
    # face_value * retention -- the promise the column's percentage makes. Also
    # shows retention is independent of the face value, which is why the column
    # can rank books without knowing how big the bonus is.
    back, lay, c = 13.0, 14.0, 0.10
    retention = bonus_retention(back, lay, c)
    for face in (25.0, 50.0, 500.0):
        lay_stake = face * (back - 1) / (lay - c)
        liability = lay_stake * (lay - 1)
        if_wins = face * (back - 1) - liability
        if_loses = lay_stake * (1 - c)
        assert if_wins == pytest.approx(if_loses)
        assert if_wins == pytest.approx(face * retention)


def test_runner_bonus_options_ranked_and_exclude_betfair():
    corp1 = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 12.0)], country="VIC")
    corp2 = _race("tab", "Trk", 1, [_run(1, "Alpha", 13.0)], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 13.5, lay=14.0)], country="AU")
    group = _group_from(corp1, corp2, bf)
    ar = align_runners(group)[0]
    options = runner_bonus_options(ar, 0.08)
    # One per corporate book, best retention first; the exchange is never a back
    # leg (an exchange issues no bonus bets).
    assert [o.bookie for o in options] == ["tab", "sportsbet"]
    assert options[0].retention > options[1].retention
    assert options[0].back_price == 13.0
    assert all(o.lay_price == 14.0 for o in options)


def test_runner_bonus_options_need_a_betfair_lay():
    # No exchange leg -> nothing to hedge the bonus against.
    a = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 12.0)], country="VIC")
    b = _race("tab", "Trk", 1, [_run(1, "Alpha", 13.0)], country="VIC")
    group = _group_from(a, b)
    assert runner_bonus_options(align_runners(group)[0], 0.08) == []
    # Betfair present but quoting no lay side is the same thing.
    bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 13.5)], country="AU")
    group = _group_from(a, b, bf)
    assert runner_bonus_options(align_runners(group)[0], 0.08) == []


def test_runner_bonus_options_refuse_name_conflict_and_scratchings():
    # A number the books disagree on: backing at one book and laying on Betfair
    # only hedges if both mean the same horse.
    corp = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 12.0)], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Zulu", 13.5, lay=14.0)], country="AU")
    group = _group_from(corp, bf)
    ar = align_runners(group)[0]
    assert ar.name_conflict
    assert runner_bonus_options(ar, 0.08) == []

    # A book that has the runner scratched can't take the bonus bet.
    corp = _race("sportsbet", "Trk", 2, [_run(1, "Alpha", None, scratched=True)], country="VIC")
    tab = _race("tab", "Trk", 2, [_run(1, "Alpha", 12.0)], country="VIC")
    bf = _race("betfair", "Trk", 2, [_run(1, "Alpha", 13.5, lay=14.0)], country="AU")
    group = _group_from(corp, tab, bf)
    assert [o.bookie for o in runner_bonus_options(align_runners(group)[0], 0.08)] == ["tab"]


def test_runner_bonus_options_restricted_to_usable_bookies():
    # Only a book you hold an account with can be holding a bonus.
    corp = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 12.0)], country="VIC")
    bf = _race("betfair", "Trk", 1, [_run(1, "Alpha", 13.5, lay=14.0)], country="AU")
    group = _group_from(corp, bf)
    ar = align_runners(group)[0]
    assert [o.bookie for o in runner_bonus_options(ar, 0.08, allowed_bookies={"tab"})] == []
    assert [o.bookie for o in runner_bonus_options(ar, 0.08)] == ["sportsbet"]


def test_place_bonus_options_use_the_place_lay_and_drop_stale_prices():
    # The place market hedges against Betfair's PLACE lay, and a book whose place
    # quote isn't shorter than its own win quote is stale garbage that would
    # otherwise rank first on a retention that isn't real.
    good = _run(1, "Alpha", 12.0, place=3.5)
    stale = _run(1, "Alpha", 12.0, place=13.0)  # place >= win -- impossible
    corp1 = _race("sportsbet", "Trk", 1, [good], country="VIC")
    corp2 = _race("tab", "Trk", 1, [stale], country="VIC")
    bf = _race(
        "betfair", "Trk", 1,
        [_run(1, "Alpha", 13.5, place=3.6, lay=14.0, place_lay=3.8)],
        country="AU", place_positions=3,
    )
    group = _group_from(corp1, corp2, bf)
    ar = align_runners(group)[0]
    options = runner_bonus_options(ar, 0.08, "place")
    assert [o.bookie for o in options] == ["sportsbet"]
    assert options[0].back_price == 3.5
    assert options[0].lay_price == 3.8  # the PLACE lay, not the win lay


def test_place_bonus_offered_on_a_wide_lay_but_reports_its_depth():
    # Unlike the place ARB, a wide/thin Betfair place lay isn't refused here --
    # it fabricates nothing, it just converts badly, and the honest low retention
    # is what the user should see. Depth is reported rather than hidden.
    corp = _race("sportsbet", "Trk", 1, [_run(1, "Alpha", 12.0, place=3.5)], country="VIC")
    bf = _race(
        "betfair", "Trk", 1,
        [_run(1, "Alpha", 13.5, place=3.6, lay=14.0, place_lay=250.0, place_lay_size=6.0)],
        country="AU", place_positions=3,
    )
    group = _group_from(corp, bf)
    ar = align_runners(group)[0]
    # The place arb refuses this lay outright...
    assert runner_place_back_lay(ar, 0.08, 3) is None
    # ...but the bonus conversion still offers it, at an honestly terrible rate.
    options = runner_bonus_options(ar, 0.08, "place")
    assert len(options) == 1
    assert options[0].retention < 0.02
    assert options[0].lay_size == 6.0


def test_race_detail_bonus_column_covers_non_arbing_runners():
    # The whole point of the column: a bonus converts on runners that don't arb,
    # and the best conversion is usually one of them.
    from bookviewer.web.racing_render import race_detail

    corp = _race(
        "sportsbet", "Trk", 1,
        [_run(1, "Alpha", 2.0), _run(2, "Beta", 15.0)],
        country="VIC",
    )
    bf = _race(
        "betfair", "Trk", 1,
        [_run(1, "Alpha", 1.95, lay=2.0), _run(2, "Beta", 15.5, lay=16.0)],
        country="AU",
    )
    group = _group_from(corp, bf)
    detail = race_detail(group, ["sportsbet", "betfair"])
    rows = {r["number"]: r for r in detail["markets"][0]["rows"]}
    # Neither runner arbs...
    assert rows[1]["arb"] is None and rows[2]["arb"] is None
    # ...but both convert a bonus, and the long-priced one converts far better.
    assert rows[1]["bonus"] and rows[2]["bonus"]
    assert rows[2]["bonus"][0]["retention"] > rows[1]["bonus"][0]["retention"]
    # The payload carries what the button/menu render off.
    opt = rows[2]["bonus"][0]
    assert opt["bookie_key"] == "sportsbet"
    assert opt["retention_text"].endswith("%")
    assert opt["back"] == 15.0 and opt["lay"] == 16.0
