package den

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/subtle"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

const (
	// Proxy states reported by /_ctl/status.
	ProxyStateStarting   = "starting"
	ProxyStateActive     = "active"
	ProxyStateSwitching  = "switching"
	ProxyStateRecovering = "recovering"
	ProxyStateStopping   = "stopping"

	defaultProxyReadyTimeout   = 15 * time.Second
	defaultProxyReadyPollEvery = 100 * time.Millisecond
	defaultProxyHoldTimeout    = 5 * time.Second
	defaultProxyQuiesceTimeout = 5 * time.Second
	defaultProxyPromoteTimeout = 10 * time.Second
	defaultProxyRetireTimeout  = 3 * time.Second
	defaultProxyCrashWindow    = 60 * time.Second
	defaultProxyCrashMaxFast   = 5
)

var defaultProxyCrashBackoff = []time.Duration{
	500 * time.Millisecond,
	2 * time.Second,
	5 * time.Second,
	15 * time.Second,
}

// ProxyState is persisted atomically to <ClaudeHome>/wolfeden-proxy.json (mode 0600).
type ProxyState struct {
	ProxyPID      int    `json:"proxy_pid"`
	CtlURL        string `json:"ctl_url"`
	Token         string `json:"token"`
	PublicHost    string `json:"public_host"`
	PublicPort    int    `json:"public_port"`
	BackendPID    int    `json:"backend_pid"`
	BackendPort   int    `json:"backend_port"`
	BootSHA       string `json:"boot_sha,omitempty"`
	StartedAt     string `json:"started_at"`
	CutoverCount  int    `json:"cutover_count"`
	LastCutoverAt string `json:"last_cutover_at,omitempty"`
}

// ProxyStatus is the JSON body returned by GET /_ctl/status.
type ProxyStatus struct {
	ProxyPID         int         `json:"proxy_pid"`
	PublicHost       string      `json:"public_host"`
	PublicPort       int         `json:"public_port"`
	CtlURL           string      `json:"ctl_url"`
	State            string      `json:"state"`
	Switching        bool        `json:"switching"`
	BackendPID       int         `json:"backend_pid"`
	BackendPort      int         `json:"backend_port"`
	BootSHA          string      `json:"boot_sha,omitempty"`
	StartedAt        string      `json:"started_at"`
	CutoverCount     int         `json:"cutover_count"`
	LastCutoverAt    string      `json:"last_cutover_at,omitempty"`
	LastCutoverError string      `json:"last_cutover_error,omitempty"`
	Ngrok            NgrokStatus `json:"ngrok"`
}

// ReloadRequest is the optional JSON payload accepted by POST /_ctl/reload.
type ReloadRequest struct {
	Reason        string  `json:"reason,omitempty"`
	Source        string  `json:"source,omitempty"`
	DrainTimeoutS float64 `json:"drain_timeout_s,omitempty"`
	Force         bool    `json:"force,omitempty"`
	Sync          bool    `json:"sync,omitempty"`
}

// BackendHandle abstracts a running backend process so tests can substitute
// lightweight in-process or fake-subprocess handles.
type BackendHandle interface {
	PID() int
	ExitCh() <-chan error
	Kill() error
	Wait(timeout time.Duration) error
}

// SpawnBackendRequest describes one standby backend spawn.
type SpawnBackendRequest struct {
	Host       string
	Port       int
	ReadyFile  string
	PublicHost string
	PublicPort int
	Env        []string
	StdoutPath string
	StderrPath string
	DefaultCwd string
	ExtraRuns  []string
}

// SpawnBackendFunc launches a standby backend process.
type SpawnBackendFunc func(req SpawnBackendRequest) (BackendHandle, error)

// ProxyConfig configures a ProxySupervisor instance.
type ProxyConfig struct {
	Paths          config.Paths
	Host           string
	ExplicitHost   bool
	Port           int
	DefaultCwd     string
	ExtraRunsDirs  []string
	ReadyTimeout   time.Duration
	ReadyPollEvery time.Duration
	HoldTimeout    time.Duration
	QuiesceTimeout time.Duration
	PromoteTimeout time.Duration
	RetireTimeout  time.Duration
	CrashBackoff   []time.Duration
	CrashMaxFast   int
	CrashWindow    time.Duration
	StatePath      string
	LogPath        string
	SpawnBackend   SpawnBackendFunc
	Ngrok          *NgrokSupervisor
	LoadConfig     func() (map[string]interface{}, error)
	ListenFunc     func(network, address string) (net.Listener, error)
	BindRetryDelay time.Duration
}

// ProxyStatePath returns the path to wolfeden-proxy.json under claudeHome.
func ProxyStatePath(claudeHome string) string {
	return filepath.Join(claudeHome, "wolfeden-proxy.json")
}

// LoadProxyState reads wolfeden-proxy.json from claudeHome.
func LoadProxyState(claudeHome string) (*ProxyState, error) {
	b, err := os.ReadFile(ProxyStatePath(claudeHome))
	if err != nil {
		return nil, err
	}
	var st ProxyState
	if err := json.Unmarshal(b, &st); err != nil {
		return nil, err
	}
	if st.CtlURL == "" || st.Token == "" {
		return nil, fmt.Errorf("invalid proxy state: missing ctl_url or token")
	}
	return &st, nil
}

type readyFilePayload struct {
	Port      int    `json:"port"`
	Host      string `json:"host"`
	PID       int    `json:"pid"`
	Role      string `json:"role"`
	BootSHA   string `json:"boot_sha"`
	StartedAt string `json:"started_at"`
}

type activeBackend struct {
	handle    BackendHandle
	pid       int
	port      int
	host      string
	bootSHA   string
	startedAt string
	targetURL *url.URL
	retired   atomic.Bool
	stopWatch chan struct{}
	stopOnce  sync.Once
}

func (b *activeBackend) stopWatching() {
	b.retired.Store(true)
	b.stopOnce.Do(func() {
		close(b.stopWatch)
	})
}

func (b *activeBackend) baseURL() string {
	return fmt.Sprintf("http://%s", net.JoinHostPort(b.host, strconv.Itoa(b.port)))
}

// ProxySupervisor owns the public listener, loopback control plane, standby
// backend cutover state machine, crash-recovery watchdog, and ngrok supervisor.
type ProxySupervisor struct {
	cfg        ProxyConfig
	token      string
	startedAt  string
	transport  *http.Transport
	ctlClient  *http.Client
	ngrok      *NgrokSupervisor
	childJob   *childLifetimeJob
	logMu      sync.Mutex
	reloadMu   sync.Mutex
	listenerMu sync.Mutex

	publicLn  net.Listener
	publicSrv *http.Server
	ctlLn     net.Listener
	ctlSrv    *http.Server
	ctlURL    string

	mu             sync.RWMutex
	state          string
	active         *activeBackend
	cutoverCh      chan struct{}
	cutoverCount   int
	lastCutoverAt  string
	lastCutoverErr string
	publicHost     string
	publicPort     int
	shuttingDown   bool
	crashTimes     []time.Time

	doneCh   chan struct{}
	doneOnce sync.Once
	retireWG sync.WaitGroup
}

