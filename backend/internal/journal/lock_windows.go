//go:build windows

package journal

import (
	"fmt"
	"os"
	"syscall"
	"unsafe"
)

func lockFile(f *os.File) error {
	dll := syscall.NewLazyDLL("kernel32.dll")
	proc := dll.NewProc("LockFileEx")
	var ov syscall.Overlapped
	ok, _, err := proc.Call(f.Fd(), 3, 0, 1, 0, uintptr(unsafe.Pointer(&ov)))
	if ok == 0 {
		return fmt.Errorf("LockFileEx: %w", err)
	}
	return nil
}
