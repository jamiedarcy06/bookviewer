"""Name normalization for cross-bookie matching.

Different bookies format the same player differently -- accents, a middle
name/second surname present on one side and not the other, doubles pairs
joined with '/', names truncated mid-word, and the same name transliterated
two ways. `name_tokens` reduces a side's display name to the set of
word-tokens involved so callers can compare by overlap rather than
requiring an exact string match.

`names_match` is the entry point matching.py and arb.py use to decide
whether two display names are the same side of the same fixture. Read its
docstring before loosening anything here: the comparison rules below are
individually permissive by design and it is `names_match`, not they, that
keeps them honest.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

# Letters that carry a genuine base-glyph modification rather than a
# combining diacritic -- NFKD does not decompose these (e.g. "Đoković"
# would otherwise silently lose its D), so they need an explicit map.
# Caught live: slugify("Novak Đoković") dropped the initial letter entirely
# before this was added.
_SPECIAL_CHARS = str.maketrans(
    {
        # "đ" needs the two-char "dj" -- the standard English
        # transliteration (e.g. "Đoković" -> "Djokovic"), confirmed by
        # checking it actually matches that transliterated form, not a bare "d".
        "đ": "dj", "Đ": "Dj",
        "ø": "o", "Ø": "O",
        "ł": "l", "Ł": "L",
        "ß": "ss",
        "æ": "ae", "Æ": "AE",
        "œ": "oe", "Œ": "OE",
    }
)


def _fold_diacritics(s: str) -> str:
    s = s.translate(_SPECIAL_CHARS)
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


# MLB team nicknames some bookies quote in a form the general token rules
# below can't bridge -- verified live against Kalshi's and TAB's own MLB
# boards. Two shapes hit this:
#
#   Kalshi: "A's" for the Athletics has no shared real word with "Athletics"
#   at all (tokens {"a","s"} vs {"athletics"}; the only possible pairing is
#   the bare initial "a" standing in for the whole word, which _player_match's
#   substantive-pairing guard correctly refuses -- the same guard that stops
#   an unrelated tennis name matching on a shared initial), and "WS" is an
#   acronym for "White Sox", not a truncation of either word, so
#   `_token_compatible`'s prefix/edit-distance rules (which cover truncation
#   and transliteration, not acronyms) never accept it.
#
#   TAB: the three multi-team cities are the only MLB sides TAB abbreviates
#   ("NY Yankees"/"NY Mets", "LA Dodgers"/"LA Angels", "Chicago WSox" -- every
#   single-team city, and the Cubs, it spells in full). Each abbreviates the
#   CITY ("NY"->"New York", "LA"->"Los Angeles") or clips the nickname
#   ("WSox"->"White Sox"), so the shortened token shares no prefix and is too
#   short for the single-edit fuzz -- "NY Yankees" pairs only "yankees" and,
#   needing every token of the shorter side accounted for, fails outright
#   against "New York Yankees" (verified live: these five sat unmatched while
#   every full-name city matched). A per-city token rewrite ("la"->"los
#   angeles") is unsafe -- "la" is a real token in tennis names ("Montes-De La
#   Torre") -- so like the Kalshi forms these are exact whole-phrase aliases.
#
# Rather than loosen any general token rule -- all exist to block real
# false-positive classes elsewhere -- these are hand-verified whole-phrase
# aliases, applied before any tokenizing: an exact normalized-string match
# only, so a token like "ws" or "la" can never leak into an unrelated
# comparison the way a general acronym/abbreviation rule would. Each maps onto
# the full name every other bookie uses, so the two LA (and two NY) sides stay
# distinct -- "los angeles dodgers" never matches "los angeles angels".
_TEAM_NAME_ALIASES = {
    "a s": "athletics",
    "chicago ws": "chicago white sox",
    "chicago wsox": "chicago white sox",
    "ny yankees": "new york yankees",
    "ny mets": "new york mets",
    "la dodgers": "los angeles dodgers",
    "la angels": "los angeles angels",
    # NFL: the same two multi-team-city abbreviations MLB needs, verified live
    # 2026-07-26 against TAB's NFL board ("LA Rams"/"LA Chargers"/"NY Giants"/
    # "NY Jets" where Sportsbet/Pinnacle spell the city in full). Whole-phrase
    # aliases carrying the nickname, so the two LA (and two NY) sides stay
    # distinct -- "los angeles rams" never matches "los angeles chargers".
    # Every single-team city TAB clips to the bare city ("New England",
    # "Green Bay", "Kansas City", "Las Vegas", ...) already matches the full
    # "{City} {Nickname}" name by token-subset, so only these four need an alias.
    "la rams": "los angeles rams",
    "la chargers": "los angeles chargers",
    "ny giants": "new york giants",
    "ny jets": "new york jets",
}


# AFL/NRL club names one bookie clips in a form the general token rules can't
# bridge (no shared prefix, too short or too far for the single-edit fuzz).
# Verified live 2026-07-24 against real splits on the boards: the same fixture
# sat on two Overview rows because these forms never matched.
#
# Two shapes, both canonicalising the variants onto ONE spelling for comparison
# only (no displayed name is ever rewritten -- callers keep raw side_a/side_b):
#
#   _TEAM_PHRASE_ALIASES collapses a multi-word name to its acronym, applied
#   BEFORE tokenising. Deliberately the long->short direction: expanding "gws"
#   to "greater western sydney" would inject a "sydney" token that then
#   over-matches a bookie's bare "Sydney" for the Swans (a real second AFL
#   Sydney side), so instead the long form drops down to "gws" and neither
#   carries a lone "sydney". "New Zealand Warriors"/"NZ Warriors" unify the same
#   way. Word-bounded so "new zealander"-style substrings can't be mangled.
#
#   _TEAM_TOKEN_ALIASES rewrites a single clipped token to the canonical word,
#   so one entry covers every fixture the club plays and either spelling of the
#   rest of the side (TAB's "Nth Qld"/"Wst Bulldogs", Betfair's "North Qld").
#   Each is an unambiguous abbreviation that collides with no real word in
#   another team, sport or player name here, so it can never merge two sides
#   ("wst"->"western" never touches "West Coast", which tokenises as "west").
_TEAM_PHRASE_ALIASES = (
    (re.compile(r"\bgreater western sydney\b"), "gws"),
    (re.compile(r"\bnew zealand\b"), "nz"),
)
_TEAM_TOKEN_ALIASES = {
    "nth": "north",
    "qld": "queensland",
    "wst": "western",
}


# Sized for a whole US board's labels (~100k distinct a cycle): at 4096 it
# thrashed and re-normalised every label every EV pass (2026-11-06).
@lru_cache(maxsize=1 << 18)
def normalize_text(s: str) -> str:
    # Punctuation becomes a SPACE, not nothing. Bookies disagree about whether
    # a compound name is hyphenated, spaced, or initialled -- "Reyes-Varela" /
    # "Reyes Varela", "Montes-De La Torre" / "Montes de la Torre", "N.Sriram
    # Balaji" / "N Sriram Balaji". Deleting the punctuation welded those into
    # single tokens ("reyesvarela", "nsriram") that could never line up with
    # the spaced spelling; splitting on it makes all three forms agree.
    s = _fold_diacritics(s)
    s = s.lower()
    s = re.sub(r"[^a-z0-9\s/]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    # Footy club-name canonicalisation (comparison only) -- phrase collapses
    # first, then single-token rewrites. Both are no-ops on the tennis/MLB
    # vocabulary (none of their tokens appear as keys), so this is free there.
    for pattern, repl in _TEAM_PHRASE_ALIASES:
        if pattern.search(s):
            s = pattern.sub(repl, s)
    tokens = s.split()
    if any(tok in _TEAM_TOKEN_ALIASES for tok in tokens):
        s = " ".join(_TEAM_TOKEN_ALIASES.get(tok, tok) for tok in tokens)
    return _TEAM_NAME_ALIASES.get(s, s)


# Per-side caches are sized well past a full board's distinct side names
# (~4.6k across every bookie's live tennis board, 2026-10): at the old 4096 they
# evicted mid-pass, so the matcher re-tokenized nearly every side every cycle.
@lru_cache(maxsize=32768)
def name_tokens(side_name: str) -> frozenset[str]:
    """All name-word tokens across every player on a side.

    Handles doubles (players joined by '/') and uses every word of each
    player's name -- not just the last one -- so a compound surname quoted
    in full by one bookie ("Daniel Merida Aguilar") and abbreviated by
    another ("Daniel Merida") still overlaps fully.
    """
    players = [p.strip() for p in normalize_text(side_name).split("/") if p.strip()]
    tokens: set[str] = set()
    for p in players:
        tokens.update(p.split())
    return frozenset(tokens)


@lru_cache(maxsize=32768)
def name_players(side_name: str) -> tuple[frozenset[str], ...]:
    """One token set per player on a side -- ("A / B" -> two sets).

    The per-player split is what `names_match` needs and `name_tokens`
    throws away: flattening a doubles side into one bag of tokens loses the
    fact that a given initial belongs to a *particular* player, which is
    exactly the confusion that let a singles match merge into a doubles one
    (see names_match)."""
    players = [p.strip() for p in normalize_text(side_name).split("/") if p.strip()]
    return tuple(frozenset(p.split()) for p in players)


@lru_cache(maxsize=32768)
def substantive_initials_mask(side_name: str) -> int:
    """Bitmask of the first characters of a side's substantive (2+ char)
    tokens -- a cheap NECESSARY condition for `names_match`, used by the
    matcher to discard almost every unrelated candidate pair with one integer
    AND instead of a full name comparison.

    Why it's exact (never rejects a real match): `_player_match` requires at
    least one substantive pairing -- two tokens both `_is_substantive` (2+
    chars) and `_token_compatible` -- and every compatible pair shares its
    first character (prefix and single-edit rules both demand it, and the
    umlaut collapse never touches the first letter). So if two sides share no
    first character among their 2+ char tokens, no player on one can match any
    player on the other. Caught live 2026-10-15: a full tennis board (~2.3k
    events, 16 books) spent ~6s per match cycle in 2.2M `_sides_match` calls,
    nearly all between unrelated fixtures inside tennis's 18h window."""
    mask = 0
    for player in name_players(side_name):
        for token in player:
            if len(token) >= 2:
                mask |= 1 << ord(token[0])
    return mask


