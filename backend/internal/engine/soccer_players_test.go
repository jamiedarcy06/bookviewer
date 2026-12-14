package engine

import (
	"bookviewer/internal/domain"
	"bookviewer/internal/fair"
	"bookviewer/internal/identity"
	"testing"
)

// Every pair the 2026-11-26 UCL orphan list showed as one player.
func TestSoccerSamePlayerLiveSplits(t *testing.T) {
	same := [][2]string{
		{"mykola matviienko", "mykola matviyenko"}, {"mykola matvienko", "mykola matviienko"},
		{"oleksandr karavaiev", "oleksandr karavaev"}, {"aleksey isaev", "aleksey isayev"},
		{"rahman dasdamirov", "rahman dashdamirov"}, {"umarali rahmonaliyev", "umarali rakhmonaliev"},
		{"umarli rahmonaliev", "umarali rakhmonaliev"}, {"abdulla xaybulayev", "abdulakh khaybulaev"},
		{"abdullah khaybulayev", "abdulakh khaybulayev"}, {"valeriy bondar", "valerii bondar"},
		{"v bondar", "valerii bondar"}, {"illya zabarnyi", "illia zabarnyi"}, {"oleg ocheretko", "oleh ocheretko"},
		{"xayal aliyev", "khayal aliyev"}, {"kiril fesyun", "kiril fesiun"}, {"marian shved", "maryan shved"},
		{"mattheo lavelli", "matteo lavelli"}, {"b el khannous", "bilal el khannouss"},
		{"jakob hansen", "jakob segadal hansen"}, {"martin roseth", "martin ove roseth"},
		{"emmanuel ayaosi", "emmanuel dennis ayaosi"}, {"hakon arnar haraldsson", "hakon haraldsson"},
		{"herman johan haugen", "herman haugen"}, {"rafael ferreira nel", "rafael nel"},
		{"lassina franck traore", "lassina traore"}, {"luis javier suarez", "luis suarez"},
		{"wesley franca", "wesley vinicius franca lima"}, {"argus driessche", "argus vanden driessche"},
		{"munir levent mercan", "levent mercan"}, {"nizar el jmili", "nizar el jmili ben hamou"},
		{"a bonny", "ange yoan bonny"}, {"i kahveci", "irfan can kahveci"}, {"j mickels", "joy lance mickels"},
		{"m yandas", "mert hakan yandas"}, {"kim min jae", "min jae kim"}, {"lee kang in", "kang in lee"},
		{"jesse bisiwi", "jesse bisiwu"}, {"irakli azarov", "irakli azarovi"}, {"hamza igmane", "hamza igamane"},
		{"sondre bjorshol", "sondre flem bjornshol"}, {"safonov", "matvey safonov"},
		{"kaique pereira", "kaique pereira azarias"}, {"pedro lima", "pedro lima barros"},
	}
	for _, p := range same {
		if !soccerSamePlayer(p[0], p[1]) || !soccerSamePlayer(p[1], p[0]) {
			t.Errorf("%q / %q should be one player", p[0], p[1])
		}
	}
	different := [][2]string{
		{"tiago santos", "tiago morais"}, {"james smith", "john smith"}, {"phil foden", "alex foden"},
		{"lucas hernandez", "theo hernandez"}, {"marlon gomes", "marlon santos"}, {"gabriel teixeira", "gabriel carvalho"},
		{"jalen williams", "jaylin williams"}, {"xavi simons", "xavi espart"}, {"kaique", "kaique pereira"},
	}
	for _, p := range different {
		if soccerSamePlayer(p[0], p[1]) {
			t.Errorf("%q / %q are different players", p[0], p[1])
		}
	}
	if got := identity.EPLPlayer("Cəfər Muxtarov"); got != "cafar muxtarov" {
		t.Errorf("schwa: %q", got)
	}
}

// The fold stays unique: an initial next to two compatible full names is
// left alone, and a later spelling joins the first one registered.
func TestUCLReconcileFoldsSpellings(t *testing.T) {
	e := New(nil, fair.Default())
	fm := map[string]string{"raw": "game"}
	q := func(names ...string) []domain.Quote {
		out := []domain.Quote{}
		for _, n := range names {
			out = append(out, domain.Quote{Fixture: "raw", Market: "ucl_player_goals", Subject: n, Legs: [3]domain.Leg{{Label: n + " Over 0.5"}}})
		}
		return out
	}
	e.reconcilePlayers(q("rahman dashdamirov", "jakob segadal hansen", "jeff chabot", "jordan chabot"), fm)
	out := e.reconcilePlayers(q("rahman dasdamirov", "jakob hansen", "j chabot"), fm)
	want := []string{"rahman dashdamirov", "jakob segadal hansen", "j chabot"}
	for i, w := range want {
		if out[i].Subject != w || out[i].Legs[0].Label != w+" Over 0.5" {
			t.Fatalf("got %+v", out)
		}
	}
}
