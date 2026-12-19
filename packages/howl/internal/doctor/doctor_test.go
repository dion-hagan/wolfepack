package doctor

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func TestDoctorRunAndRenderNoColor(t *testing.T) {
	paths, err := config.ResolvePaths("", t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	rep := Run(paths)
	if len(rep.Tools) == 0 || len(rep.Services) == 0 {
		t.Fatalf("expected populated tools and services")
	}
	foundDen := false
	for _, s := range rep.Services {
		if s.Name == "WolfeDen UI" {
			foundDen = true
			if !strings.HasSuffix(s.URL, "/api/health") {
				t.Fatalf("expected WolfeDen UI probe to target /api/health, got %q", s.URL)
			}
		}
	}
	if !foundDen {
		t.Fatalf("expected WolfeDen UI in Services")
	}
	if httpProbeTimeout < 1500*time.Millisecond {
		t.Fatalf("expected httpProbeTimeout >= 1500ms, got %v", httpProbeTimeout)
	}
	out := Render(theme.New(true), rep)
	if out == "" {
		t.Fatalf("expected non-empty doctor output")
	}
}

func TestProbeHTTPWithFallback(t *testing.T) {
	var hits []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits = append(hits, r.URL.Path)
		switch r.URL.Path {
		case "/api/health":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"ok":true}`))
		case "/api/old-health":
			w.WriteHeader(http.StatusNotFound)
		case "/api/config":
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{}`))
		default:
			w.WriteHeader(http.StatusInternalServerError)
		}
	}))
	defer srv.Close()

	// Primary /api/health succeeds without hitting fallback.
	up, code := probeHTTPWithFallback(srv.URL+"/api/health", srv.URL+"/api/config")
	if !up || code != http.StatusOK {
		t.Fatalf("expected primary health OK, got up=%v code=%d", up, code)
	}
	if len(hits) != 1 || hits[0] != "/api/health" {
		t.Fatalf("expected only /api/health to be probed, got %v", hits)
	}

	// 404 on primary falls back cleanly to /api/config.
	hits = nil
	up, code = probeHTTPWithFallback(srv.URL+"/api/old-health", srv.URL+"/api/config")
	if !up || code != http.StatusOK {
		t.Fatalf("expected fallback config OK, got up=%v code=%d", up, code)
	}
	if len(hits) != 2 || hits[0] != "/api/old-health" || hits[1] != "/api/config" {
		t.Fatalf("expected fallback probe sequence, got %v", hits)
	}
}
