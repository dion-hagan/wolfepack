package den

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

type fakeBackendMode int

const (
	modeNormal fakeBackendMode = iota
	modeExitImmediately
	modeNeverReady
	modePromoteFail
	modeQuiesceLoopsStillRunning
)

type fakeBackend struct {
	pid        int
	bootSHA    string
	mode       fakeBackendMode
	token      string
	ln         net.Listener
	srv        *http.Server
	port       int
	exitCh     chan error
	exitOnce   sync.Once
	roleMu     sync.Mutex
	role       string
	sseMu      sync.Mutex
	sseCancels []context.CancelFunc
	// quiesceAlive names the threads a modeQuiesceLoopsStillRunning response
	// reports in "alive_threads" (wp-q00 ops diagnostics).
	quiesceAlive []string

	reloadFailedCount atomic.Int32
	quiesceCount      atomic.Int32
	unquiesceCount    atomic.Int32
	promoteCount      atomic.Int32
	shutdownCount     atomic.Int32
	killed            atomic.Bool
	promotedAt        atomic.Int64
	shutdownAt        atomic.Int64
	lastHeadersMu     sync.Mutex
	lastClientIP      string
	lastProxyToken    string
	lastPublicHost    string
	lastPublicPort    string
	lastFwdProto      string
}

func newFakeBackend(t *testing.T, pid int, bootSHA string, mode fakeBackendMode, req SpawnBackendRequest) *fakeBackend {
	t.Helper()
	fb := &fakeBackend{
		pid:     pid,
		bootSHA: bootSHA,
		mode:    mode,
		role:    "standby",
		exitCh:  make(chan error, 1),
	}
	for _, kv := range req.Env {
		if strings.HasPrefix(kv, "WOLFEDEN_PROXY_TOKEN=") {
			fb.token = strings.TrimPrefix(kv, "WOLFEDEN_PROXY_TOKEN=")
		}
	}

	if mode == modeExitImmediately {
		go func() {
			time.Sleep(15 * time.Millisecond)
			fb.finish(errors.New("exit status 1"))
		}()
		return fb
	}

	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("fake backend listen: %v", err)
	}
	fb.ln = ln
	fb.port = ln.Addr().(*net.TCPAddr).Port
	fb.srv = &http.Server{Handler: http.HandlerFunc(fb.serve)}
	go func() {
		_ = fb.srv.Serve(ln)
	}()

	if mode != modeNeverReady && req.ReadyFile != "" {
		payload, _ := json.Marshal(map[string]interface{}{
			"port":       fb.port,
			"host":       "127.0.0.1",
			"pid":        fb.pid,
			"role":       "standby",
			"boot_sha":   fb.bootSHA,
			"started_at": time.Now().UTC().Format(time.RFC3339),
		})
		tmp := req.ReadyFile + ".tmp"
		if err := os.WriteFile(tmp, payload, 0o600); err != nil {
			t.Fatalf("write ready tmp: %v", err)
		}
		if err := os.Rename(tmp, req.ReadyFile); err != nil {
			t.Fatalf("rename ready file: %v", err)
		}
	}
	return fb
}

func (fb *fakeBackend) PID() int             { return fb.pid }
func (fb *fakeBackend) ExitCh() <-chan error { return fb.exitCh }
func (fb *fakeBackend) Kill() error {
	fb.killed.Store(true)
	fb.closeSSE()
	if fb.srv != nil {
		_ = fb.srv.Close()
	}
	fb.finish(errors.New("killed"))
	return nil
}
func (fb *fakeBackend) Wait(timeout time.Duration) error {
	select {
	case err := <-fb.exitCh:
		return err
	case <-time.After(timeout):
		return errors.New("wait timeout")
	}
}

func (fb *fakeBackend) finish(err error) {
	fb.exitOnce.Do(func() {
		fb.exitCh <- err
		close(fb.exitCh)
	})
}

func (fb *fakeBackend) closeSSE() {
	fb.sseMu.Lock()
	cancels := fb.sseCancels
	fb.sseCancels = nil
	fb.sseMu.Unlock()
	for _, c := range cancels {
		c()
	}
}

func (fb *fakeBackend) getRole() string {
	fb.roleMu.Lock()
	defer fb.roleMu.Unlock()
	return fb.role
}

func (fb *fakeBackend) setRole(r string) {
	fb.roleMu.Lock()
	fb.role = r
	fb.roleMu.Unlock()
}

func (fb *fakeBackend) checkInternalAuth(r *http.Request) bool {
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(strings.ToLower(auth), "bearer ") {
		return strings.TrimSpace(auth[7:]) == fb.token
	}
	return r.Header.Get("X-WolfeDen-Proxy-Token") == fb.token
}

