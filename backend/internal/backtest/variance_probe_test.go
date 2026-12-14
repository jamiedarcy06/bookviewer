package backtest

// Research probe (2026-11-17): can only-+EV selection/sizing that knows how a
// game's bets correlate cut the variance enough for a 95% CI above zero in
// ~750 bets? Run with BT_MANIFEST (and BT_GOB to cache the loaded index).
// Nothing here is used by the server.

import (
	"encoding/gob"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"testing"
)

func probeBets(t *testing.T) []*Bet {
	m := os.Getenv("BT_MANIFEST")
	if m == "" {
		t.Skip()
	}
	cache := os.Getenv("BT_GOB")
	if cache != "" {
		if f, err := os.Open(cache); err == nil {
			defer f.Close()
			var bets []*Bet
			if err := gob.NewDecoder(f).Decode(&bets); err == nil {
				return bets
			}
		}
	}
	ix := NewIndex(m)
	if _, err := ix.Refresh(); err != nil {
		t.Fatal(err)
	}
	bets, _, _ := ix.snapshot()
	if cache != "" {
		if f, err := os.Create(cache); err == nil {
			if err := gob.NewEncoder(f).Encode(bets); err != nil {
				t.Logf("gob: %v", err)
			}
			f.Close()
		}
	}
	return bets
}

// ---- factor model -------------------------------------------------------

// fx: a bet's loadings on the game's margin factor (home team wins by more:
// +), total factor (more points: +) and its player's own factor.
type fx struct {
	kind      string // side | total | team_total | player | other
	m, t, p   float64
	player    string
	group     string // corrGroup without venue: same outcome any book/line
	cat       string // fixture|market|subject
	side      int
}

func overOf(b *Bet) (bool, bool) {
	switch {
	case strings.Contains(b.Outcome, " Under ") || strings.HasPrefix(b.Outcome, "Under ") || strings.HasSuffix(b.Outcome, " Under"):
		return false, true
	case strings.Contains(b.Outcome, " Over ") || strings.HasPrefix(b.Outcome, "Over ") || strings.HasSuffix(b.Outcome, " Over"):
		return true, true
	}
	return false, false
}

func periodScale(m string) float64 {
	switch {
	case strings.Contains(m, "_h1_") || strings.Contains(m, "_h2_"):
		return .65
	case strings.Contains(m, "_q1_") || strings.Contains(m, "_q2_") || strings.Contains(m, "_q3_") || strings.Contains(m, "_q4_"):
		return .45
	}
	return 1
}

type loadParams struct {
	side, total, ttM, ttT, plM, plT, plP float64
}

// calibrated on TestCorrProbe (2026-11-17, 59 games): side~side same team
// +.80, side~team total +.64, player~side +.12, player~total ~0.
var defaultLoads = loadParams{side: .9, total: .65, ttM: .7, ttT: .5, plM: .13, plT: .03, plP: .6}

func loadings(b *Bet, teams *Teams, lp loadParams) fx {
	s := Selected{Fixture: b.Fixture, Market: b.Market, Outcome: b.Outcome, Side: b.Side}
	f := fx{group: corrGroup(&s), cat: b.Fixture + "|" + b.Market + "|" + b.Subject, side: b.Side, kind: "other"}
	var g *gameTeams
	if teams != nil {
		g = teams.games[b.Fixture]
	}
	sign := 0.0
	if g != nil && b.Lean == leanTeam {
		if b.Pro == g.home {
			sign = 1
		} else if b.Pro == g.away {
			sign = -1
		}
	}
	over, hasOU := overOf(b)
	ou := 0.0
	if hasOU {
		ou = -1
		if over {
			ou = 1
		}
	}
	sc := periodScale(b.Market)
	m := b.Market
	switch {
	case strings.Contains(m, "_player_"):
		f.kind = "player"
		f.player = strings.Join(normName(b.Subject), " ")
		f.m = sign * lp.plM
		f.t = ou * lp.plT
		f.p = ou * lp.plP
	case m == "match_winner" || strings.HasSuffix(m, "_moneyline") || strings.HasSuffix(m, "_line"):
		f.kind = "side"
		f.m = sign * lp.side * sc
	case strings.Contains(m, "team_total"):
		f.kind = "team_total"
		f.m = sign * lp.ttM * sc
		f.t = ou * lp.ttT * sc
	case strings.HasSuffix(m, "_total_points") || strings.HasSuffix(m, "total_points"):
		f.kind = "total"
		f.t = ou * lp.total * sc
	}
	return f
}

