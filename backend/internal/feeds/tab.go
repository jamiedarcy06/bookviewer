package feeds

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/transport"
	"errors"
	"bookviewer/internal/identity"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/url"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"
)

type TAB struct {
	HTTP
	cards cardCache
	// Akamai block backoff, shared by every sport (one IP, one block).
	mu           sync.Mutex
	blockedUntil time.Time
	loaded       bool
	now          func() time.Time
	// PauseFile keeps the pause across restarts (a restart must not probe a
	// banned IP early). Empty = in memory only.
	PauseFile string
	// Session is the Chrome-earned Akamai session (tab_gate.go) its
	// scheduler was configured with (Session.Configure). Nil = the old
	// cookie-handshake path, which Akamai refuses from this IP since
	// 2026-12-08 evening.
	Session *TABSession
	// idleUntil: a sport whose last pass found nothing to price is not
	// listed again until then (tabIdlePoll).
	idleUntil map[string]time.Time
	// served counts API answers since the last pause (tabSessionBudget).
	served int
}

// TAB's Akamai blocks this IP for ~1h after ~1000 requests, however slowly
// they come: 950 at 30/min, 980 at 8/min, 969 at 6/min (2026-12-08/09). So
// the feed stops itself short of it: after tabSessionBudget answers it rests
// tabRestPause (the same hour a block costs, without tripping the block --
// which also locks the user's own browser out of TAB and may escalate).
var tabSessionBudget = 850

const tabRestPause = time.Hour

// TAB's Akamai blocked this IP outright from 2026-12-08 ~12:32 AEDT: the Go
// client 403'd after every handshake, plain curl was tarpitted (TLS up, no
// reply), and a real headed Chrome on a fresh profile got TAB's own "Something
// went wrong" page with every API call failing. Polling it every 2 min per
// sport (each failure also restarting the session) only entrenches it, and the
// scheduler Cooldown it used held queued requests, so fetches sat in flight
// for 5-15 min. A handshake that still 403s now parks the feed: every call
// (board, tennis, and the SGM pricer via Blocked/NoteBlock) fails at once for
// 24h, then ONE probe; still 403 = another 24h (user's call 2026-12-08: no TAB
// requests until the ban lapses, check once a day). The pause is saved to
// PauseFile so a restart doesn't probe early.
//
// Since 2026-12-08 23:00 (user: "fix" after the second block of the day) the
// probe is hourly: it is one Chrome page load (TABSession), what a person
// checking the site does, and the day's first block lifted in < 10h. The
// block is on VOLUME (a Chrome session lasted 32 min at ~0.5 req/s, ~950
// requests), so TAB now polls each sport every tabPoll with fewer cards a
// pass, behind a 6s scheduler gap (cmd/bookviewer): <= 10 req/min total,
// a third of what tripped it.
const tabBlockPause = time.Hour

// tabPoll is the pause between one sport's completed TAB passes (the service
// default is 30s; with 8 sports that alone was most of the volume).
const tabPoll = 2 * time.Minute

func (*TAB) PollInterval() time.Duration { return tabPoll }

func (t *TAB) clock() time.Time {
	if t.now != nil {
		return t.now()
	}
	return time.Now()
}

// load reads PauseFile once; t.mu held.
func (t *TAB) load() {
	if t.loaded {
		return
	}
	t.loaded = true
	if t.PauseFile == "" {
		return
	}
	raw, err := os.ReadFile(t.PauseFile)
	if err != nil {
		return
	}
	var saved struct {
		Until time.Time `json:"until"`
	}
	if json.Unmarshal(raw, &saved) == nil && saved.Until.After(t.blockedUntil) {
		t.blockedUntil = saved.Until
	}
}

// save writes the pause; t.mu held.
func (t *TAB) save() {
	if t.PauseFile == "" {
		return
	}
	raw, _ := json.Marshal(map[string]any{"until": t.blockedUntil.UTC()})
	tmp := t.PauseFile + ".tmp"
	if os.WriteFile(tmp, raw, 0o644) == nil {
		_ = os.Rename(tmp, t.PauseFile)
	}
}

