package engine

import "strings"

// Soccer player spellings (UCL/EPL), caught live 2026-11-26: the /mappings
// page listed 123 UCL orphans on nine games, almost all one player under two
// names that samePlayer (first name + squeezed surname) can't see:
//
//   - transliteration: Ukrainian/Russian/Azerbaijani names come in every
//     romanisation ("mykola matviienko / matviyenko / matvienko", "oleksandr
//     karavaiev / karavaev", "aleksey isaev / isayev", "rahman dasdamirov /
//     dashdamirov", "abdulla xaybulayev / abdulakh khaybulaev", "valeriy /
//     valerii bondar", "illya / illia zabarnyi", "oleg / oleh ocheretko");
//   - middle names one book prints and the rest drop ("jakob segadal hansen",
//     "martin ove roseth", "emmanuel dennis ayaosi", "wesley vinicius franca
//     lima"), or a given name dropped ("munir levent mercan", "caumenan
//     nguessan");
//   - PointsBet's initial over a multi-word given name ("a bonny" = "ange yoan
//     bonny", "i kahveci" = "irfan can kahveci");
//   - Korean order ("kim min jae" / "min jae kim");
//   - one-letter typos in a long surname ("jesse bisiwi / bisiwu", "irakli
//     azarov / azarovi", "hamza igmane / igamane").
//
// reconcilePlayers still folds a name only onto the ONE known name on that
// game this accepts, so two candidates (a "j chabot" beside two Chabots)
// leave it alone. Only soccer: a US roster has too many shared surnames.
func soccerSamePlayer(a, b string) bool {
	ta, tb := soccerTokens(a), soccerTokens(b)
	if len(ta) == 0 || len(tb) == 0 {
		return false
	}
	if len(ta) > len(tb) {
		ta, tb, a, b = tb, ta, b, a
	}
	if strings.Join(ta, " ") == strings.Join(tb, " ") {
		return true
	}
	if len(ta) == 1 {
		// A bare surname ("foden"), or a mononym that is the first of a 3+
		// word legal name ("alisson" / "alisson ramses becker").
		return ta[0] == tb[len(tb)-1] || len(tb) >= 3 && len(ta[0]) >= 4 && ta[0] == tb[0]
	}
	if len(ta) == len(tb) && sameMultiset(ta, tb) {
		return true
	}
	last, llast := ta[len(ta)-1], tb[len(tb)-1]
	lastOK := last == llast || len(llast) >= 5 && within1(last, llast)
	switch {
	case ta[0] == tb[0]:
		// Same given name: the rest runs in order through the other's rest
		// ("wesley franca" / "wesley vinicius franca lima"), the surname
		// allowed one slip when everything else lines up.
		if subsequence(ta[1:], tb[1:]) {
			return true
		}
		return lastOK && subsequence(ta[1:len(ta)-1], tb[1:len(tb)-1])
	case firstNamesFit(ta[0], tb[0]) || initialOf(a, b):
		// An initial, a prefix or a one-letter romanisation of the given
		// name: only with the identical surname.
		return last == llast && subsequence(ta[1:len(ta)-1], tb[1:len(tb)-1])
	}
	// A given name dropped: the shorter is one run of the longer.
	return contiguous(ta, tb)
}

// initialOf: a's given name is the initial of b's as printed (the keys
// rewrite "phil" to "fil", "khayal" to "hayal").
func initialOf(a, b string) bool {
	return len(a) > 1 && a[1] == ' ' && len(b) > 1 && a[0] == b[0]
}

func firstNamesFit(a, b string) bool {
	if len(a) > len(b) {
		a, b = b, a
	}
	if strings.HasPrefix(b, a) && (len(a) == 1 || len(a) >= 3) {
		return true
	}
	return len(a) >= 4 && within1(a, b)
}

// soccerTokens: each token reduced to a romanisation-free key -- kh/x -> h,
// sh -> s, th -> t, a glide i/y between vowels dropped, y -> i, doubled
// letters single.
func soccerTokens(s string) []string {
	ts := strings.Fields(s)
	for i, t := range ts {
		ts[i] = soccerKey(t)
	}
	return ts
}

var soccerDigraphs = strings.NewReplacer("kh", "h", "x", "h", "sh", "s", "th", "t")

func soccerKey(t string) string {
	b := []byte(soccerDigraphs.Replace(t))
	vowel := func(c byte) bool { return strings.IndexByte("aeiou", c) >= 0 }
	out := make([]byte, 0, len(b))
	for i, c := range b {
		if (c == 'y' || c == 'i') && i > 0 && i+1 < len(b) && vowel(b[i-1]) && b[i-1] != 'y' && vowel(b[i+1]) {
			continue
		}
		if c == 'y' {
			c = 'i'
		}
		if n := len(out); n > 0 && out[n-1] == c {
			continue
		}
		out = append(out, c)
	}
	return string(out)
}

func sameMultiset(a, b []string) bool {
	n := map[string]int{}
	for _, t := range a {
		n[t]++
	}
	for _, t := range b {
		if n[t]--; n[t] < 0 {
			return false
		}
	}
	return true
}

func subsequence(short, long []string) bool {
	i := 0
	for _, t := range long {
		if i < len(short) && short[i] == t {
			i++
		}
	}
	return i == len(short)
}

func contiguous(short, long []string) bool {
	for k := 0; k+len(short) <= len(long); k++ {
		if strings.Join(long[k:k+len(short)], " ") == strings.Join(short, " ") {
			return true
		}
	}
	return false
}

// within1: Levenshtein distance <= 1.
func within1(a, b string) bool {
	if len(a) > len(b) {
		a, b = b, a
	}
	if len(b)-len(a) > 1 {
		return false
	}
	i := 0
	for i < len(a) && a[i] == b[i] {
		i++
	}
	if len(a) == len(b) {
		return i == len(a) || a[i+1:] == b[i+1:]
	}
	return a[i:] == b[i+1:]
}
