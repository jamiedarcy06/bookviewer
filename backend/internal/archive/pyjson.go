// Package archive builds the research archive straight from the journal: a
// sequential, checkpointed native replay that keeps, per finished game, every
// bettable outcome's price stretches at or above an EV floor plus its closing
// values, on the recording drive. It ports the reduction research/storage.py
// did over its SQLite index (positions, intervals, closing) -- ids included, so
// both produce the same archive.
package archive

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"math"
	"strconv"
	"strings"
	"time"
	"unicode/utf16"
)

// pyFloat formats v as Python's repr(float) (json.dumps uses it): the
// shortest round-trip digits, fixed notation when -4 <= exponent < 16 (with
// ".0" when integral), otherwise d[.ddd]e[+-]XX.
func pyFloat(v float64) string {
	if math.IsNaN(v) || math.IsInf(v, 0) {
		panic("pyFloat: non-finite value") // json.dumps(allow_nan=False) refuses
	}
	e := strconv.FormatFloat(v, 'e', -1, 64) // e.g. -2.195e+02
	sign := ""
	if e[0] == '-' {
		sign, e = "-", e[1:]
	}
	mant, expText, _ := strings.Cut(e, "e")
	exp, _ := strconv.Atoi(expText)
	digits := strings.Replace(mant, ".", "", 1)
	if -4 <= exp && exp < 16 {
		var out string
		if exp >= 0 {
			if len(digits) <= exp+1 {
				out = digits + strings.Repeat("0", exp+1-len(digits)) + ".0"
			} else {
				out = digits[:exp+1] + "." + digits[exp+1:]
			}
		} else {
			out = "0." + strings.Repeat("0", -exp-1) + digits
		}
		return sign + out
	}
	m := digits[:1]
	if len(digits) > 1 {
		m += "." + digits[1:]
	}
	es := "+"
	if exp < 0 {
		es, exp = "-", -exp
	}
	return fmt.Sprintf("%s%se%s%02d", sign, m, es, exp)
}

// pyString is json.dumps(s) with ensure_ascii=True.
func pyString(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		default:
			// Python escapes everything outside printable ASCII (' '..'~').
			switch {
			case r >= 0x20 && r <= 0x7e:
				b.WriteRune(r)
			case r >= 0x10000:
				a, c := utf16.EncodeRune(r)
				fmt.Fprintf(&b, `\u%04x\u%04x`, a, c)
			default:
				fmt.Fprintf(&b, `\u%04x`, r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

func sha24(text string) string {
	sum := sha256.Sum256([]byte(text))
	return hex.EncodeToString(sum[:])[:24]
}

// economicID is storage.canonical_row's market id:
// sha256(json.dumps([fixture, market, subject, line], separators=(",",":")))[:24].
func economicID(fixture, market, subject string, line *float64) string {
	l := "null"
	if line != nil {
		l = pyFloat(*line)
	}
	return sha24("[" + pyString(fixture) + "," + pyString(market) + "," + pyString(subject) + "," + l + "]")
}

// positionID is sha256(f"{mid}|{side}|{venue}")[:24].
func positionID(mid string, side int, venue string) string {
	return sha24(mid + "|" + strconv.Itoa(side) + "|" + venue)
}

// epoch is storage.frame_epoch: Python datetimes hold microseconds, so a
// nanosecond time rounds UP to the next microsecond (an entry never precedes
// the frame it was known in), then seconds as a float exactly as
// datetime.timestamp() computes them (integer microseconds / 1e6).
func epoch(t time.Time) float64 {
	ns := t.UnixNano()
	us := ns / 1000
	if ns%1000 > 0 {
		us++
	} else if ns%1000 < 0 {
		// Before 1970 truncation runs the other way; never happens for frames.
		us = int64(math.Ceil(float64(ns) / 1000))
	}
	return float64(us) / 1e6
}
