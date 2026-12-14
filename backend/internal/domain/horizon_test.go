package domain

import (
	"testing"
	"time"
)

func TestHorizonDefault(t *testing.T) {
	if DefaultHorizon != 12*time.Hour {
		t.Fatalf("default horizon %v, want 12h (user's call 2026-12-02)", DefaultHorizon)
	}
	if auditHorizon == "" && envHorizon() == 0 && Horizon("nba") != 12*time.Hour {
		t.Fatalf("Horizon(nba) = %v", Horizon("nba"))
	}
}
