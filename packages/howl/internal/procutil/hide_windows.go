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

// DetachedProcess is the Windows DETACHED_PROCESS flag. Combining it with
// CREATE_NO_WINDOW fails CreateProcess, and leaving a process detached without
// a hidden console causes grandchild console tools (e.g. powershell.exe under
// agy.exe) to spawn visible console windows.
const DetachedProcess = 0x00000008

// HideWindow configures cmd so Windows never shows a console window when the
// child process starts. Passing nil is a safe no-op. Anything already set on
// cmd.SysProcAttr is preserved: an existing attribute struct is reused,
// DETACHED_PROCESS is cleared (if set), and CreateNoWindow is OR-ed so
// HideWindow composes safely with CREATE_NEW_PROCESS_GROUP and other setup.
func HideWindow(cmd *exec.Cmd) {
	if cmd == nil {
		return
	}
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.HideWindow = true
	cmd.SysProcAttr.CreationFlags &^= DetachedProcess
	cmd.SysProcAttr.CreationFlags |= CreateNoWindow
}
