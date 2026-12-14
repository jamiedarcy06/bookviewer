from research.epl import settle, scoreboard, team


def result(h=2, a=1):
    return dict(status='final', home='MCI', away='FUL', scores={'MCI': h, 'FUL': a}, periods={'MCI': [1, h-1], 'FUL': [0, a]})


def test_three_way_result_and_exact_team_identity():
    assert team('Man City') == 'MCI'
    assert team('Manchester United FC (Women)') is None
    assert team('United') is None
    assert settle('epl', 'epl_result', 'Draw', result(1, 1))['status'] == 'won'
    assert settle('epl', 'epl_result', 'Manchester City', result(1, 1))['status'] == 'lost'
    assert settle('epl', 'epl_result', 'Fulham', result(1, 2))['status'] == 'won'
    assert settle('epl', 'epl_h1_result', 'Manchester City', result())['status'] == 'won'
    assert settle('epl', 'epl_h2_result', 'Draw', result(2, 1))['status'] == 'won'


def test_goal_lines_pushes_btts_and_missing_stats():
    assert settle('epl', 'epl_total_goals', 'Over 2.5', result())['status'] == 'won'
    assert settle('epl', 'epl_total_goals', 'Over 3', result())['status'] == 'push'
    assert settle('epl', 'epl_line', 'Manchester City -1.5', result())['status'] == 'lost'
    assert settle('epl', 'epl_line', 'Fulham +1', result())['status'] == 'push'
    assert settle('epl', 'epl_line', 'Fulham +1.25', result())['status'] == 'unsettled'
    assert settle('epl', 'epl_btts', 'Yes', result())['status'] == 'won'
    assert settle('epl', 'epl_h1_btts', 'No', result())['status'] == 'won'
    assert settle('epl', 'epl_team_total_goals', 'FUL Over 0.5', result())['status'] == 'won'
    assert settle('epl', 'epl_total_corners', 'Over 9.5', result())['status'] == 'unsettled'
    no_half = result(); no_half['periods'] = {}
    assert settle('epl', 'epl_h1_total_goals', 'Over 0.5', no_half)['status'] == 'unsettled'


def test_espn_scoreboard_and_no_invented_half_scores():
    e = dict(id='1', date='2026-11-21T12:30:00Z', status={'type': {'completed': True}}, competitions=[{'competitors': [
        dict(homeAway='home', team={'displayName': 'Manchester City'}, score='2'),
        dict(homeAway='away', team={'displayName': 'Fulham'}, score='1')]}])
    r = scoreboard(e)
    assert r['home'] == 'MCI' and r['away'] == 'FUL' and r['scores']['MCI'] == 2
    assert r['periods'] == {}
    assert settle('epl', 'epl_result', 'Manchester City', r)['status'] == 'won'


def test_ucl_club_scope_and_regulation_grading():
    assert team('BV Borussia 09 Dortmund', 'ucl') == 'BVB'
    assert team('Arsenal Women', 'ucl') is None
    assert team('Bayern Munich') is None
    r = dict(status='final', home='ARS', away='BVB', scores={'ARS': 2, 'BVB': 1}, periods={'ARS': [1, 1], 'BVB': [0, 1]})
    assert settle('ucl', 'ucl_result', 'Arsenal FC', r)['status'] == 'won'
    assert settle('ucl', 'ucl_h2_result', 'Draw', r)['status'] == 'won'
    assert settle('ucl', 'ucl_total_goals', 'Over 2.5', r)['status'] == 'won'
    event = dict(id='ucl1', date='2026-11-24T20:00:00Z', status={'type': {'completed': True}}, competitions=[{'competitors': [
        dict(homeAway='home', team={'displayName': 'Arsenal'}, score='2'),
        dict(homeAway='away', team={'displayName': 'Borussia Dortmund'}, score='1')]}])
    parsed = scoreboard(event, 'ucl')
    assert parsed['sport'] == 'ucl' and parsed['away'] == 'BVB'


def test_ucl_extra_time_uses_regulation_halves_and_never_the_penalty_score():
    event = dict(id='knockout', date='2026-11-24T20:00:00Z', status={'period': 4, 'type': {'completed': True, 'detail': 'Final after extra time'}}, competitions=[{'competitors': [
        dict(homeAway='home', team={'displayName': 'Arsenal'}, score='3', linescores=[{'period': 1, 'value': 1}, {'period': 2, 'value': 0}, {'period': 3, 'value': 1}, {'period': 4, 'value': 1}]),
        dict(homeAway='away', team={'displayName': 'Borussia Dortmund'}, score='2', linescores=[{'period': 1, 'value': 0}, {'period': 2, 'value': 1}, {'period': 3, 'value': 0}, {'period': 4, 'value': 1}])]}])
    parsed = scoreboard(event, 'ucl')
    assert parsed['scores'] == {'ARS': 1, 'BVB': 1}
    assert settle('ucl', 'ucl_result', 'Draw', parsed)['status'] == 'won'
    assert settle('ucl', 'ucl_total_goals', 'Over 2.5', parsed)['status'] == 'lost'
    for side in event['competitions'][0]['competitors']:
        side.pop('linescores')
    assert settle('ucl', 'ucl_result', 'Arsenal', scoreboard(event, 'ucl'))['status'] == 'unsettled'
