package research

import (
	"bookviewer/internal/domain"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"math"
	"reflect"
	"slices"
	"strings"
	"sync"
	"time"
)

// fastMarketHash is marketHash without reflection or copying: it appends
// exactly the bytes hasher.value would write for the normalised market
// (Quote.Observed, Leg.SourceAt, Leg.DepthAt, BookPrice.Since zeroed; an
// empty ViaBooks hashed as nil, as marketHash's append-copy made it) into one
// pooled buffer and SHA-256s it once. The digests are identical, so
// checkpoints' closing hashes stay valid. The reflection walk was 23% of the
// archive builder's CPU plus much of its garbage (profiled 2026-11-15): one
// tiny sha256.Write per field, a copied quote map per market.
//
// It is hand-written against the domain types' current shape: fastShapeOK
// compares that shape (by reflection, once) with the one it was written for,
// and marketHash falls back to the reflection walk if a field was added,
// removed or reordered. TestFastMarketHash checks the two agree.
func fastMarketHash(m *domain.Market) string {
	bp := hashBufs.Get().(*[]byte)
	b := (*bp)[:0]
	b = putStr(b, m.ID)
	f := &m.Fixture
	b = putStr(b, f.ID)
	b = putStr(b, f.Sport)
	b = putStr(b, f.TeamA)
	b = putStr(b, f.TeamB)
	b = putStr(b, f.NameA)
	b = putStr(b, f.NameB)
	b = putTime(b, f.Start)
	b = putBool(b, f.Live)
	b = putStr(b, m.Key)
	b = putStr(b, m.Subject)
	b = putFloatPtr(b, m.Line)
	if m.Quotes == nil {
		// A nil map walks as an empty one (MapKeys of nil is empty).
		b = putU64(b, 0)
	} else {
		keys := make([]string, 0, len(m.Quotes))
		for k := range m.Quotes {
			keys = append(keys, k)
		}
		slices.Sort(keys)
		b = putU64(b, uint64(len(keys)))
		for _, k := range keys {
			b = putStr(b, k)
			q := m.Quotes[k]
			b = putBool(b, q.Stale)
			b = putStr(b, q.Fixture)
			b = putStr(b, q.Market)
			b = putStr(b, q.Subject)
			b = putFloatPtr(b, q.Line)
			b = putU64(b, 3)
			for i := range q.Legs {
				l := &q.Legs[i]
				if len(l.ViaBooks) == 0 {
					b = putU64(b, math.MaxUint64)
				} else {
					b = putU64(b, uint64(len(l.ViaBooks)))
					for _, v := range l.ViaBooks {
						b = putStr(b, v.Book)
						b = putU64(b, math.Float64bits(v.Odds))
						b = putU64(b, 0) // Since, zeroed
					}
				}
				b = putU64(b, 0) // SourceAt, zeroed
				b = putBool(b, l.Delayed)
				b = putStr(b, l.Label)
				b = putU64(b, math.Float64bits(l.Odds))
				b = putU64(b, math.Float64bits(l.Bid))
				b = putU64(b, math.Float64bits(l.Ask))
				if l.Levels == nil {
					b = putU64(b, math.MaxUint64)
				} else {
					b = putU64(b, uint64(len(l.Levels)))
					for _, v := range l.Levels {
						b = putU64(b, math.Float64bits(v.Odds))
						b = putU64(b, math.Float64bits(v.Stake))
					}
				}
				b = putFloatPtr(b, l.Limit)
				b = putStr(b, l.Ref)
				b = putStr(b, l.Via)
				b = putU64(b, 0) // DepthAt, zeroed
				b = putStr(b, l.DepthVia)
				b = putStr(b, l.VenueMarket)
				b = putStr(b, l.VenueSelection)
			}
			b = putBool(b, q.EVEligible)
			b = putU64(b, 0) // Observed, zeroed
			b = putStr(b, q.Feed)
		}
	}
	sum := sha256.Sum256(b)
	if cap(b) <= 1<<20 { // don't pin a freak market's buffer
		*bp = b
		hashBufs.Put(bp)
	}
	return hex.EncodeToString(sum[:])
}

var hashBufs = sync.Pool{New: func() any { b := make([]byte, 0, 16<<10); return &b }}

func putU64(b []byte, v uint64) []byte { return binary.LittleEndian.AppendUint64(b, v) }

func putStr(b []byte, s string) []byte {
	return append(putU64(b, uint64(len(s))), s...)
}

func putBool(b []byte, v bool) []byte {
	if v {
		return putU64(b, 1)
	}
	return putU64(b, 0)
}

func putFloatPtr(b []byte, p *float64) []byte {
	if p == nil {
		return putU64(b, 0)
	}
	return putU64(putU64(b, 1), math.Float64bits(*p))
}

func putTime(b []byte, t time.Time) []byte {
	if t.IsZero() {
		return putU64(b, 0)
	}
	_, offset := t.Zone()
	b = putU64(b, 1)
	b = putU64(b, uint64(t.UnixNano()))
	return putU64(b, uint64(int64(offset)))
}

// fastShape is the hashed shape of domain.Market fastMarketHash was written
// for (shapeOf's output). Regenerate it only together with fastMarketHash.
const fastShape = "Market{ID:string,Fixture:Fixture{ID:string,Sport:string,TeamA:string,TeamB:string,NameA:string,NameB:string,Start:time,Live:bool},Key:string,Subject:string,Line:*float64,Quotes:map[string]Quote{Stale:bool,Fixture:string,Market:string,Subject:string,Line:*float64,Legs:[3]Leg{ViaBooks:[]BookPrice{Book:string,Odds:float64,Since:time},SourceAt:time,Delayed:bool,Label:string,Odds:float64,Bid:float64,Ask:float64,Levels:[]Level{Odds:float64,Stake:float64},Limit:*float64,Ref:string,Via:string,DepthAt:time,DepthVia:string,VenueMarket:string,VenueSelection:string},EVEligible:bool,Observed:time,Feed:string}}"

var fastShapeOK = shapeOf(reflect.TypeOf(domain.Market{})) == fastShape

// shapeOf describes a type exactly as hasher.value walks it: the hashed
// fields of every struct, in order, with their kinds.
func shapeOf(t reflect.Type) string {
	var sb strings.Builder
	var walk func(t reflect.Type)
	walk = func(t reflect.Type) {
		switch t.Kind() {
		case reflect.Struct:
			if t == timeType {
				sb.WriteString("time")
				return
			}
			sb.WriteString(t.Name() + "{")
			for n, i := range fieldsOf(t) {
				if n > 0 {
					sb.WriteString(",")
				}
				sb.WriteString(t.Field(i).Name + ":")
				walk(t.Field(i).Type)
			}
			sb.WriteString("}")
		case reflect.Map:
			sb.WriteString("map[" + t.Key().Kind().String() + "]")
			walk(t.Elem())
		case reflect.Slice:
			sb.WriteString("[]")
			walk(t.Elem())
		case reflect.Array:
			sb.WriteString("[" + itoa(t.Len()) + "]")
			walk(t.Elem())
		case reflect.Pointer:
			sb.WriteString("*")
			walk(t.Elem())
		default:
			sb.WriteString(t.Kind().String())
		}
	}
	walk(t)
	return sb.String()
}

func itoa(n int) string {
	if n == 0 {
		return "0"
	}
	var d []byte
	for ; n > 0; n /= 10 {
		d = append([]byte{byte('0' + n%10)}, d...)
	}
	return string(d)
}