// NewProxySupervisor initializes a ProxySupervisor with defaults applied.
func NewProxySupervisor(cfg ProxyConfig) (*ProxySupervisor, error) {
	if cfg.Paths.ClaudeHome == "" {
		// Bundle-aware fallback (wp-kzl.2, Sycamore review): prefer
		// ResolveDenPaths so a supervisor built without paths still resolves
		// packaged bundles; fall back to the legacy checkout resolution only
		// when bundle resolution fails.
		paths, err := config.ResolveDenPaths("", "")
		if err != nil {
			paths, err = config.ResolvePaths("", "")
			if err != nil {
				return nil, err
			}
		}
		cfg.Paths = paths
	}
	if cfg.Port < 0 {
		cfg.Port = config.DefaultPort
	}
	if cfg.ReadyTimeout <= 0 {
		cfg.ReadyTimeout = defaultProxyReadyTimeout
	}
	if cfg.ReadyPollEvery <= 0 {
		cfg.ReadyPollEvery = defaultProxyReadyPollEvery
	}
	if cfg.HoldTimeout <= 0 {
		cfg.HoldTimeout = defaultProxyHoldTimeout
	}
	if cfg.QuiesceTimeout <= 0 {
		cfg.QuiesceTimeout = defaultProxyQuiesceTimeout
	}
	if cfg.PromoteTimeout <= 0 {
		cfg.PromoteTimeout = defaultProxyPromoteTimeout
	}
	if cfg.RetireTimeout <= 0 {
		cfg.RetireTimeout = defaultProxyRetireTimeout
	}
	if len(cfg.CrashBackoff) == 0 {
		cfg.CrashBackoff = append([]time.Duration(nil), defaultProxyCrashBackoff...)
	}
	if cfg.CrashMaxFast <= 0 {
		cfg.CrashMaxFast = defaultProxyCrashMaxFast
	}
	if cfg.CrashWindow <= 0 {
		cfg.CrashWindow = defaultProxyCrashWindow
	}
	if cfg.StatePath == "" {
		cfg.StatePath = ProxyStatePath(cfg.Paths.ClaudeHome)
	}
	if cfg.LogPath == "" {
		cfg.LogPath = filepath.Join(cfg.Paths.ClaudeHome, "wolfeden-proxy.log")
	}
	if cfg.LoadConfig == nil {
		cfgPath := cfg.Paths.WolfedenCfg
		cfg.LoadConfig = func() (map[string]interface{}, error) {
			return config.LoadWolfedenRaw(cfgPath)
		}
	}
	if cfg.ListenFunc == nil {
		cfg.ListenFunc = net.Listen
	}
	if cfg.BindRetryDelay <= 0 {
		cfg.BindRetryDelay = 150 * time.Millisecond
	}

	rawCfg, _ := cfg.LoadConfig()
	initialHost := effectiveBindHost(rawCfg, cfg.Host, cfg.ExplicitHost)

	tok, err := generateProxyToken()
	if err != nil {
		return nil, err
	}
	childJob, err := newChildLifetimeJob()
	if err != nil {
		return nil, err
	}

	tr := &http.Transport{
		DialContext: (&net.Dialer{
			Timeout:   5 * time.Second,
			KeepAlive: 30 * time.Second,
		}).DialContext,
		ResponseHeaderTimeout: 0,
		DisableCompression:    true,
		MaxIdleConns:          128,
		MaxIdleConnsPerHost:   64,
		IdleConnTimeout:       90 * time.Second,
	}

	s := &ProxySupervisor{
		cfg:        cfg,
		token:      tok,
		startedAt:  time.Now().UTC().Format(time.RFC3339),
		transport:  tr,
		ctlClient:  &http.Client{},
		childJob:   childJob,
		state:      ProxyStateStarting,
		publicHost: initialHost,
		publicPort: cfg.Port,
		doneCh:     make(chan struct{}),
	}
	if cfg.SpawnBackend == nil {
		s.cfg.SpawnBackend = s.defaultSpawnBackend
	}
	if cfg.Ngrok != nil {
		s.ngrok = cfg.Ngrok
	} else {
		s.ngrok = NewNgrokSupervisor(NgrokOptions{
			ClaudeHome:     cfg.Paths.ClaudeHome,
			PublicPort:     cfg.Port,
			PrepareCommand: childJob.PrepareCmd,
			AssignChild:    childJob.Assign,
			Logf:           s.logf,
		})
	}

	s.publicSrv = &http.Server{
		Handler:           http.HandlerFunc(s.servePublic),
		WriteTimeout:      0,
		ReadHeaderTimeout: 30 * time.Second,
		IdleTimeout:       120 * time.Second,
	}
	s.ctlSrv = &http.Server{
		Handler:           http.HandlerFunc(s.serveCtl),
		WriteTimeout:      30 * time.Second,
		ReadHeaderTimeout: 15 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	return s, nil
}

func generateProxyToken() (string, error) {
	buf := make([]byte, 32)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}

func effectiveBindHost(cfg map[string]interface{}, cliHost string, explicit bool) string {
	if explicit && strings.TrimSpace(cliHost) != "" {
		return strings.TrimSpace(cliHost)
	}
	if boolFromMap(cfg, "lan_hub_enabled") {
		if cfg != nil {
			if raw, ok := cfg["lan_hub_host"].(string); ok && strings.TrimSpace(raw) != "" {
				return strings.TrimSpace(raw)
			}
		}
		return "0.0.0.0"
	}
	if strings.TrimSpace(cliHost) != "" {
		return strings.TrimSpace(cliHost)
	}
	return "127.0.0.1"
}

// Start binds the control and public listeners, boots the initial standby
// backend, promotes it, starts ngrok sync, and writes wolfeden-proxy.json.
func (s *ProxySupervisor) Start() error {
	_ = os.MkdirAll(s.cfg.Paths.ClaudeHome, 0o755)

	ctlLn, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return fmt.Errorf("bind proxy control listener: %w", err)
	}
	s.ctlLn = ctlLn
	s.ctlURL = "http://" + ctlLn.Addr().String()
	go func() {
		if err := s.ctlSrv.Serve(ctlLn); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			s.logf("control listener error: %v", err)
		}
	}()

	pubAddr := net.JoinHostPort(s.currentPublicHost(), strconv.Itoa(s.cfg.Port))
	pubLn, err := s.cfg.ListenFunc("tcp", pubAddr)
	if err != nil {
		_ = s.ctlSrv.Close()
		_ = s.childJob.Close()
		return fmt.Errorf("bind proxy public listener on %s: %w", pubAddr, err)
	}
	s.listenerMu.Lock()
	s.publicLn = pubLn
	s.listenerMu.Unlock()

	if tcpAddr, ok := pubLn.Addr().(*net.TCPAddr); ok {
		s.mu.Lock()
		s.publicPort = tcpAddr.Port
		s.mu.Unlock()
		s.ngrok.UpdatePort(tcpAddr.Port)
	}

	s.servePublicListener(pubLn)
	s.logf("proxy listening on %s (ctl=%s)", pubLn.Addr().String(), s.ctlURL)

	b, err := s.spawnAndWaitStandby(s.currentPublicHost(), s.currentPublicPort())
	if err != nil {
		s.cleanupOnStartError()
		return fmt.Errorf("boot initial standby backend: %w", err)
	}
	if err := s.promoteBackend(b); err != nil {
		s.killBackend(b)
		s.cleanupOnStartError()
		return fmt.Errorf("promote initial backend: %w", err)
	}

	s.mu.Lock()
	s.active = b
	s.state = ProxyStateActive
	s.mu.Unlock()

	if err := s.persistState(); err != nil {
		s.logf("failed to persist proxy state: %v", err)
	}
	go s.watchBackend(b)

	// Reconcile proxy-owned ngrok tunnel once the backend is live.
	if rawCfg, err := s.cfg.LoadConfig(); err == nil {
		s.ngrok.SyncFromConfig(rawCfg)
	}
	return nil
}