func (t *TAB) parked() (time.Time, bool) {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.load()
	return t.blockedUntil, t.clock().Before(t.blockedUntil)
}

// Blocked reports the pause for TAB requests made outside this feed (SGM).
func (t *TAB) Blocked() (time.Time, bool) { return t.parked() }

// NoteBlock parks the feed after a 403 that survived the handshake.
func (t *TAB) NoteBlock() {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.load()
	now := t.clock()
	if now.Before(t.blockedUntil) {
		return // another sport already parked this block
	}
	t.served = 0
	t.blockedUntil = now.Add(tabBlockPause)
	t.save()
	log.Printf("tab: Akamai 403 after handshake, no TAB requests until %s", t.blockedUntil.Format(time.RFC3339))
}

func (t *TAB) noteOK() {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.load()
	now := t.clock()
	if !t.blockedUntil.IsZero() && !now.Before(t.blockedUntil) {
		t.blockedUntil = time.Time{}
		if t.PauseFile != "" {
			_ = os.Remove(t.PauseFile)
		}
	}
	t.served++
	if t.served >= tabSessionBudget && !now.Before(t.blockedUntil) {
		t.served = 0
		t.blockedUntil = now.Add(tabRestPause)
		t.save()
		log.Printf("tab: %d requests served, resting until %s (Akamai blocks ~1000)", tabSessionBudget, t.blockedUntil.Format(time.RFC3339))
	}
}

func (*TAB) Name() string { return "tab" }

// TABHeaders are a Chrome page's fetch to TAB's API (since 2026-12-08: the
// requests ride a Chrome-earned session over Chrome's TLS profile, and the
// pass supplies the UA it was earned with; transport.UseChromeTLS). The
// pre-Chrome Firefox header set is tabFirefoxHeaders.
func TABHeaders() map[string]string {
	return map[string]string{
		"Accept":          "application/json, text/plain, */*",
		"Accept-Language": "en-US,en;q=0.9",
		"Accept-Encoding": "gzip, deflate, br, zstd",
		"User-Agent":      "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
		"Origin":          "https://www.tab.com.au",
		"Referer":         "https://www.tab.com.au/",
		"Sec-Fetch-Dest":  "empty",
		"Sec-Fetch-Mode":  "cors",
		"Sec-Fetch-Site":  "same-site",
		"Priority":        "u=1, i",
	}
}

// tabFirefoxHeaders preserves the default HTTP headers of the working Python
// Firefox transport as well as its explicit overrides. Omitting those defaults
// leaves the API returning 403 even after its handshake cookies are sent
// (verified 2026-11-09: without defaults 403/403/403, with them 403/200/200).
func tabFirefoxHeaders() map[string]string {
	return map[string]string{
		"Accept":                    "application/json, text/plain, */*",
		"Accept-Language":           "en-US,en;q=0.9",
		"Accept-Encoding":           "gzip, deflate, br, zstd",
		"User-Agent":                "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:152.0) Gecko/20100101 Firefox/152.0",
		"Origin":                    "https://www.tab.com.au",
		"Referer":                   "https://www.tab.com.au/",
		"Upgrade-Insecure-Requests": "1",
		"Sec-Fetch-Dest":            "document",
		"Sec-Fetch-Mode":            "navigate",
		"Sec-Fetch-Site":            "none",
		"Sec-Fetch-User":            "?1",
		"Priority":                  "u=0, i",
		"Te":                        "trailers",
	}
}

func tab403(err error) bool {
	return err != nil && (strings.Contains(err.Error(), "HTTP 403:") || errors.Is(err, transport.ErrNoBrowserPass))
}

