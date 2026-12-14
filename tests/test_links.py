"""Regression tests for slugify() and both bookies' match_url(). slugify
was verified byte-for-byte against real search-indexed Pinnacle URLs, and
BetrClient.match_url against a real URL the user provided -- see
conversation history for both."""
import unittest
from datetime import datetime, timezone

from bookviewer.bookies.betfair import BetfairClient
from bookviewer.bookies.betr import BetrClient
from bookviewer.bookies.betright import BetrightClient
from bookviewer.bookies.crownbet import CrownbetClient
from bookviewer.bookies.palmerbet import PalmerbetClient
from bookviewer.bookies.picklebet import PicklebetClient
from bookviewer.bookies.pinnacle import PinnacleClient
from bookviewer.bookies.pointsbet import PointsbetClient
from bookviewer.bookies.sportsbet import SportsbetClient
from bookviewer.bookies.tab import TabClient
from bookviewer.bookies.tabtouch import TabtouchClient
from bookviewer.bookies.unibet import UnibetClient
from bookviewer.models import NormalizedEvent
from bookviewer.text_normalize import slugify


class TestSlugify(unittest.TestCase):
    def test_known_league_slugs(self):
        self.assertEqual(slugify("ATP Stuttgart - SF"), "atp-stuttgart-sf")
        self.assertEqual(slugify("ATP Challenger Campinas - R1"), "atp-challenger-campinas-r1")
        self.assertEqual(slugify("ITF Women Wuning - R16"), "itf-women-wuning-r16")

    def test_known_player_slugs(self):
        self.assertEqual(slugify("Alexander Bublik"), "alexander-bublik")
        self.assertEqual(slugify("Facundo Diaz Acosta"), "facundo-diaz-acosta")
        self.assertEqual(slugify("Roman Andres Burruchaga"), "roman-andres-burruchaga")

    def test_accents_stripped(self):
        self.assertEqual(slugify("Novak Đoković"), "novak-djokovic")


class TestPinnacleMatchUrl(unittest.TestCase):
    def test_builds_verified_pattern(self):
        event = NormalizedEvent(
            bookie="pinnacle",
            event_id="1631874571",
            sport="tennis",
            competition="ATP Stuttgart - SF",
            start_time=datetime(2026, 7, 18, tzinfo=timezone.utc),
            side_a="Alexander Bublik",
            side_b="Taylor Fritz",
            odds_a=1.9,
            odds_b=1.9,
        )
        url = PinnacleClient().match_url(event)
        self.assertEqual(
            url,
            "https://www.pinnacle.com/en/tennis/atp-stuttgart-sf/alexander-bublik-vs-taylor-fritz/1631874571/",
        )


class TestBetrMatchUrl(unittest.TestCase):
    def test_builds_url_matching_given_example(self):
        event = NormalizedEvent(
            bookie="betr",
            event_id="2128936",
            sport="tennis",
            competition="ATP Umag",
            start_time=datetime(2026, 7, 18, tzinfo=timezone.utc),
            side_a="Daniel Merida",
            side_b="Damir Dzumhur",
            odds_a=1.44,
            odds_b=2.75,
            region="Croatia",
        )
        url = BetrClient().match_url(event)
        self.assertEqual(
            url,
            "https://www.betr.com.au/sports/Tennis/104/Croatia/ATP-Umag/Daniel-Merida-v-Damir-Dzumhur/2128936/All-Markets",
        )

    def test_none_without_region(self):
        event = NormalizedEvent(
            bookie="betr",
            event_id="1",
            sport="tennis",
            competition="ATP Umag",
            start_time=datetime(2026, 7, 18, tzinfo=timezone.utc),
            side_a="A",
            side_b="B",
            odds_a=1.5,
            odds_b=2.5,
            region=None,
        )
        self.assertIsNone(BetrClient().match_url(event))