# German/Nordic names reach us under two different ASCII conventions: the
# umlaut either transliterates ("Pörtner" -> "Poertner", "Müller" ->
# "Mueller", "Strömberg" -> "Stroemberg") or simply loses its diaeresis
# ("Portner" -- also what _fold_diacritics does to a name still spelled with
# the umlaut). Both spellings occur across these bookies for the same player,
# so tokens are compared with the digraph collapsed to the bare vowel, which
# maps all three forms onto one. Comparison only -- no displayed name is
# ever rewritten.
_UMLAUT_DIGRAPHS = (("oe", "o"), ("ue", "u"), ("ae", "a"))


@lru_cache(maxsize=8192)
def _collapse_umlauts(token: str) -> str:
    # Memoized: this sits in the innermost loop of the matcher (tens of
    # millions of calls per poll over a vocabulary of only a few thousand
    # distinct name tokens), and three str.replace passes each time made it
    # the single most expensive function in the whole match cycle.
    for digraph, bare in _UMLAUT_DIGRAPHS:
        token = token.replace(digraph, bare)
    return token


# Short tokens are excluded from single-edit matching entirely: at four
# characters a one-edit neighbourhood is dense enough to hold genuinely
# different names, and the tokens that most need protecting (initials) are
# shortest of all.
_FUZZY_MIN_LENGTH = 5


