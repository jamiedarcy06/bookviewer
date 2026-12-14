package archive

import (
	"encoding/binary"
	"encoding/json"
	"math"
	"sort"
	"sync"
)

// Interning closed stretches' shared parts. An open game holds every stretch
// since it entered the window: 3.18M of them across 22 games on 2026-11-15
// (~780 bytes each, the builder's whole 2.7 GB live heap), yet they carried
// only 213k distinct fair Qualities, 20.6k distinct ladders and 2.8k market
// ids -- each split repeats the parts that didn't change. A closed stretch is
// never mutated (upgrade() replaces P whole), so equal parts can share one
// copy. Interning changes no output: encoding a shared value writes the same
// bytes. The tables are a cache: reset when large, which only stops older
// copies being shared with newer ones.
type interner struct {
	mu      sync.Mutex
	quality map[string]*Quality
	levels  map[string][][3]float64
	strs    map[string]string
	key     []byte
}

const internLimit = 2_000_000

var shared = &interner{}

func (in *interner) reset() {
	in.quality = map[string]*Quality{}
	in.levels = map[string][][3]float64{}
	in.strs = map[string]string{}
}

// stretch interns s's Recorded, ladder and Quality in place.
func (in *interner) stretch(s *stretch) {
	in.mu.Lock()
	defer in.mu.Unlock()
	if in.quality == nil || len(in.quality)+len(in.levels)+len(in.strs) > internLimit {
		in.reset()
	}
	s.Recorded = in.str(s.Recorded)
	if len(s.Extra.Levels) > 0 {
		k := in.key[:0]
		for _, lv := range s.Extra.Levels {
			for _, v := range lv {
				k = binary.LittleEndian.AppendUint64(k, math.Float64bits(v))
			}
		}
		in.key = k
		if got, ok := in.levels[string(k)]; ok {
			s.Extra.Levels = got
		} else {
			in.levels[string(k)] = s.Extra.Levels
		}
	}
	if q := s.Extra.Q; q != nil {
		k, ok := qualityKey(in.key[:0], q)
		in.key = k
		if ok {
			if got, found := in.quality[string(k)]; found {
				s.Extra.Q = got
			} else {
				for i, src := range q.Sources {
					q.Sources[i] = in.str(src)
				}
				for i := range q.Votes {
					q.Votes[i].V = in.str(q.Votes[i].V)
				}
				in.quality[string(k)] = q
			}
		}
	}
}

func (in *interner) str(s string) string {
	if got, ok := in.strs[s]; ok {
		return got
	}
	in.strs[s] = s
	return s
}

// qualityKey identifies a Quality by exactly what its JSON encodes; ok is
// false for a value whose encoding is not one-to-one with its bits (NaN/Inf
// fail to encode), which is then left unshared.
func qualityKey(k []byte, q *Quality) ([]byte, bool) {
	f := func(v float64) bool {
		k = binary.LittleEndian.AppendUint64(k, math.Float64bits(v))
		return !math.IsNaN(v) && !math.IsInf(v, 0)
	}
	ptr := func(p *float64) bool {
		if p == nil {
			k = append(k, 0)
			return true
		}
		k = append(k, 1)
		return f(*p)
	}
	if q.Sources == nil {
		k = append(k, 0)
	} else {
		k = append(k, 1)
		k = binary.LittleEndian.AppendUint64(k, uint64(len(q.Sources)))
		for _, s := range q.Sources {
			k = binary.LittleEndian.AppendUint64(k, uint64(len(s)))
			k = append(k, s...)
		}
	}
	ok := ptr(q.Pin) && ptr(q.Spread) && f(q.Dis)
	// Liq: nil and empty both encode as absent (omitempty).
	keys := make([]string, 0, len(q.Liq))
	for v := range q.Liq {
		keys = append(keys, v)
	}
	sort.Strings(keys)
	k = binary.LittleEndian.AppendUint64(k, uint64(len(keys)))
	for _, v := range keys {
		k = binary.LittleEndian.AppendUint64(k, uint64(len(v)))
		k = append(k, v...)
		ok = f(q.Liq[v]) && ok
	}
	// Votes: nil and empty both encode as absent (omitempty), as do a
	// vote's B/A; its W/M encode nil as null, so nil is marked there.
	k = binary.LittleEndian.AppendUint64(k, uint64(len(q.Votes)))
	floats := func(xs []float64, null bool) {
		if null && xs == nil {
			k = append(k, 0)
			return
		}
		k = append(k, 1)
		k = binary.LittleEndian.AppendUint64(k, uint64(len(xs)))
		for _, x := range xs {
			ok = f(x) && ok
		}
	}
	for _, v := range q.Votes {
		k = binary.LittleEndian.AppendUint64(k, uint64(len(v.V)))
		k = append(k, v.V...)
		floats(v.W, true)
		ok = ptr(v.X) && ok
		floats(v.M, true)
		floats(v.B, false)
		floats(v.A, false)
	}
	return k, ok
}

