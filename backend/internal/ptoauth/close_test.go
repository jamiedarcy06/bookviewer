package ptoauth

import (
	"errors"
	"testing"

	"github.com/coder/websocket"
)

func TestCloseDetail(t *testing.T) {
	if got := closeDetail(websocket.CloseError{Code: 1001, Reason: "server restart"}); got != `close 1001 "server restart"` {
		t.Fatal(got)
	}
	if got := closeDetail(errors.New("EOF")); got != "no close frame: EOF" {
		t.Fatal(got)
	}
}
