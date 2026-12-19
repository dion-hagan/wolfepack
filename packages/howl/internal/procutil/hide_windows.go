//go:build windows

package procutil

import (
	"os/exec"
	"syscall"
)

// CreateNoWindow is the Windows CreateProcess flag that starts a child
// without giving it a console window, so console tools (git, taskkill,
// powershell, cmd) never flash a window on screen.
const CreateNoWindow = 0x08000000

// HideWindow configures cmd so Windows never shows a console window when the
// child process starts. Passing nil is a safe no-op. Anything already set on
// cmd.SysProcAttr is preserved: an existing attribute struct is reused and
// CreationFlags is OR-ed, so HideWindow composes with other process setup.
//
// Note: CREATE_NO_WINDOW must not be combined with DETACHED_PROCESS
// (Windows rejects the pair); callers that detach should drop the detached
// flag and rely on HideWindow plus CREATE_NEW_PROCESS_GROUP instead.
func HideWindow(cmd *exec.Cmd) {
	if cmd == nil {
		return
	}
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.HideWindow = true
	cmd.SysProcAttr.CreationFlags |= CreateNoWindow
}