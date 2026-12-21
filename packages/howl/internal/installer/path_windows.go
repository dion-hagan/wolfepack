//go:build windows

package installer

import (
	"encoding/binary"
	"errors"
	"fmt"
	"os"
	"syscall"
	"unsafe"
)

var (
	modKernel32                  = syscall.NewLazyDLL("kernel32.dll")
	procExpandEnvironmentStrings = modKernel32.NewProc("ExpandEnvironmentStringsW")
)

const (
	machineEnvSubkey = `SYSTEM\CurrentControlSet\Control\Session Manager\Environment`
	userEnvSubkey    = `Environment`
)

// RefreshProcessPath re-reads Machine and User Path values from the Windows Registry,
// merges them with the current process PATH (preserving process-local entries),
// updates the process PATH environment variable, and returns the merged value.
func RefreshProcessPath() (string, error) {
	machinePath, mErr := readRegistryString(syscall.HKEY_LOCAL_MACHINE, machineEnvSubkey, "Path")
	userPath, uErr := readRegistryString(syscall.HKEY_CURRENT_USER, userEnvSubkey, "Path")

	if mErr != nil && uErr != nil {
		return os.Getenv("PATH"), fmt.Errorf("read registry PATH failed (machine: %v; user: %v)", mErr, uErr)
	}

	merged := MergePathLists(os.Getenv("PATH"), machinePath, userPath, ";", true)
	if err := os.Setenv("PATH", merged); err != nil {
		return os.Getenv("PATH"), err
	}
	return merged, nil
}

func readRegistryString(root syscall.Handle, subkey, valueName string) (string, error) {
	subkeyPtr, err := syscall.UTF16PtrFromString(subkey)
	if err != nil {
		return "", err
	}
	var handle syscall.Handle
	err = syscall.RegOpenKeyEx(root, subkeyPtr, 0, syscall.KEY_READ, &handle)
	if err != nil {
		if errors.Is(err, syscall.ERROR_FILE_NOT_FOUND) {
			return "", nil
		}
		return "", err
	}
	defer syscall.RegCloseKey(handle)

	namePtr, err := syscall.UTF16PtrFromString(valueName)
	if err != nil {
		return "", err
	}

	var valType uint32
	var bufLen uint32
	err = syscall.RegQueryValueEx(handle, namePtr, nil, &valType, nil, &bufLen)
	if err != nil {
		if errors.Is(err, syscall.ERROR_FILE_NOT_FOUND) {
			return "", nil
		}
		return "", err
	}
	if bufLen == 0 {
		return "", nil
	}

	var buf []byte
	for {
		buf = make([]byte, bufLen)
		err = syscall.RegQueryValueEx(handle, namePtr, nil, &valType, &buf[0], &bufLen)
		if errors.Is(err, syscall.ERROR_MORE_DATA) {
			continue
		}
		if err != nil {
			if errors.Is(err, syscall.ERROR_FILE_NOT_FOUND) {
				return "", nil
			}
			return "", err
		}
		break
	}

	if valType != syscall.REG_SZ && valType != syscall.REG_EXPAND_SZ {
		return "", nil
	}
	raw := decodeUTF16Bytes(buf[:bufLen])
	if valType == syscall.REG_EXPAND_SZ {
		return expandWindowsEnv(raw), nil
	}
	return raw, nil
}

func decodeUTF16Bytes(b []byte) string {
	n := len(b) / 2
	if n == 0 {
		return ""
	}
	u16 := make([]uint16, n)
	for i := 0; i < n; i++ {
		u16[i] = binary.LittleEndian.Uint16(b[i*2:])
	}
	return syscall.UTF16ToString(u16)
}

func expandWindowsEnv(s string) string {
	if s == "" {
		return ""
	}
	src, err := syscall.UTF16PtrFromString(s)
	if err != nil {
		return s
	}
	needed, _, _ := procExpandEnvironmentStrings.Call(
		uintptr(unsafe.Pointer(src)),
		0,
		0,
	)
	if needed == 0 {
		return s
	}
	dst := make([]uint16, needed)
	n, _, _ := procExpandEnvironmentStrings.Call(
		uintptr(unsafe.Pointer(src)),
		uintptr(unsafe.Pointer(&dst[0])),
		needed,
	)
	if n == 0 {
		return s
	}
	return syscall.UTF16ToString(dst)
}
