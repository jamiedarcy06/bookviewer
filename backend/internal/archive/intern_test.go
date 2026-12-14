package archive

import (
	"math"
	"math/rand"
	"testing"
)

func randomExtra(r *rand.Rand) Extra {
	pick := []float64{0, 1, 1.5, 2.25, -0.0, 100, 0.1 + 0.2}
	f := func() float64 {
		if r.Intn(40) == 0 {
			return []float64{math.NaN(), math.Inf(1)}[r.Intn(2)]
		}
		return pick[r.Intn(len(pick))]
	}
	fp := func() *float64 {
		if r.Intn(2) == 0 {
			return nil
		}
		v := f()
		return &v
	}
	var x Extra
	switch r.Intn(3) {
	case 1:
		x.Levels = [][3]float64{}
	case 2:
		for n := r.Intn(3); n >= 0; n-- {
			x.Levels = append(x.Levels, [3]float64{f(), f(), f()})
		}
	}
	x.Limit = fp()
	if r.Intn(4) > 0 {
		q := &Quality{Pin: fp(), Spread: fp(), Dis: f()}
		switch r.Intn(3) {
		case 1:
			q.Sources = []string{}
		case 2:
			q.Sources = []string{"pinnacle", "kalshi"}[:1+r.Intn(2)]
		}
		switch r.Intn(3) {
		case 1:
			q.Liq = map[string]float64{}
		case 2:
			q.Liq = map[string]float64{"kalshi": f()}
			if r.Intn(2) == 0 {
				q.Liq["polymarket"] = f()
			}
		}
		fs := func() []float64 {
			switch r.Intn(4) {
			case 0:
				return nil
			case 1:
				return []float64{}
			}
			return []float64{f(), f()}[:1+r.Intn(2)]
		}
		switch r.Intn(3) {
		case 1:
			q.Votes = []Vote{}
		case 2:
			for n := r.Intn(3); n >= 0; n-- {
				q.Votes = append(q.Votes, Vote{V: []string{"pinnacle", "kalshi", "sportradar"}[r.Intn(3)], W: fs(), X: fp(), M: fs(), B: fs(), A: fs()})
			}
		}
		x.Q = q
	}
	return x
}

func TestSameExtraMatchesJSON(t *testing.T) {
	r := rand.New(rand.NewSource(3))
	same := 0
	for i := 0; i < 200000; i++ {
		a := randomExtra(r)
		b := a
		if r.Intn(2) == 0 {
			b = randomExtra(r)
		}
		want := sameExtraJSON(a, b)
		if got := sameExtra(a, b); got != want {
			t.Fatalf("case %d: sameExtra=%v json=%v\n%+v\n%+v", i, got, want, a, b)
		}
		if want {
			same++
		}
	}
	if same < 1000 {
		t.Fatalf("too few equal cases (%d) to mean anything", same)
	}
}

func TestInternKeepsEncoding(t *testing.T) {
	r := rand.New(rand.NewSource(4))
	in := &interner{}
	for i := 0; i < 50000; i++ {
		x := randomExtra(r)
		s := stretch{Recorded: "m1", Extra: x}
		before := sameExtraJSON(x, x)
		_ = before
		orig := Extra{Levels: x.Levels, Limit: x.Limit}
		if x.Q != nil {
			cp := *x.Q
			orig.Q = &cp
		}
		in.stretch(&s)
		if !sameExtraJSON(s.Extra, orig) && sameExtraJSON(orig, orig) {
			t.Fatalf("case %d: interning changed the encoding", i)
		}
	}
}