func (s *ProxySupervisor) cleanupOnStartError() {
	s.listenerMu.Lock()
	if s.publicLn != nil {
		_ = s.publicLn.Close()
		s.publicLn = nil
	}
	s.listenerMu.Unlock()
	if s.publicSrv != nil {
		_ = s.publicSrv.Close()
	}
	if s.ctlSrv != nil {
		_ = s.ctlSrv.Close()
	}
	s.ngrok.Stop()
	_ = s.childJob.Close()
	_ = os.Remove(s.cfg.StatePath)
	s.markDone()
}

func (s *ProxySupervisor) servePublicListener(ln net.Listener) {
	go func() {
		if err := s.publicSrv.Serve(ln); err != nil && !errors.Is(err, http.ErrServerClosed) && !errors.Is(err, net.ErrClosed) {
			s.logf("public listener error: %v", err)
		}
	}()
}

// Run starts the supervisor and blocks until shutdown completes or ctx is canceled.
func (s *ProxySupervisor) Run(ctx context.Context) error {
	if err := s.Start(); err != nil {
		return err
	}
	select {
	case <-s.doneCh:
		return nil
	case <-ctx.Done():
		s.Shutdown()
		return nil
	}
}

// Done returns a channel closed once graceful shutdown finishes.
func (s *ProxySupervisor) Done() <-chan struct{} {
	return s.doneCh
}

// PublicAddr returns the current bound host:port of the public listener.
func (s *ProxySupervisor) PublicAddr() string {
	return net.JoinHostPort(s.currentPublicHost(), strconv.Itoa(s.currentPublicPort()))
}

// CtlURL returns the loopback control plane URL.
func (s *ProxySupervisor) CtlURL() string {
	return s.ctlURL
}

// Token returns the per-run control plane token (for tests and local callers).
func (s *ProxySupervisor) Token() string {
	return s.token
}

// Status returns a snapshot of supervisor status.
func (s *ProxySupervisor) Status() ProxyStatus {
	s.mu.RLock()
	st := ProxyStatus{
		ProxyPID:         os.Getpid(),
		PublicHost:       s.publicHost,
		PublicPort:       s.publicPort,
		CtlURL:           s.ctlURL,
		State:            s.state,
		Switching:        s.state == ProxyStateSwitching,
		StartedAt:        s.startedAt,
		CutoverCount:     s.cutoverCount,
		LastCutoverAt:    s.lastCutoverAt,
		LastCutoverError: s.lastCutoverErr,
	}
	if s.active != nil {
		st.BackendPID = s.active.pid
		st.BackendPort = s.active.port
		st.BootSHA = s.active.bootSHA
	}
	s.mu.RUnlock()
	st.Ngrok = s.ngrok.Status()
	return st
}

// Reload executes a synchronous standby-then-promote cutover.
func (s *ProxySupervisor) Reload(req ReloadRequest) error {
	if !s.reloadMu.TryLock() {
		return errReloadInProgress
	}
	defer s.reloadMu.Unlock()
	return s.performReloadLocked(req)
}

var (
	errReloadInProgress = errors.New("reload_in_progress")
	errCutoverRaceRetry = errors.New("cutover_race_retry")
)

// Shutdown gracefully quiesces the active backend, stops ngrok, closes
// listeners, removes wolfeden-proxy.json, and signals Done().
func (s *ProxySupervisor) Shutdown() {
	s.gracefulShutdown()
	if s.ctlSrv != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = s.ctlSrv.Shutdown(ctx)
	}
	s.markDone()
}

func (s *ProxySupervisor) markDone() {
	s.doneOnce.Do(func() {
		close(s.doneCh)
	})
}

func tryLockWithTimeout(mu *sync.Mutex, timeout time.Duration) bool {
	if mu.TryLock() {
		return true
	}
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		time.Sleep(25 * time.Millisecond)
		if mu.TryLock() {
			return true
		}
	}
	return mu.TryLock()
}

func (s *ProxySupervisor) gracefulShutdown() {
	// Wait briefly for an in-flight cutover to settle before tearing down so
	// shutdown cannot race with promotion of a new backend.
	if tryLockWithTimeout(&s.reloadMu, 5*time.Second) {
		defer s.reloadMu.Unlock()
	}

	s.mu.Lock()
	if s.shuttingDown {
		s.mu.Unlock()
		return
	}
	s.shuttingDown = true
	s.state = ProxyStateStopping
	active := s.active
	s.active = nil
	cutCh := s.cutoverCh
	s.cutoverCh = nil
	s.mu.Unlock()

	if cutCh != nil {
		close(cutCh)
	}

	s.logf("shutting down proxy supervisor")

	if active != nil {
		active.stopWatching()
		_, _ = s.callQuiesce(active, 2.0, false)
		s.retireBackendSync(active)
	}

	s.retireWG.Wait()
	s.ngrok.Stop()
	_ = s.childJob.Close()

	s.listenerMu.Lock()
	ln := s.publicLn
	s.publicLn = nil
	s.listenerMu.Unlock()
	if ln != nil {
		_ = ln.Close()
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_ = s.publicSrv.Shutdown(ctx)

	_ = os.Remove(s.cfg.StatePath)
}

func (s *ProxySupervisor) snapshot() (state string, active *activeBackend, cutoverCh chan struct{}) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.state, s.active, s.cutoverCh
}

func (s *ProxySupervisor) currentPublicHost() string {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.publicHost
}

func (s *ProxySupervisor) currentPublicPort() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.publicPort
}

func (s *ProxySupervisor) isShuttingDown() bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.shuttingDown
}

func (s *ProxySupervisor) isActive(b *activeBackend) bool {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.active == b
}

func writeJSON(w http.ResponseWriter, status int, payload interface{}) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

func isBlockedPublicPath(rawPath string) bool {
	clean := strings.ToLower(path.Clean("/" + rawPath))
	if clean == "/_internal" || strings.HasPrefix(clean, "/_internal/") ||
		clean == "/_ctl" || strings.HasPrefix(clean, "/_ctl/") {
		return true
	}
	rawLow := strings.ToLower(rawPath)
	return rawLow == "/_internal" || strings.HasPrefix(rawLow, "/_internal/") ||
		rawLow == "/_ctl" || strings.HasPrefix(rawLow, "/_ctl/")
}

func clientPeerIP(remoteAddr string) string {
	host, _, err := net.SplitHostPort(remoteAddr)
	if err == nil {
		return host
	}
	return ""
}

