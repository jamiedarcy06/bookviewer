package ptoauth

import (
	"path/filepath"
	"testing"
)

func TestSessionOwnsPersistentIdentityUntilClose(t *testing.T) {
	dir := t.TempDir()
	signer := signer(t)
	if err := signer.Save(filepath.Join(dir, "native.pem")); err != nil {
		t.Fatal(err)
	}
	s, err := OpenSession(dir, "")
	if err != nil {
		t.Fatal(err)
	}
	if other, err := OpenSession(dir, ""); err == nil {
		other.Close()
		t.Fatal("two owners acquired the same native state")
	}
	if err = s.Close(); err != nil {
		t.Fatal(err)
	}
	other, err := OpenSession(dir, "")
	if err != nil {
		t.Fatal("graceful restart could not acquire state", err)
	}
	if other.signer.Thumbprint() != signer.Thumbprint() {
		t.Fatal("identity changed")
	}
	other.Close()
}