func rho(a, b *fx) float64 {
	if a.group == b.group {
		return 1
	}
	if a.cat == b.cat && a.side != b.side {
		return -1
	}
	r := a.m*b.m + a.t*b.t
	if a.player != "" && a.player == b.player {
		r += a.p * b.p
	}
	return math.Max(-.95, math.Min(.95, r))
}

// ---- replay -------------------------------------------------------------

type policy struct {
	name       string
	base       float64 // min EV for an ordinary bet
	maxOdds    float64
	kappa      float64 // threshold += kappa * corr(bet, game position)
	hedgeFloor float64 // >0: a bet with corr <= -hedgeRho needs only this EV
	hedgeRho   float64
	stake      string // flat | kelly | ckelly
	k          float64
	lean       string
	from       float64 // minutes before start
	minSharpe  float64 // e / sd per unit stake
	maxGame    float64 // >0: cap on a game's model SD ($)
	exposure   string
	blind      bool // decide with no cross-market correlation (same outcome / opposite side only)
}

type held struct {
	f     fx
	sd    float64 // $ SD of this position
	stake float64
	dir   int
	venue string
}

type outcome struct {
	pol                                        policy
	n, games                                   int
	stake, exp, expClose, pl                   float64
	varF, varI                                 float64 // model variances: factor, current independent-group
	resSq                                      float64 // sum over games of (pl - exp)^2
	gamePL                                     []float64
	gameExp                                    []float64
	clv                                        float64
	clvN                                       int
	dd                                         float64
	hedges                                     int
	sel                                        []Selected
}

const probeBank = 10000.0