func (fb *fakeBackend) serve(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/_internal/") {
		if !fb.checkInternalAuth(r) {
			writeJSON(w, http.StatusForbidden, map[string]interface{}{"ok": false, "error": "forbidden"})
			return
		}
		switch r.URL.Path {
		case "/_internal/ready":
			writeJSON(w, http.StatusOK, map[string]interface{}{
				"ok":       true,
				"role":     fb.getRole(),
				"ready":    true,
				"pid":      fb.pid,
				"port":     fb.port,
				"boot_sha": fb.bootSHA,
			})
		case "/_internal/promote":
			fb.promoteCount.Add(1)
			if fb.mode == modePromoteFail {
				writeJSON(w, http.StatusInternalServerError, map[string]interface{}{"ok": false, "error": "boom"})
				return
			}
			fb.setRole("active")
			fb.promotedAt.Store(time.Now().UnixNano())
			writeJSON(w, http.StatusOK, map[string]interface{}{
				"ok":       true,
				"role":     "active",
				"pid":      fb.pid,
				"boot_sha": fb.bootSHA,
			})
		case "/_internal/quiesce":
			fb.quiesceCount.Add(1)
			if fb.mode == modeQuiesceLoopsStillRunning {
				writeJSON(w, http.StatusOK, map[string]interface{}{
					"ok":            true,
					"quiesced":      false,
					"loops_stopped": false,
					"alive_threads": fb.quiesceAlive,
				})
				return
			}
			fb.setRole("quiescing")
			// Small realistic quiesce window so concurrent requests hit the hold gate.
			time.Sleep(40 * time.Millisecond)
			writeJSON(w, http.StatusOK, map[string]interface{}{
				"ok":                 true,
				"quiesced":           true,
				"loops_stopped":      true,
				"inflight_remaining": 0,
			})
		case "/_internal/unquiesce":
			fb.unquiesceCount.Add(1)
			fb.setRole("active")
			writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true, "role": "active", "unquiesced": true})
		case "/_internal/reload-failed":
			fb.reloadFailedCount.Add(1)
			writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true, "rolled_back": true})
		case "/_internal/shutdown":
			fb.shutdownCount.Add(1)
			fb.shutdownAt.Store(time.Now().UnixNano())
			fb.setRole("shutting_down")
			fb.closeSSE()
			writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true})
			go func() {
				time.Sleep(25 * time.Millisecond)
				if fb.srv != nil {
					_ = fb.srv.Close()
				}
				fb.finish(nil)
			}()
		default:
			writeJSON(w, http.StatusNotFound, map[string]interface{}{"ok": false})
		}
		return
	}

	// Regular proxied requests: record injected proxy headers.
	fb.lastHeadersMu.Lock()
	fb.lastClientIP = r.Header.Get("X-WolfeDen-Client-IP")
	fb.lastProxyToken = r.Header.Get("X-WolfeDen-Proxy-Token")
	fb.lastPublicHost = r.Header.Get("X-WolfeDen-Public-Host")
	fb.lastPublicPort = r.Header.Get("X-WolfeDen-Public-Port")
	fb.lastFwdProto = r.Header.Get("X-Forwarded-Proto")
	fb.lastHeadersMu.Unlock()

	w.Header().Set("X-WolfeDen-Pid", strconv.Itoa(fb.pid))
	w.Header().Set("X-WolfeDen-Started-At", "2026-12-21T00:00:00Z")
	w.Header().Set("X-WolfeDen-Role", fb.getRole())

	if r.URL.Path == "/api/health" {
		writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true, "pid": fb.pid, "role": fb.getRole()})
		return
	}
	if fb.getRole() != "active" {
		writeJSON(w, http.StatusServiceUnavailable, map[string]interface{}{"ok": false, "error": "backend_" + fb.getRole()})
		return
	}
	if r.URL.Path == "/api/events" {
		w.Header().Set("Content-Type", "text/event-stream")
		w.Header().Set("Cache-Control", "no-cache")
		flusher, ok := w.(http.Flusher)
		if !ok {
			http.Error(w, "no flusher", http.StatusInternalServerError)
			return
		}
		ctx, cancel := context.WithCancel(r.Context())
		fb.sseMu.Lock()
		fb.sseCancels = append(fb.sseCancels, cancel)
		fb.sseMu.Unlock()
		defer cancel()

		_, _ = fmt.Fprintf(w, "retry: 250\ndata: {\"pid\":%d,\"seq\":1}\n\n", fb.pid)
		flusher.Flush()

		ticker := time.NewTicker(15 * time.Millisecond)
		defer ticker.Stop()
		seq := 2
		for {
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
				_, err := fmt.Fprintf(w, "data: {\"pid\":%d,\"seq\":%d}\n\n", fb.pid, seq)
				if err != nil {
					return
				}
				flusher.Flush()
				seq++
			}
		}
	}
	writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true, "pid": fb.pid, "boot_sha": fb.bootSHA})
}

