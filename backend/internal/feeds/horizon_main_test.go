package feeds

import (
	"os"
	"testing"
	"time"

	"bookviewer/internal/domain"
)

// The captured fixtures here were recorded under the old 24h collection
// window (many games sit 12-24h out), so this package's tests pin it.
// domain.TestHorizonDefault covers the server's 12h default.
func TestMain(m *testing.M) {
	domain.DefaultHorizon = 24 * time.Hour
	os.Exit(m.Run())
}
