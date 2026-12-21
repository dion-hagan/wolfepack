package den

import (
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// TestHelperNgrokProcess acts as a cross-platform fake ngrok binary when
// GO_WANT_NGROK_HELPER=1 is set.
func TestHelperNgrokProcess(t *testing.T) {
	if os.Getenv("GO_WANT_NGROK_HELPER") != "1" {
		return
	}
	mode := os.Getenv("FAKE_NGROK_MODE")
	switch mode {
	case "perm_error":
		fmt.Println("t=2026-12-21 lvl=eror msg=\"failed to reconnect session\" err=\"ERR_NGROK_105: invalid authtoken\"")
		os.Exit(1)
	case "sleep":
		fmt.Println("t=2026-12-21 lvl=info msg=\"started tunnel\"")
		time.Sleep(10 * time.Second)
		os.Exit(0)
	default:
		os.Exit(0)
	}
}

func fakeNgrokCmdBuilder(mode string) func(bin string, args []string) *exec.Cmd {
	return func(_ string, args []string) *exec.Cmd {
		cs := append([]string{"-test.run=TestHelperNgrokProcess", "--"}, args...)
		cmd := exec.Command(os.Args[0], cs...)
		cmd.Env = append(os.Environ(), "GO_WANT_NGROK_HELPER=1", "FAKE_NGROK_MODE="+mode)
		return cmd
	}
}

func TestNgrokDisabledByEnv(t *testing.T) {
	t.Setenv("WOLFEDEN_DISABLE_NGROK", "1")
	launched := false
	sup := NewNgrokSupervisor(NgrokOptions{
		ClaudeHome: t.TempDir(),
		PublicPort: 4100,
		FindBinary: func() string { return "fake-ngrok" },
		BuildCommand: func(bin string, args []string) *exec.Cmd {
			launched = true
			return exec.Command(bin, args...)
		},
	})
	st := sup.SyncFromConfig(map[string]interface{}{
		"ngrok_enabled":               true,
		"ngrok_allow_unauthenticated": true,
	})
	if st.State != "disabled" || !st.Disabled {
		t.Fatalf("expected disabled status, got %+v", st)
	}
	if launched {
		t.Fatal("ngrok must not launch when WOLFEDEN_DISABLE_NGROK=1")
	}
}

func TestNgrokOAuthGuardrail(t *testing.T) {
	t.Setenv("WOLFEDEN_DISABLE_NGROK", "")
	var launches atomic.Int32
	sup := NewNgrokSupervisor(NgrokOptions{
		ClaudeHome:    t.TempDir(),
		PublicPort:    4100,
		PollURL:       "http://127.0.0.1:1/never",
		PollTimeout:   100 * time.Millisecond,
		PollInterval:  20 * time.Millisecond,
		WatchInterval: 20 * time.Millisecond,
		FindBinary:    func() string { return "fake-ngrok" },
		BuildCommand: func(bin string, args []string) *exec.Cmd {
			launches.Add(1)
			return fakeNgrokCmdBuilder("sleep")(bin, args)
		},
	})
	defer sup.Stop()

	// Missing email without allow_unauthenticated -> blocked.
	st := sup.SyncFromConfig(map[string]interface{}{
		"ngrok_enabled":        true,
		"ngrok_domain":         "example.ngrok.io",
		"ngrok_oauth_provider": "google",
		"ngrok_oauth_email":    "",
	})
	if st.State != "blocked" {
		t.Fatalf("expected blocked status when OAuth email missing, got %+v", st)
	}
	if st.URL == nil || *st.URL != "https://example.ngrok.io" {
		t.Fatalf("expected url https://example.ngrok.io, got %+v", st.URL)
	}
	if launches.Load() != 0 {
		t.Fatalf("expected 0 launches while blocked, got %d", launches.Load())
	}

	// Setting allow_unauthenticated=true allows launch.
	st = sup.SyncFromConfig(map[string]interface{}{
		"ngrok_enabled":               true,
		"ngrok_allow_unauthenticated": true,
	})
	if st.State != "starting" {
		t.Fatalf("expected starting when allow_unauthenticated=true, got %+v", st)
	}
	if launches.Load() != 1 {
		t.Fatalf("expected 1 launch, got %d", launches.Load())
	}
	sup.Stop()

	// Setting OAuth provider + email also allows launch.
	st = sup.SyncFromConfig(map[string]interface{}{
		"ngrok_enabled":        true,
		"ngrok_oauth_provider": "google",
		"ngrok_oauth_email":    "owner@example.com",
	})
	if st.State != "starting" {
		t.Fatalf("expected starting when OAuth email configured, got %+v", st)
	}
	if launches.Load() != 2 {
		t.Fatalf("expected 2 launches, got %d", launches.Load())
	}
}

func TestNgrokPermanentErrorStopsRetries(t *testing.T) {
	t.Setenv("WOLFEDEN_DISABLE_NGROK", "")
	claudeHome := t.TempDir()
	var launches atomic.Int32
	sup := NewNgrokSupervisor(NgrokOptions{
		ClaudeHome:    claudeHome,
		PublicPort:    4100,
		Backoff:       []time.Duration{20 * time.Millisecond, 20 * time.Millisecond},
		PollURL:       "http://127.0.0.1:1/never",
		PollTimeout:   300 * time.Millisecond,
		PollInterval:  20 * time.Millisecond,
		WatchInterval: 20 * time.Millisecond,
		FindBinary:    func() string { return "fake-ngrok" },
		BuildCommand: func(bin string, args []string) *exec.Cmd {
			launches.Add(1)
			return fakeNgrokCmdBuilder("perm_error")(bin, args)
		},
	})
	defer sup.Stop()

	st := sup.SyncFromConfig(map[string]interface{}{
		"ngrok_enabled":               true,
		"ngrok_allow_unauthenticated": true,
	})
	if st.State != "starting" {
		t.Fatalf("expected starting, got %+v", st)
	}

	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		cur := sup.Status()
		if cur.State == "error" && strings.Contains(cur.Detail, "ERR_NGROK_105") {
			// Wait a bit to confirm watchdog does NOT retry.
			time.Sleep(150 * time.Millisecond)
			if got := launches.Load(); got != 1 {
				t.Fatalf("permanent error should stop retries; launches=%d, want 1", got)
			}
			// Verify log file captured stdout output.
			logData, _ := os.ReadFile(filepath.Join(claudeHome, "wolfeden-ngrok.log"))
			if !strings.Contains(string(logData), "ERR_NGROK_105") {
				t.Fatalf("expected ngrok log to contain ERR_NGROK_105, got %q", string(logData))
			}
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("expected error status with ERR_NGROK_105, got %+v (launches=%d)", sup.Status(), launches.Load())
}
