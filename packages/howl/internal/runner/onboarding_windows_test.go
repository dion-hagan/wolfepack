//go:build windows

package runner

import (
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

func TestBuildWorkerCmdHidesWindowForEveryTransport(t *testing.T) {
	cases := []struct {
		name            string
		bin             string
		nativeAgy       bool
		nativeClaude    bool
		directAnthropic bool
	}{
		{name: "agy_cli_exe", bin: `C:\agy\bin\agy.exe`, nativeAgy: true},
		{name: "agy_cli_cmd", bin: `C:\agy\bin\agy.cmd`, nativeAgy: true},
		{name: "claude_cli_exe", bin: `C:\claude\claude.exe`, nativeClaude: true},
		{name: "direct_anthropic_exe", bin: `C:\claude\claude.exe`, directAnthropic: true},
		{name: "ccr_cmd", bin: `C:\ccr\ccr-wrapper.cmd`},
	}

	for _, tc := range cases {
		tc := tc
		t.Run(tc.name, func(t *testing.T) {
			cmd := buildWorkerCmd(tc.bin, []string{"-p", "hi"}, tc.nativeAgy, tc.nativeClaude, tc.directAnthropic)
			if cmd.SysProcAttr == nil {
				t.Fatalf("%s: SysProcAttr is nil", tc.name)
			}
			if !cmd.SysProcAttr.HideWindow {
				t.Errorf("%s: HideWindow must be true", tc.name)
			}
			if cmd.SysProcAttr.CreationFlags&procutil.CreateNoWindow == 0 {
				t.Errorf("%s: CreationFlags missing CreateNoWindow (%#x): got %#x", tc.name, procutil.CreateNoWindow, cmd.SysProcAttr.CreationFlags)
			}
			if cmd.SysProcAttr.CreationFlags&procutil.DetachedProcess != 0 {
				t.Errorf("%s: CreationFlags must NOT contain DetachedProcess (%#x): got %#x", tc.name, procutil.DetachedProcess, cmd.SysProcAttr.CreationFlags)
			}
		})
	}
}
