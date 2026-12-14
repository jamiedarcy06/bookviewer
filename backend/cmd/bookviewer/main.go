package main

import (
	"bookviewer/internal/backtest"
	"bookviewer/internal/depth"
	"bookviewer/internal/domain"
	"bookviewer/internal/engine"
	"bookviewer/internal/fair"
	"bookviewer/internal/feeds"
	"bookviewer/internal/httpapi"
	"bookviewer/internal/journal"
	"bookviewer/internal/kalshiauth"
	"bookviewer/internal/mockbets"
	"bookviewer/internal/pricing"
	"bookviewer/internal/ptoauth"
	"bookviewer/internal/research"
	"bookviewer/internal/service"
	"bookviewer/internal/sgm"
	"bookviewer/internal/transport"
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"runtime/debug"
	"strings"
	"syscall"
	"time"
	_ "time/tzdata"
)

func main() {
	err := run()
	if err != nil {
		slog.Error("bookviewer stopped", "error", err)
	}
	serverLog.Close()
	if err != nil {
		os.Exit(1)
	}
}
func loadEnv(path string) {
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		k = strings.TrimSpace(k)
		v = strings.Trim(strings.TrimSpace(v), "\"'")
		if ok && os.Getenv(k) == "" {
			_ = os.Setenv(k, v)
		}
	}
}
func defaultData() string {
	if p := os.Getenv("BOOKVIEWER_GO_DATA"); p != "" {
		return p
	}
	if p := os.Getenv("LOCALAPPDATA"); p != "" {
		return filepath.Join(p, "bookviewer-go", "recordings")
	}
	return "data/recordings"
}
func defaultSports() string {
	if s := strings.TrimSpace(os.Getenv("BOOKVIEWER_SPORTS")); s != "" {
		return s
	}
	return "nba,nfl,ncaab,ncaaf,epl,ucl,laliga,tennis"
}

