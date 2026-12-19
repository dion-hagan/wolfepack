package den

import (
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"testing"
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