def _within_one_edit(a: str, b: str) -> bool:
    """Whether one substitution, insertion or deletion turns `a` into `b`.
    Short-circuits on length, so this never walks a full DP table."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if i == len(a):
        return True  # equal, or `b` has exactly one extra trailing character
    if len(a) == len(b):
        return a[i + 1 :] == b[i + 1 :]  # one substitution
    return a[i:] == b[i + 1 :]  # one insertion into `b`


def _token_compatible(a: str, b: str) -> bool:
    """Same identity, allowing one spelling to be a PREFIX of the other.

    This covers two situations that are really the same relation. A
    single-letter initial standing in for a full given name: Sportsbet, TAB
    and PointsBet quote doubles pairs (and some lower-tier singles players)
    as "H Y C Wong" / "Etcheverry T M" where other bookies spell it out
    ("Hong Yi Cody Wong"). And a genuinely *truncated* name: Betfair caps
    its runner names, so players arrive clipped mid-word -- "Mario Gonzalez
    Fernande(z)", "Inaki Montes-De La Torr(e)", "Sorribes To(rmo)" -- which
    an exact-token rule could never pair up either.

    On top of that, two long tokens are compatible if they differ by a
    single character edit -- the residue after the mechanical rules above,
    where a name has genuinely been transliterated differently rather than
    shortened: "Hennemann"/"Hennermann", "Anastasiia Sobolieva"/"Anastasiya
    Soboleva", "Rodero"/"Romero". Deliberately kept to the tightest form
    that clears those: both tokens at least `_FUZZY_MIN_LENGTH` characters,
    same first letter, edit distance 1. Wider transliterations that need 2+
    edits ("Alexander"/"Aleksandr", "Abedallah"/"Abdullah", "Pyotr"/"Petr")
    are left unmatched on purpose -- at that distance a rule general enough
    to catch them also starts pairing genuinely different surnames, and an
    unmatched fixture costs a comparison while a wrongly matched one puts
    two different matches' prices on the same row.

    NOTE this is deliberately permissive and is NOT safe on its own: a bare
    initial prefix-matches any name starting with that letter, so a side
    made mostly of initials can "match" an unrelated name outright. See
    `names_match`, which is what constrains it; don't compare whole names
    with this directly."""
    a, b = _collapse_umlauts(a), _collapse_umlauts(b)
    if a.startswith(b) or b.startswith(a):
        return True
    return (
        min(len(a), len(b)) >= _FUZZY_MIN_LENGTH
        and a[0] == b[0]
        and _within_one_edit(a, b)
    )


@lru_cache(maxsize=8192)
def _initials(tokens: frozenset[str]) -> frozenset[str]:
    """The set of first letters across a player's tokens -- the key to the
    fast reject in `_player_match`."""
    return frozenset(token[0] for token in tokens)


def _is_substantive(a: str, b: str) -> bool:
    """True when a pairing is between two real words rather than a bare
    initial standing in for a name. Only substantive pairings are evidence
    that two names refer to the same person -- see `names_match`."""
    return min(len(a), len(b)) >= 2


def _kuhn(
    tokens: list[str],
    large_list: list[str],
    match_of: dict[int, str],
    compatible,
    locked: frozenset[int],
) -> None:
    """Augment `match_of` (large index -> small token) with as many of
    `tokens` as possible, under `compatible`. Indices in `locked` are left
    alone -- that's how an earlier, higher-quality round of pairing is kept
    from being undone by a later, looser one."""

    def try_assign(token: str, visited: set[int]) -> bool:
        for i, candidate in enumerate(large_list):
            if i in visited or i in locked or not compatible(token, candidate):
                continue
            visited.add(i)
            if i not in match_of or try_assign(match_of[i], visited):
                match_of[i] = token
                return True
        return False

    for token in tokens:
        if token not in match_of.values():
            try_assign(token, set())


def _pair_tokens(small: frozenset[str], large: frozenset[str]) -> tuple[list[tuple[str, str]], int]:
    """Pair two token sets, returning (pairs, number_of_substantive_pairs).

    Done in two rounds, and the order matters. Round one pairs only real
    words with real words; round two fills whatever is left over using bare
    initials, without disturbing round one's pairs.

    A single-round maximum matching is not good enough here, because "a
    maximum matching" is not "the *right* maximum matching". Comparing
    {k, krawietz} with {k, krawietz}, a single round happily pairs
    krawietz->k and k->krawietz: complete, maximum, and entirely made of
    initial stand-ins, so a caller checking for real-word support sees none
    and rejects two names that are in fact identical. Caught live -- it
    dropped every doubles fixture where one bookie writes "K. Krawietz" and
    another "Krawietz K". Pairing real words first makes the degenerate
    crosswise option unreachable."""
    large_list = list(large)
    match_of: dict[int, str] = {}

    def substantive(a: str, b: str) -> bool:
        return _is_substantive(a, b) and _token_compatible(a, b)

    ordered = sorted(small, key=len, reverse=True)
    _kuhn(ordered, large_list, match_of, substantive, frozenset())
    substantive_count = len(match_of)
    _kuhn(ordered, large_list, match_of, _token_compatible, frozenset(match_of))
    return [(token, large_list[i]) for i, token in match_of.items()], substantive_count


def _max_bipartite_match(small: frozenset[str], large: frozenset[str]) -> int:
    return len(_pair_tokens(small, large)[0])


@lru_cache(maxsize=16384)
def token_overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Overlap coefficient: |matched pairs| / min(|a|,|b|), matched via
    `_token_compatible` rather than plain set intersection. 1.0 means the
    smaller set is fully accounted for in the larger one (handles truncated
    / compound names and single-letter initials) while still requiring
    every token of the shorter one to line up -- a lone shared token won't
    score 1.0 against a larger set.

    Cached: inputs are the interned frozensets `name_tokens` returns, and
    the overview re-runs matching from scratch every poll over a slowly-
    changing set of players, so the same token-set pairs recur constantly
    across the pairwise candidate scan and arb alignment. Pure function of
    its two args, so memoizing is transparent."""
    if not a or not b:
        return 0.0
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    return _max_bipartite_match(small, large) / len(small)


