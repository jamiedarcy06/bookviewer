from bookviewer import us_layout
from bookviewer.props import _LABELS, PLAYER_PROP_KEYS


def _section(key, label="", rows=None, subjects=None):
    rows = rows or [{"label": "x"}]
    return {"align_key": key, "label": label or key, "rows": rows, "subjects": subjects or [""] * len(rows)}


def test_every_aligned_us_key_has_a_named_group():
    for sport in us_layout.US_SPORTS:
        keys = [k for k in _LABELS if k.startswith(f"{sport}_")] + ["match_winner"]
        assert len(keys) > 10
        for key in keys:
            group, _ = us_layout.classify(sport, key)
            assert group != us_layout.GROUP_OTHER, (sport, key)
            if key in PLAYER_PROP_KEYS:
                assert group in ("player", us_layout.GROUP_SCORERS), key


def test_group_order_and_unmatched_last():
    keys = [
        "nfl_player_pass_yards", "fourcasters_only:foo", "nfl_first_scoring_play", "nfl_result_3way",
        "nfl_total_points", "nfl_h1_line", "nfl_line", "nfl_q1_moneyline", "nfl_h1_moneyline", "match_winner",
        "nfl_race_to_20", "nfl_race_to_3",
    ]
    out = us_layout.arrange("nfl", [_section(k, subjects=["Patrick Mahomes"]) for k in keys])
    assert [s["align_key"] for s in out] == [
        "match_winner", "nfl_h1_moneyline", "nfl_q1_moneyline", "nfl_line", "nfl_h1_line", "nfl_total_points",
        "nfl_result_3way", "nfl_first_scoring_play", "nfl_race_to_3", "nfl_race_to_20",
        "nfl_player_pass_yards", "fourcasters_only:foo",
    ]
    assert out[0]["group"] == "Moneyline" and out[-1]["group"] == us_layout.GROUP_OTHER
    assert all("subjects" not in s for s in out)


def test_player_props_split_by_player():
    yards = _section(
        "nfl_player_pass_yards", "Player Passing Yards",
        rows=[{"label": "Josh Allen Over 249.5"}, {"label": "Patrick Mahomes Over 259.5"}],
        subjects=["Josh Allen", "Patrick Mahomes"],
    )
    tds = _section(
        "nfl_player_pass_tds", "Player Passing Touchdowns",
        rows=[{"label": "P. Mahomes Over 1.5"}], subjects=["P. Mahomes"],
    )
    out = us_layout.arrange("nfl", [tds, yards])
    assert [(s["group"], s["label"]) for s in out] == [
        ("Josh Allen", "Passing Yards"),
        ("Patrick Mahomes", "Passing Yards"),
        ("Patrick Mahomes", "Passing Touchdowns"),
    ]
    assert len({s["key"] for s in out}) == 3
    assert all(s["group_kind"] == "player" for s in out)