// sameExtra reports whether a and b encode identically (the stretch-split
// test). It compares fields directly; JSON-encoding both was 11% of the
// serial Apply path (2026-11-15). Values JSON can't encode fall back to it.
func sameExtra(a, b Extra) bool {
	eq, ok := extraEqual(a, b)
	if !ok {
		return sameExtraJSON(a, b)
	}
	return eq
}

func sameExtraJSON(a, b Extra) bool {
	x, _ := json.Marshal(a)
	y, _ := json.Marshal(b)
	return string(x) == string(y)
}

// finite floats encode to the same JSON exactly when their bits are equal
// (shortest round-trip formatting; -0 encodes as "-0").
func finite(v float64) bool { return !math.IsNaN(v) && !math.IsInf(v, 0) }

func floatEq(a, b float64) (eq, ok bool) {
	if !finite(a) || !finite(b) {
		return false, false
	}
	return math.Float64bits(a) == math.Float64bits(b), true
}

func ptrEq(a, b *float64) (eq, ok bool) {
	if a == nil || b == nil {
		if a != nil && !finite(*a) || b != nil && !finite(*b) {
			return false, false
		}
		return a == nil && b == nil, true
	}
	return floatEq(*a, *b)
}

func extraEqual(a, b Extra) (eq, ok bool) {
	// Check every float for finiteness even after a difference is found,
	// so a non-encodable value always takes the JSON path, as before.
	eq = true
	if len(a.Levels) != len(b.Levels) {
		eq = false
	}
	for _, lv := range [2][][3]float64{a.Levels, b.Levels} {
		for _, l := range lv {
			for _, v := range l {
				if !finite(v) {
					return false, false
				}
			}
		}
	}
	if eq {
		for i := range a.Levels {
			if a.Levels[i] != b.Levels[i] || math.Float64bits(a.Levels[i][0]) != math.Float64bits(b.Levels[i][0]) ||
				math.Float64bits(a.Levels[i][1]) != math.Float64bits(b.Levels[i][1]) || math.Float64bits(a.Levels[i][2]) != math.Float64bits(b.Levels[i][2]) {
				eq = false
				break
			}
		}
	}
	e, k := ptrEq(a.Limit, b.Limit)
	if !k {
		return false, false
	}
	eq = eq && e
	if a.Q == nil || b.Q == nil {
		for _, q := range []*Quality{a.Q, b.Q} {
			if q != nil {
				if _, k := qualityKey(nil, q); !k {
					return false, false
				}
			}
		}
		return eq && a.Q == nil && b.Q == nil, true
	}
	qa, ka := qualityKey(nil, a.Q)
	qb, kb := qualityKey(nil, b.Q)
	if !ka || !kb {
		return false, false
	}
	return eq && string(qa) == string(qb), true
}
