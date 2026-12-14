package feeds

import (
	"bookviewer/internal/domain"
	"time"
)

func parseEPLSportsbet(f domain.Fixture, markets []any, at time.Time) []domain.Quote {
	out := []domain.Quote{}
	for _, x := range markets {
		m := obj(x)
		if m["statusCode"] != "A" {
			continue
		}
		name := str(m["name"])
		key, hint, n := eplMarket("sportsbet", name)
		if key == "" {
			continue
		}
		sels := []auSelection{}
		for _, sx := range arr(m["selections"]) {
			s := obj(sx)
			if s["statusCode"] != "A" {
				continue
			}
			label := str(s["name"])
			leg := located(priceLeg(label, num(obj(s["price"])["winPrice"])), name, label)
			v := auSelection{Label: label, Leg: leg}
			if s["handicap"] != nil {
				v.Line = domain.Ptr(num(s["handicap"]))
			}
			sels = append(sels, v)
		}
		out = append(out, eplQuotes(f, key, hint, n, sels, at)...)
	}
	return uniqueQuotes(out)
}