func parseSports(value string) ([]string, error) {
	var sports []string
	seen := map[string]bool{}
	for _, raw := range strings.Split(value, ",") {
		s := strings.ToLower(strings.TrimSpace(raw))
		if !domain.ValidSport(s) {
			return nil, fmt.Errorf("unsupported sport %q", raw)
		}
		if !seen[s] {
			sports = append(sports, s)
			seen[s] = true
		}
	}
	return sports, nil
}
func run() error {
	if len(os.Args) > 1 && os.Args[1] == "pto-auth" {
		return ptoauth.Run(os.Args[2:], os.Stdout)
	}
	loadEnv(".env")
	loadEnv("../.env")
	if len(os.Args) > 1 && os.Args[1] == "kalshi-check" {
		signer, err := kalshiauth.Load(os.Getenv("KALSHI_API_KEY_ID"), os.Getenv("KALSHI_PRIVATE_KEY_PATH"))
		if err != nil {
			return err
		}
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		sch := transport.New(ctx, time.Second, nil)
		sch.SetSigner(signer.Sign)
		var result map[string]any
		if _, err = sch.JSON(ctx, "https://api.elections.kalshi.com/trade-api/v2/account/limits", nil, "board", 0, &result); err != nil {
			return err
		}
		return json.NewEncoder(os.Stdout).Encode(result)
	}
	if len(os.Args) > 1 && os.Args[1] == "kalshi-keygen" {
		fs := flag.NewFlagSet("kalshi-keygen", flag.ContinueOnError)
		dir := fs.String("dir", "", "local directory outside version control")
		if err := fs.Parse(os.Args[2:]); err != nil {
			return err
		}
		if *dir == "" {
			return fmt.Errorf("--dir is required")
		}
		if err := kalshiauth.Generate(*dir); err != nil {
			return err
		}
		fmt.Println("Generated private.pem and public.pem. Register public.pem with Kalshi and use the NEW returned key ID.")
		return nil
	}
	if len(os.Args) > 1 && os.Args[1] == "stop" {
		fs := flag.NewFlagSet("stop", flag.ContinueOnError)
		data := fs.String("data", defaultData(), "recording directory of the server to stop")
		if err := fs.Parse(os.Args[2:]); err != nil {
			return err
		}
		return os.WriteFile(filepath.Join(*data, "shutdown.request"), []byte("stop\n"), 0600)
	}
	if len(os.Args) > 1 && (os.Args[1] == "replay" || os.Args[1] == "validate") {
		return replay(os.Args[1], os.Args[2:])
	}
	fs := flag.NewFlagSet("bookviewer", flag.ContinueOnError)
	addr := fs.String("addr", "127.0.0.1:4100", "HTTP listen address (loopback only)")
	data := fs.String("data", defaultData(), "fresh recording directory, preferably on SSD")
	archive := fs.String("archive", "", "Python research archive JSON (default: DATA/research/archive.json)")
	journalDir := fs.String("journal", "", "recording directory the archive's market inspector reads (default: -data)")
	live := fs.Bool("live", false, "enable actual venue requests (default: labelled offline demo)")
	venueList := fs.String("venues", "pinnacle,polymarket_us,kalshi,polymarket,novig,betfair,ladbrokes,sportsbet,pointsbet,tab,tabtouch,betr,unibet,fourcasters", "native collectors to start")
	sportList := fs.String("sports", defaultSports(), "comma-separated leagues (BOOKVIEWER_SPORTS; default nba,nfl,ncaab,ncaaf,epl,ucl,laliga,tennis)")
	poll := fs.Duration("poll", 30*time.Second, "minimum pause between a venue/sport's completed fetches")
	ptoCredentials := fs.String("pto-credentials", os.Getenv("BOOKVIEWER_PTO_CREDENTIALS"), "existing private PTO identity directory; enables NBA/NFL PickTheOdds")
	clvOnly := fs.Bool("clv-only", false, "sleep mode: collect only the games of open bets (bet log + mock bets), for their closing lines")
	pricingPath := fs.String("pricing", os.Getenv("BOOKVIEWER_PRICING"), "pricing settings JSON, a patch onto the fair defaults (default: pricing.json in the working directory or its parent)")
	if err := fs.Parse(os.Args[1:]); err != nil {
		return err
	}
	if *poll < 5*time.Second {
		return fmt.Errorf("poll must be at least 5s")
	}
	host, _, err := net.SplitHostPort(*addr)
	if err != nil {
		return err
	}
	ip := net.ParseIP(host)
	if ip == nil || !ip.IsLoopback() {
		return fmt.Errorf("listen address must be a loopback IP")
	}
	sports, err := parseSports(*sportList)
	if err != nil {
		return err
	}
	if *clvOnly {
		// Nothing is admitted until the open bets are read below. Set before any
		// collector exists: PickTheOdds resolves its games in Prepare.
		feeds.SetGate([]domain.Fixture{})
		// The point of sleeping is memory: collect at 2x the (small) live set
		// and keep the ceiling low, not memlimit.go's full-board 300 / 3 GiB.
		if os.Getenv("GOGC") == "" {
			debug.SetGCPercent(100)
		}
		if os.Getenv("GOMEMLIMIT") == "" {
			debug.SetMemoryLimit(512 << 20)
		}
		slog.Info("CLV-only sleep mode: collecting only the games of open bets")
	}
	loadEnv(".env")
	loadEnv("../.env")
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	writer, err := journal.Open(*data)
	if err != nil {
		return err
	}
	// Pricing settings (pricing.json): the run record below carries the
	// result, so the archive replay prices with it from this run on.
	pricingConfig, err := loadPricing(*pricingPath)
	if err != nil {
		return err
	}
	backtest.ClosingConfig = pricingConfig
	e := engine.New(writer, pricingConfig)
	svc := service.New(e, writer)
	svc.Sports = append([]string{}, sports...)
	var cs []feeds.Collector
	var fourcasters *feeds.Fourcasters
	var picktheodds *feeds.PickTheOdds
	var ptoError string
	var kalshi *feeds.Kalshi
	// One TAB block pause for the board feed and the SGM pricer, kept on disk.
	// TAB's API answers only a Chrome-earned Akamai session from this IP
	// (since 2026-12-08 evening): the board feed and the SGM pricer share one.
	tabFeed := &feeds.TAB{PauseFile: filepath.Join(*data, "tab-block.json"), Session: &feeds.TABSession{}}
	mode := "demo"
	if *live {
		mode = "live"
		// Selecting Unabated makes it authoritative for Poly US, including liquidity.
		// Both views share downloads; expired snapshots remain display-only.
		var unabated *feeds.Unabated
		for _, v := range strings.Split(*venueList, ",") {
			if v == "unabated" || v == "polymarket_us" {
				sch := transport.New(ctx, 2*time.Second, nil)
				sch.MaxResponseBytes = 384 << 20
				unabated = &feeds.Unabated{HTTP: feeds.HTTP{S: sch}}
				svc.Schedulers["unabated"] = sch
				cs = append(cs, unabated)
				break
			}
		}
		for _, v := range strings.Split(*venueList, ",") {
			if v == "unabated" {
				continue
			}
			if v == "polymarket_us" && unabated != nil {
				cs = append(cs, &feeds.UnabatedPolyUS{Source: unabated})
				// Relays retain full-game/player coverage. Native NBA period
				// catalogs supply the quarter markets they omit, sharing the
				// existing gateway pacer with order books and slug resolution.
				svc.Schedulers[v] = transport.New(ctx, 500*time.Millisecond, map[string]time.Duration{"depth": 2 * time.Second, "slugs": 2 * time.Second})
				cs = append(cs, &feeds.PolyUSPeriods{Source: &feeds.PolyUS{HTTP: feeds.HTTP{S: svc.Schedulers[v]}}})
				continue
			}
			gap := time.Second
			switch v {
			case "kalshi":
				gap = 3 * time.Second
			case "novig":
				gap = 3 * time.Second
			case "pinnacle":
				gap = 500 * time.Millisecond
			case "polymarket_us":
				gap = 500 * time.Millisecond
			case "polymarket":
				gap = 500 * time.Millisecond
			case "sportsbet":
				gap = 500 * time.Millisecond
			case "tab":
				// TAB's Akamai blocks this IP on volume (2026-12-08): <= 10/min.
				gap = 6 * time.Second
			case "unibet", "tabtouch", "fourcasters", "betfair", "ladbrokes", "pointsbet", "betr", "prophetx":
				gap = time.Second
			default:
				closeCtx, closeCancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer closeCancel()
				_ = writer.Close(closeCtx)
				return fmt.Errorf("unknown or unported venue %q", v)
			}
			if v == "kalshi" && os.Getenv("KALSHI_API_KEY_ID") != "" && os.Getenv("KALSHI_PRIVATE_KEY_PATH") != "" {
				gap = time.Second
			}
			depthGap := 5 * time.Second
			if v == "polymarket_us" {
				depthGap = 2 * time.Second
			}
			sch := transport.New(ctx, gap, map[string]time.Duration{"depth": depthGap, "slugs": 2 * time.Second})
			if v == "kalshi" && os.Getenv("KALSHI_API_KEY_ID") != "" && os.Getenv("KALSHI_PRIVATE_KEY_PATH") != "" {
				signer, err := kalshiauth.Load(os.Getenv("KALSHI_API_KEY_ID"), os.Getenv("KALSHI_PRIVATE_KEY_PATH"))
				if err != nil {
					return err
				}
				sch.SetSigner(signer.Sign)
			}
			if v == "betr" {
				sch.UseHTTP1()
			}
			if v == "pointsbet" {
				if err := sch.UseBrowserTLS(); err != nil {
					return err
				}
			}
			if v == "tab" {
				if err := tabFeed.Session.Configure(sch); err != nil {
					return err
				}
			}
			svc.Schedulers[v] = sch
			h := feeds.HTTP{S: sch}
			switch v {
			case "pinnacle":
				key := os.Getenv("PINNACLE_API_KEY")
				if key == "" {
					key = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
				}
				cs = append(cs, &feeds.Pinnacle{HTTP: h, APIKey: key})
			case "kalshi":
				kalshi = &feeds.Kalshi{HTTP: h}
				cs = append(cs, kalshi)
			case "polymarket_us":
				cs = append(cs, &feeds.PolyUS{HTTP: h})
			case "polymarket":
				cs = append(cs, &feeds.Polymarket{HTTP: h})
			case "novig":
				cs = append(cs, &feeds.Novig{HTTP: h})
			case "prophetx":
				cs = append(cs, &feeds.ProphetX{HTTP: h, APIKey: os.Getenv("PROPHETX_API_KEY"), AccessKey: os.Getenv("PROPHETX_ACCESS_KEY"), SecretKey: os.Getenv("PROPHETX_SECRET_KEY")})
			case "sportsbet":
				h.Headers = map[string]string{"Accept": "application/json", "apptoken": "cxp-desktop-web", "channel": "cxp", "Referer": "https://www.sportsbet.com.au/"}
				cs = append(cs, &feeds.Sportsbet{HTTP: h})
			case "betfair":
				cs = append(cs, &feeds.Betfair{HTTP: h, AppKey: os.Getenv("BETFAIR_APP_KEY"), Username: os.Getenv("BETFAIR_USERNAME"), Password: os.Getenv("BETFAIR_PASSWORD")})
			case "ladbrokes":
				cs = append(cs, &feeds.Ladbrokes{HTTP: h})
			case "pointsbet":
				h.Headers = map[string]string{"Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9", "Origin": "https://pointsbet.com.au", "Referer": "https://pointsbet.com.au/"}
				cs = append(cs, &feeds.PointsBet{HTTP: h})
			case "tab":
				h.Headers = feeds.TABHeaders()
				tabFeed.HTTP = h
				cs = append(cs, tabFeed)
			case "betr":
				h.Headers = map[string]string{"Accept": "application/json", "Content-Type": "application/json", "Origin": "https://www.betr.com.au", "Referer": "https://www.betr.com.au/"}
				cs = append(cs, &feeds.Betr{HTTP: h})
			case "unibet":
				cs = append(cs, &feeds.Kambi{HTTP: h, Venue: v, Brand: "ubau"})
			case "tabtouch":
				cs = append(cs, &feeds.Kambi{HTTP: h, Venue: v, Brand: "rwwawa"})
			case "fourcasters":
				fourcasters = &feeds.Fourcasters{HTTP: h, APIKey: os.Getenv("FOURCASTERS_API_KEY"), Sports: sports}
				cs = append(cs, fourcasters)
			}
		}
	} else {
		for _, v := range []string{"pinnacle", "sportsbet"} {
			cs = append(cs, &feeds.Demo{Venue: v, Base: time.Now().UTC()})
		}
	}
	if *live && *ptoCredentials != "" {
		identityDir := *ptoCredentials
		if !filepath.IsAbs(identityDir) {
			if _, err := os.Stat(identityDir); os.IsNotExist(err) {
				identityDir = filepath.Join("..", identityDir)
			}
		}
		session, openErr := ptoauth.OpenSession(identityDir, filepath.Join(identityDir, "firefox-profile.json"))
		if openErr != nil {
			ptoError = openErr.Error()
		} else {
			defer session.Close()
			direct := map[string]bool{}
			for _, collector := range cs {
				// Unabated's Poly US is a once-a-minute snapshot relay, not a
				// direct feed: PickTheOdds' streamed Poly US runs beside it and
				// the engine keeps whichever price is newer.
				if _, relay := collector.(*feeds.UnabatedPolyUS); relay {
					continue
				}
				direct[collector.Name()] = true
			}
			p := &feeds.PickTheOdds{Session: session, Sports: sports, Direct: direct, PlayerNames: e.PlayerSubjects}
			if kalshi != nil {
				p.Volume = kalshi.MoneylineVolume
			}
			prepare, stop := context.WithTimeout(ctx, 90*time.Second)
			prepareErr := p.Prepare(prepare)
			stop()
			if prepareErr != nil {
				ptoError = prepareErr.Error()
				_ = session.Close()
			} else {
				picktheodds = p
				cs = append(cs, p)
			}
		}
		if ptoError != "" {
			svc.ReportSourceError("picktheodds", ptoError)
			slog.Error("PickTheOdds disabled after initialization failure", "error", ptoError)
		}
	}
	svc.Mode = mode
	go func() {
		ticker := time.NewTicker(time.Second)
		defer ticker.Stop()
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				if _, err := os.Stat(filepath.Join(*data, "shutdown.request")); err == nil {
					_ = os.Remove(filepath.Join(*data, "shutdown.request"))
					cancel()
					return
				}
			}
		}
	}()
	depths := depth.New(e, svc.Schedulers)
	stream := &depth.Stream{Engine: e, MaxTokens: 20000}
	kalshiStream := &depth.KalshiStream{Engine: e}
	if sch := svc.Schedulers["kalshi"]; sch != nil && os.Getenv("KALSHI_API_KEY_ID") != "" && os.Getenv("KALSHI_PRIVATE_KEY_PATH") != "" {
		if signer, err := kalshiauth.Load(os.Getenv("KALSHI_API_KEY_ID"), os.Getenv("KALSHI_PRIVATE_KEY_PATH")); err == nil {
			kalshiStream.Sign = signer.Sign
		}
	}
	// Tennis exists only for players in a running tour event's main singles
	// draw (identity.TennisGame); the schedule keeps that pool current.
	var tennisSchedule *feeds.TennisSchedule
	for _, s := range sports {
		if s == "tennis" && *live {
			tennisSchedule = &feeds.TennisSchedule{S: transport.New(ctx, 2*time.Second, nil)}
			if os.Getenv("BOOKVIEWER_TENNIS_AUDIT") == "1" {
				log.Printf("tennis: AUDIT pool from Pinnacle's whole board (not tour draws) -- scratch servers only")
				key := os.Getenv("PINNACLE_API_KEY")
				if key == "" {
					key = "CmX2KcMrXuFmNg6YFbmTxE0y9CIrOi0R"
				}
				pin := &feeds.Pinnacle{HTTP: feeds.HTTP{S: tennisSchedule.S}, APIKey: key}
				tennisSchedule.AuditNames = func(ctx context.Context) ([]string, error) { return feeds.PinnacleTennisNames(ctx, pin) }
			}
			go tennisSchedule.Run(ctx)
		}
	}
	svc.ExtraHealth = func() map[string]any {
		on, games := feeds.Gated()
		extra := map[string]any{"clv_only": map[string]any{"on": on, "games": games}, "epl_unresolved_names": feeds.EPLUnresolvedNames(), "tennis_unresolved_names": feeds.TennisUnresolvedNames(), "ucl_unresolved_names": feeds.UCLUnresolvedNames(), "laliga_unresolved_names": feeds.LaLigaUnresolvedNames(), "college_unresolved_names": feeds.CollegeUnresolvedNames(), "rest_depth": depths.Status(), "polymarket_stream": stream.Status(), "kalshi_stream": kalshiStream.Status()}
		if fourcasters != nil {
			extra["fourcasters_stream"] = fourcasters.Status()
		}
		if tennisSchedule != nil {
			extra["tennis_schedule"] = tennisSchedule.Status()
		}
		if picktheodds != nil {
			extra["picktheodds_stream"] = picktheodds.Status()
			extra["picktheodds_books"] = picktheodds.Books()
		}
		if ptoError != "" {
			extra["picktheodds_error"] = ptoError
		}
		return extra
	}
	if sch := svc.Schedulers["polymarket_us"]; sch != nil {
		sch.Isolate("depth")
		sch.Isolate("slugs")
	}
	if err = svc.RecordRun(ctx, mode); err != nil {
		return err
	}
	if fourcasters != nil {
		fourcasters.Start(ctx)
	}
	if picktheodds != nil {
		svc.AuditPTO = picktheodds.AuditLeagueMetadata
		picktheodds.Start(ctx)
	}
	svc.Start(ctx, cs, sports, *poll)
	if *live {
		depths.Start(ctx)
		if svc.Schedulers["polymarket"] != nil {
			stream.Start(ctx)
		}
		kalshiStream.Start(ctx)
	}
	if *archive == "" {
		*archive = filepath.Join(*data, "research", "archive.json")
	}
	// The archive page's market inspector reads the journal itself.
	if *journalDir == "" {
		*journalDir = *data
	}
	httpapi.EnableJournal(*journalDir)
	httpapi.EnableSleep(filepath.Join(*data, "operations"))
	bets, err := mockbets.Open(filepath.Join(*data, "mockbets.json"))
	if err != nil {
		return err
	}
	// Only the open bets' games are read (each market's view and every
	// book's newest read of its game): the whole display board every 5s was
	// ~40k views to find a handful.
	go bets.Track(ctx, 5*time.Second, func(now time.Time) []domain.Market {
		return e.DisplayMarketsAround(bets.OpenMarkets(), now)
	}, e.Config)
	// Same-game multi pricing on every AU book at once: POST /api/sgm (no UI).
	if pricer, err := sgm.New(ctx, e.Detail, sgm.Options{TABHeaders: feeds.TABHeaders(), TABBlocked: tabFeed.Blocked, TABNoteBlock: tabFeed.NoteBlock, TAB: tabFeed.Session, Config: e.Config}); err == nil {
		httpapi.EnableSGM(pricer)
	} else {
		fmt.Fprintln(os.Stderr, "sgm pricing disabled:", err)
	}
	realBets, err := httpapi.OpenBetLog(filepath.Join(*data, "bet-log.json"), "logs")
	if err != nil {
		return err
	}
	go realBets.AutoSettle(ctx, time.Minute)
	// Closing lines for the bet log's own bets (archive-independent).
	go realBets.TrackCloses(ctx, 10*time.Second, svc)
	if *clvOnly {
		go func() {
			t := time.NewTicker(30 * time.Second)
			defer t.Stop()
			for {
				// Never nil: a nil gate would admit everything.
				feeds.SetGate(append(append([]domain.Fixture{}, realBets.OpenFixtures()...), bets.OpenFixtures()...))
				select {
				case <-ctx.Done():
					return
				case <-t.C:
				}
			}
		}()
	}
	server := &http.Server{Addr: *addr, Handler: httpapi.HandlerWithOptions(svc, *archive, bets, realBets), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 15 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second}
	errs := make(chan error, 1)
	go func() { errs <- server.ListenAndServe() }()
	slog.Info("bookviewer Go backend", "url", "http://"+*addr, "mode", mode, "recordings", *data, "sports", sports)
	select {
	case <-ctx.Done():
	case err = <-errs:
		if !errors.Is(err, http.ErrServerClosed) {
			cancel()
		}
	}
	cancel()
	svc.Wait()
	if fourcasters != nil {
		fourcasters.Wait()
	}
	if picktheodds != nil {
		picktheodds.Wait()
	}
	depths.Wait()
	stream.Wait()
	kalshiStream.Wait()
	shutdown, done := context.WithTimeout(context.Background(), 30*time.Second)
	defer done()
	receipt, recordErr := writer.Append(shutdown, []journal.Record{journal.NewRecord("run_stop", "", "", time.Now().UTC(), map[string]any{"reason": "clean"})})
	if recordErr == nil {
		select {
		case <-receipt:
		case <-time.After(5 * time.Second):
		}
	}
	_ = server.Shutdown(shutdown)
	if closeErr := writer.Close(shutdown); closeErr != nil {
		return closeErr
	}
	if err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}