func newTestProxy(t *testing.T, spawner SpawnBackendFunc, mutateCfg func(*ProxyConfig)) *ProxySupervisor {
	t.Helper()
	claudeHome := t.TempDir()
	cfg := ProxyConfig{
		Paths:          config.Paths{ClaudeHome: claudeHome, WolfedenCfg: filepath.Join(claudeHome, "wolfeden.json")},
		Host:           "127.0.0.1",
		ExplicitHost:   true,
		Port:           0,
		ReadyTimeout:   600 * time.Millisecond,
		ReadyPollEvery: 15 * time.Millisecond,
		HoldTimeout:    3 * time.Second,
		QuiesceTimeout: 2 * time.Second,
		PromoteTimeout: 2 * time.Second,
		RetireTimeout:  1 * time.Second,
		CrashBackoff:   []time.Duration{30 * time.Millisecond, 60 * time.Millisecond},
		CrashMaxFast:   5,
		CrashWindow:    10 * time.Second,
		SpawnBackend:   spawner,
	}
	if mutateCfg != nil {
		mutateCfg(&cfg)
	}
	sup, err := NewProxySupervisor(cfg)
	if err != nil {
		t.Fatalf("NewProxySupervisor: %v", err)
	}
	if err := sup.Start(); err != nil {
		t.Fatalf("ProxySupervisor.Start: %v", err)
	}
	t.Cleanup(func() {
		sup.Shutdown()
	})
	return sup
}

func ctlPost(t *testing.T, sup *ProxySupervisor, path string, body interface{}) (int, map[string]interface{}) {
	t.Helper()
	var reader io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		reader = bytes.NewReader(b)
	}
	req, err := http.NewRequest(http.MethodPost, sup.CtlURL()+path, reader)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+sup.Token())
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("ctl POST %s: %v", path, err)
	}
	defer resp.Body.Close()
	out := map[string]interface{}{}
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func TestProxyZeroDropCutoverUnderLoad(t *testing.T) {
	var mu sync.Mutex
	var spawned []*fakeBackend
	nextPID := 1001

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		pid := nextPID
		nextPID++
		sha := fmt.Sprintf("sha-%d", pid)
		mu.Unlock()
		fb := newFakeBackend(t, pid, sha, modeNormal, req)
		mu.Lock()
		spawned = append(spawned, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	pubURL := "http://" + sup.PublicAddr() + "/api/test"
	client := &http.Client{Timeout: 4 * time.Second}

	stopLoad := make(chan struct{})
	var wg sync.WaitGroup
	var errCount atomic.Int32
	var sawA, sawB atomic.Bool
	var lastErrMu sync.Mutex
	var lastErr string

	for i := 0; i < 20; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				select {
				case <-stopLoad:
					return
				default:
				}
				resp, err := client.Get(pubURL)
				if err != nil {
					errCount.Add(1)
					lastErrMu.Lock()
					lastErr = err.Error()
					lastErrMu.Unlock()
					continue
				}
				pid := resp.Header.Get("X-WolfeDen-Pid")
				_, _ = io.Copy(io.Discard, resp.Body)
				_ = resp.Body.Close()
				if resp.StatusCode != http.StatusOK {
					errCount.Add(1)
					lastErrMu.Lock()
					lastErr = fmt.Sprintf("status=%d pid=%s", resp.StatusCode, pid)
					lastErrMu.Unlock()
				}
				if pid == "1001" {
					sawA.Store(true)
				} else if pid == "1002" {
					sawB.Store(true)
				}
				time.Sleep(10 * time.Millisecond)
			}
		}()
	}

	time.Sleep(60 * time.Millisecond)
	code, _ := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Reason: "test cutover", Source: "unit", Sync: true})
	if code != http.StatusOK {
		t.Fatalf("POST /_ctl/reload returned %d, want 200", code)
	}
	time.Sleep(80 * time.Millisecond)
	close(stopLoad)
	wg.Wait()

	if errCount.Load() != 0 {
		t.Fatalf("expected 0 dropped/non-200 requests during cutover, got %d (last=%s)", errCount.Load(), lastErr)
	}
	if !sawA.Load() || !sawB.Load() {
		t.Fatalf("expected traffic on both A and B (sawA=%v sawB=%v)", sawA.Load(), sawB.Load())
	}
	st := sup.Status()
	if st.CutoverCount != 1 {
		t.Fatalf("cutover_count = %d, want 1", st.CutoverCount)
	}
	if st.BackendPID != 1002 {
		t.Fatalf("active backend_pid = %d, want 1002", st.BackendPID)
	}
	// Verify token is never logged in wolfeden-proxy.log.
	logBytes, _ := os.ReadFile(sup.cfg.LogPath)
	if strings.Contains(string(logBytes), sup.Token()) {
		t.Fatalf("proxy token leaked into %s", sup.cfg.LogPath)
	}
}