// get reads one TAB API document. With a Session: earn/renew the Chrome
// session first, and on a 403 renew it once and retry; only a 403 Chrome
// itself gets (ErrTABBlocked) parks the feed.
func (t *TAB) get(ctx context.Context, path string, out any) (time.Time, error) {
	if until, ok := t.parked(); ok {
		return time.Time{}, fmt.Errorf("TAB 403 (Akamai block): paused until %s", until.UTC().Format(time.RFC3339))
	}
	if t.Session == nil {
		return t.getHandshake(ctx, path, out)
	}
	if err := t.Session.Ensure(ctx); err != nil {
		if errors.Is(err, ErrTABBlocked) {
			t.NoteBlock()
		}
		return time.Time{}, fmt.Errorf("TAB session: %w", err)
	}
	var at time.Time
	var err error
	for i := 0; i < 2; i++ {
		gen, _, _ := t.Session.Pass.State()
		at, err = t.HTTP.get(ctx, path, out)
		if err == nil {
			t.noteOK()
			return at, nil
		}
		if !tab403(err) || i == 1 {
			break
		}
		if e := t.Session.Rejected(ctx, gen); e != nil {
			if errors.Is(e, ErrTABBlocked) {
				t.NoteBlock()
			}
			return at, fmt.Errorf("%v (renewing TAB session: %w)", err, e)
		}
	}
	return at, err
}

// getHandshake is the pre-Chrome path: the API's first 403 sets its one-hour
// session cookies. Retry only this documented handshake, at most twice.
func (t *TAB) getHandshake(ctx context.Context, path string, out any) (time.Time, error) {
	var at time.Time
	var err error
	for i := 0; i < 3; i++ {
		at, err = t.HTTP.get(ctx, path, out)
		if err == nil {
			t.noteOK()
			return at, nil
		}
		if !strings.Contains(err.Error(), "HTTP 403:") {
			return at, err
		}
	}
	// Still 403 after the handshake: drop the session and park the feed.
	t.S.ResetCookies(path)
	t.NoteBlock()
	return at, err
}
// tabIdlePoll: an empty sport is re-listed this often, not every tabPoll.
// TAB's Akamai blocks the IP after ~1000 requests however slowly they come
// (2026-12-08: ~950 at 30/min, ~980 at 8/min, each then ~1h blocked), and a
// third of the budget went on listings of sports with nothing in the horizon.
const tabIdlePoll = 15 * time.Minute

func (t *TAB) Fetch(ctx context.Context, sport string) (domain.Batch, error) {
	now := t.clock()
	t.mu.Lock()
	idle := now.Before(t.idleUntil[sport])
	t.mu.Unlock()
	if idle {
		return domain.Batch{Venue: t.Name(), Sport: sport, At: now.UTC(), Partial: true}, nil
	}
	b, err := t.fetch(ctx, sport)
	if err == nil {
		t.mu.Lock()
		if t.idleUntil == nil {
			t.idleUntil = map[string]time.Time{}
		}
		if len(b.Fixtures) == 0 {
			t.idleUntil[sport] = now.Add(tabIdlePoll)
		} else {
			delete(t.idleUntil, sport)
		}
		t.mu.Unlock()
	}
	return b, err
}