func (s *ProxySupervisor) servePublic(w http.ResponseWriter, r *http.Request) {
	if isBlockedPublicPath(r.URL.Path) {
		writeJSON(w, http.StatusNotFound, map[string]interface{}{"ok": false, "error": "not_found"})
		return
	}

	clean := strings.ToLower(path.Clean("/" + r.URL.Path))
	proxyPIDStr := strconv.Itoa(os.Getpid())

	if r.Method == http.MethodGet && clean == "/api/health" {
		state, active, _ := s.snapshot()
		w.Header().Set("X-WolfeDen-Proxy-Pid", proxyPIDStr)
		switch {
		case state == ProxyStateSwitching:
			if active != nil {
				w.Header().Set("X-WolfeDen-Pid", strconv.Itoa(active.pid))
			}
			writeJSON(w, http.StatusOK, map[string]interface{}{
				"ok":        true,
				"proxy":     true,
				"switching": true,
			})
			return
		case state == ProxyStateRecovering || active == nil:
			w.Header().Set("Retry-After", "1")
			writeJSON(w, http.StatusServiceUnavailable, map[string]interface{}{
				"ok":         false,
				"proxy":      true,
				"recovering": true,
			})
			return
		default:
			s.dispatchProxy(w, r, active, true, true)
			return
		}
	}

	state, active, cutCh := s.snapshot()
	if state == ProxyStateSwitching && cutCh != nil {
		timer := time.NewTimer(s.cfg.HoldTimeout)
		select {
		case <-cutCh:
			timer.Stop()
		case <-timer.C:
		case <-r.Context().Done():
			timer.Stop()
			return
		}
		state, active, _ = s.snapshot()
	}

	if state == ProxyStateStopping {
		w.Header().Set("Retry-After", "1")
		writeJSON(w, http.StatusServiceUnavailable, map[string]interface{}{"ok": false, "error": "proxy_stopping"})
		return
	}
	if state == ProxyStateRecovering || active == nil {
		w.Header().Set("Retry-After", "1")
		writeJSON(w, http.StatusServiceUnavailable, map[string]interface{}{"ok": false, "proxy": true, "recovering": true})
		return
	}

	isIdempotent := r.Method == http.MethodGet || r.Method == http.MethodHead || r.Method == http.MethodOptions
	s.dispatchProxy(w, r, active, isIdempotent, false)
}

func (s *ProxySupervisor) dispatchProxy(w http.ResponseWriter, r *http.Request, target *activeBackend, allowRetry bool, injectProxyPID bool) {
	proxyPIDStr := strconv.Itoa(os.Getpid())
	pubHost := s.currentPublicHost()
	pubPort := strconv.Itoa(s.currentPublicPort())
	peerIP := clientPeerIP(r.RemoteAddr)

	attempt := func(b *activeBackend, canRetry bool) (retry bool) {
		var transportErr error
		rp := &httputil.ReverseProxy{
			Transport:     s.transport,
			FlushInterval: -1,
			Director: func(out *http.Request) {
				out.URL.Scheme = b.targetURL.Scheme
				out.URL.Host = b.targetURL.Host
				// Preserve caller Host header if present for URL generation / cookies;
				// X-WolfeDen-Public-Host/Port carry the bound address explicitly.
				out.Header.Del("X-WolfeDen-Proxy-Token")
				out.Header.Del("X-WolfeDen-Client-IP")
				out.Header.Del("X-WolfeDen-Public-Host")
				out.Header.Del("X-WolfeDen-Public-Port")
				out.Header.Set("X-WolfeDen-Proxy-Token", s.token)
				out.Header.Set("X-WolfeDen-Client-IP", peerIP)
				out.Header.Set("X-WolfeDen-Public-Host", pubHost)
				out.Header.Set("X-WolfeDen-Public-Port", pubPort)
			},
			ModifyResponse: func(resp *http.Response) error {
				if canRetry && resp.StatusCode == http.StatusServiceUnavailable {
					role := strings.ToLower(strings.TrimSpace(resp.Header.Get("X-WolfeDen-Role")))
					if role == "quiescing" || role == "shutting_down" || role == "standby" {
						return errCutoverRaceRetry
					}
				}
				if injectProxyPID {
					resp.Header.Set("X-WolfeDen-Proxy-Pid", proxyPIDStr)
				}
				return nil
			},
			ErrorHandler: func(rw http.ResponseWriter, req *http.Request, err error) {
				transportErr = err
				if canRetry && req.Context().Err() == nil {
					retry = true
					return
				}
				if injectProxyPID {
					rw.Header().Set("X-WolfeDen-Proxy-Pid", proxyPIDStr)
				}
				rw.Header().Set("Retry-After", "1")
				writeJSON(rw, http.StatusServiceUnavailable, map[string]interface{}{
					"ok":    false,
					"error": "backend_unavailable",
				})
			},
		}
		rp.ServeHTTP(w, r)
		_ = transportErr
		return retry
	}

	if !attempt(target, allowRetry) {
		return
	}

	// Wait for an in-progress cutover (or a brief beat) before retrying once.
	state, next, cutCh := s.snapshot()
	if state == ProxyStateSwitching && cutCh != nil {
		timer := time.NewTimer(s.cfg.HoldTimeout)
		select {
		case <-cutCh:
			timer.Stop()
		case <-timer.C:
		case <-r.Context().Done():
			timer.Stop()
			return
		}
		state, next, _ = s.snapshot()
	} else {
		timer := time.NewTimer(50 * time.Millisecond)
		select {
		case <-timer.C:
		case <-r.Context().Done():
			timer.Stop()
			return
		}
		state, next, _ = s.snapshot()
	}

	if next == nil || state == ProxyStateRecovering || state == ProxyStateStopping {
		if injectProxyPID {
			w.Header().Set("X-WolfeDen-Proxy-Pid", proxyPIDStr)
		}
		w.Header().Set("Retry-After", "1")
		writeJSON(w, http.StatusServiceUnavailable, map[string]interface{}{
			"ok":    false,
			"error": "backend_unavailable",
		})
		return
	}
	attempt(next, false)
}

func (s *ProxySupervisor) checkCtlAuth(w http.ResponseWriter, r *http.Request) bool {
	tok := ""
	auth := strings.TrimSpace(r.Header.Get("Authorization"))
	if strings.HasPrefix(strings.ToLower(auth), "bearer ") {
		tok = strings.TrimSpace(auth[7:])
	}
	if tok == "" {
		tok = strings.TrimSpace(r.Header.Get("X-WolfeDen-Proxy-Token"))
	}
	if tok == "" {
		writeJSON(w, http.StatusUnauthorized, map[string]interface{}{"ok": false, "error": "unauthorized"})
		return false
	}
	if subtle.ConstantTimeCompare([]byte(tok), []byte(s.token)) != 1 {
		writeJSON(w, http.StatusForbidden, map[string]interface{}{"ok": false, "error": "forbidden"})
		return false
	}
	return true
}

func (s *ProxySupervisor) serveCtl(w http.ResponseWriter, r *http.Request) {
	if !s.checkCtlAuth(w, r) {
		return
	}
	switch {
	case r.Method == http.MethodGet && r.URL.Path == "/_ctl/status":
		writeJSON(w, http.StatusOK, s.Status())
	case r.Method == http.MethodPost && r.URL.Path == "/_ctl/reload":
		s.handleCtlReload(w, r)
	case r.Method == http.MethodPost && r.URL.Path == "/_ctl/shutdown":
		s.handleCtlShutdown(w, r)
	case r.Method == http.MethodGet && r.URL.Path == "/_ctl/ngrok/status":
		writeJSON(w, http.StatusOK, s.ngrok.Status())
	case r.Method == http.MethodPost && r.URL.Path == "/_ctl/ngrok/sync":
		rawCfg, _ := s.cfg.LoadConfig()
		st := s.ngrok.SyncFromConfig(rawCfg)
		writeJSON(w, http.StatusOK, st)
	default:
		writeJSON(w, http.StatusNotFound, map[string]interface{}{"ok": false, "error": "not_found"})
	}
}

