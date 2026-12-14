package feeds

import (
	"errors"
	"testing"
)

func TestSportsbetEmptyWindow(t *testing.T) {
	cases := map[string]bool{
		`HTTP 404: {"message":"404 - \"\"","code":"ERR_BAD_REQUEST","uniqueIdentifier":"a4cb87b4"}`: true,
		`HTTP 404: <html>Not Found</html>`:                                                       false,
		`HTTP 504: <html>504 Gateway Time-out</html>`:                                            false,
	}
	for msg, want := range cases {
		if got := sbEmptyWindow(errors.New(msg)); got != want {
			t.Errorf("sbEmptyWindow(%q) = %v, want %v", msg, got, want)
		}
	}
	if sbEmptyWindow(nil) {
		t.Error("nil error is not an empty window")
	}
}
