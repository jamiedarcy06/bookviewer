from scripts.verify_go_coverage import audit

NOW = 1794000000

def market():
    from datetime import datetime, timezone
    def at(delta):
        return datetime.fromtimestamp(NOW+delta, timezone.utc).isoformat()
    return {'id': 'm', 'key': 'nba_total_points', 'line': 220.5,
            'fixture': {'id': 'f', 'sport': 'nba', 'name_a': 'Boston Celtics', 'team_a': 'BOS',
                        'name_b': 'New York Knicks', 'team_b': 'NYK', 'start': at(3600)},
            'quotes': {'sportsbet': {'fixture': 'f', 'market': 'nba_total_points', 'line': 220.5,
                       'observed': at(-20), 'ev_eligible': True,
                       'legs': [{'odds': 1.9, 'levels': [{'odds': 1.9, 'stake': 25}]}, {'odds': 2.0}]}}}


def test_depth_unknown_and_age_are_explicit():
    report = audit([market()], {}, NOW)
    assert report['error_count'] == 0
    row = report['coverage'][0]
    assert row['depth_known'] == row['depth_unknown'] == 1
    assert row['quote_age_seconds']['max'] == 20


def test_semantics_freshness_and_depth_fail_independently():
    m = market(); q = m['quotes']['sportsbet']
    q['observed'] = '2020-01-01T00:00:00Z'
    q['line'] = 220
    q['legs'][0]['levels'][0]['odds'] = 2.1
    report = audit([m], {}, NOW)
    assert report['error_count'] == 4
    assert any('Stale' in e for e in report['errors'])
    assert any('Depth top' in e for e in report['errors'])


def test_successful_empty_and_not_loaded_differ():
    health = {'feeds': [{'venue': 'unibet', 'sport': 'nfl', 'last_success': '2026-11-07T00:00:00Z'},
                        {'venue': 'unibet', 'sport': 'ncaab', 'in_flight': True}]}
    from scripts.verify_go_coverage import timestamp
    report = audit([], health, timestamp('2026-11-07T00:01:00Z'))
    assert {r['sport']: r['status'] for r in report['coverage']} == {'ncaab': 'not_loaded', 'nfl': 'empty'}
