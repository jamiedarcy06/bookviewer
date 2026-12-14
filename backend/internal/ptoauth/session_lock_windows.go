//go:build windows

package ptoauth

import (
	"golang.org/x/sys/windows"
	"os"
)

// Keep the same .lock convention as the standalone commands, but let Windows
// delete it even after a crash. An orphaned lock must not disable supervised
// restarts. The private parent directory supplies its existing user-only ACL.
func openSessionLock(path string) (*os.File, error) {
	p, err := windows.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	h, err := windows.CreateFile(p, windows.GENERIC_WRITE|windows.DELETE, 0, nil, windows.CREATE_NEW, windows.FILE_ATTRIBUTE_NORMAL|windows.FILE_FLAG_DELETE_ON_CLOSE, 0)
	if err != nil {
		return nil, err
	}
	return os.NewFile(uintptr(h), path), nil
}
