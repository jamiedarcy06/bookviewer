package archive

import (
	"encoding/json"
	"os"
	"strconv"
	"testing"
	"time"
)

// Cases were produced by CPython 3.12 (json.dumps, frame_epoch); see
// testdata/pycases.json. Ids must match the Python research index exactly.
func TestPythonCompatibleEncoding(t *testing.T) {
	raw, err := os.ReadFile("testdata/pycases.json")
	if err != nil {
		t.Fatal(err)
	}
	var c struct {
		Floats  [][2]json.RawMessage `json:"floats"`
		Strings [][2]string          `json:"strings"`
		IDs     [][2]json.RawMessage `json:"ids"`
		Times   [][2]string          `json:"times"`
	}
	if err = json.Unmarshal(raw, &c); err != nil {
		t.Fatal(err)
	}
	for _, f := range c.Floats {
		var v float64
		var want string
		_ = json.Unmarshal(f[0], &v)
		_ = json.Unmarshal(f[1], &want)
		if got := pyFloat(v); got != want {
			t.Errorf("pyFloat(%v) = %s, Python %s", v, got, want)
		}
	}
	for _, s := range c.Strings {
		if got := pyString(s[0]); got != s[1] {
			t.Errorf("pyString(%q) = %s, Python %s", s[0], got, s[1])
		}
	}
	for _, id := range c.IDs {
		var args []any
		var want string
		_ = json.Unmarshal(id[0], &args)
		_ = json.Unmarshal(id[1], &want)
		var line *float64
		if args[3] != nil {
			v := args[3].(float64)
			line = &v
		}
		if got := economicID(args[0].(string), args[1].(string), args[2].(string), line); got != want {
			t.Errorf("economicID(%v) = %s, Python %s", args, got, want)
		}
	}
	for _, tc := range c.Times {
		at, err := time.Parse(time.RFC3339Nano, tc[0])
		if err != nil {
			t.Fatal(err)
		}
		want, _ := strconv.ParseFloat(tc[1], 64)
		if got := epoch(at); got != want {
			t.Errorf("epoch(%s) = %v, Python %v", tc[0], got, want)
		}
	}
}