func TestProxySSEContinuityAndImmediateFlush(t *testing.T) {
	var mu sync.Mutex
	var backends []*fakeBackend
	nextPID := 2001

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		pid := nextPID
		nextPID++
		mu.Unlock()
		fb := newFakeBackend(t, pid, fmt.Sprintf("sha-%d", pid), modeNormal, req)
		mu.Lock()
		backends = append(backends, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	sseURL := "http://" + sup.PublicAddr() + "/api/events"
	start := time.Now()
	resp, err := http.Get(sseURL)
	if err != nil {
		t.Fatalf("SSE GET: %v", err)
	}
	defer resp.Body.Close()

	br := bufio.NewReader(resp.Body)
	var firstData string
	for {
		line, rerr := br.ReadString('\n')
		if rerr != nil {
			t.Fatalf("read first SSE frame: %v", rerr)
		}
		if strings.HasPrefix(line, "data:") {
			firstData = strings.TrimSpace(line)
			break
		}
	}
	latency := time.Since(start)
	if latency > 50*time.Millisecond {
		t.Fatalf("first SSE frame took %s (>50ms); FlushInterval:-1 may be broken", latency)
	}
	if !strings.Contains(firstData, `"pid":2001`) {
		t.Fatalf("expected initial SSE from pid 2001, got %s", firstData)
	}

	// Trigger cutover while SSE stream is open.
	code, _ := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Sync: true})
	if code != http.StatusOK {
		t.Fatalf("reload returned %d", code)
	}

	// Old stream must close cleanly (after B promoted).
	done := make(chan struct{})
	go func() {
		defer close(done)
		_, _ = io.Copy(io.Discard, br)
	}()
	select {
	case <-done:
	case <-time.After(2 * time.Second):
		t.Fatal("old SSE stream did not close after cutover")
	}

	mu.Lock()
	fbA, fbB := backends[0], backends[1]
	mu.Unlock()
	if fbA.shutdownAt.Load() < fbB.promotedAt.Load() {
		t.Fatalf("backend A shut down before backend B promoted (A=%d < B=%d)", fbA.shutdownAt.Load(), fbB.promotedAt.Load())
	}

	// Immediate reconnect must hit B with 200 OK.
	resp2, err := http.Get(sseURL)
	if err != nil {
		t.Fatalf("SSE reconnect: %v", err)
	}
	defer resp2.Body.Close()
	if resp2.StatusCode != http.StatusOK {
		t.Fatalf("SSE reconnect status = %d, want 200", resp2.StatusCode)
	}
	if got := resp2.Header.Get("X-WolfeDen-Pid"); got != "2002" {
		t.Fatalf("SSE reconnect hit pid %q, want 2002", got)
	}
}

func TestProxyRollbackOnBadStandby(t *testing.T) {
	for _, tc := range []struct {
		name     string
		failMode fakeBackendMode
	}{
		{"immediate exit", modeExitImmediately},
		{"readiness timeout", modeNeverReady},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var mu sync.Mutex
			var backends []*fakeBackend
			attempt := 0

			sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
				mu.Lock()
				attempt++
				cur := attempt
				mu.Unlock()
				mode := modeNormal
				if cur == 2 {
					mode = tc.failMode
				}
				fb := newFakeBackend(t, 3000+cur, fmt.Sprintf("sha-%d", cur), mode, req)
				mu.Lock()
				backends = append(backends, fb)
				mu.Unlock()
				return fb, nil
			}, nil)

			code, _ := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Sync: true})
			if code != http.StatusInternalServerError {
				t.Fatalf("expected 500 on failed standby reload, got %d", code)
			}

			mu.Lock()
			fbA := backends[0]
			mu.Unlock()
			if fbA.reloadFailedCount.Load() != 1 {
				t.Fatalf("expected A /_internal/reload-failed count=1, got %d", fbA.reloadFailedCount.Load())
			}

			resp, err := http.Get("http://" + sup.PublicAddr() + "/api/health")
			if err != nil {
				t.Fatalf("health after rollback: %v", err)
			}
			_ = resp.Body.Close()
			if resp.StatusCode != http.StatusOK || resp.Header.Get("X-WolfeDen-Pid") != "3001" {
				t.Fatalf("expected A (3001) serving 200 OK, got status=%d pid=%s", resp.StatusCode, resp.Header.Get("X-WolfeDen-Pid"))
			}
			if sup.Status().BackendPID != 3001 {
				t.Fatalf("active backend_pid = %d, want 3001", sup.Status().BackendPID)
			}
		})
	}
}

func TestProxyRollbackOnPromoteFailure(t *testing.T) {
	var mu sync.Mutex
	var backends []*fakeBackend
	attempt := 0

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		attempt++
		cur := attempt
		mu.Unlock()
		mode := modeNormal
		if cur == 2 {
			mode = modePromoteFail
		}
		fb := newFakeBackend(t, 4000+cur, fmt.Sprintf("sha-%d", cur), mode, req)
		mu.Lock()
		backends = append(backends, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	code, _ := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Sync: true})
	if code != http.StatusInternalServerError {
		t.Fatalf("expected 500 on promote failure, got %d", code)
	}

	mu.Lock()
	fbA, fbB := backends[0], backends[1]
	mu.Unlock()
	if !fbB.killed.Load() {
		t.Fatal("expected failed standby B to be killed")
	}
	if fbA.unquiesceCount.Load() != 1 {
		t.Fatalf("expected A /_internal/unquiesce count=1, got %d", fbA.unquiesceCount.Load())
	}

	resp, err := http.Get("http://" + sup.PublicAddr() + "/api/test")
	if err != nil {
		t.Fatalf("GET after unquiesce: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK || resp.Header.Get("X-WolfeDen-Pid") != "4001" {
		t.Fatalf("expected A (4001) serving 200 OK after unquiesce, got status=%d pid=%s", resp.StatusCode, resp.Header.Get("X-WolfeDen-Pid"))
	}
}

