from bookviewer.arb_scan import count_and_describe
from bookviewer.bookies.polymarket import _is_dead_book
from bookviewer.props import PropCategory, PropLine, PropOutcome

BOOKIES = ["pinnacle", "sportsbet", "ladbrokes", "polymarket"]


def category(align_key: str, *pairs: tuple[str, float]) -> PropCategory:
    """One bookie's version of a two-outcome market, as a single PropLine --
    it's a bookie bundling both legs as one bet that vouches for the market
    being exhaustive (see props.build_outcome_rows)."""
    return PropCategory(
        align_key=align_key,
        label=align_key,
        lines=[PropLine(outcomes=[PropOutcome(label=label, price=price) for label, price in pairs])],
    )


# The sweep no longer counts the moneyline (match_winner) -- it's owned by the
# live overview poll and folded into the displayed count separately (see
# arb_scan.MONEYLINE_ALIGN_KEY). So the tally tests below exercise a *non*-
# moneyline verified market; the moneyline's own exclusion has its own test.


def test_no_arb_counts_zero():
    props = {
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 1.90), ("Bob +1.5", 1.90))],
        "ladbrokes": [category("match_set_handicap", ("Alice -1.5", 1.85), ("Bob +1.5", 1.95))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (0, 0)
    assert counts.any is False


def test_realisable_arb_counts_on_both_tallies():
    # Best of each leg across two usable books: 1/2.10 + 1/2.10 = 0.952 < 1.
    props = {
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70))],
        "ladbrokes": [category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (1, 1)


def test_arb_needing_an_unusable_book_counts_only_in_total():
    # The arb only exists because Pinnacle prices Bob at 2.10; on usable
    # books alone the best pair is 2.10/1.70, which doesn't arb.
    props = {
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70))],
        "pinnacle": [category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (0, 1)


def test_arbs_are_counted_per_market_not_per_leg():
    # Two separate arbing markets, each with two legs -- four arbing rows,
    # but two arbs.
    props = {
        "sportsbet": [
            category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70)),
            category("match_total_sets", ("Over 2.5", 2.10), ("Under 2.5", 1.70)),
        ],
        "ladbrokes": [
            category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10)),
            category("match_total_sets", ("Over 2.5", 1.70), ("Under 2.5", 2.10)),
        ],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (2, 2)


def test_moneyline_is_not_counted_by_the_sweep():
    # A clear head-to-head arb (1/2.10 + 1/2.10 = 0.952 < 1) contributes
    # nothing to the sweep's tally: the moneyline is owned by the live poll
    # and folded into the [g/y/r] at render time, not swept.
    props = {
        "sportsbet": [category("match_winner", ("Alice", 2.10), ("Bob", 1.70))],
        "ladbrokes": [category("match_winner", ("Alice", 1.70), ("Bob", 2.10))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.pre_fee_realisable, counts.total) == (0, 0, 0)


def test_unverified_market_never_counts():
    # An unrecognised align_key can't be vouched for as mutually exclusive
    # and exhaustive, so its price math is ignored entirely -- see
    # props.is_verified_market.
    props = {
        "sportsbet": [category("sportsbet_only:Whatever", ("Alice", 2.10), ("Bob", 1.70))],
        "ladbrokes": [category("sportsbet_only:Whatever", ("Alice", 1.70), ("Bob", 2.10))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (0, 0)


def test_leg_priced_only_by_unusable_book_is_not_realisable():
    # Alice is only offered by Pinnacle: there's a genuine arb, but you
    # can't back one side of it anywhere you can bet.
    props = {
        "pinnacle": [category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70))],
        "sportsbet": [
            PropCategory("match_set_handicap", "match_set_handicap", [PropLine([PropOutcome("Bob +1.5", 2.10)])])
        ],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (0, 1)



def test_polymarket_fee_splits_realisable_from_pre_fee():
    # Best legs: Polymarket's Alice @2.05 and Sportsbet's Bob @2.00 -- an arb
    # before fees, but Polymarket's taker fee erases it. So it counts toward
    # the pre-fee tally (yellow) and the total, but not the fee-net realisable
    # tally (green).
    props = {
        "polymarket": [category("match_set_handicap", ("Alice -1.5", 2.05), ("Bob +1.5", 1.50))],
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 1.50), ("Bob +1.5", 2.00))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.pre_fee_realisable, counts.total) == (0, 1, 1)


