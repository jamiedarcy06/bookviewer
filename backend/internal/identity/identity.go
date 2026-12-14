package identity

import (
	_ "embed"
	"encoding/json"
	"golang.org/x/text/unicode/norm"
	"regexp"
	"strings"
	"unicode"
)

// Generated from the archived, hand-verified identity tables, not guessed aliases.
//
//go:embed teams.json
var data []byte

type table struct {
	Lookup    map[string]string   `json:"lookup"`
	Nick      map[string]string   `json:"nick"`
	Squeezed  map[string]string   `json:"squeezed"`
	Ambiguous []string            `json:"ambiguous"`
	Mascots   map[string][]string `json:"mascots"`
	Names     map[string]string   `json:"names"`
}

var tables map[string]table

func init() {
	if err := json.Unmarshal(data, &tables); err != nil {
		panic(err)
	}
	registerEPL()
	registerUCL()
}

var latinFold = strings.NewReplacer("ß", "ss", "ı", "i", "ø", "o", "æ", "ae", "œ", "oe", "ł", "l", "đ", "d", "ð", "d", "þ", "th", "ə", "a")

var parens = regexp.MustCompile(`[\(\[][^\)\]]*[\)\]]`)
var rank = regexp.MustCompile(`^\s*(?:\(\d{1,2}\)|#\d{1,2})\s*`)
var division = regexp.MustCompile(`(?i)\s*\((?:FBS|FCS|D1|D-I)\)\s*$`)

func Normalize(s string, college bool) string {
	if college {
		s = division.ReplaceAllString(rank.ReplaceAllString(s, ""), "")
		s = strings.ReplaceAll(s, "´", "'")
		s = strings.ReplaceAll(s, "&", " and ")
	} else {
		s = parens.ReplaceAllString(s, "")
	}
	var b strings.Builder
	// Letters NFKD leaves whole would otherwise become spaces: Novig's
	// "Pascal Groß" read "pascal gro", "Ferdi Kadıoğlu" "ferdi kad oglu"
	// (2026-11-22), never meeting anyone's "pascal gross" / "ferdi kadioglu".
	// Azerbaijani schwa too (Novig's "Cəfər").
	s = latinFold.Replace(strings.ToLower(s))
	for _, r := range norm.NFKD.String(s) {
		if unicode.Is(unicode.Mn, r) {
			continue
		}
		if college && strings.ContainsRune("'’‘`", r) {
			continue
		}
		if r >= 'a' && r <= 'z' || r >= '0' && r <= '9' {
			b.WriteRune(r)
		} else {
			b.WriteByte(' ')
		}
	}
	ts := strings.Fields(b.String())
	if college {
		for i, t := range ts {
			switch t {
			case "nthn":
				ts[i] = "northern"
			case "sthn":
				ts[i] = "southern"
			case "intl":
				ts[i] = "international"
			}
		}
	}
	return strings.Join(ts, " ")
}
func Resolve(sport, name string) string {
	if sport == "tennis" {
		return resolveTennis(name)
	}
	t, ok := tables[sport]
	if !ok {
		return ""
	}
	if sport == "epl" || sport == "ucl" || sport == "laliga" {
		if _, ok := t.Names[strings.ToUpper(name)]; ok {
			return strings.ToUpper(name)
		}
		return t.Lookup[Normalize(name, true)]
	}
	college := sport == "ncaab" || sport == "ncaaf"
	s := Normalize(name, college)
	// Native feeds may already carry the canonical abbreviation.
	if _, ok := t.Names[strings.ToUpper(name)]; ok {
		return strings.ToUpper(name)
	}
	if c := t.Lookup[s]; c != "" {
		return c
	}
	if !college {
		hit := ""
		for n, c := range t.Nick {
			if strings.Contains(" "+s+" ", " "+n+" ") {
				if hit != "" && hit != c {
					return ""
				}
				hit = c
			}
		}
		return hit
	}
	if !strings.Contains(s, " ") {
		if c := t.Squeezed[s]; c != "" {
			return c
		}
	}
	ts := strings.Fields(s)
	for k := len(ts) - 1; k > 0; k-- {
		prefix := strings.Join(ts[:k], " ")
		c := t.Lookup[prefix]
		if c == "" {
			for _, a := range t.Ambiguous {
				if a == prefix {
					return ""
				}
			}
			continue
		}
		mascot := t.Mascots[c]
		tail := ts[k:]
		if len(tail) <= len(mascot) && strings.Join(tail, " ") == strings.Join(mascot[len(mascot)-len(tail):], " ") {
			return c
		}
		return ""
	}
	return ""
}
func Name(sport, code string) string {
	if sport == "tennis" {
		if n := tennisDisplay(code); n != "" {
			return n
		}
		return code
	}
	if n := tables[sport].Names[code]; n != "" {
		return n
	}
	return code
}

