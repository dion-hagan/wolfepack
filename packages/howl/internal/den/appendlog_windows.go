//go:build windows

package den

import (
	"os"
	"syscall"
)

const (
	fileAppendData  = 0x0004
	fileSynchronize = 0x00100000
)

// openAppendLog opens path with kernel-level atomic append semantics and full
// sharing flags so concurrent writers and rename-rotation never clobber bytes
// or hit Windows sharing violations.
func openAppendLog(path string) (*os.File, error) {
	p, err := syscall.UTF16PtrFromString(path)
	if err != nil {
		return nil, err
	}
	access := uint32(fileAppendData | fileSynchronize)
	share := uint32(syscall.FILE_SHARE_READ | syscall.FILE_SHARE_WRITE | syscall.FILE_SHARE_DELETE)
	h, err := syscall.CreateFile(
		p,
		access,
		share,
		nil,
		syscall.OPEN_ALWAYS,
		syscall.FILE_ATTRIBUTE_NORMAL,
		0,
	)
	if err != nil {
		return nil, &os.PathError{Op: "open", Path: path, Err: err}
	}
	return os.NewFile(uintptr(h), path), nil
}
