"""Premier League result identity and grading. No guesses for missing stats."""
from pathlib import Path
import json
import re
import unicodedata
from datetime import datetime


def _norm(name):
    text = ''.join(c for c in unicodedata.normalize('NFKD', name.lower().replace('&', ' and ')) if not unicodedata.combining(c))
    return ' '.join(re.sub(r'[^a-z0-9]', ' ', text).split())


_clubs = json.loads((Path(__file__).resolve().parents[1] / 'backend/internal/identity/epl_teams.json').read_text(encoding='utf-8'))
_lookup = {_norm(name): code for code, names in _clubs.items() for name in [code, *names]}


_ucl_clubs = json.loads((Path(__file__).resolve().parents[1] / 'backend/internal/identity/ucl_teams.json').read_text(encoding='utf-8'))
_ucl_lookup = {_norm(name): code for code, names in _ucl_clubs.items() for name in [code, *names]}
_laliga_clubs = json.loads((Path(__file__).resolve().parents[1] / 'backend/internal/identity/laliga_teams.json').read_text(encoding='utf-8'))
_laliga_lookup = {_norm(name): code for code, names in _laliga_clubs.items() for name in [code, *names]}
SOCCER = ('epl', 'ucl', 'laliga')

def team(name, sport="epl"):
    return {'ucl': _ucl_lookup, 'laliga': _laliga_lookup}.get(sport, _lookup).get(_norm(name or ''))


def scoreboard(event, sport="epl"):
    comps = event.get('competitions') or []
    if len(comps) != 1:
        return None
    comp = comps[0]
    sides = {}
    for c in comp.get('competitors', []):
        data = c.get('team', {})
        code = team(data.get('displayName'), sport) or team(data.get('name'), sport)
        if not code or c.get('homeAway') not in ('home', 'away'):
            return None
        sides[c['homeAway']] = (code, c)
    if len(sides) != 2 or sides['home'][0] == sides['away'][0]:
        return None
    typ = (comp.get('status') or event.get('status') or {}).get('type', {})
    status = 'final' if typ.get('completed') else 'scheduled'
    if typ.get('name') == 'STATUS_CANCELED':
        status = 'cancelled'
    scores, periods = {}, {}
    status_data = comp.get('status') or event.get('status') or {}
    detail = ' '.join(str(typ.get(k, '')) for k in ('name', 'detail', 'shortDetail')).lower()
    extra_time = int(status_data.get('period') or 0) > 2 or any(word in detail for word in ('extra time', 'penalt', 'shootout', '_aet', '_ot', '_pen'))
    missing_regulation = False
    for code, c in sides.values():
        try:
            scores[code] = float(c['score'])
        except (KeyError, TypeError, ValueError):
            return None
        ls = c.get('linescores') or []
        has_extra = extra_time or any(int(x.get('period') or 0) > 2 for x in ls) or c.get('shootoutScore') is not None
        # Require explicit numbered halves: never divide the final score.
        by_period = {int(x['period']): float(x['value']) for x in ls if x.get('period') in (1, 2) and x.get('value') is not None}
        if set(by_period) == {1, 2}:
            periods[code] = [by_period[1], by_period[2]]
        # UCL knockout games can continue beyond regulation. The ordinary 1X2,
        # goal totals and handicaps settle at 90 minutes, excluding shootouts.
        if has_extra:
            if set(by_period) == {1, 2}:
                scores[code] = by_period[1] + by_period[2]
            else:
                missing_regulation = True
    if missing_regulation:
        scores = {}
    return dict(sport=sport, espn_id=str(event['id']), start_ts=datetime.fromisoformat(event['date'].replace('Z', '+00:00')).timestamp(),
                home=sides['home'][0], away=sides['away'][0], scores=scores, periods=periods, status=status, players=None)


def settle(sport, market, outcome, result):
    if sport not in SOCCER:
        from bookviewer.ev_results import settle as legacy
        return legacy(sport, market, outcome, result)
    def answer(status, actual='', why=''):
        return dict(status=status, actual=actual, why=why)
    if not result or result.get('status') not in ('final', 'cancelled', 'canceled', 'abandoned'):
        return answer('pending', why='no final result yet')
    if result['status'] != 'final':
        return answer('void', why=result['status'])
    period = 'h1' if market.startswith(sport+'_h1_') else 'h2' if market.startswith(sport+'_h2_') else ''
    kind = market.removeprefix(sport+'_').removeprefix(period + '_' if period else '')
    scores = result.get('scores', {})
    if period:
        scores = {code: ps[0 if period == 'h1' else 1] for code, ps in result.get('periods', {}).items() if len(ps) == 2}
    home, away = result.get('home'), result.get('away')
    if home not in scores or away not in scores:
        return answer('unsettled', why='period scores missing')
    h, a = scores[home], scores[away]
    shown = f'{home} {h:g}-{a:g} {away}'
    if kind == 'result':
        picked = 'draw' if outcome.lower() in ('draw', 'tie', 'the draw') else team(outcome, sport)
        if picked not in (home, away, 'draw'):
            return answer('unsettled', why='outcome not resolved')
        winner = home if h > a else away if a > h else 'draw'
        return answer('won' if picked == winner else 'lost', shown)
    if kind == 'btts' and outcome.lower() in ('yes', 'no'):
        return answer('won' if ((h > 0 and a > 0) == (outcome.lower() == 'yes')) else 'lost', shown)
    ou = re.fullmatch(r'(?:(.+?) )?(Over|Under) ([+-]?\d+(?:\.\d+)?)', outcome)
    if kind in ('total_goals', 'team_total_goals') and ou:
        who, side, line = ou.groups()
        actual = h + a
        if kind == 'team_total_goals':
            code = team(who, sport)
            if code not in (home, away):
                return answer('unsettled', why='team unresolved')
            actual = scores[code]
        line = float(line)
        if (line * 2) % 1:
            return answer('unsettled', why='split Asian line not graded')
        win = actual > line if side == 'Over' else actual < line
        return answer('push' if actual == line else 'won' if win else 'lost', shown)
    spread = re.fullmatch(r'(.+?) ([+-]\d+(?:\.\d+)?)', outcome)
    if kind == 'line' and spread:
        who, line = spread.groups()
        code, line = team(who, sport), float(line)
        if code not in (home, away) or (line * 2) % 1:
            return answer('unsettled', why='team unresolved or split Asian line')
        diff = scores[code] - scores[away if code == home else home] + line
        return answer('push' if diff == 0 else 'won' if diff > 0 else 'lost', shown)
    return answer('unsettled', why='stat not supplied by the result source')
