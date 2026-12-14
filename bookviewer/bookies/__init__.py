"""Registry of available bookie clients.

To add a new bookmaker: write a BookieClient subclass in its own module
here, then add it to ALL_CLIENTS below. Nothing else in the app references
bookies by name.
"""
from .base import BookieClient
from .bet365 import Bet365Client
from .betfair import BetfairClient
from .betr import BetrClient
from .betright import BetrightClient
from .crownbet import CrownbetClient
from .fourcasters import FourcastersClient
from .goldenbet import GoldenBetClient
from .kalshi import KalshiClient
from .ladbrokes import LadbrokesClient
from .novig import NovigClient
from .palmerbet import PalmerbetClient
from .pascal import PascalClient
from .picklebet import PicklebetClient
from .pinnacle import PinnacleClient
from .playup import PlayupClient
from .pointsbet import PointsbetClient
from .polymarket import PolymarketClient
from .polymarket_us import PolymarketUsClient
from .predictfun import PredictfunClient
from .sportsbet import SportsbetClient
from .tab import TabClient
from .tabtouch import TabtouchClient
from .tradiebet import TradiebetClient
from .unibet import UnibetClient

# Column order in the overview grid follows this list's order. To park a
# book without deregistering its client code, add its name to
# web.py::DISABLED_BOOKIES instead of removing it from this list.
ALL_CLIENTS: list[type[BookieClient]] = [
    PolymarketClient,
    PolymarketUsClient,
    KalshiClient,
    BetfairClient,
    PinnacleClient,
    # US-sports exchanges ported from the predictfun app (NBA/NFL only).
    NovigClient,
    PascalClient,
    PredictfunClient,
    FourcastersClient,
    Bet365Client,
    BetrClient,
    BetrightClient,
    CrownbetClient,
    GoldenBetClient,
    LadbrokesClient,
    PalmerbetClient,
    PicklebetClient,
    PlayupClient,
    PointsbetClient,
    SportsbetClient,
    TabClient,
    TabtouchClient,
    TradiebetClient,
    UnibetClient,
]

__all__ = [
    "BookieClient",
    "Bet365Client",
    "CrownbetClient",
    "GoldenBetClient",
    "PinnacleClient",
    "BetfairClient",
    "BetrClient",
    "BetrightClient",
    "KalshiClient",
    "LadbrokesClient",
    "PalmerbetClient",
    "PicklebetClient",
    "PlayupClient",
    "PointsbetClient",
    "PolymarketClient",
    "PolymarketUsClient",
    "SportsbetClient",
    "TabClient",
    "TabtouchClient",
    "TradiebetClient",
    "UnibetClient",
    "NovigClient",
    "PascalClient",
    "PredictfunClient",
    "FourcastersClient",
    "ALL_CLIENTS",
]