@lru_cache(maxsize=4096)
def slugify(text: str) -> str:
    """URL-slug a display name: lowercase, strip accents, non-alphanumeric
    runs collapsed to a single hyphen. Verified byte-for-byte against real
    Pinnacle URLs found via search (league and player slugs both) -- see
    conversation history for the specific examples checked."""
    text = _fold_diacritics(text).lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def _player_match(a: frozenset[str], b: frozenset[str]) -> bool:
    """Whether two single players' token sets name the same person.

    Every token of the shorter name must be accounted for in the longer one
    (the overlap-coefficient rule that lets "Daniel Merida" pair with
    "Daniel Merida Aguilar"), AND at least one of those pairings must be
    substantive rather than an initial standing in for a full name.

    That second condition is the load-bearing one. Without it, "Maria
    Timofeeva" matches "Etcheverry T M" perfectly -- maria->M, timofeeva->T,
    every token accounted for, overlap 1.00 -- because a bare initial
    prefix-matches any name starting with that letter. Caught live: it
    merged a women's singles match into an unrelated men's doubles match,
    putting two completely different fixtures' prices on one row. Requiring
    one real word to agree costs nothing legitimate ("H Y C Wong" still
    pairs with "Hong Yi Cody Wong" on the surname) and kills that whole
    class of coincidence."""
    if not a or not b:
        return False
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    # Fast reject before the O(V*E) pairing. Every rule in _token_compatible
    # -- prefix and single-edit alike -- requires both tokens to start with
    # the same letter (collapsing an umlaut digraph never changes the first
    # letter), so a token whose initial appears nowhere in the other name can
    # never be paired, and the full-coverage test below is already lost. The
    # overwhelming majority of candidate pairs are unrelated fixtures that
    # die here instead of running a bipartite match.
    if not _initials(small) <= _initials(large):
        return False
    pairs, substantive_count = _pair_tokens(small, large)
    return len(pairs) == len(small) and substantive_count >= 1