class TestBetrightMatchUrl(unittest.TestCase):
    def _event(self, **overrides) -> NormalizedEvent:
        event = dict(
            bookie="betright",
            event_id="2031470|409|102620",  # masterEventId|masterCategoryId|categoryId
            sport="tennis",
            competition="ITF W15 Kursumlijska Banja",
            start_time=datetime(2026, 7, 22, tzinfo=timezone.utc),
            side_a="Andrea Obradovic",
            side_b="Maria Golovina",
            odds_a=2.0,
            odds_b=1.8,
            region="Serbia",
        )
        event.update(overrides)
        return NormalizedEvent(**event)

    def test_builds_url_matching_given_example(self):
        """Reproduces the exact per-match URL the user supplied: the tournament
        path plus the "{sideA} v {sideB}" slug and the trailing masterEventId."""
        self.assertEqual(
            BetrightClient().match_url(self._event()),
            "https://www.betright.com.au/sport/tennis/104/serbia/409/"
            "itf-w15-kursumlijska-banja/102620/andrea-obradovic-v-maria-golovina/2031470",
        )

    def test_none_without_region(self):
        self.assertIsNone(BetrightClient().match_url(self._event(region=None)))

    def test_none_when_ids_not_packed(self):
        """An event_id missing the masterCategoryId/categoryId can't build the
        URL -- no link rather than a malformed one."""
        self.assertIsNone(BetrightClient().match_url(self._event(event_id="2031470")))


class TestSportsbetMatchUrl(unittest.TestCase):
    def test_builds_url_matching_captured_referer(self):
        """Verified against a real Referer header captured live for this
        exact match -- see docs/sportsbet.txt."""
        event = NormalizedEvent(
            bookie="sportsbet",
            event_id="10718612",
            sport="tennis",
            competition="ATP Umag",
            start_time=datetime(2026, 7, 19, tzinfo=timezone.utc),
            side_a="Daniel Merida",
            side_b="Damir Dzumhur",
            odds_a=1.39,
            odds_b=2.84,
        )
        url = SportsbetClient().match_url(event)
        self.assertEqual(
            url,
            "https://www.sportsbet.com.au/betting/tennis/atp-umag/daniel-merida-v-damir-dzumhur-10718612",
        )

    def test_builds_url_for_second_captured_match(self):
        event = NormalizedEvent(
            bookie="sportsbet",
            event_id="10718032",
            sport="tennis",
            competition="UTR Women Newport Beach USA",
            start_time=datetime(2026, 7, 19, tzinfo=timezone.utc),
            side_a="Veronica Miroshnichenko",
            side_b="Kate Mansfield",
            odds_a=1.08,
            odds_b=7.0,
        )
        url = SportsbetClient().match_url(event)
        self.assertEqual(
            url,
            "https://www.sportsbet.com.au/betting/tennis/utr-women-newport-beach-usa/"
            "veronica-miroshnichenko-v-kate-mansfield-10718032",
        )


class TestUnibetMatchUrl(unittest.TestCase):
    def test_builds_url_matching_the_confirmed_real_link(self):
        """Verified against a real URL the user opened for this exact match --
        which is also event 1028447839 in this app's own capture. Nothing but
        the event id goes into it: no slug, no competition, no live variant."""
        event = NormalizedEvent(
            bookie="unibet",
            event_id="1028447839",
            sport="tennis",
            competition="Challenger Qual. Bloomfield Hills",
            start_time=datetime(2026, 7, 20, tzinfo=timezone.utc),
            side_a="Dhakshineswar Suresh",
            side_b="Bruno Kuzuhara",
            odds_a=2.5,
            odds_b=1.5,
        )
        self.assertEqual(
            UnibetClient().match_url(event),
            "https://www.unibet.com.au/betting/sports/event/1028447839",
        )