func TestProxyAbortsWhenQuiesceLoopsNotStopped(t *testing.T) {
	var mu sync.Mutex
	var backends []*fakeBackend
	attempt := 0

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		attempt++
		cur := attempt
		mu.Unlock()
		mode := modeNormal
		if cur == 1 {
			mode = modeQuiesceLoopsStillRunning
		}
		fb := newFakeBackend(t, 4500+cur, "sha", mode, req)
		mu.Lock()
		backends = append(backends, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	code, _ := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Sync: true})
	if code != http.StatusInternalServerError {
		t.Fatalf("expected 500 when quiesce reports loops_stopped=false, got %d", code)
	}
	mu.Lock()
	fbA, fbB := backends[0], backends[1]
	mu.Unlock()
	if fbB.promoteCount.Load() != 0 {
		t.Fatalf("B must never be promoted when A loops did not stop (count=%d)", fbB.promoteCount.Load())
	}
	if !fbB.killed.Load() {
		t.Fatal("expected aborted standby B to be killed")
	}
	if fbA.unquiesceCount.Load() != 1 {
		t.Fatalf("expected A unquiesce count=1, got %d", fbA.unquiesceCount.Load())
	}
}

// TestProxyPromoteTimeoutDefaultsTo30Seconds pins the wp-q00 default: promote
// now answers in sub-seconds (heavy boot init moved to a daemon thread), but
// the supervisor keeps >=30s of headroom as belt-and-suspenders for cold busy
// hosts.
func TestProxyPromoteTimeoutDefaultsTo30Seconds(t *testing.T) {
	claudeHome := t.TempDir()
	sup, err := NewProxySupervisor(ProxyConfig{
		Paths: config.Paths{ClaudeHome: claudeHome, WolfedenCfg: filepath.Join(claudeHome, "wolfeden.json")},
		Host:  "127.0.0.1",
		Port:  0,
	})
	if err != nil {
		t.Fatalf("NewProxySupervisor: %v", err)
	}
	if defaultProxyPromoteTimeout < 30*time.Second {
		t.Fatalf("defaultProxyPromoteTimeout = %v, want >= 30s (wp-q00)", defaultProxyPromoteTimeout)
	}
	if sup.cfg.PromoteTimeout < 30*time.Second {
		t.Fatalf("cfg.PromoteTimeout = %v, want >= 30s (wp-q00)", sup.cfg.PromoteTimeout)
	}
}