def _within_edits(a: str, b: str, max_edits: int) -> bool:
    """Whether `a` and `b` are within `max_edits` Levenshtein edits. Short
    strings only (name tokens), so a plain rolling DP with an early-out once a
    whole row exceeds the budget is more than fast enough -- this only runs in
    the loosened-given-name fallback, which is already gated hard (see
    _near_given_name / matching._corroborated_sides)."""
    if abs(len(a) - len(b)) > max_edits:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_best = cur[0]
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if cur[j] < row_best:
                row_best = cur[j]
        if row_best > max_edits:
            return False
        prev = cur
    return prev[-1] <= max_edits


def _common_prefix_len(a: str, b: str) -> int:
    n = 0
    for ca, cb in zip(a, b):
        if ca != cb:
            break
        n += 1
    return n


# Minimum length for a token to be eligible as a loosened given name -- keeps
# a 2-3 char coincidence (or an initial that slipped past _token_compatible)
# from ever reaching the near-match test below.
_NEAR_GIVEN_MIN_LENGTH = 4


def _near_given_name(a: str, b: str) -> bool:
    """Whether two tokens are the SAME given name spelled differently by two
    bookies -- a nickname/short form or a transliteration/typo.

    This is deliberately looser than `_token_compatible` (it accepts things a
    2+ edit apart) and is therefore NEVER safe on its own: it is only ever
    reached for the given-name token of a player whose SURNAME already matched
    exactly AND whose fixture's *other* side is a full strict match (see
    `_player_match_loose` and matching._corroborated_sides). That fixture-level
    corroboration is what makes it safe -- the same opponent can't be in two
    simultaneous matches -- so a looser given-name rule here can't merge two
    genuinely different players who happen to share a surname.

    Same first letter, both at least `_NEAR_GIVEN_MIN_LENGTH` long, and then
    either a >=3-char shared prefix (a short form: Caty/Catherine,
    Alex/Alejandro) or edit distance <=2 (a transliteration/typo:
    Siddhant/Siddanth, Abedallah/Abdullah). All four caught live 2026-07-26,
    each a fixture split across two Overview rows with disjoint bookie sets."""
    if len(a) < _NEAR_GIVEN_MIN_LENGTH or len(b) < _NEAR_GIVEN_MIN_LENGTH:
        return False
    if a[0] != b[0]:
        return False
    return _common_prefix_len(a, b) >= 3 or _within_edits(a, b, 2)