func (s *ProxySupervisor) handleCtlReload(w http.ResponseWriter, r *http.Request) {
	var req ReloadRequest
	if r.Body != nil {
		dec := json.NewDecoder(io.LimitReader(r.Body, 64*1024))
		if err := dec.Decode(&req); err != nil && !errors.Is(err, io.EOF) {
			writeJSON(w, http.StatusBadRequest, map[string]interface{}{"ok": false, "error": "invalid_json"})
			return
		}
	}
	if !s.reloadMu.TryLock() {
		writeJSON(w, http.StatusConflict, map[string]interface{}{"ok": false, "error": "reload_in_progress"})
		return
	}
	if req.Sync {
		defer s.reloadMu.Unlock()
		if err := s.performReloadLocked(req); err != nil {
			writeJSON(w, http.StatusInternalServerError, map[string]interface{}{
				"ok":     false,
				"error":  err.Error(),
				"status": s.Status(),
			})
			return
		}
		writeJSON(w, http.StatusOK, map[string]interface{}{
			"ok":     true,
			"status": s.Status(),
		})
		return
	}
	go func() {
		defer s.reloadMu.Unlock()
		if err := s.performReloadLocked(req); err != nil {
			s.logf("async reload failed: %v", err)
		}
	}()
	writeJSON(w, http.StatusAccepted, map[string]interface{}{"ok": true, "reloading": true})
}

func (s *ProxySupervisor) handleCtlShutdown(w http.ResponseWriter, _ *http.Request) {
	s.gracefulShutdown()
	writeJSON(w, http.StatusOK, map[string]interface{}{"ok": true})
	go func() {
		time.Sleep(50 * time.Millisecond)
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
		defer cancel()
		_ = s.ctlSrv.Shutdown(ctx)
		s.markDone()
	}()
}

func (s *ProxySupervisor) setLastCutoverError(msg string) {
	s.mu.Lock()
	s.lastCutoverErr = msg
	s.mu.Unlock()
}

func (s *ProxySupervisor) performReloadLocked(req ReloadRequest) error {
	if s.isShuttingDown() {
		return errors.New("proxy_shutting_down")
	}

	s.mu.RLock()
	old := s.active
	oldHost := s.publicHost
	pubPort := s.publicPort
	s.mu.RUnlock()

	rawCfg, _ := s.cfg.LoadConfig()
	desiredHost := effectiveBindHost(rawCfg, s.cfg.Host, s.cfg.ExplicitHost)

	drainTimeout := req.DrainTimeoutS
	if drainTimeout <= 0 {
		drainTimeout = s.cfg.QuiesceTimeout.Seconds()
	}

	s.logf("reload started (reason=%q source=%q old_pid=%d)", req.Reason, req.Source, backendPID(old))

	// Step 1-2: Spawn standby B and verify readiness while A serves 100% traffic.
	cand, err := s.spawnAndWaitStandby(desiredHost, pubPort)
	if err != nil {
		errMsg := fmt.Sprintf("standby failed: %v", err)
		s.logf("%s", errMsg)
		s.setLastCutoverError(errMsg)
		if old != nil {
			_ = s.callInternalPost(old, "/_internal/reload-failed", map[string]interface{}{"error": errMsg}, 3*time.Second, nil)
		}
		return err
	}

	// If there is no active backend (e.g., recovering), promote directly.
	if old == nil {
		if err := s.promoteBackend(cand); err != nil {
			s.killBackend(cand)
			s.setLastCutoverError(fmt.Sprintf("promote failed: %v", err))
			return err
		}
		listenerLost, swapErr := s.swapPublicHostIfNeeded(oldHost, desiredHost, pubPort)
		if swapErr != nil {
			s.setLastCutoverError(fmt.Sprintf("bind swap %s -> %s failed: %v", oldHost, desiredHost, swapErr))
		} else {
			s.setLastCutoverError("")
		}
		if listenerLost {
			s.mu.Lock()
			s.active = cand
			s.state = ProxyStateRecovering
			s.mu.Unlock()
			_ = s.persistState()
			go s.watchBackend(cand)
			go s.recoverPublicListener(desiredHost, oldHost, pubPort)
			return fmt.Errorf("public bind swap lost listener (%s -> %s): %w", oldHost, desiredHost, swapErr)
		}
		s.commitActiveBackend(cand, false)
		go s.watchBackend(cand)
		return swapErr
	}

	// Step 3: Enter SWITCHING with a fresh hold-gate channel.
	cutCh := make(chan struct{})
	s.mu.Lock()
	s.state = ProxyStateSwitching
	s.cutoverCh = cutCh
	s.mu.Unlock()

	releaseToOld := func() {
		s.mu.Lock()
		if s.state == ProxyStateSwitching {
			s.state = ProxyStateActive
		}
		if s.cutoverCh == cutCh {
			s.cutoverCh = nil
		}
		s.mu.Unlock()
		close(cutCh)
	}

	// Step 4: Quiesce A synchronously.
	loopsStopped, qErr := s.callQuiesce(old, drainTimeout, req.Force)
	if qErr != nil || !loopsStopped {
		errMsg := fmt.Sprintf("quiesce aborted (loops_stopped=%v): %v", loopsStopped, qErr)
		s.logf("%s", errMsg)
		s.setLastCutoverError(errMsg)
		s.killBackend(cand)
		_ = s.callInternalPost(old, "/_internal/unquiesce", map[string]interface{}{}, 5*time.Second, nil)
		releaseToOld()
		if qErr != nil {
			return qErr
		}
		return errors.New(errMsg)
	}

	// Step 5: Promote B.
	if pErr := s.promoteBackend(cand); pErr != nil {
		errMsg := fmt.Sprintf("promote failed: %v", pErr)
		s.logf("%s", errMsg)
		s.setLastCutoverError(errMsg)
		s.killBackend(cand)

		unqErr := s.callInternalPost(old, "/_internal/unquiesce", map[string]interface{}{}, 5*time.Second, nil)
		if unqErr != nil {
			// Double fault: terminate both and trigger crash-recovery cold boot.
			s.logf("double fault: unquiesce of old pid=%d failed: %v", old.pid, unqErr)
			old.stopWatching()
			s.killBackend(old)
			s.mu.Lock()
			s.active = nil
			s.state = ProxyStateRecovering
			if s.cutoverCh == cutCh {
				s.cutoverCh = nil
			}
			s.mu.Unlock()
			close(cutCh)
			go s.recoverFromCrash()
			return fmt.Errorf("%s; unquiesce failed: %w", errMsg, unqErr)
		}
		releaseToOld()
		return pErr
	}

	// Step 6: Optional LAN bind-host swap.
	listenerLost, swapErr := s.swapPublicHostIfNeeded(oldHost, desiredHost, pubPort)
	if swapErr != nil {
		errMsg := fmt.Sprintf("bind swap %s -> %s failed: %v", oldHost, desiredHost, swapErr)
		s.logf("%s", errMsg)
		s.setLastCutoverError(errMsg)
	} else {
		s.setLastCutoverError("")
	}

	// Step 7: Atomic cutover, persist state, release held requests to B.
	old.stopWatching()
	s.mu.Lock()
	s.active = cand
	if listenerLost {
		s.state = ProxyStateRecovering
	} else {
		s.state = ProxyStateActive
		s.cutoverCount++
		s.lastCutoverAt = time.Now().UTC().Format(time.RFC3339)
	}
	if s.cutoverCh == cutCh {
		s.cutoverCh = nil
	}
	cutoverNum := s.cutoverCount
	s.mu.Unlock()

	if err := s.persistState(); err != nil {
		s.logf("failed to persist proxy state after cutover: %v", err)
	}
	close(cutCh)

	go s.watchBackend(cand)

	// Step 8: Async retire old backend A.
	s.retireWG.Add(1)
	go func() {
		defer s.retireWG.Done()
		s.retireBackendSync(old)
	}()

	if listenerLost {
		go s.recoverPublicListener(desiredHost, oldHost, pubPort)
		return fmt.Errorf("public bind swap lost listener (%s -> %s): %w", oldHost, desiredHost, swapErr)
	}
	if swapErr != nil {
		return fmt.Errorf("public bind swap %s -> %s failed (kept %s): %w", oldHost, desiredHost, oldHost, swapErr)
	}

	s.logf("cutover #%d complete (old_pid=%d new_pid=%d new_port=%d)", cutoverNum, old.pid, cand.pid, cand.port)
	return nil
}