// TestProxyQuiesceAbortSurfacesAliveThreads verifies that when a backend
// reports loops_stopped=false together with alive_threads, the proxy's abort
// error names the still-running threads so ops can see exactly which loop
// blocked the cutover (wp-q00 diagnostics).
func TestProxyQuiesceAbortSurfacesAliveThreads(t *testing.T) {
	var mu sync.Mutex
	var backends []*fakeBackend
	attempt := 0

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		attempt++
		cur := attempt
		mu.Unlock()
		mode := modeNormal
		if cur == 1 {
			mode = modeQuiesceLoopsStillRunning
		}
		fb := newFakeBackend(t, 4600+cur, "sha", mode, req)
		if cur == 1 {
			fb.quiesceAlive = []string{"wolfeden-recall-indexer"}
		}
		mu.Lock()
		backends = append(backends, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	code, body := ctlPost(t, sup, "/_ctl/reload", ReloadRequest{Sync: true})
	if code != http.StatusInternalServerError {
		t.Fatalf("expected 500 when quiesce reports loops_stopped=false, got %d", code)
	}
	errMsg, _ := body["error"].(string)
	if !strings.Contains(errMsg, "alive_threads=[wolfeden-recall-indexer]") {
		t.Fatalf("abort error must name the still-alive threads, got: %q", errMsg)
	}
	if !strings.Contains(errMsg, "loops_stopped=false") {
		t.Fatalf("abort error must report loops_stopped=false, got: %q", errMsg)
	}
}

func TestProxySecurityBoundaries(t *testing.T) {
	var fb *fakeBackend
	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		fb = newFakeBackend(t, 5001, "sha-sec", modeNormal, req)
		return fb, nil
	}, nil)

	// 1. Public listener rejects /_internal/* and /_ctl/* with 404.
	for _, p := range []string{"/_internal/promote", "/_internal", "/_ctl/reload", "/_ctl", "/foo/../_internal/promote"} {
		resp, err := http.Get("http://" + sup.PublicAddr() + p)
		if err != nil {
			t.Fatalf("GET %s: %v", p, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusNotFound {
			t.Fatalf("public GET %s = %d, want 404", p, resp.StatusCode)
		}
	}

	// 2. Spoofed proxy headers are stripped and replaced.
	req, _ := http.NewRequest(http.MethodGet, "http://"+sup.PublicAddr()+"/api/test", nil)
	req.Header.Set("X-WolfeDen-Client-IP", "10.99.99.99")
	req.Header.Set("X-WolfeDen-Proxy-Token", "fake-token")
	req.Header.Set("X-WolfeDen-Public-Host", "evil.example")
	req.Header.Set("X-WolfeDen-Public-Port", "9999")
	req.Header.Set("X-Forwarded-Proto", "https")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatalf("spoofed header GET: %v", err)
	}
	_ = resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		t.Fatalf("spoofed header GET status = %d, want 200", resp.StatusCode)
	}
	fb.lastHeadersMu.Lock()
	gotIP := fb.lastClientIP
	gotTok := fb.lastProxyToken
	gotHost := fb.lastPublicHost
	gotPort := fb.lastPublicPort
	gotProto := fb.lastFwdProto
	fb.lastHeadersMu.Unlock()
	if gotIP != "127.0.0.1" {
		t.Fatalf("X-WolfeDen-Client-IP = %q, want 127.0.0.1", gotIP)
	}
	if gotTok != sup.Token() {
		t.Fatalf("X-WolfeDen-Proxy-Token not replaced with real proxy token")
	}
	if gotHost != "127.0.0.1" {
		t.Fatalf("X-WolfeDen-Public-Host = %q, want 127.0.0.1", gotHost)
	}
	_, wantPort, _ := net.SplitHostPort(sup.PublicAddr())
	if gotPort != wantPort {
		t.Fatalf("X-WolfeDen-Public-Port = %q, want %q", gotPort, wantPort)
	}
	if gotProto != "https" {
		t.Fatalf("X-Forwarded-Proto = %q, want https", gotProto)
	}

	// 3. Control plane requires valid Bearer token (401 missing, 403 invalid).
	r1, err := http.Get(sup.CtlURL() + "/_ctl/status")
	if err != nil {
		t.Fatal(err)
	}
	_ = r1.Body.Close()
	if r1.StatusCode != http.StatusUnauthorized {
		t.Fatalf("missing ctl token status = %d, want 401", r1.StatusCode)
	}

	badReq, _ := http.NewRequest(http.MethodGet, sup.CtlURL()+"/_ctl/status", nil)
	badReq.Header.Set("Authorization", "Bearer wrong-token")
	r2, err := http.DefaultClient.Do(badReq)
	if err != nil {
		t.Fatal(err)
	}
	_ = r2.Body.Close()
	if r2.StatusCode != http.StatusForbidden {
		t.Fatalf("wrong ctl token status = %d, want 403", r2.StatusCode)
	}
}

func TestProxyCrashRecoveryWatchdog(t *testing.T) {
	var mu sync.Mutex
	var backends []*fakeBackend
	nextPID := 6001

	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		mu.Lock()
		pid := nextPID
		nextPID++
		mu.Unlock()
		fb := newFakeBackend(t, pid, fmt.Sprintf("sha-%d", pid), modeNormal, req)
		mu.Lock()
		backends = append(backends, fb)
		mu.Unlock()
		return fb, nil
	}, nil)

	mu.Lock()
	fbA := backends[0]
	mu.Unlock()

	// Kill active backend externally.
	_ = fbA.Kill()

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		resp, err := http.Get("http://" + sup.PublicAddr() + "/api/health")
		if err == nil {
			pid := resp.Header.Get("X-WolfeDen-Pid")
			_ = resp.Body.Close()
			if resp.StatusCode == http.StatusOK && pid == "6002" {
				return
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("proxy did not recover to backend 6002 within 3s (status=%+v)", sup.Status())
}

func TestProxyCtlShutdownRemovesStateFile(t *testing.T) {
	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		return newFakeBackend(t, 7001, "sha-down", modeNormal, req), nil
	}, nil)

	statePath := sup.cfg.StatePath
	if _, err := os.Stat(statePath); err != nil {
		t.Fatalf("expected state file %s to exist: %v", statePath, err)
	}

	code, _ := ctlPost(t, sup, "/_ctl/shutdown", nil)
	if code != http.StatusOK {
		t.Fatalf("POST /_ctl/shutdown returned %d, want 200", code)
	}
	select {
	case <-sup.Done():
	case <-time.After(3 * time.Second):
		t.Fatal("supervisor did not exit after /_ctl/shutdown")
	}
	if _, err := os.Stat(statePath); !os.IsNotExist(err) {
		t.Fatalf("expected state file %s removed on shutdown, err=%v", statePath, err)
	}
}