def test_polymarket_arb_wide_enough_to_survive_the_fee_is_realisable():
    props = {
        "polymarket": [category("match_set_handicap", ("Alice -1.5", 2.15), ("Bob +1.5", 1.50))],
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 1.50), ("Bob +1.5", 2.00))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.pre_fee_realisable, counts.total) == (1, 1, 1)


def dead_category(align_key: str, *pairs: tuple[str, float]) -> PropCategory:
    """A market listed with an entirely empty order book -- Polymarket does
    this for nearly every tennis prop, and its own site hides them."""
    return PropCategory(
        align_key=align_key,
        label=align_key,
        lines=[
            PropLine(
                outcomes=[
                    PropOutcome(label=label, price=price, has_book=False) for label, price in pairs
                ]
            )
        ],
    )


def test_polymarket_only_dead_category_is_not_counted():
    # A category consisting of nothing but empty books is a phantom -- see
    # props.has_any_real_book and polymarket.DEAD_BOOK_MIN_SPREAD.
    props = {"polymarket": [dead_category("match_total_games", ("Over 21.5", 2.10), ("Under 21.5", 2.10))]}
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (0, 0)


def test_dead_book_beside_a_real_bookie_is_still_counted():
    # The category is real -- other bookies price it -- so Polymarket's
    # empty book stays in the comparison instead of suppressing the market.
    props = {
        "polymarket": [dead_category("match_set_handicap", ("Alice -1.5", 1.01), ("Bob +1.5", 1.01))],
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70))],
        "ladbrokes": [category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10))],
    }
    counts, _ = count_and_describe(props, BOOKIES)
    assert (counts.realisable, counts.total) == (1, 1)


def test_placeholder_books_are_dead():
    assert _is_dead_book(0.98)  # 0.01@0.99
    assert _is_dead_book(1.0)  # no bid at all
    assert _is_dead_book(0.96)  # 0.02@0.98, the jittered form


def test_real_books_are_not_dead():
    assert not _is_dead_book(0.10)  # a normal moneyline
    assert not _is_dead_book(0.30)
    assert not _is_dead_book(0.85)  # wide, but with real money behind it


# -- count_and_describe: the swept count, plus a best-arb breadcrumb ----------


def test_moneyline_arb_gets_no_summary_and_no_count():
    # The moneyline is owned by the live poll, not the sweep: it never gets a
    # breadcrumb (that would duplicate the cell's live description) and never
    # contributes to the swept count either.
    props = {
        "sportsbet": [category("match_winner", ("Alice", 2.10), ("Bob", 1.70))],
        "ladbrokes": [category("match_winner", ("Alice", 1.70), ("Bob", 2.10))],
    }
    counts, summary = count_and_describe(props, BOOKIES)
    assert summary is None
    assert counts.total == 0


def test_non_moneyline_arb_is_described():
    # A set-handicap arb on two usable books: the breadcrumb names the
    # market, the book to back per leg, and the edge.
    props = {
        "sportsbet": [category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70))],
        "ladbrokes": [category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10))],
    }
    _counts, summary = count_and_describe(props, BOOKIES)
    assert summary is not None
    assert summary.align_key == "match_set_handicap"
    assert set(summary.leg_bookies) == {"sportsbet", "ladbrokes"}
    assert summary.edge > 0


def test_summary_points_at_the_non_moneyline_arb_and_ignores_the_moneyline():
    # Both markets arb, but the moneyline is owned by the live poll: only the
    # set-handicap counts (total == 1), and the breadcrumb points at it -- the
    # market the bare [n/m] otherwise couldn't identify.
    props = {
        "sportsbet": [
            category("match_winner", ("Alice", 2.10), ("Bob", 1.70)),
            category("match_set_handicap", ("Alice -1.5", 2.10), ("Bob +1.5", 1.70)),
        ],
        "ladbrokes": [
            category("match_winner", ("Alice", 1.70), ("Bob", 2.10)),
            category("match_set_handicap", ("Alice -1.5", 1.70), ("Bob +1.5", 2.10)),
        ],
    }
    counts, summary = count_and_describe(props, BOOKIES)
    assert counts.total == 1
    assert summary is not None and summary.align_key == "match_set_handicap"