func (t *TAB) fetch(ctx context.Context, sport string) (domain.Batch, error) {
	if sport == "tennis" {
		return t.fetchTennis(ctx)
	}
	root := "https://api.beta.tab.com.au/v1/tab-info-service/sports/"
	if auFamily(sport) == "basketball" {
		root += "Basketball"
	} else {
		root += "American%20Football"
	}
	if domain.IsSoccer(sport) {
		root = "https://api.beta.tab.com.au/v1/tab-info-service/sports/Soccer"
	}
	root += "/competitions/" + url.PathEscape(map[string]string{"epl": "English Premier League", "ucl": "UEFA Champions League", "laliga": "Spanish Primera Division", "nba": "NBA", "nfl": "NFL", "ncaab": "NCAA Basketball", "ncaaf": "College Football"}[sport]) + "/matches"
	var body Object
	at, err := t.get(ctx, root+"?jurisdiction=NSW", &body)
	if err != nil {
		return domain.Batch{}, err
	}
	b := domain.Batch{Venue: t.Name(), Sport: sport, At: at, Partial: true}
	fs := []domain.Fixture{}
	for _, x := range arr(body["matches"]) {
		stub := obj(x)
		start := stamp(stub["startTime"])
		if start.IsZero() || !start.After(at) || start.After(at.Add(domain.Horizon(sport))) || boolean(stub["inPlay"]) {
			continue
		}
		id := str(stub["name"])
		// TAB's card is fetched before its teams are resolved, so the
		// college power gate (identity.PowerGame) runs on the listing name
		// here: skip only when both sides resolve and neither is power.
		if a, b, ok := strings.Cut(id, " v "); ok {
			if ca, cb := identity.Resolve(sport, a), identity.Resolve(sport, b); ca != "" && cb != "" && !identity.PowerGame(sport, ca, cb) {
				continue
			}
		}
		fs = append(fs, domain.Fixture{ID: id, Start: start})
	}
	// Cards per pass (was 8 / soccer 18 until the 2026-12-08 volume block):
	// the soonest 2 are pinned, the rest rotate.
	// The budget allows for the 6s scheduler gap shared by every sport; a
	// card is kept 10 min (not 5) so the rotation outlives the slower pace.
	limit, budget := 4, 90*time.Second
	if domain.IsSoccer(sport) {
		limit, budget = 6, 120*time.Second
	}
	t.cards.setMaxAge(10 * time.Minute)
	detailCtx, cancel := context.WithTimeout(ctx, budget)
	defer cancel()
	chosen := t.cards.chooseLimit(t.Name(), sport, fs, limit, 2)
	attempted := 0
	defer func() { t.cards.finish(sport, len(chosen), 2, attempted) }()
	for _, stub := range chosen {
		if detailCtx.Err() != nil {
			acquisitionWarning(&b, detailCtx.Err())
			break
		}
		attempted++
		var card Object
		read, err := t.get(detailCtx, root+"/"+url.PathEscape(stub.ID)+"?jurisdiction=NSW", &card)
		if err != nil {
			acquisitionWarning(&b, err)
			continue
		}
		f, ok := tabFixture(sport, card)
		if !ok || !eligible(f, read) {
			continue
		}
		t.cards.put(sport, f, parseTAB(f, card, read), read, true)
	}
	return t.cards.batch(b), nil
}
func tabFixture(sport string, card Object) (domain.Fixture, bool) {
	names := map[string]string{}
	for _, x := range arr(card["contestants"]) {
		c := obj(x)
		names[str(c["position"])] = str(c["name"])
	}
	for _, x := range arr(card["markets"]) {
		m := obj(x)
		if m["betOption"] == "Head To Head" {
			for _, px := range arr(m["propositions"]) {
				p := obj(px)
				names[str(p["position"])] = str(p["name"])
			}
		}
	}
	f, ok := fixture(sport, str(card["name"]), names["HOME"], names["AWAY"], stamp(card["startTime"]))
	f.Live = boolean(card["inPlay"])
	return f, ok
}
func parseTAB(f domain.Fixture, card Object, at time.Time) []domain.Quote {
	// TAB's NFL scorer list says SURNAME First (TEAM), while O/U props
	// use F Surname. Resolve only a unique full name on this same card.
	// Basketball's N+ markets give "Anthony Black (ORL)" while its O/U and
	// ladder markets say "Ant Black" / "A Caruso" (caught live 2026-11-11).
	roster := map[string]bool{}
	for _, mx := range arr(card["markets"]) {
		for _, px := range arr(obj(mx)["propositions"]) {
			label := str(obj(px)["name"])
			if who, ok := tabFullPlayer(label); ok {
				roster[who] = true
			} else if auFamily(f.Sport) == "basketball" && tabTeamTagged.MatchString(label) {
				roster[identity.Player(auSuffix.ReplaceAllString(label, ""))] = true
			}
		}
	}
	teams := map[string]string{}
	for _, x := range arr(card["contestants"]) {
		c := obj(x)
		teams[str(c["position"])] = str(c["name"])
	}
	out := []domain.Quote{}
	for _, x := range arr(card["markets"]) {
		m := obj(x)
		if m["isOpen"] == false {
			continue
		}
		name := str(m["betOption"])
		key, hint, n := auMarket(f, "tab", name)
		if strings.Contains(key, "_team_") {
			if strings.Contains(name, "Home") {
				hint = teams["HOME"]
			} else if strings.Contains(name, "Away") {
				hint = teams["AWAY"]
			}
		}
		sels := []auSelection{}
		for _, px := range arr(m["propositions"]) {
			p := obj(px)
			if p["isOpen"] == false {
				continue
			}
			raw := str(p["name"])
			label := raw
			if strings.Contains(key, "_player_") {
				// "Ant Black Double-Double": the contract is the market's.
				label = tabPlayerLabel(tabDoubleSuffix.ReplaceAllString(label, ""), roster)
			}
			leg := priceLeg(label, num(p["returnWin"]))
			leg.VenueMarket, leg.VenueSelection = name, raw
			leg = sgmRef(leg, str(p["id"]))
			sels = append(sels, auSelection{Label: label, Leg: leg})
		}
		out = append(out, auQuotes(f, key, hint, n, sels, at)...)
	}
	return uniqueQuotes(out)
}