func (s *ProxySupervisor) commitActiveBackend(b *activeBackend, incrementCutover bool) {
	s.mu.Lock()
	s.active = b
	s.state = ProxyStateActive
	if incrementCutover {
		s.cutoverCount++
		s.lastCutoverAt = time.Now().UTC().Format(time.RFC3339)
	}
	s.mu.Unlock()
	if err := s.persistState(); err != nil {
		s.logf("failed to persist proxy state: %v", err)
	}
}

func (s *ProxySupervisor) swapPublicHostIfNeeded(oldHost, desiredHost string, port int) (listenerLost bool, err error) {
	if desiredHost == "" || desiredHost == oldHost {
		return false, nil
	}
	s.listenerMu.Lock()
	defer s.listenerMu.Unlock()

	oldLn := s.publicLn
	if oldLn != nil {
		// Close the existing listener first because 127.0.0.1:<port> and
		// 0.0.0.0:<port> conflict on the same port on Windows/Linux.
		_ = oldLn.Close()
		s.publicLn = nil
	}

	tryBind := func(host string, attempts int) (net.Listener, error) {
		addr := net.JoinHostPort(host, strconv.Itoa(port))
		var lastErr error
		for i := 0; i < attempts; i++ {
			ln, lerr := s.cfg.ListenFunc("tcp", addr)
			if lerr == nil {
				return ln, nil
			}
			lastErr = lerr
			if i+1 < attempts && !s.isShuttingDown() {
				time.Sleep(s.cfg.BindRetryDelay)
			}
		}
		return nil, lastErr
	}

	newLn, err := tryBind(desiredHost, 3)
	if err == nil {
		s.publicLn = newLn
		s.mu.Lock()
		s.publicHost = desiredHost
		s.mu.Unlock()
		s.servePublicListener(newLn)
		s.logf("swapped public listener from %s to %s", oldHost, desiredHost)
		return false, nil
	}

	rbLn, rbErr := tryBind(oldHost, 3)
	if rbErr == nil {
		s.publicLn = rbLn
		s.servePublicListener(rbLn)
		return false, err
	}
	return true, fmt.Errorf("desired %s: %v; rollback %s: %w", desiredHost, err, oldHost, rbErr)
}

func (s *ProxySupervisor) recoverPublicListener(desiredHost, oldHost string, port int) {
	delay := s.cfg.BindRetryDelay
	if delay <= 0 {
		delay = 150 * time.Millisecond
	}
	hosts := []string{desiredHost}
	if oldHost != "" && oldHost != desiredHost {
		hosts = append(hosts, oldHost)
	}
	for !s.isShuttingDown() {
		timer := time.NewTimer(delay)
		select {
		case <-timer.C:
		case <-s.doneCh:
			timer.Stop()
			return
		}
		s.listenerMu.Lock()
		if s.publicLn != nil {
			s.listenerMu.Unlock()
			return
		}
		var boundLn net.Listener
		var boundHost string
		for _, h := range hosts {
			if h == "" {
				continue
			}
			ln, err := s.cfg.ListenFunc("tcp", net.JoinHostPort(h, strconv.Itoa(port)))
			if err == nil {
				boundLn = ln
				boundHost = h
				break
			}
		}
		if boundLn != nil {
			s.publicLn = boundLn
			s.listenerMu.Unlock()
			s.mu.Lock()
			s.publicHost = boundHost
			if s.state == ProxyStateRecovering && s.active != nil && !s.shuttingDown {
				s.state = ProxyStateActive
			}
			s.lastCutoverErr = ""
			s.mu.Unlock()
			s.servePublicListener(boundLn)
			_ = s.persistState()
			s.logf("recovered public listener on %s:%d", boundHost, port)
			return
		}
		s.listenerMu.Unlock()
		delay *= 2
		if delay > 2*time.Second {
			delay = 2 * time.Second
		}
	}
}

func (s *ProxySupervisor) spawnAndWaitStandby(publicHost string, publicPort int) (*activeBackend, error) {
	readyDir := s.cfg.Paths.ClaudeHome
	_ = os.MkdirAll(readyDir, 0o755)
	rf, err := os.CreateTemp(readyDir, "wolfeden-ready-*.json")
	if err != nil {
		return nil, err
	}
	readyPath := rf.Name()
	_ = rf.Close()
	// Remove placeholder so we wait for the backend's atomic write.
	_ = os.Remove(readyPath)
	defer os.Remove(readyPath)

	stdoutPath := filepath.Join(s.cfg.Paths.ClaudeHome, "wolfeden-server.log")
	stderrPath := filepath.Join(s.cfg.Paths.ClaudeHome, "wolfeden-server.err.log")
	rotateLogIfOversized(stdoutPath, maxServerLogBytes)
	rotateLogIfOversized(stderrPath, maxServerLogBytes)

	env := []string{
		"WOLFEDEN_PROXY_MANAGED=1",
		"WOLFEDEN_PROXY_CTL_URL=" + s.ctlURL,
		"WOLFEDEN_PROXY_TOKEN=" + s.token,
		"WOLFEDEN_PUBLIC_HOST=" + publicHost,
		"WOLFEDEN_PUBLIC_PORT=" + strconv.Itoa(publicPort),
	}

	req := SpawnBackendRequest{
		Host:       "127.0.0.1",
		Port:       0,
		ReadyFile:  readyPath,
		PublicHost: publicHost,
		PublicPort: publicPort,
		Env:        env,
		StdoutPath: stdoutPath,
		StderrPath: stderrPath,
		DefaultCwd: s.cfg.DefaultCwd,
		ExtraRuns:  append([]string(nil), s.cfg.ExtraRunsDirs...),
	}

	handle, err := s.cfg.SpawnBackend(req)
	if err != nil {
		return nil, err
	}

	deadline := time.Now().Add(s.cfg.ReadyTimeout)
	var meta readyFilePayload
	haveMeta := false

	for time.Now().Before(deadline) {
		select {
		case exitErr, ok := <-handle.ExitCh():
			_ = handle.Kill()
			if !ok || exitErr == nil {
				return nil, errors.New("standby exited before ready")
			}
			return nil, fmt.Errorf("standby exited before ready: %w", exitErr)
		default:
		}

		if !haveMeta {
			if data, rerr := os.ReadFile(readyPath); rerr == nil && len(data) > 0 {
				var parsed readyFilePayload
				if json.Unmarshal(data, &parsed) == nil && parsed.Port > 0 {
					if parsed.Host == "" {
						parsed.Host = "127.0.0.1"
					}
					meta = parsed
					haveMeta = true
				}
			}
		}

		if haveMeta {
			ok, rMeta := s.probeReady(meta.Host, meta.Port)
			if ok {
				pid := rMeta.PID
				if pid <= 0 {
					pid = meta.PID
				}
				if pid <= 0 {
					pid = handle.PID()
				}
				bootSHA := rMeta.BootSHA
				if bootSHA == "" {
					bootSHA = meta.BootSHA
				}
				startedAt := rMeta.StartedAt
				if startedAt == "" {
					startedAt = meta.StartedAt
				}
				u, _ := url.Parse(fmt.Sprintf("http://%s", net.JoinHostPort(meta.Host, strconv.Itoa(meta.Port))))
				return &activeBackend{
					handle:    handle,
					pid:       pid,
					port:      meta.Port,
					host:      meta.Host,
					bootSHA:   bootSHA,
					startedAt: startedAt,
					targetURL: u,
					stopWatch: make(chan struct{}),
				}, nil
			}
		}

		time.Sleep(s.cfg.ReadyPollEvery)
	}

	_ = handle.Kill()
	return nil, fmt.Errorf("standby readiness timed out after %s", s.cfg.ReadyTimeout)
}