class TestAflMatchUrls(unittest.TestCase):
    """Each AFL match_url reproduces the exact real page URL the user supplied
    for the same fixture (Melbourne v Geelong, round 20 2026) -- verified, not
    guessed. Only AFL is enabled per bookie; other unverified sports stay None."""

    @staticmethod
    def _event(**overrides) -> NormalizedEvent:
        event = dict(
            bookie="x",
            event_id="1",
            sport="afl",
            competition="AFL",
            start_time=datetime(2026, 7, 24, tzinfo=timezone.utc),
            side_a="Melbourne",
            side_b="Geelong Cats",
            odds_a=1.9,
            odds_b=1.9,
        )
        event.update(overrides)
        return NormalizedEvent(**event)

    def test_sportsbet(self):
        url = SportsbetClient().match_url(self._event(event_id="10703162"))
        self.assertEqual(
            url,
            "https://www.sportsbet.com.au/betting/australian-rules/afl/melbourne-v-geelong-cats-10703162",
        )

    def test_betfair(self):
        url = BetfairClient().match_url(self._event(event_id="1.260037817"))
        self.assertEqual(url, "https://www.betfair.com/exchange/plus/australian-rules/market/1.260037817")

    def test_pinnacle(self):
        url = PinnacleClient().match_url(
            self._event(
                event_id="1632613784",
                competition="Aussie Rules Football (AFL)",
                side_a="Melbourne Demons",
                side_b="Geelong Cats",
            )
        )
        self.assertEqual(
            url,
            "https://www.pinnacle.com/en/aussie-rules/aussie-rules-football-afl/"
            "melbourne-demons-vs-geelong-cats/1632613784/",
        )

    def test_betr(self):
        url = BetrClient().match_url(
            self._event(event_id="2128893", region="AFL", competition="AFL Premiership")
        )
        self.assertEqual(
            url,
            "https://www.betr.com.au/sports/Australian-Rules/101/AFL/AFL-Premiership/"
            "Melbourne-v-Geelong-Cats/2128893/All-Markets",
        )

    def test_betright(self):
        url = BetrightClient().match_url(
            self._event(
                event_id="2028827|43|79",  # masterEventId|masterCategoryId|categoryId
                region="Australia",
                side_b="Geelong",
            )
        )
        self.assertEqual(
            url,
            "https://www.betright.com.au/sport/australian-rules/101/australia/43/afl/79/"
            "melbourne-v-geelong/2028827",
        )

    def test_tab(self):
        url = TabClient().match_url(self._event(event_id="Melbourne v Geelong"))
        self.assertEqual(
            url,
            "https://www.tab.com.au/sports/betting/AFL%20Football/competitions/AFL/"
            "matches/Melbourne%20v%20Geelong",
        )

    def test_tabtouch(self):
        url = TabtouchClient().match_url(self._event(event_id="1025745521"))
        self.assertEqual(url, "https://www.tabtouch.mobi/tabtouch-sports/event/1025745521")

    def test_pointsbet(self):
        url = PointsbetClient().match_url(self._event(event_id="2814787"))
        self.assertEqual(url, "https://pointsbet.com.au/sports/aussie-rules/AFL/2814787")

    def test_picklebet(self):
        url = PicklebetClient().match_url(
            self._event(event_id="7ae6a925-74a7-4f73-bbbb-a758b4ddca5b")
        )
        self.assertEqual(
            url,
            "https://picklebet.com/en-au/sports/betting/match/"
            "7ae6a925-74a7-4f73-bbbb-a758b4ddca5b/all/",
        )

    def test_palmerbet(self):
        url = PalmerbetClient().match_url(
            self._event(event_id="f038ac4f-ff1a-78d3-1c1e-d5ccba6547cb")
        )
        self.assertEqual(
            url,
            "https://www.palmerbet.com/sports/australian-rules/AFL/Melbourne-v-Geelong-Cats/"
            "f038ac4f-ff1a-78d3-1c1e-d5ccba6547cb",
        )

    def test_crownbet(self):
        url = CrownbetClient().match_url(
            self._event(event_id="bd7df5b5-f027-5787-b35e-381fbe86d810")
        )
        self.assertEqual(url, "https://crownbet.com.au/sports/event/bd7df5b5-f027-5787-b35e-381fbe86d810")

    def test_non_afl_sports_stay_none_for_afl_only_bookies(self):
        """The bookies whose match_url is AFL-gated must not emit a link for
        an MLB/tennis event -- the URL shapes are unverified for those sports."""
        for client in (TabtouchClient(), PointsbetClient(), PicklebetClient(), CrownbetClient()):
            for sport in ("tennis", "mlb"):
                self.assertIsNone(client.match_url(self._event(sport=sport)))


if __name__ == "__main__":
    unittest.main()