func replay(command string, args []string) error {
	fs := flag.NewFlagSet(command, flag.ContinueOnError)
	data := fs.String("data", defaultData(), "recording directory")
	minEV := fs.Float64("min-ev", 0, "minimum fractional EV")
	configPath := fs.String("config", "", "optional JSON fair settings override")
	details := fs.Bool("details", false, "include changed raw market/source breakdowns")
	if err := fs.Parse(args); err != nil {
		return err
	}
	var override *fair.Config
	if *configPath != "" {
		data, err := os.ReadFile(*configPath)
		if err != nil {
			return err
		}
		c := fair.Default()
		if err = json.Unmarshal(data, &c); err != nil {
			return err
		}
		override = &c
	}
	replayer, err := research.New(research.State{}, override)
	if err != nil {
		return err
	}
	enc := json.NewEncoder(os.Stdout)
	frames, records := 0, 0
	err = journal.Read(*data, func(f journal.Frame, rs []journal.Record) error {
		frames++
		records += len(rs)
		if command == "replay" {
			update, err := replayer.Apply(research.Frame{Seq: f.Seq, At: f.At, Records: rs})
			if err != nil {
				return err
			}
			out := map[string]any{"seq": f.Seq, "at": f.At, "rows": replayer.Rows(*minEV), "boundary": update.Boundary, "end_at": update.EndAt}
			if *details {
				out["markets"] = update.Closing
			}
			return enc.Encode(out)
		}
		return nil
	})
	if err != nil {
		return err
	}
	if command == "validate" {
		return enc.Encode(map[string]any{"valid": true, "frames": frames, "records": records})
	}
	return nil
}

// loadPricing reads the pricing settings: the explicit path (which must
// exist), else pricing.json in the working directory or its parent (the
// supervisor runs the backend from the repo root), else the defaults.
func loadPricing(path string) (fair.Config, error) {
	candidates := []string{path}
	if path == "" {
		candidates = []string{"pricing.json", filepath.Join("..", "pricing.json")}
	}
	for _, p := range candidates {
		c, found, err := pricing.Load(p)
		if err != nil {
			return c, err
		}
		if found {
			slog.Info("pricing settings", "file", p, "source_weights", c.SourceWeights)
			return c, nil
		}
		if path != "" {
			return c, fmt.Errorf("pricing settings %s not found", path)
		}
	}
	slog.Info("pricing settings: none found, fair defaults")
	return fair.Default(), nil
}