// Player matching is exact after punctuation/diacritic normalization and explicit
// aliases. Unlisted initials are not guessed; missing an edge is cheaper than
// inventing one.
//
// Three spellings are folded deterministically because they never change who
// is meant: apostrophes are dropped ("Royce O'Neale" = "Royce ONeale", which
// books also write), spelt-out initials are joined ("P.J. Washington" =
// "PJ Washington"; a lone initial "J Smith" stays as it is), and a doubled
// suffix is collapsed (TAB's "Terrence Shannon Jr Jr"). Everything that needs
// the game's other names to decide (an initial, "Cam" for "Cameron", a suffix
// only one book prints) is engine.reconcilePlayers' job, per fixture.
func Player(name string) string {
	for _, a := range []string{"'", "’", "‘", "`", "´"} {
		name = strings.ReplaceAll(name, a, "")
	}
	ts := strings.Fields(Normalize(name, false))
	out := make([]string, 0, len(ts))
	for i := 0; i < len(ts); i++ {
		j := i
		for j < len(ts) && len(ts[j]) == 1 && ts[j][0] >= 'a' && ts[j][0] <= 'z' {
			j++
		}
		if j-i >= 2 {
			out = append(out, strings.Join(ts[i:j], ""))
			i = j - 1
			continue
		}
		out = append(out, ts[i])
	}
	// PointsBet's "Ollie Gordon ll" (two ells for II, 2026-11-22).
	if len(out) > 2 {
		switch out[len(out)-1] {
		case "ll":
			out[len(out)-1] = "ii"
		case "lll":
			out[len(out)-1] = "iii"
		}
	}
	for len(out) > 2 && PlayerSuffix[out[len(out)-1]] && out[len(out)-1] == out[len(out)-2] {
		out = out[:len(out)-1]
	}
	s := strings.Join(out, " ")
	if canonical := playerAliases[s]; canonical != "" {
		return canonical
	}
	return s
}

// PlayerSuffix: generational suffixes as Player leaves them.
var PlayerSuffix = map[string]bool{"jr": true, "sr": true, "ii": true, "iii": true, "iv": true, "v": true}

// Explicit name variants seen across the NBA/NFL feeds. Do not strip
// suffixes globally or guess initials: different people can share a base name.
var playerAliases = map[string]string{
	"herb jones": "herbert jones", "kenny gainwell": "kenneth gainwell",
	"g antetokounmpo": "giannis antetokounmpo",
	"ros johnson":     "roschon johnson", "sky bell": "skyler bell",
	"ben yurosek":    "benjamin yurosek",
	"aaron jones sr": "aaron jones", "bobby portis jr": "bobby portis",
	"chris godwin jr": "chris godwin", "darius acuff jr": "darius acuff",
	"david sills v": "david sills", "derrick jones jr": "derrick jones",
	"james cook iii": "james cook", "luther burden iii": "luther burden",
	"odell beckham jr": "odell beckham", "ted hurst iii": "ted hurst",
	"trey murphy iii": "trey murphy",
	// 2026-11-11 NBA sweep: most books say "Wendell Carter Jr", Unabated and
	// Poly US drop it; TABtouch/Unibet add a Jr Jase Richardson doesn't have;
	// PointsBet "S Gilgeous-Alexander", TAB "Shai G-Alexander".
	"wendell carter jr": "wendell carter", "jase richardson jr": "jase richardson",
	"s gilgeous alexander": "shai gilgeous alexander", "shai g alexander": "shai gilgeous alexander",
	// Found by the /mappings page's orphan list, 2026-11-11.
	"cam johnson": "cameron johnson", "michael porter jr": "michael porter", "kelly oubre jr": "kelly oubre",
	"alexandre sarr": "alex sarr",
	// 2026-11-22 orphan sweep (live board + the journal since 2026-11-11).
	// Each is one real player's other spelling; none shares a game with a
	// different player of the canonical name.
	"nickeil a walker": "nickeil alexander walker", "n alexander walker": "nickeil alexander walker", // TAB, BestBook
	"an rodgers": "aaron rodgers", "a st brown": "amon ra st brown", // TAB
	"r flourney": "ryan flournoy", "ryan flourney": "ryan flournoy", // TAB
	"patrick bryant": "pat bryant", "andrew ogletree": "drew ogletree", "reginald virgil": "reggie virgil", // PointsBet
	"kevin concepcion": "kc concepcion", "gregory jackson": "gg jackson", "carlton carrington": "bub carrington", // Novig, 4casters
	"lu dort":      "luguentz dort",                                                 // Ladbrokes
	"t shannon jr": "terrence shannon", "s mamukelashvili": "sandro mamukelashvili", // PointsBet, BestBook
	"c murray boyles": "collin murray boyles", "cm boyles": "collin murray boyles", // PointsBet, TAB
}

// Individual contracts must never absorb aggregate, defence or multi-player
// selections. Check the raw name too: normalization erases '/' and '+'.
func IndividualPlayer(name string) bool {
	if strings.ContainsAny(name, "/+&") {
		return false
	}
	s := " " + Player(name) + " "
	if strings.TrimSpace(s) == "" || s == " player " || s == " none " || s == " field " {
		return false
	}
	for _, marker := range []string{" any ", " other ", " either ", " both ", " or ", " and ", " vs ", " defense ", " defence ", " d st ", " no touchdown ", " no scorer "} {
		if strings.Contains(s, marker) {
			return false
		}
	}
	return true
}