// Two-letter capitalized given names (DJ Moore, TJ Hockenson) also occur in
// ordinary first-name order. They are not evidence of a surname-first label.
var tabSurnameFirst = regexp.MustCompile(`^([A-Z][A-Z'-]{2,}) ([A-Za-z][A-Za-z' .-]*)$`)

// A basketball N+ runner: "Anthony Black (ORL)", a full name and team code.
var tabTeamTagged = regexp.MustCompile(`^[A-Za-z][A-Za-z' .-]* [A-Za-z][A-Za-z' .-]* \([A-Z]{2,4}\)$`)
var tabGivenPrefix = regexp.MustCompile(`^[A-Za-z]+$`)
var tabDoubleSuffix = regexp.MustCompile(`(?i)\s+(?:double|triple)-double\s*$`)

func tabFullPlayer(label string) (string, bool) {
	name := strings.TrimSpace(auSuffix.ReplaceAllString(label, ""))
	hit := tabSurnameFirst.FindStringSubmatch(name)
	if hit == nil {
		return "", false
	}
	return identity.Player(hit[2] + " " + hit[1]), true
}

func tabPlayerLabel(label string, roster map[string]bool) string {
	// Alternate ladders repeat the surname-first form before their threshold.
	// Reorder only the player prefix, retaining the contract text verbatim.
	for _, re := range []*regexp.Regexp{auOU, auPlus} {
		if hit := re.FindStringSubmatch(label); hit != nil && strings.TrimSpace(hit[1]) != "" {
			prefix := strings.TrimSpace(hit[1])
			if full, ok := tabFullPlayer(prefix); ok {
				return full + " " + strings.TrimSpace(strings.TrimPrefix(label, hit[1]))
			}
		}
	}
	if full, ok := tabFullPlayer(label); ok {
		return full
	}
	// TAB shortens names on its O/U and ladder markets: an initial or short
	// given name ("A Caruso", "Ant Black"), a vowel-dropped surname ("Jas
	// Richdsn", "I Hartstein", "Franz Wagnr"), or the surname alone
	// ("G-Alexander"). Resolve only against this card's own full names, and
	// only to exactly one of them; an exact surname beats an abbreviation.
	name, rest := "", ""
	for _, re := range []*regexp.Regexp{auOU, auPlus} {
		if hit := re.FindStringSubmatch(label); hit != nil && strings.TrimSpace(hit[1]) != "" {
			name, rest = hit[1], label[len(hit[1]):]
			break
		}
	}
	if name == "" {
		ts := strings.Fields(strings.TrimSpace(auSuffix.ReplaceAllString(label, "")))
		if len(ts) < 2 {
			return label
		}
		name, rest = ts[0]+" "+ts[1], strings.Join(ts[2:], " ")
	}
	full := tabRosterMatch(strings.TrimSpace(auSuffix.ReplaceAllString(name, "")), roster)
	if full == "" {
		return label
	}
	return strings.TrimSpace(full + " " + strings.TrimSpace(rest))
}

