package backtest

// Snapshot is the index's bets, version and meta as last refreshed, for
// offline runs over another archive (cmd/tape backtest scores an
// experiment's published archive with the page's rules).
func (ix *Index) Snapshot() ([]*Bet, int64, Meta) { return ix.snapshot() }
