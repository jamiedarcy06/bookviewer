package feeds

import "testing"

func TestLadbrokesManifestBothQuotings(t *testing.T) {
	h := "f0ac8bacb623e9cf16de27e88c7a9114b7f7f6756cb0177f202aa442ae9ecc9d"
	for _, src := range []string{
		`{"SportingCategoryScreen":"` + h + `","X":"1"}`,
		"SportingCategoryScreen:`" + h + "`,SportingCompetitionPopularSameGameMultis:`46204ce1d6f4370ce04f4e5f6e5039ded30f62b17e96cce0c0b94a8981bc5356`",
	} {
		m := ladsOperation.FindStringSubmatch(src)
		if m == nil || m[1] != h {
			t.Fatalf("no hash in %q: %v", src, m)
		}
	}
	if m := ladsOp("SportingRegionScreen").FindStringSubmatch("SportingRegionScreenX:`" + h + "`"); m != nil {
		t.Fatalf("matched a longer operation name: %v", m)
	}
}