func (s *ProxySupervisor) probeReady(host string, port int) (bool, readyFilePayload) {
	var out struct {
		OK        bool   `json:"ok"`
		Ready     bool   `json:"ready"`
		Role      string `json:"role"`
		PID       int    `json:"pid"`
		Port      int    `json:"port"`
		BootSHA   string `json:"boot_sha"`
		StartedAt string `json:"started_at"`
	}
	u := fmt.Sprintf("http://%s/_internal/ready", net.JoinHostPort(host, strconv.Itoa(port)))
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, u, nil)
	if err != nil {
		return false, readyFilePayload{}
	}
	req.Header.Set("Authorization", "Bearer "+s.token)
	resp, err := s.ctlClient.Do(req)
	if err != nil {
		return false, readyFilePayload{}
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return false, readyFilePayload{}
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return false, readyFilePayload{}
	}
	if !out.Ready || out.Role != "standby" {
		return false, readyFilePayload{}
	}
	return true, readyFilePayload{
		PID:       out.PID,
		Port:      out.Port,
		Host:      host,
		Role:      out.Role,
		BootSHA:   out.BootSHA,
		StartedAt: out.StartedAt,
	}
}

func (s *ProxySupervisor) callInternalPost(b *activeBackend, endpoint string, payload interface{}, timeout time.Duration, dst interface{}) error {
	var body io.Reader
	if payload != nil {
		raw, err := json.Marshal(payload)
		if err != nil {
			return err
		}
		body = bytes.NewReader(raw)
	}
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.baseURL()+endpoint, body)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+s.token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := s.ctlClient.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(io.LimitReader(resp.Body, 256*1024))
	if err != nil {
		return err
	}
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("%s returned HTTP %d: %s", endpoint, resp.StatusCode, strings.TrimSpace(string(data)))
	}
	if dst != nil && len(data) > 0 {
		_ = json.Unmarshal(data, dst)
	}
	return nil
}

func (s *ProxySupervisor) callQuiesce(b *activeBackend, drainTimeoutS float64, force bool) (bool, error) {
	var resp struct {
		OK                bool `json:"ok"`
		Quiesced          bool `json:"quiesced"`
		LoopsStopped      bool `json:"loops_stopped"`
		InflightRemaining int  `json:"inflight_remaining"`
	}
	timeout := time.Duration(drainTimeoutS*1000)*time.Millisecond + 6*time.Second
	if timeout < 8*time.Second {
		timeout = 8 * time.Second
	}
	err := s.callInternalPost(b, "/_internal/quiesce", map[string]interface{}{
		"drain_timeout_s": drainTimeoutS,
		"force":           force,
	}, timeout, &resp)
	if err != nil {
		return false, err
	}
	return resp.LoopsStopped, nil
}

func (s *ProxySupervisor) promoteBackend(b *activeBackend) error {
	var resp struct {
		OK      bool   `json:"ok"`
		Role    string `json:"role"`
		PID     int    `json:"pid"`
		BootSHA string `json:"boot_sha"`
	}
	err := s.callInternalPost(b, "/_internal/promote", map[string]interface{}{}, s.cfg.PromoteTimeout, &resp)
	if err != nil {
		return err
	}
	if resp.PID > 0 {
		b.pid = resp.PID
	}
	if resp.BootSHA != "" {
		b.bootSHA = resp.BootSHA
	}
	return nil
}

func (s *ProxySupervisor) retireBackendSync(b *activeBackend) {
	if b == nil {
		return
	}
	_ = s.callInternalPost(b, "/_internal/shutdown", map[string]interface{}{}, 2*time.Second, nil)
	if b.handle == nil {
		return
	}
	if err := b.handle.Wait(s.cfg.RetireTimeout); err != nil {
		_ = b.handle.Kill()
		_ = b.handle.Wait(1 * time.Second)
	}
}

func (s *ProxySupervisor) killBackend(b *activeBackend) {
	if b == nil || b.handle == nil {
		return
	}
	_ = b.handle.Kill()
	_ = b.handle.Wait(2 * time.Second)
}

func (s *ProxySupervisor) watchBackend(b *activeBackend) {
	if b == nil || b.handle == nil {
		return
	}
	select {
	case <-b.stopWatch:
		return
	case err := <-b.handle.ExitCh():
		if b.retired.Load() || s.isShuttingDown() || !s.isActive(b) {
			return
		}
		s.logf("active backend pid=%d exited unexpectedly: %v", b.pid, err)
		s.recoverFromCrash()
	}
}

