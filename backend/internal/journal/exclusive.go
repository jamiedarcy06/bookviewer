package journal

import (
	"fmt"
	"os"
)

// ExclusiveLock holds a non-blocking OS lock on path until the file is
// closed (or the process exits, even by a crash). Used by other single
// writers, e.g. the archive builder's cache.
func ExclusiveLock(path string) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err = lockFile(f); err != nil {
		f.Close()
		return nil, fmt.Errorf("%s is held by another process: %w", path, err)
	}
	return f, nil
}