func TestProxyBindHostSwapFailureEntersRecoveringAndRecovers(t *testing.T) {
	tmp := t.TempDir()
	var cfgMu sync.Mutex
	lanEnabled := false
	var listenMu sync.Mutex
	var requestedAddresses []string // every bind address the supervisor asked ListenFunc for
	failSwapsRemaining := 6         // fail 3 desired attempts + 3 rollback attempts

	var nextPID atomic.Int32
	nextPID.Store(8100)

	sup, err := NewProxySupervisor(ProxyConfig{
		Paths: config.Paths{
			ClaudeHome:  tmp,
			WolfedenCfg: filepath.Join(tmp, "wolfeden.json"),
		},
		Host:           "127.0.0.1",
		Port:           0,
		ReadyTimeout:   3 * time.Second,
		ReadyPollEvery: 10 * time.Millisecond,
		HoldTimeout:    2 * time.Second,
		QuiesceTimeout: 2 * time.Second,
		PromoteTimeout: 2 * time.Second,
		RetireTimeout:  1 * time.Second,
		BindRetryDelay: 15 * time.Millisecond,
		SpawnBackend: func(req SpawnBackendRequest) (BackendHandle, error) {
			pid := int(nextPID.Add(1))
			return newFakeBackend(t, pid, fmt.Sprintf("sha-%d", pid), modeNormal, req), nil
		},
		LoadConfig: func() (map[string]interface{}, error) {
			cfgMu.Lock()
			defer cfgMu.Unlock()
			return map[string]interface{}{"lan_hub_enabled": lanEnabled}, nil
		},
		ListenFunc: func(network, address string) (net.Listener, error) {
			// Record every requested bind address so the test can prove the
			// supervisor really asked for the LAN (0.0.0.0) bind host.
			listenMu.Lock()
			requestedAddresses = append(requestedAddresses, address)
			listenMu.Unlock()

			// Initial boot binds :0; bind swaps target an explicit non-zero port.
			if !strings.HasSuffix(address, ":0") {
				listenMu.Lock()
				if failSwapsRemaining > 0 {
					failSwapsRemaining--
					listenMu.Unlock()
					return nil, errors.New("simulated EADDRINUSE")
				}
				listenMu.Unlock()
			}

			// Never hand a wildcard address to the real OS socket: on Windows a
			// 0.0.0.0/:: bind raises the Defender Firewall prompt. The recorded
			// request above still proves the supervisor asked for the public bind
			// host, and the health probe dials 127.0.0.1, so rewriting the socket
			// bind to loopback keeps the test hermetic.
			bindAddr := address
			if host, port, serr := net.SplitHostPort(address); serr == nil && (host == "0.0.0.0" || host == "::" || host == "") {
				bindAddr = net.JoinHostPort("127.0.0.1", port)
			}
			return net.Listen(network, bindAddr)
		},
	})
	if err != nil {
		t.Fatalf("NewProxySupervisor failed: %v", err)
	}
	if err := sup.Start(); err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	t.Cleanup(func() { sup.Shutdown() })

	// Flip LAN hub on to trigger a bind-host swap (127.0.0.1 -> 0.0.0.0) that fails both desired + rollback.
	cfgMu.Lock()
	lanEnabled = true
	cfgMu.Unlock()

	reloadErr := sup.Reload(ReloadRequest{Reason: "lan toggle test", Source: "cli", Sync: true})
	if reloadErr == nil {
		t.Fatalf("expected Reload to fail when bind swap and rollback both fail")
	}

	st := sup.Status()
	if st.LastCutoverError == "" && st.State == ProxyStateActive {
		// Recovery goroutine may already have raced ahead; check below only if not yet recovered.
	} else if st.State != ProxyStateRecovering && st.State != ProxyStateActive {
		t.Fatalf("unexpected state after bind swap failure: %+v", st)
	}

	// Because failSwapsRemaining is now 0, recoverPublicListener should rebind and restore Active.
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		cur := sup.Status()
		if cur.State == ProxyStateActive && cur.LastCutoverError == "" {
			resp, rerr := http.Get(fmt.Sprintf("http://127.0.0.1:%d/api/health", cur.PublicPort))
			if rerr == nil {
				_ = resp.Body.Close()
				if resp.StatusCode == http.StatusOK {
					// Prove the swap + recovery actually requested the public bind
					// host 0.0.0.0:<port>, even though the OS socket above was
					// rewritten to loopback to avoid the firewall prompt.
					listenMu.Lock()
					sawPublicBind := false
					wantPort := strconv.Itoa(cur.PublicPort)
					for _, addr := range requestedAddresses {
						if host, port, aerr := net.SplitHostPort(addr); aerr == nil && host == "0.0.0.0" && port == wantPort {
							sawPublicBind = true
							break
						}
					}
					listenMu.Unlock()
					if !sawPublicBind {
						t.Fatalf("expected a requested bind on 0.0.0.0:%d, got %v", cur.PublicPort, requestedAddresses)
					}
					return
				}
			}
		}
		time.Sleep(25 * time.Millisecond)
	}
	t.Fatalf("proxy did not recover public listener within 3s (status=%+v)", sup.Status())
}

