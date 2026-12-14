package feeds

import (
	"strings"
	"sync"
)

var collegeUnknown = struct {
	sync.Mutex
	names map[string]map[string]string
}{names: map[string]map[string]string{}}

func noteCollegeUnknown(sport, name, id string) {
	if strings.TrimSpace(name) == "" {
		return
	}
	collegeUnknown.Lock()
	defer collegeUnknown.Unlock()
	if collegeUnknown.names[sport] == nil {
		collegeUnknown.names[sport] = map[string]string{}
	}
	if len(collegeUnknown.names[sport]) < 256 {
		collegeUnknown.names[sport][name] = id
	}
}

// CollegeUnresolvedNames makes rejected school spellings visible to live
// matching audits, including non-D1 opponents that must remain unmatched.
// Never guess a school from its mascot or silently drop failures from the audit.
func CollegeUnresolvedNames() map[string]map[string]string {
	collegeUnknown.Lock()
	defer collegeUnknown.Unlock()
	out := map[string]map[string]string{}
	for sport, names := range collegeUnknown.names {
		out[sport] = map[string]string{}
		for name, id := range names {
			out[sport][name] = id
		}
	}
	return out
}

var tennisUnknown = struct {
	sync.Mutex
	names map[string]string
}{names: map[string]string{}}

func noteTennisUnknown(name, id string) {
	if strings.TrimSpace(name) == "" {
		return
	}
	tennisUnknown.Lock()
	defer tennisUnknown.Unlock()
	if len(tennisUnknown.names) < 256 {
		tennisUnknown.names[name] = id
	}
}

// TennisUnresolvedNames lists names that failed to resolve while their
// opponent was a main-draw player: a spelling to check, never guessed.
func TennisUnresolvedNames() map[string]string {
	tennisUnknown.Lock()
	defer tennisUnknown.Unlock()
	out := map[string]string{}
	for k, v := range tennisUnknown.names {
		out[k] = v
	}
	return out
}