var tabNameSuffix = map[string]bool{"jr": true, "sr": true, "ii": true, "iii": true, "iv": true, "v": true}

func tabStripSuffix(parts []string) []string {
	for len(parts) > 2 && tabNameSuffix[parts[len(parts)-1]] {
		parts = parts[:len(parts)-1]
	}
	return parts
}

// tabAbbrev: short is long itself, a prefix of it, or (keeping both its
// first and last letters) a letter subsequence of it -- "richdsn" of
// "richardson". The last-letter rule stops "black" claiming "blackwell".
func tabAbbrev(short, long string, prefixOK bool) bool {
	if short == long || (prefixOK && strings.HasPrefix(long, short)) {
		return true
	}
	if len(short) < 3 || short[0] != long[0] || short[len(short)-1] != long[len(long)-1] {
		return false
	}
	i := 0
	for j := 0; j < len(long) && i < len(short); j++ {
		if long[j] == short[i] {
			i++
		}
	}
	return i == len(short)
}

func tabSubsequence(short, long string) bool {
	i := 0
	for j := 0; j < len(long) && i < len(short); j++ {
		if long[j] == short[i] {
			i++
		}
	}
	return i == len(short)
}

func tabRosterMatch(name string, roster map[string]bool) string {
	ts := strings.Fields(name)
	if len(ts) == 0 || len(ts) > 3 {
		return ""
	}
	given := ""
	if len(ts) >= 2 {
		g := strings.TrimSuffix(ts[0], ".")
		if !tabGivenPrefix.MatchString(g) {
			return ""
		}
		given, ts = identity.Player(g), ts[1:]
	}
	sur := strings.Fields(identity.Player(strings.Join(ts, " ")))
	for len(sur) > 1 && tabNameSuffix[sur[len(sur)-1]] {
		sur = sur[:len(sur)-1]
	}
	s := strings.Join(sur, "")
	if len(s) < 2 {
		return ""
	}
	// TAB also cuts a name at 11 characters ("V Wembanyam", "B Podziemsk",
	// "Don Mitchel", "VJ Edgecomb"), and shortens given name and surname
	// together ("Jul Champ" = Julian Champagnie), so the surname's last
	// letter is gone: a cut surname may be a prefix (or, cut after dropping
	// vowels, a letter subsequence) of the full one. Neither applies to a
	// bare initial under the cap ("C Black" never claims Chris Blackwell).
	truncated := len(strings.TrimSpace(name)) >= 11
	exact, abbrev := "", ""
	exactN, abbrevN := 0, 0
	for full := range roster {
		parts := tabStripSuffix(strings.Fields(full))
		if len(parts) < 2 || (given != "" && !tabAbbrev(given, parts[0], true)) {
			continue
		}
		rs := strings.Join(parts[1:], "")
		cut := len(s) >= 4 && (truncated || len(s) >= 5 && len(given) >= 2 && given != parts[0])
		if s == rs || s == parts[len(parts)-1] {
			exact, exactN = full, exactN+1
		} else if tabAbbrev(s, rs, false) || cut && s[0] == rs[0] && tabSubsequence(s, rs) {
			abbrev, abbrevN = full, abbrevN+1
		}
	}
	if exactN == 1 {
		return exact
	}
	if exactN == 0 && abbrevN == 1 {
		return abbrev
	}
	return ""
}