def _player_match_loose(a: frozenset[str], b: frozenset[str]) -> bool:
    """`_player_match` loosened on the GIVEN NAME only, anchored on an exact
    surname.

    Same full-coverage requirement as `_player_match` (every token of the
    shorter name accounted for in the longer), but a token may now be
    accounted for by `_near_given_name` -- a nickname or transliteration -- in
    addition to `_token_compatible`. To keep that honest, at least one pairing
    must be an EXACT equal substantive token (the surname), not merely
    compatible: this is the anchor that stops the looser given-name rule from
    pairing two different surnames. Callers MUST additionally require the
    fixture's other side to strict-match (see matching._corroborated_sides) --
    on its own this is far too permissive to compare whole fixtures with."""
    if not a or not b:
        return False
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    if not _initials(small) <= _initials(large):
        return False
    large_list = list(large)
    match_of: dict[int, str] = {}
    ordered = sorted(small, key=len, reverse=True)
    # Round 1: exact substantive equalities only -- the surname anchor(s).
    _kuhn(ordered, large_list, match_of,
          lambda x, y: x == y and _is_substantive(x, y), frozenset())
    if not match_of:
        return False
    # Round 2: fill the rest (the given name) with the usual compatibility OR
    # the loosened near-given-name rule, without disturbing the anchors.
    _kuhn(ordered, large_list, match_of,
          lambda x, y: _token_compatible(x, y) or _near_given_name(x, y), frozenset(match_of))
    return len(match_of) == len(small)


@lru_cache(maxsize=16384)
def names_match_given_loose(side_a: str, side_b: str) -> bool:
    """`names_match` with the given-name loosening of `_player_match_loose`.

    Structurally identical to `names_match` (same player-count guard, same
    per-player bipartite pairing) but each player is compared with
    `_player_match_loose` instead of `_player_match`. NOT a drop-in replacement
    for `names_match`: it is only meant for ONE side of a fixture whose other
    side already strict-matches -- matching._corroborated_sides enforces that,
    and the strict other side is the corroboration that makes this safe."""
    players_a, players_b = name_players(side_a), name_players(side_b)
    if not players_a or len(players_a) != len(players_b):
        return False
    if len(players_a) == 1:
        return _player_match_loose(players_a[0], players_b[0])
    unused = list(players_b)
    for player in players_a:
        for i, candidate in enumerate(unused):
            if _player_match_loose(player, candidate):
                unused.pop(i)
                break
        else:
            return False
    return True


@lru_cache(maxsize=16384)
def names_match(side_a: str, side_b: str) -> bool:
    """Whether two bookies' display names refer to the same side of a match.

    Compared player by player rather than as one flat bag of tokens, with
    two guards a flat comparison can't express:

      1. The two sides must field the SAME NUMBER of players. A singles side
         can never match a doubles side. Every bookie here marks a doubles
         pair with '/' (verified across the live schedule: of 327
         multi-bookie matched groups, exactly one disagreed on player count,
         and that one was the false merge described in `_player_match`).
      2. Each player must pair off with a distinct player on the other side,
         via `_player_match`. Doubles pairs are listed in either order
         ("A / B" vs "B / A"), so the pairing is a small bipartite matching
         rather than positional.

    Keeping players separate is what stops one player's initial from being
    "used up" satisfying a token that belongs to the other player."""
    players_a, players_b = name_players(side_a), name_players(side_b)
    if not players_a or len(players_a) != len(players_b):
        return False
    if len(players_a) == 1:
        return _player_match(players_a[0], players_b[0])

    unused = list(players_b)
    for player in players_a:
        for i, candidate in enumerate(unused):
            if _player_match(player, candidate):
                unused.pop(i)
                break
        else:
            return False
    return True
