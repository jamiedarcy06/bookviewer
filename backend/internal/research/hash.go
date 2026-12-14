package research

import (
	"encoding/binary"
	"io"
	"sync"
	"encoding/hex"
	"hash"
	"math"
	"reflect"
	"sort"
	"time"

	"crypto/sha256"
)

// marketHash identifies a market's economic inputs: every exported field of
// the market (as JSON would see them), with observation/transport timestamps
// (Quote.Observed, Leg.SourceAt, Leg.DepthAt, BookPrice.Since) zeroed by the
// caller's normalisation. It used to JSON-encode and SHA the market, which was
// ~45% of replay CPU plus most of its GC (profiled 2026-11-11). This walks the
// same fields by reflection into SHA-256 directly, with no JSON. Walking every
// exported field means a field added to the domain types later is covered
// automatically, as it was with JSON.
type hasher struct {
	h   hash.Hash
	buf [8]byte
}

var timeType = reflect.TypeOf(time.Time{})

func (s *hasher) u64(v uint64) {
	binary.LittleEndian.PutUint64(s.buf[:], v)
	s.h.Write(s.buf[:])
}

func (s *hasher) str(v string) {
	s.u64(uint64(len(v)))
	io.WriteString(s.h, v) // sha256's digest writes strings without a copy
}

// fieldsOf caches each struct type's hashed fields: exported and not json:"-".
var fieldCache sync.Map

func fieldsOf(t reflect.Type) []int {
	if cached, ok := fieldCache.Load(t); ok {
		return cached.([]int)
	}
	fields := []int{}
	for i := 0; i < t.NumField(); i++ {
		if f := t.Field(i); f.IsExported() && f.Tag.Get("json") != "-" {
			fields = append(fields, i)
		}
	}
	fieldCache.Store(t, fields)
	return fields
}

func (s *hasher) value(v reflect.Value) {
	switch v.Kind() {
	case reflect.Struct:
		if v.Type() == timeType {
			t := v.Interface().(time.Time)
			if t.IsZero() {
				s.u64(0)
				return
			}
			_, offset := t.Zone()
			s.u64(1)
			s.u64(uint64(t.UnixNano()))
			s.u64(uint64(int64(offset)))
			return
		}
		for _, i := range fieldsOf(v.Type()) {
			s.value(v.Field(i))
		}
	case reflect.Map:
		if v.Type().Key().Kind() != reflect.String {
			panic("marketHash: only string-keyed maps hash deterministically")
		}
		keys := v.MapKeys()
		sort.Slice(keys, func(i, j int) bool { return keys[i].String() < keys[j].String() })
		s.u64(uint64(len(keys)))
		for _, k := range keys {
			s.value(k)
			s.value(v.MapIndex(k))
		}
	case reflect.Slice:
		if v.IsNil() {
			s.u64(math.MaxUint64)
			return
		}
		fallthrough
	case reflect.Array:
		s.u64(uint64(v.Len()))
		for i := 0; i < v.Len(); i++ {
			s.value(v.Index(i))
		}
	case reflect.Pointer, reflect.Interface:
		if v.IsNil() {
			s.u64(0)
			return
		}
		s.u64(1)
		s.value(v.Elem())
	case reflect.String:
		s.str(v.String())
	case reflect.Bool:
		if v.Bool() {
			s.u64(1)
		} else {
			s.u64(0)
		}
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		s.u64(uint64(v.Int()))
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		s.u64(v.Uint())
	case reflect.Float32, reflect.Float64:
		s.u64(math.Float64bits(v.Float()))
	default:
		panic("marketHash: unsupported kind " + v.Kind().String())
	}
}

func digest(v any) string {
	s := &hasher{h: sha256.New()}
	s.value(reflect.ValueOf(v))
	return hex.EncodeToString(s.h.Sum(nil))
}
