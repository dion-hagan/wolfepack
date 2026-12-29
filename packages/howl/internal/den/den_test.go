package den

import (
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func splitHostPort(t *testing.T, addr string) (string, int) {
	t.Helper()
	h, pStr, err := net.SplitHostPort(addr)
	if err != nil {
		t.Fatalf("SplitHostPort(%q): %v", addr, err)
	}
	p, err := strconv.Atoi(pStr)
	if err != nil {
		t.Fatalf("Atoi(%q): %v", pStr, err)
	}
	return h, p
}

func TestHealthCheckPrefersApiHealth(t *testing.T) {
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		if r.URL.Path == "/api/health" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
			return
		}
		w.WriteHeader(http.StatusInternalServerError)
	}))
	defer srv.Close()

	h, p := splitHostPort(t, srv.Listener.Addr().String())
	if !HealthCheck(h, p) {
		t.Fatalf("expected HealthCheck true when /api/health returns 200")
	}
	if len(paths) != 1 || paths[0] != "/api/health" {
		t.Fatalf("expected single /api/health probe, got %v", paths)
	}
}

func TestHealthCheckFallsBackToConfigOn404(t *testing.T) {
	var paths []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		paths = append(paths, r.URL.Path)
		switch r.URL.Path {
		case "/api/health":
			w.WriteHeader(http.StatusNotFound)
		case "/api/config":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{}`))
		default:
			w.WriteHeader(http.StatusInternalServerError)
		}
	}))
	defer srv.Close()

	h, p := splitHostPort(t, srv.Listener.Addr().String())
	if !HealthCheck(h, p) {
		t.Fatalf("expected HealthCheck true on 404 fallback to /api/config")
	}
	if len(paths) != 2 || paths[0] != "/api/health" || paths[1] != "/api/config" {
		t.Fatalf("expected [/api/health /api/config], got %v", paths)
	}
}

// --- Packaged bundle resolution (wp-kzl.2) -----------------------------------

// freeTestPort reserves an ephemeral port and releases it again, so a test can
// probe a port that is offline without colliding with a live listener.
func freeTestPort(t *testing.T) int {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen for free port: %v", err)
	}
	port := ln.Addr().(*net.TCPAddr).Port
	_ = ln.Close()
	return port
}

func TestWolfedenServerScriptResolution(t *testing.T) {
	t.Run("bundle metadata wins over the checkout layout", func(t *testing.T) {
		want := filepath.Join("bundle-root", "wolfeden", "server.py")
		paths := config.Paths{
			RepoRoot:         filepath.Join("bundle-root"),
			ServerScriptPath: want,
		}
		if got := wolfedenServerScript(paths); got != want {
			t.Errorf("wolfedenServerScript = %q, want %q", got, want)
		}
	})

	t.Run("checkout layout under RepoRoot", func(t *testing.T) {
		paths := config.Paths{RepoRoot: filepath.Join("repo-root")}
		want := filepath.Join("repo-root", "packages", "wolfeden", "server.py")
		if got := wolfedenServerScript(paths); got != want {
			t.Errorf("wolfedenServerScript = %q, want %q", got, want)
		}
	})

	t.Run("whitespace-only metadata falls back to RepoRoot", func(t *testing.T) {
		paths := config.Paths{RepoRoot: filepath.Join("repo-root"), ServerScriptPath: "   "}
		want := filepath.Join("repo-root", "packages", "wolfeden", "server.py")
		if got := wolfedenServerScript(paths); got != want {
			t.Errorf("wolfedenServerScript = %q, want %q", got, want)
		}
	})

	t.Run("no root and no metadata is empty", func(t *testing.T) {
		if got := wolfedenServerScript(config.Paths{}); got != "" {
			t.Errorf("wolfedenServerScript = %q, want empty", got)
		}
	})
}

func TestStartWithOptionsFailsClosedWithoutRoot(t *testing.T) {
	paths := config.Paths{ClaudeHome: filepath.Join(t.TempDir(), "claude")}
	port := freeTestPort(t)

	_, err := StartWithOptions(paths, StartOptions{ListenHost: "127.0.0.1", Port: port, NoProxy: true})
	if err == nil {
		t.Fatal("StartWithOptions without any resolved root = nil error, want fail closed")
	}
	for _, want := range []string{"--repo", config.EnvBundleRoot} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("error %q must mention %q", err.Error(), want)
		}
	}
}

func TestStartWithOptionsMissingServerScript(t *testing.T) {
	t.Run("checkout root without server.py names the checkout path", func(t *testing.T) {
		repo := filepath.Join(t.TempDir(), "repo")
		if err := os.MkdirAll(repo, 0o755); err != nil {
			t.Fatalf("mkdir: %v", err)
		}
		paths := config.Paths{RepoRoot: repo, ClaudeHome: filepath.Join(t.TempDir(), "claude")}
		port := freeTestPort(t)

		_, err := StartWithOptions(paths, StartOptions{ListenHost: "127.0.0.1", Port: port, NoProxy: true})
		if err == nil {
			t.Fatal("StartWithOptions without server.py = nil error, want fail closed")
		}
		if want := filepath.Join(repo, "packages", "wolfeden", "server.py"); !strings.Contains(err.Error(), want) {
			t.Errorf("error %q must name %q", err.Error(), want)
		}
	})

	t.Run("packaged bundle metadata names the bundle script", func(t *testing.T) {
		bundle := filepath.Join(t.TempDir(), "app", "resources")
		missing := filepath.Join(bundle, "wolfeden", "server.py")
		paths := config.Paths{
			RepoRoot:         bundle,
			IsPackagedBundle: true,
			ServerScriptPath: missing,
			ClaudeHome:       filepath.Join(t.TempDir(), "claude"),
		}
		port := freeTestPort(t)

		_, err := StartWithOptions(paths, StartOptions{ListenHost: "127.0.0.1", Port: port, NoProxy: true})
		if err == nil {
			t.Fatal("StartWithOptions with missing bundle server.py = nil error, want fail closed")
		}
		if !strings.Contains(err.Error(), missing) {
			t.Errorf("error %q must name the bundle script %q", err.Error(), missing)
		}
	})
}

func TestDefaultSpawnBackendFailsClosed(t *testing.T) {
	t.Run("no resolved root", func(t *testing.T) {
		sup := &ProxySupervisor{cfg: ProxyConfig{Paths: config.Paths{ClaudeHome: filepath.Join(t.TempDir(), "claude")}}}

		_, err := sup.defaultSpawnBackend(SpawnBackendRequest{Host: "127.0.0.1", Port: 4321})
		if err == nil {
			t.Fatal("defaultSpawnBackend without a root = nil error, want fail closed")
		}
		for _, want := range []string{"--repo", config.EnvBundleRoot} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q must mention %q", err.Error(), want)
			}
		}
	})

	t.Run("bundle script metadata is honoured and named in the error", func(t *testing.T) {
		base := t.TempDir()
		repo := filepath.Join(base, "repo")
		if err := os.MkdirAll(repo, 0o755); err != nil {
			t.Fatalf("mkdir: %v", err)
		}
		bundle := filepath.Join(base, "app", "resources")
		missing := filepath.Join(bundle, "wolfeden", "server.py")
		sup := &ProxySupervisor{cfg: ProxyConfig{Paths: config.Paths{
			RepoRoot:         repo,
			IsPackagedBundle: true,
			ServerScriptPath: missing,
			ClaudeHome:       filepath.Join(base, "claude"),
		}}}

		_, err := sup.defaultSpawnBackend(SpawnBackendRequest{Host: "127.0.0.1", Port: 4321})
		if err == nil {
			t.Fatal("defaultSpawnBackend with missing bundle server.py = nil error, want fail closed")
		}
		if !strings.Contains(err.Error(), missing) {
			t.Errorf("error %q must name the bundle script %q", err.Error(), missing)
		}
		if unwanted := filepath.Join(repo, "packages", "wolfeden", "server.py"); strings.Contains(err.Error(), unwanted) {
			t.Errorf("error %q must not fall back to the checkout layout", err.Error())
		}
	})
}

func TestGetStatusReportsBundleMode(t *testing.T) {
	t.Run("packaged bundle metadata is reported offline", func(t *testing.T) {
		base := t.TempDir()
		bundle := filepath.Join(base, "app", "resources")
		paths := config.Paths{
			ClaudeHome:       filepath.Join(base, "claude"),
			RepoRoot:         bundle,
			IsPackagedBundle: true,
			WolfedenDir:      filepath.Join(bundle, "wolfeden"),
			ServerScriptPath: filepath.Join(bundle, "wolfeden", "server.py"),
			WolfedenCfg:      filepath.Join(base, "claude", "wolfeden.json"),
		}
		port := freeTestPort(t)

		st := GetStatus(paths, "127.0.0.1", port)
		if st.Running {
			t.Error("Running = true on a free port, want false")
		}
		if st.RepoRoot != bundle || !st.IsPackagedBundle {
			t.Errorf("bundle metadata not reported: %+v", st)
		}
		if st.WolfedenDir != paths.WolfedenDir || st.ServerScriptPath != paths.ServerScriptPath {
			t.Errorf("resource paths not reported: %+v", st)
		}
		if st.Port != port {
			t.Errorf("Port = %d, want %d", st.Port, port)
		}
	})

	t.Run("checkout mode reports the checkout root", func(t *testing.T) {
		base := t.TempDir()
		repo := filepath.Join(base, "wolfepack")
		paths := config.Paths{
			ClaudeHome:  filepath.Join(base, "claude"),
			RepoRoot:    repo,
			WolfedenDir: filepath.Join(repo, "packages", "wolfeden"),
			WolfedenCfg: filepath.Join(base, "claude", "wolfeden.json"),
		}
		port := freeTestPort(t)

		st := GetStatus(paths, "127.0.0.1", port)
		if st.Running {
			t.Error("Running = true on a free port, want false")
		}
		if st.RepoRoot != repo || st.IsPackagedBundle {
			t.Errorf("checkout metadata not reported: %+v", st)
		}
	})
}

func TestIsLoopbackHost(t *testing.T) {
	for _, h := range []string{"", "127.0.0.1", "127.0.1.1", "localhost", "LOCALHOST", "::1", "[::1]", "::ffff:127.0.0.1"} {
		if !isLoopbackHost(h) {
			t.Errorf("isLoopbackHost(%q) = false, want true", h)
		}
	}
	for _, h := range []string{"0.0.0.0", "::", "100.96.57.25", "192.168.1.5"} {
		if isLoopbackHost(h) {
			t.Errorf("isLoopbackHost(%q) = true, want false", h)
		}
	}
}

func TestBuildServerAndProxyArgsOmitDefaultLoopbackHost(t *testing.T) {
	t.Run("direct omits loopback host when not explicit", func(t *testing.T) {
		args := buildDirectServerArgs("server.py", []string{"-3"}, "127.0.0.1", 4100, StartOptions{})
		joined := strings.Join(args, " ")
		if strings.Contains(joined, "--host") || strings.Contains(joined, "--explicit-host") {
			t.Errorf("unexpected host flag in %v", args)
		}
	})

	t.Run("direct passes host and explicit-host when explicit", func(t *testing.T) {
		args := buildDirectServerArgs("server.py", nil, "127.0.0.1", 4100, StartOptions{ExplicitHost: true})
		joined := strings.Join(args, " ")
		if !strings.Contains(joined, "--host 127.0.0.1 --explicit-host") {
			t.Errorf("expected --host 127.0.0.1 --explicit-host in %v", args)
		}
	})

	t.Run("direct passes non-loopback host even when not explicit", func(t *testing.T) {
		args := buildDirectServerArgs("server.py", nil, "100.96.57.25", 4100, StartOptions{})
		joined := strings.Join(args, " ")
		if !strings.Contains(joined, "--host 100.96.57.25") {
			t.Errorf("expected --host 100.96.57.25 in %v", args)
		}
		if strings.Contains(joined, "--explicit-host") {
			t.Errorf("did not expect --explicit-host in %v", args)
		}
	})

	t.Run("proxy daemon omits default loopback host when not explicit", func(t *testing.T) {
		args := buildProxyDaemonArgs(config.Paths{RepoRoot: "/repo"}, StartOptions{}, "127.0.0.1", 4100)
		joined := strings.Join(args, " ")
		if strings.Contains(joined, "--host") || strings.Contains(joined, "--explicit-host") {
			t.Errorf("unexpected host flag in %v", args)
		}
	})

	t.Run("proxy daemon forwards explicit loopback host", func(t *testing.T) {
		args := buildProxyDaemonArgs(config.Paths{RepoRoot: "/repo"}, StartOptions{ExplicitHost: true}, "127.0.0.1", 4100)
		joined := strings.Join(args, " ")
		if !strings.Contains(joined, "--host 127.0.0.1 --explicit-host") {
			t.Errorf("expected --host 127.0.0.1 --explicit-host in %v", args)
		}
	})
}