func (s *ProxySupervisor) recoverFromCrash() {
	s.reloadMu.Lock()
	defer s.reloadMu.Unlock()

	if s.isShuttingDown() {
		return
	}
	// If another goroutine already restored a live backend, nothing to do.
	s.mu.Lock()
	if s.active != nil && s.state == ProxyStateActive && !s.active.retired.Load() {
		// Check whether active already exited isn't easy here without non-blocking read:
		select {
		case <-s.active.handle.ExitCh():
			// Dead; proceed to recover.
		default:
			s.mu.Unlock()
			return
		}
	}
	s.active = nil
	s.state = ProxyStateRecovering
	s.mu.Unlock()

	attempt := 0
	for !s.isShuttingDown() {
		now := time.Now()
		s.mu.Lock()
		var recent []time.Time
		for _, ts := range s.crashTimes {
			if now.Sub(ts) <= s.cfg.CrashWindow {
				recent = append(recent, ts)
			}
		}
		recent = append(recent, now)
		s.crashTimes = recent
		fastCount := len(recent)
		s.mu.Unlock()

		if fastCount > s.cfg.CrashMaxFast {
			msg := fmt.Sprintf("crash recovery halted after %d crashes in %s", s.cfg.CrashMaxFast, s.cfg.CrashWindow)
			s.logf("%s", msg)
			s.setLastCutoverError(msg)
			return
		}

		idx := attempt
		if idx >= len(s.cfg.CrashBackoff) {
			idx = len(s.cfg.CrashBackoff) - 1
		}
		delay := s.cfg.CrashBackoff[idx]
		attempt++
		if attempt > 1 {
			timer := time.NewTimer(delay)
			select {
			case <-timer.C:
			case <-s.doneCh:
				timer.Stop()
				return
			}
		}

		cand, err := s.spawnAndWaitStandby(s.currentPublicHost(), s.currentPublicPort())
		if err != nil {
			s.logf("crash recovery attempt %d standby failed: %v", attempt, err)
			s.setLastCutoverError(err.Error())
			continue
		}
		if err := s.promoteBackend(cand); err != nil {
			s.killBackend(cand)
			s.logf("crash recovery attempt %d promote failed: %v", attempt, err)
			s.setLastCutoverError(err.Error())
			continue
		}
		s.commitActiveBackend(cand, false)
		s.setLastCutoverError("")
		s.logf("crash recovery succeeded (new_pid=%d new_port=%d)", cand.pid, cand.port)
		go s.watchBackend(cand)
		return
	}
}

func (s *ProxySupervisor) persistState() error {
	s.mu.RLock()
	st := ProxyState{
		ProxyPID:      os.Getpid(),
		CtlURL:        s.ctlURL,
		Token:         s.token,
		PublicHost:    s.publicHost,
		PublicPort:    s.publicPort,
		StartedAt:     s.startedAt,
		CutoverCount:  s.cutoverCount,
		LastCutoverAt: s.lastCutoverAt,
	}
	if s.active != nil {
		st.BackendPID = s.active.pid
		st.BackendPort = s.active.port
		st.BootSHA = s.active.bootSHA
	}
	s.mu.RUnlock()

	raw, err := json.MarshalIndent(st, "", "  ")
	if err != nil {
		return err
	}
	raw = append(raw, '\n')
	dir := filepath.Dir(s.cfg.StatePath)
	_ = os.MkdirAll(dir, 0o755)
	tmpPath := fmt.Sprintf("%s.tmp.%d", s.cfg.StatePath, os.Getpid())
	if err := os.WriteFile(tmpPath, raw, 0o600); err != nil {
		return err
	}
	_ = os.Chmod(tmpPath, 0o600)
	if err := os.Rename(tmpPath, s.cfg.StatePath); err != nil {
		_ = os.Remove(tmpPath)
		return err
	}
	return nil
}

func (s *ProxySupervisor) logf(format string, args ...interface{}) {
	msg := fmt.Sprintf(format, args...)
	if s.token != "" {
		msg = strings.ReplaceAll(msg, s.token, "[redacted]")
	}
	line := fmt.Sprintf("%s [proxy] %s\n", time.Now().UTC().Format(time.RFC3339), msg)
	s.logMu.Lock()
	defer s.logMu.Unlock()
	_ = os.MkdirAll(filepath.Dir(s.cfg.LogPath), 0o755)
	rotateLogIfOversized(s.cfg.LogPath, maxServerLogBytes)
	f, err := openAppendLog(s.cfg.LogPath)
	if err != nil {
		return
	}
	_, _ = f.WriteString(line)
	_ = f.Close()
}

func backendPID(b *activeBackend) int {
	if b == nil {
		return 0
	}
	return b.pid
}

type execBackendHandle struct {
	cmd    *exec.Cmd
	pid    int
	exitCh chan error
}

func (h *execBackendHandle) PID() int              { return h.pid }
func (h *execBackendHandle) ExitCh() <-chan error  { return h.exitCh }
func (h *execBackendHandle) Kill() error {
	if h.cmd == nil || h.cmd.Process == nil {
		return nil
	}
	return h.cmd.Process.Kill()
}
func (h *execBackendHandle) Wait(timeout time.Duration) error {
	select {
	case err := <-h.exitCh:
		return err
	case <-time.After(timeout):
		return errors.New("wait timeout")
	}
}

func (s *ProxySupervisor) defaultSpawnBackend(req SpawnBackendRequest) (BackendHandle, error) {
	// Bundle-aware resolution (wp-kzl.2): honours the resolved ServerScriptPath
	// when present, else the classic checkout layout. Unresolvable roots fail
	// closed with an actionable message.
	serverPy := wolfedenServerScript(s.cfg.Paths)
	if serverPy == "" {
		return nil, fmt.Errorf("wolfepack repo root not found; pass --repo <path> or set %s", config.EnvBundleRoot)
	}
	if _, err := os.Stat(serverPy); err != nil {
		return nil, fmt.Errorf("WolfeDen server.py not found at %s", serverPy)
	}
	pyBin, pyPrefix := findPython()
	if pyBin == "" {
		return nil, fmt.Errorf("python 3 not found on PATH")
	}
	args := append([]string{}, pyPrefix...)
	args = append(args,
		serverPy,
		"--standby",
		"--host", req.Host,
		"--port", strconv.Itoa(req.Port),
		"--ready-file", req.ReadyFile,
	)
	if req.DefaultCwd != "" {
		args = append(args, "--default-cwd", req.DefaultCwd)
	}
	for _, d := range req.ExtraRuns {
		if d != "" {
			args = append(args, "--extra-runs-dir", d)
		}
	}

	cmd := exec.Command(pyBin, args...)
	cmd.Dir = filepath.Dir(serverPy)
	cmd.Env = mergeEnv(os.Environ(), req.Env)

	stdoutLog, _ := openAppendLog(req.StdoutPath)
	stderrLog, _ := openAppendLog(req.StderrPath)
	if stdoutLog != nil {
		cmd.Stdout = stdoutLog
	}
	if stderrLog != nil {
		cmd.Stderr = stderrLog
	}
	detachCmd(cmd)
	s.childJob.PrepareCmd(cmd)

	if err := cmd.Start(); err != nil {
		if stdoutLog != nil {
			_ = stdoutLog.Close()
		}
		if stderrLog != nil {
			_ = stderrLog.Close()
		}
		return nil, err
	}
	if aerr := s.childJob.Assign(cmd); aerr != nil {
		s.logf("backend child job assign warning (pid=%d): %v", cmd.Process.Pid, aerr)
	}
	if stdoutLog != nil {
		_ = stdoutLog.Close()
	}
	if stderrLog != nil {
		_ = stderrLog.Close()
	}

	exitCh := make(chan error, 1)
	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}
	go func() {
		err := cmd.Wait()
		exitCh <- err
		close(exitCh)
	}()

	return &execBackendHandle{
		cmd:    cmd,
		pid:    pid,
		exitCh: exitCh,
	}, nil
}

func mergeEnv(base, overrides []string) []string {
	keys := make(map[string]bool, len(overrides))
	for _, kv := range overrides {
		if k, _, ok := strings.Cut(kv, "="); ok {
			keys[strings.ToUpper(k)] = true
		}
	}
	out := make([]string, 0, len(base)+len(overrides))
	for _, kv := range base {
		k, _, ok := strings.Cut(kv, "=")
		if ok && keys[strings.ToUpper(k)] {
			continue
		}
		out = append(out, kv)
	}
	out = append(out, overrides...)
	return out
}