func replay(bets []*Bet, teams *Teams, pol policy, lp loadParams) outcome {
	if pol.maxOdds == 0 {
		pol.maxOdds = 1000
	}
	if pol.from == 0 {
		pol.from = 30
	}
	if pol.exposure == "" {
		pol.exposure = "net"
	}
	lowest := pol.base
	if pol.hedgeFloor > 0 && pol.hedgeFloor < lowest {
		lowest = pol.hedgeFloor
	}
	if pol.kappa > 0 || pol.stake == "ckelly" {
		lowest = Floor
	}
	var cands []candidate
	fxs := map[*Bet]fx{}
	for _, b := range bets {
		if b.Venue == "polymarket" || b.Venue == "polymarket_us" {
			continue
		}
		for i := range b.Points {
			p := &b.Points[i]
			begin, end := math.Max(p.From, p.Start-pol.from*60), math.Min(p.To, p.Start)
			if p.EV < lowest || p.EV > 10 || p.Odds > pol.maxOdds || !(begin < end) {
				continue
			}
			cands = append(cands, candidate{at: begin, bet: b, point: p})
		}
		dlp := lp
		if pol.blind {
			dlp = loadParams{}
		}
		fxs[b] = loadings(b, teams, dlp)
	}
	sort.Slice(cands, func(i, j int) bool {
		a, b := cands[i], cands[j]
		if a.at != b.at {
			return a.at < b.at
		}
		if a.point.EV != b.point.EV {
			return a.point.EV > b.point.EV
		}
		return a.bet.ID < b.bet.ID
	})
	taken := map[string]bool{}
	games := map[string][]held{}
	cats := map[string][]held{}
	leanBooks := map[string]map[string]string{}
	leanFirst := map[string]string{}
	var out []Selected
	o := outcome{pol: pol}
	for _, c := range cands {
		b, p := c.bet, c.point
		if taken[b.ID] {
			continue
		}
		f := fxs[b]
		pf := p.Fair
		sdU := p.Net * math.Sqrt(pf*(1-pf)) // per $1 stake
		e := p.EV
		// correlation with the game's current position
		pos := games[b.Fixture]
		cov, varP := 0.0, 0.0 // cov per $1 of this bet with position; var of position
		for i := range pos {
			cov += rho(&f, &pos[i].f) * sdU * pos[i].sd
			for j := range pos {
				varP += rho(&pos[i].f, &pos[j].f) * pos[i].sd * pos[j].sd
			}
		}
		corrP := 0.0
		if varP > 0 && sdU > 0 {
			corrP = cov / (sdU * math.Sqrt(varP))
		}
		thr := pol.base + pol.kappa*corrP
		if pol.hedgeFloor > 0 && corrP <= -pol.hedgeRho {
			thr = math.Min(thr, pol.hedgeFloor)
		}
		thr = math.Max(thr, Floor)
		if pol.stake == "ckelly" && pol.kappa == 0 && pol.hedgeFloor == 0 {
			thr = pol.base
		}
		if e < thr {
			continue
		}
		if pol.minSharpe > 0 && e/sdU < pol.minSharpe {
			continue
		}
		// same-game lean
		if pol.lean != "" && b.Lean == leanTeam {
			if fst, ok := leanFirst[b.Fixture]; ok {
				if pol.lean == "game" && fst != b.Pro {
					continue
				}
				if want, ok := leanBooks[b.Fixture][b.Venue]; pol.lean == "book" && ok && want != b.Pro {
					continue
				}
			}
		}
		dir := 1
		if b.Side == 1 {
			dir = -1
		}
		key := b.Fixture + "|" + b.Market + "|" + b.Subject
		hedge := false
		if pol.exposure == "net" {
			net := 0
			for _, h := range cats[key] {
				net += h.dir
			}
			if net+dir > 1 || net+dir < -1 {
				continue
			}
			if net == -dir {
				clash := false
				for _, h := range cats[key] {
					clash = clash || h.dir == -dir && h.venue == b.Venue
				}
				if clash {
					continue
				}
				hedge = true
			}
		}
		var stake float64
		switch pol.stake {
		case "kelly":
			kf := math.Max(0, math.Min(1, (p.Net*pf-1)/(p.Net-1)))
			stake = pol.k * kf * probeBank
		case "ckelly":
			stake = (pol.k*probeBank*e - cov) / (sdU * sdU)
			stake = math.Min(stake, pol.k*probeBank)
		default:
			stake = 100
		}
		if pol.maxGame > 0 {
			// shrink so the game's SD stays under the cap
			for stake > 1 {
				v := varP + 2*stake*cov + stake*stake*sdU*sdU
				if math.Sqrt(math.Max(v, 0)) <= pol.maxGame {
					break
				}
				stake *= .8
			}
		}
		if stake < 1 {
			continue
		}
		net := fillNet(p, stake, thr)
		h := held{f: f, sd: stake * net * math.Sqrt(pf*(1-pf)), stake: stake, dir: dir, venue: b.Venue}
		games[b.Fixture] = append(pos, h)
		cats[key] = append(cats[key], h)
		taken[b.ID] = true
		if b.Lean == leanTeam {
			if _, ok := leanFirst[b.Fixture]; !ok {
				leanFirst[b.Fixture] = b.Pro
				leanBooks[b.Fixture] = map[string]string{}
			}
			if _, ok := leanBooks[b.Fixture][b.Venue]; !ok {
				leanBooks[b.Fixture][b.Venue] = b.Pro
			}
		}
		s := Selected{ID: b.ID, Fixture: b.Fixture, Sport: b.Sport, Match: b.Match, Market: b.Market, Group: Group(b.Market),
			Outcome: b.Outcome, Venue: b.Venue, Side: b.Side, Entry: c.at, Start: p.Start, Odds: p.Odds, Net: net, Fair: pf,
			EV: net*pf - 1, Stake: stake, Status: b.Settlement.Status, Hedge: hedge, Pro: b.Pro}
		switch b.Settlement.Status {
		case "won":
			v := stake * (net - 1)
			s.Profit = &v
		case "lost":
			v := -stake
			s.Profit = &v
		case "void", "push":
			v := 0.0
			s.Profit = &v
		}
		if b.Closing != nil && !b.Closing.Provisional && b.Closing.Fair > 0 {
			v, cf := net*b.Closing.Fair-1, b.Closing.Fair
			s.CLV, s.CloseFair = &v, &cf
		}
		out = append(out, s)
	}
	o.sel = out
	// metrics over settled won/lost bets
	type gm struct {
		pl, exp float64
		hs      []held
		ind     map[string]float64
	}
	gs := map[string]*gm{}
	sort.SliceStable(out, func(i, j int) bool { return out[i].Start < out[j].Start })
	eq, peak := 0.0, 0.0
	for i := range out {
		s := &out[i]
		if s.Profit == nil || (s.Status != "won" && s.Status != "lost") {
			continue
		}
		g := gs[s.Fixture]
		if g == nil {
			g = &gm{ind: map[string]float64{}}
			gs[s.Fixture] = g
		}
		e := s.Stake * (s.Net*s.Fair - 1)
		sd := s.Stake * s.Net * math.Sqrt(s.Fair*(1-s.Fair))
		g.pl += *s.Profit
		g.exp += e
		var bb *Bet
		_ = bb
		g.hs = append(g.hs, held{f: fxByID(bets, s.ID, teams, lp), sd: sd})
		g.ind[corrGroup(s)] += sd
		o.n++
		o.stake += s.Stake
		o.exp += e
		o.pl += *s.Profit
		if s.Hedge {
			o.hedges++
		}
		if s.CloseFair != nil {
			o.expClose += s.Stake * (s.Net**s.CloseFair - 1)
			o.clv += *s.CLV
			o.clvN++
		}
		eq += *s.Profit
		peak = math.Max(peak, eq)
		o.dd = math.Max(o.dd, peak-eq)
	}
	for _, g := range gs {
		o.games++
		for i := range g.hs {
			for j := range g.hs {
				o.varF += rho(&g.hs[i].f, &g.hs[j].f) * g.hs[i].sd * g.hs[j].sd
			}
		}
		for _, x := range g.ind {
			o.varI += x * x
		}
		o.resSq += (g.pl - g.exp) * (g.pl - g.exp)
		o.gamePL = append(o.gamePL, g.pl)
		o.gameExp = append(o.gameExp, g.exp)
	}
	return o
}

