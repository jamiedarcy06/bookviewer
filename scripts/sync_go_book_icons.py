"""Bundle missing PickTheOdds book icons from its public static asset catalog."""
import concurrent.futures
import base64
import json
from pathlib import Path
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
UI = ROOT / 'backend/internal/httpapi/ui'


def main():
    mapping_path = UI / 'book-icons.js'
    mapping = json.loads(mapping_path.read_text(encoding='utf-8').split('const BookIcons=', 1)[1].strip().rstrip(';'))
    sources_path = UI / 'icons/sources.json'
    sources = json.loads(sources_path.read_text(encoding='utf-8'))
    for alias, canonical in {'ballybet': 'bally', 'onyxodds': 'onyx', 'underdogfantasy': 'underdog'}.items():
        mapping[alias] = mapping[canonical]
    with urllib.request.urlopen('http://127.0.0.1:4100/api/health', timeout=30) as response:
        books = json.load(response)['picktheodds_books']
    # Reuse public image responses already captured with the site's catalog.
    captured = {}
    for path in (ROOT / 'hars').glob('picktheodds.app*.har'):
        for entry in json.loads(path.read_text(encoding='utf-8'))['log']['entries']:
            url = entry['request']['url']
            content = entry['response']['content']
            if '/assets/betsites/icons/' in url and content.get('encoding') == 'base64' and content.get('text'):
                captured[url] = base64.b64decode(content['text'])

    domains = dict(item.split('=', 1) for item in '''18bet=18bet.com 1xbet=1xbet.com 3et=3et.com 888sport=888sport.com bet99=bet99.ca betcris=betcris.com betjack=betjack.com betly=betly.com betobet=betobet.com betopenly=betopenly.com betsafe=betsafe.com betsson=betsson.com betus=betus.com.pa betvictor=betvictor.com bodog=bodog.eu bookmaker=bookmaker.eu boomers=boomerssportsbook.com borgata=borgataonline.com bwin=bwin.com circa=circasports.com coinbase=coinbase.com coolbet=coolbet.com coral=coral.co.uk courtside=courtside.com cryptocom=crypto.com daznbet=daznbet.com desertdiamond=playdesertdiamond.com dogghouse=dogghouse.com eaglecasino=eaglecasinoandsports.com epickfantasy=epickfantasy.com everygame=everygame.eu fourwinds=fourwindscasino.com gemini=gemini.com goldennugget=goldennuggetcasino.com heritage=heritagesports.eu ibet=ibet.com jazzsports=jazzsports.ag justbet=justbet.co leovegas=leovegas.com lowvig=lowvig.ag mrgreen=mrgreen.com mybookie=mybookie.ag neobet=neobet.de northstarbets=northstarbets.ca ogcom=og.com overtimemarkets=overtimemarkets.xyz parimatch=parimatch.com parlayplay=parlayplay.io partypoker=partypoker.com playalberta=playalberta.ca playfallsview=playfallsview.com playnow=playnow.com primesports=primesports.com prolineplus=prolineplus.olg.ca propbuilder=propbuilder.com puntnow=punt.com resortsworld=rwbet.com robinhood=robinhood.com sharpag=sharp.ag shuffle=shuffle.com sportingbet=sportingbet.com sportsbettingag=sportsbetting.ag sportsinteraction=sportsinteraction.com sportzino=sportzino.com stake=stake.com stx=stxapp.io talksportbet=talksportbet.com thrillzz=thrillzz.com titanplay=titanplay.ca tonybet=tonybet.com tooniebet=tooniebet.com virginbet=virginbet.com wynn=wynnbet.com xbet=xbet.ag'''.split())
    for alias, canonical in {'betanouk':'betano', 'betriversalberta':'rivers', 'betrpicks':'betr', 'betwayca':'betway', 'betwayus':'betway', 'fanaticsmarkets':'fanatics', 'hardrockaz':'hardrock', 'hardrockfl':'hardrock', 'hardrockin':'hardrock', 'hardrockoh':'hardrock'}.items():
        mapping[alias] = mapping[canonical]
    domains['primesportsoh'] = domains['primesports']

    def download(book):
        key = book['id']
        if key in mapping:
            return None
        url = 'https://cdn.picktheodds.app/assets/betsites/icons/' + book['site'] + '.webp'
        try:
            data = captured.get(url)
            if data:
                if data[:4] != b'RIFF' or data[8:12] != b'WEBP':
                    raise ValueError('not a WebP image')
                filename = key + '.webp'
            else:
                domain = domains.get(key)
                if not domain:
                    raise ValueError('no known icon source')
                url = 'https://www.google.com/s2/favicons?domain=' + domain + '&sz=32'
                with urllib.request.urlopen(url, timeout=25) as response:
                    data = response.read()
                if not data.startswith(b'\x89PNG\r\n\x1a\n'):
                    raise ValueError('not a PNG image')
                filename = key + '.png'
            (UI / 'icons' / filename).write_bytes(data)
            return key, filename, url
        except Exception as error:
            print(key, error)
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for result in pool.map(download, books):
            if result:
                key, filename, url = result
                mapping[key] = filename
                sources[key] = url
    mapping_path.write_text("'use strict';\nconst BookIcons=" + json.dumps(mapping, sort_keys=True) + ';\n', encoding='utf-8')
    sources_path.write_text(json.dumps(sources, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    print(f"Bundled {len(mapping)} book IDs; missing: {[b['id'] for b in books if b['id'] not in mapping]}")


if __name__ == '__main__':
    main()