func TestProxy503IncludesRetryAfterHeader(t *testing.T) {
	sup := newTestProxy(t, func(req SpawnBackendRequest) (BackendHandle, error) {
		return newFakeBackend(t, 8201, "sha-503", modeNormal, req), nil
	}, nil)

	// Force recovering state to exercise proxy-written 503 responses.
	sup.mu.Lock()
	prevActive := sup.active
	sup.state = ProxyStateRecovering
	sup.active = nil
	sup.mu.Unlock()
	defer func() {
		sup.mu.Lock()
		sup.active = prevActive
		sup.state = ProxyStateActive
		sup.mu.Unlock()
	}()

	for _, p := range []string{"/api/health", "/api/config"} {
		resp, err := http.Get("http://" + sup.PublicAddr() + p)
		if err != nil {
			t.Fatalf("GET %s failed: %v", p, err)
		}
		_ = resp.Body.Close()
		if resp.StatusCode != http.StatusServiceUnavailable {
			t.Fatalf("GET %s status = %d, want 503", p, resp.StatusCode)
		}
		if got := resp.Header.Get("Retry-After"); got != "1" {
			t.Fatalf("GET %s Retry-After = %q, want \"1\"", p, got)
		}
	}
}

func TestChildLifetimeJobHelperProcess(t *testing.T) {
	mode := os.Getenv("GO_TEST_CHILD_JOB_HELPER")
	if mode == "" {
		return
	}
	if mode == "child" {
		time.Sleep(60 * time.Second)
		os.Exit(0)
	}
	if mode == "parent" {
		job, err := newChildLifetimeJob()
		if err != nil {
			fmt.Fprintf(os.Stderr, "newChildLifetimeJob: %v\n", err)
			os.Exit(2)
		}
		self, err := os.Executable()
		if err != nil {
			fmt.Fprintf(os.Stderr, "os.Executable: %v\n", err)
			os.Exit(3)
		}
		cmd := exec.Command(self, "-test.run=^TestChildLifetimeJobHelperProcess$")
		cmd.Env = append(os.Environ(), "GO_TEST_CHILD_JOB_HELPER=child")
		job.PrepareCmd(cmd)
		if err := cmd.Start(); err != nil {
			fmt.Fprintf(os.Stderr, "cmd.Start: %v\n", err)
			os.Exit(4)
		}
		if err := job.Assign(cmd); err != nil {
			fmt.Fprintf(os.Stderr, "job.Assign: %v\n", err)
			_ = cmd.Process.Kill()
			os.Exit(5)
		}
		fmt.Printf("CHILD_PID=%d\n", cmd.Process.Pid)
		_ = os.Stdout.Sync()
		time.Sleep(60 * time.Second)
		os.Exit(0)
	}
}

func TestChildLifetimeJobKillsChildOnHardParentExit(t *testing.T) {
	if runtime.GOOS != "windows" && runtime.GOOS != "linux" {
		t.Skip("OS-enforced parent-death child cleanup is only available on Windows and Linux")
	}
	self, err := os.Executable()
	if err != nil {
		t.Fatalf("os.Executable: %v", err)
	}
	parent := exec.Command(self, "-test.run=^TestChildLifetimeJobHelperProcess$")
	parent.Env = append(os.Environ(), "GO_TEST_CHILD_JOB_HELPER=parent")
	stdout, err := parent.StdoutPipe()
	if err != nil {
		t.Fatalf("StdoutPipe: %v", err)
	}
	var stderr bytes.Buffer
	parent.Stderr = &stderr
	if err := parent.Start(); err != nil {
		t.Fatalf("start parent helper: %v", err)
	}
	t.Cleanup(func() {
		if parent.Process != nil {
			_ = parent.Process.Kill()
			_ = parent.Wait()
		}
	})

	childPIDCh := make(chan int, 1)
	go func() {
		sc := bufio.NewScanner(stdout)
		for sc.Scan() {
			line := strings.TrimSpace(sc.Text())
			if strings.HasPrefix(line, "CHILD_PID=") {
				if pid, perr := strconv.Atoi(strings.TrimPrefix(line, "CHILD_PID=")); perr == nil && pid > 0 {
					childPIDCh <- pid
					return
				}
			}
		}
	}()

	var childPID int
	select {
	case childPID = <-childPIDCh:
	case <-time.After(10 * time.Second):
		t.Fatalf("timed out waiting for CHILD_PID (stderr=%q)", stderr.String())
	}

	if !pidAlive(childPID) {
		t.Fatalf("expected child pid=%d to be alive before parent kill", childPID)
	}

	// Hard-kill the parent helper process (simulating proxy crash / Stop-Process -Force).
	if err := parent.Process.Kill(); err != nil {
		t.Fatalf("kill parent helper: %v", err)
	}
	_ = parent.Wait()

	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if !pidAlive(childPID) {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("orphaned child pid=%d survived hard parent kill after 3s", childPID)
}