var fxIndex map[string]*Bet

func fxByID(bets []*Bet, id string, teams *Teams, lp loadParams) fx {
	if fxIndex == nil {
		fxIndex = map[string]*Bet{}
		for _, b := range bets {
			fxIndex[b.ID] = b
		}
	}
	return loadings(fxIndex[id], teams, lp)
}

func (o outcome) line() string {
	sdF := math.Sqrt(o.varF)
	z := o.exp / sdF
	zHalf := .5 * o.exp / sdF
	zClose := o.expClose / sdF
	need := func(z float64) string {
		if z <= 0 {
			return "inf"
		}
		return fmt.Sprintf("%.0f", float64(o.n)*(1.96/z)*(1.96/z))
	}
	// empirical CI of the true expected P/L: game totals' sample SD around their mean
	n := float64(len(o.gamePL))
	mean := o.pl / n
	ss := 0.0
	for _, x := range o.gamePL {
		ss += (x - mean) * (x - mean)
	}
	se := math.Sqrt(n / (n - 1) * ss)
	clv := 0.0
	if o.clvN > 0 {
		clv = o.clv / float64(o.clvN)
	}
	h1, h2, s1, s2 := 0.0, 0.0, 0.0, 0.0
	for i := range o.sel {
		x := &o.sel[i]
		if x.Profit == nil || x.Status != "won" && x.Status != "lost" {
			continue
		}
		if i < len(o.sel)/2 {
			h1 += *x.Profit
			s1 += x.Stake
		} else {
			h2 += *x.Profit
			s2 += x.Stake
		}
	}
	return fmt.Sprintf("%-34s realZ=%5.2f halves %5.1f%%/%5.1f%% n=%5d g=%3d stk=%7.0f modelROI=%5.1f%% clv=%5.1f%% | realROI=%6.1f%% CI[%6.1f,%6.1f] | var real/factor=%4.2f real/indep=%4.2f | z@model=%4.2f z@close=%4.2f z@half=%4.2f | bets for 95%%: model %s close %s half %s | dd=%.0f",
		o.pol.name, o.pl/se, 100*h1/s1, 100*h2/s2, o.n, o.games, o.stake, 100*o.exp/o.stake, 100*clv,
		100*o.pl/o.stake, 100*(o.pl-1.96*se)/o.stake, 100*(o.pl+1.96*se)/o.stake,
		o.resSq/o.varF, o.resSq/o.varI, z, zClose, zHalf, need(z), need(zClose), need(zHalf), o.dd)
}

func probeTeams(t *testing.T) *Teams {
	res := filepath.Join(filepath.Dir(os.Getenv("BT_MANIFEST")), "results.json")
	teams, err := loadTeams(res)
	if err != nil {
		t.Fatal(err)
	}
	return teams
}

// TestVarianceProbe compares variance-aware, +EV-only rules.
func TestVarianceProbe(t *testing.T) {
	bets := probeBets(t)
	teams := probeTeams(t)
	lp := defaultLoads
	pols := []policy{
		{name: "flat odds<=2.5", base: .05, maxOdds: 2.5},
		{name: "ckelly odds<=3", base: .05, maxOdds: 3, stake: "ckelly", k: .25},
		{name: "ckelly odds<=2.5", base: .05, maxOdds: 2.5, stake: "ckelly", k: .25},
		{name: "ckelly odds<=3 hedge2% kappa.05", base: .05, maxOdds: 3, kappa: .05, hedgeFloor: .02, hedgeRho: .3, stake: "ckelly", k: .25},
		{name: "ckelly odds<=3 lean=book hedge2%", base: .05, maxOdds: 3, lean: "book", hedgeFloor: .02, hedgeRho: .3, stake: "ckelly", k: .25},
		{name: "ckelly odds<=3 4h", base: .05, maxOdds: 3, from: 240, stake: "ckelly", k: .25},
		{name: "ckelly odds<=3 4h hedge2% kappa.05", base: .05, maxOdds: 3, from: 240, kappa: .05, hedgeFloor: .02, hedgeRho: .3, stake: "ckelly", k: .25},
		{name: "kelly odds<=3", base: .05, maxOdds: 3, stake: "kelly", k: .25},
	}
	for _, p := range pols {
		t.Log(replay(bets, teams, p, lp).line())
	}
}

// TestCorrProbe: pooled residual correlations by pair type vs the model's.
func TestCorrProbe(t *testing.T) {
	bets := probeBets(t)
	teams := probeTeams(t)
	lp := defaultLoads
	type one struct {
		f fx
		z float64
	}
	byGame := map[string]map[string]one{}
	for _, b := range bets {
		if b.Settlement.Status != "won" && b.Settlement.Status != "lost" || len(b.Points) == 0 {
			continue
		}
		p := b.Points[0]
		if p.Fair <= 0 || p.Fair >= 1 {
			continue
		}
		f := loadings(b, teams, lp)
		w := 0.0
		if b.Settlement.Status == "won" {
			w = 1
		}
		if byGame[b.Fixture] == nil {
			byGame[b.Fixture] = map[string]one{}
		}
		if _, ok := byGame[b.Fixture][f.group]; ok {
			continue
		}
		byGame[b.Fixture][f.group] = one{f, (w - p.Fair) / math.Sqrt(p.Fair*(1-p.Fair))}
	}
	type acc struct {
		n                int
		zz, model        float64
		games            map[string]float64
	}
	accs := map[string]*acc{}
	for fid, g := range byGame {
		xs := make([]one, 0, len(g))
		for _, x := range g {
			xs = append(xs, x)
		}
		for i := range xs {
			for j := i + 1; j < len(xs); j++ {
				a, b := xs[i].f, xs[j].f
				if a.cat == b.cat {
					continue
				}
				ka, kb := a.kind, b.kind
				if ka > kb {
					ka, kb = kb, ka
				}
				rel := ""
				switch {
				case a.player != "" && a.player == b.player:
					rel = "same player"
				case (a.m != 0 && b.m != 0):
					if a.m*b.m > 0 {
						rel = "same team"
					} else {
						rel = "opp team"
					}
				case a.t != 0 && b.t != 0:
					if a.t*b.t > 0 {
						rel = "same O/U"
					} else {
						rel = "opp O/U"
					}
				default:
					rel = "unlinked"
				}
				k := ka + "~" + kb + " " + rel
				ac := accs[k]
				if ac == nil {
					ac = &acc{games: map[string]float64{}}
					accs[k] = ac
				}
				ac.n++
				ac.zz += xs[i].z * xs[j].z
				ac.model += rho(&a, &b)
				ac.games[fid] += xs[i].z * xs[j].z
			}
		}
	}
	keys := make([]string, 0, len(accs))
	for k := range accs {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		a := accs[k]
		if a.n < 30 {
			continue
		}
		// clustered SE of the mean product
		mean := a.zz / float64(a.n)
		ss := 0.0
		for _, v := range a.games {
			// game sum minus its expectation under the mean
			ss += v * v
		}
		se := math.Sqrt(ss) / float64(a.n)
		t.Logf("%-40s pairs %6d games %3d  empirical rho %+.3f (+-%.3f)  model %+.3f", k, a.n, len(a.games), mean, 1.96*se, a.model/float64(a.n))
	}
}
