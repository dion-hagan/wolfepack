package den

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	ngrokLogMaxBytes       = 10 * 1024 * 1024 // 10 MB
	ngrokRecentLinesMax    = 30
	ngrokMaxFastFailures   = 5
	ngrokHealthyResetAfter = 60 * time.Second
	defaultNgrokPollURL    = "http://127.0.0.1:4040/api/tunnels"
	defaultNgrokPollLimit  = 12 * time.Second
	defaultNgrokPollEvery  = 500 * time.Millisecond
	defaultNgrokWatchEvery = 1 * time.Second
)

var (
	defaultNgrokBackoff = []time.Duration{
		2 * time.Second,
		5 * time.Second,
		15 * time.Second,
		30 * time.Second,
	}
	allowedNgrokOAuthProviders = map[string]bool{
		"":          true,
		"google":    true,
		"github":    true,
		"microsoft": true,
		"gitlab":    true,
	}
	ngrokDomainRe              = regexp.MustCompile(`^[A-Za-z0-9.-]*$`)
	ngrokPermanentErrorMarkers = []string{
		"ERR_NGROK_105",
		"ERR_NGROK_108",
		"ERR_NGROK_107",
		"invalid authtoken",
		"authentication failed",
	}
)

// NgrokStatus mirrors WolfeDen's /api/config ngrok status payload.
type NgrokStatus struct {
	State     string  `json:"state"`
	URL       *string `json:"url"`
	Detail    string  `json:"detail"`
	Disabled  bool    `json:"disabled,omitempty"`
	Installed bool    `json:"installed"`
}

// NgrokOptions configures a proxy-owned ngrok tunnel supervisor.
type NgrokOptions struct {
	ClaudeHome     string
	PublicPort     int
	FindBinary     func() string
	BuildCommand   func(bin string, args []string) *exec.Cmd
	PrepareCommand func(cmd *exec.Cmd)
	AssignChild    func(cmd *exec.Cmd) error
	Backoff        []time.Duration
	MaxFailures    int
	HealthyReset   time.Duration
	PollURL        string
	PollTimeout    time.Duration
	PollInterval   time.Duration
	WatchInterval  time.Duration
	Logf           func(format string, args ...interface{})
}

type ngrokRunKey struct {
	enabled     bool
	port        int
	domain      string
	oauthProv   string
	oauthEmail  string
	allowUnauth bool
}

type ngrokProc struct {
	cmd       *exec.Cmd
	exited    chan error
	drainDone chan struct{}
	exitErr   error
	exitCode  int
	done      bool
	mu        sync.Mutex
}

func (p *ngrokProc) isExited() bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.done
}

func (p *ngrokProc) getExitCode() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.exitCode
}

// NgrokSupervisor owns the ngrok child process lifecycle so static domains
// stay connected across Python backend cutovers.
type NgrokSupervisor struct {
	opts       NgrokOptions
	logPath    string
	pidPath    string
	mu         sync.Mutex
	status     NgrokStatus
	proc       *ngrokProc
	activeKey  ngrokRunKey
	hasKey     bool
	generation int
	stopCh     chan struct{}
	recent     []string
}

// NewNgrokSupervisor constructs an idle NgrokSupervisor.
func NewNgrokSupervisor(opts NgrokOptions) *NgrokSupervisor {
	claudeHome := strings.TrimSpace(opts.ClaudeHome)
	if claudeHome == "" {
		claudeHome = filepath.Dir(ngrokPIDPath())
	}
	opts.ClaudeHome = claudeHome
	if opts.FindBinary == nil {
		opts.FindBinary = findNgrokBinary
	}
	if opts.BuildCommand == nil {
		prep := opts.PrepareCommand
		opts.BuildCommand = func(bin string, args []string) *exec.Cmd {
			cmd := exec.Command(bin, args...)
			detachCmd(cmd)
			if prep != nil {
				prep(cmd)
			}
			return cmd
		}
	}
	if len(opts.Backoff) == 0 {
		opts.Backoff = append([]time.Duration(nil), defaultNgrokBackoff...)
	}
	if opts.MaxFailures <= 0 {
		opts.MaxFailures = ngrokMaxFastFailures
	}
	if opts.HealthyReset <= 0 {
		opts.HealthyReset = ngrokHealthyResetAfter
	}
	if opts.PollURL == "" {
		opts.PollURL = defaultNgrokPollURL
	}
	if opts.PollTimeout <= 0 {
		opts.PollTimeout = defaultNgrokPollLimit
	}
	if opts.PollInterval <= 0 {
		opts.PollInterval = defaultNgrokPollEvery
	}
	if opts.WatchInterval <= 0 {
		opts.WatchInterval = defaultNgrokWatchEvery
	}
	st := NgrokStatus{State: "stopped", Detail: "Off"}
	if isNgrokDisabledByEnv() {
		st = NgrokStatus{
			State:    "disabled",
			Detail:   "Disabled in test/isolated environment",
			Disabled: true,
		}
	}
	return &NgrokSupervisor{
		opts:    opts,
		logPath: filepath.Join(claudeHome, "wolfeden-ngrok.log"),
		pidPath: filepath.Join(claudeHome, "wolfeden-ngrok.pid"),
		status:  st,
	}
}

func isNgrokDisabledByEnv() bool {
	v := strings.ToLower(strings.TrimSpace(os.Getenv("WOLFEDEN_DISABLE_NGROK")))
	return v == "1" || v == "true" || v == "yes" || v == "on"
}

func findNgrokBinary() string {
	if p, err := exec.LookPath("ngrok"); err == nil && p != "" {
		return p
	}
	if runtime.GOOS == "windows" {
		local := os.Getenv("LOCALAPPDATA")
		pf := os.Getenv("ProgramFiles")
		cands := []string{}
		if local != "" {
			cands = append(cands,
				filepath.Join(local, "Microsoft", "WinGet", "Links", "ngrok.exe"),
				filepath.Join(local, "ngrok", "ngrok.exe"),
			)
		}
		if pf != "" {
			cands = append(cands, filepath.Join(pf, "ngrok", "ngrok.exe"))
		}
		for _, c := range cands {
			if info, err := os.Stat(c); err == nil && !info.IsDir() {
				return c
			}
		}
	}
	return ""
}

func cleanNgrokDomain(raw string) (string, error) {
	val := strings.TrimSpace(raw)
	low := strings.ToLower(val)
	if strings.HasPrefix(low, "https://") {
		val = val[len("https://"):]
	} else if strings.HasPrefix(low, "http://") {
		val = val[len("http://"):]
	}
	if idx := strings.IndexByte(val, '/'); idx >= 0 {
		val = val[:idx]
	}
	val = strings.ToLower(strings.TrimSpace(val))
	if val == "" {
		return "", nil
	}
	if len(val) > 253 || !ngrokDomainRe.MatchString(val) {
		return "", fmt.Errorf("invalid ngrok domain")
	}
	return val, nil
}

func isPermanentNgrokError(detail string) bool {
	low := strings.ToLower(detail)
	for _, marker := range ngrokPermanentErrorMarkers {
		if strings.Contains(low, strings.ToLower(marker)) {
			return true
		}
	}
	return false
}

func extractNgrokError(exitCode int, recent []string) string {
	for i := len(recent) - 1; i >= 0; i-- {
		ln := recent[i]
		if strings.Contains(ln, "ERROR:") ||
			strings.Contains(ln, "lvl=eror") ||
			strings.Contains(ln, "lvl=crit") ||
			strings.Contains(ln, "ERR_NGROK") {
			if len(ln) > 180 {
				return ln[:180]
			}
			return ln
		}
	}
	for i := len(recent) - 1; i >= 0; i-- {
		ln := strings.TrimSpace(recent[i])
		if ln != "" {
			if len(ln) > 180 {
				return ln[:180]
			}
			return ln
		}
	}
	return fmt.Sprintf("ngrok exited with code %d", exitCode)
}

func stringPtr(s string) *string {
	if s == "" {
		return nil
	}
	v := s
	return &v
}

func boolFromMap(m map[string]interface{}, key string) bool {
	if m == nil {
		return false
	}
	v, ok := m[key]
	if !ok || v == nil {
		return false
	}
	switch b := v.(type) {
	case bool:
		return b
	case string:
		low := strings.ToLower(strings.TrimSpace(b))
		return low == "1" || low == "true" || low == "yes" || low == "on"
	default:
		return false
	}
}

func parseNgrokRunKey(cfg map[string]interface{}, port int) ngrokRunKey {
	enabled := boolFromMap(cfg, "ngrok_enabled")
	domain := ""
	if raw, ok := cfg["ngrok_domain"].(string); ok {
		if cleaned, err := cleanNgrokDomain(raw); err == nil {
			domain = cleaned
		}
	}
	oauthProv := "google"
	if raw, exists := cfg["ngrok_oauth_provider"]; exists && raw != nil {
		if s, ok := raw.(string); ok {
			oauthProv = strings.ToLower(strings.TrimSpace(s))
		} else {
			oauthProv = strings.ToLower(strings.TrimSpace(fmt.Sprint(raw)))
		}
	}
	if !allowedNgrokOAuthProviders[oauthProv] {
		oauthProv = "google"
	}
	oauthEmail := ""
	if raw, ok := cfg["ngrok_oauth_email"].(string); ok {
		oauthEmail = strings.TrimSpace(raw)
	}
	allowUnauth := boolFromMap(cfg, "ngrok_allow_unauthenticated")
	return ngrokRunKey{
		enabled:     enabled,
		port:        port,
		domain:      domain,
		oauthProv:   oauthProv,
		oauthEmail:  oauthEmail,
		allowUnauth: allowUnauth,
	}
}

// UpdatePort updates the target local port used for subsequent ngrok launches.
func (n *NgrokSupervisor) UpdatePort(port int) {
	n.mu.Lock()
	n.opts.PublicPort = port
	n.mu.Unlock()
}

// Status returns a snapshot of the proxy-managed ngrok state.
func (n *NgrokSupervisor) Status() NgrokStatus {
	if isNgrokDisabledByEnv() {
		return NgrokStatus{
			State:     "disabled",
			URL:       nil,
			Detail:    "Disabled in test/isolated environment",
			Disabled:  true,
			Installed: false,
		}
	}
	installed := n.opts.FindBinary() != ""
	n.mu.Lock()
	st := n.status
	proc := n.proc
	n.mu.Unlock()
	if proc != nil && proc.isExited() && (st.State == "starting" || st.State == "running") {
		st = NgrokStatus{
			State:  "error",
			URL:    nil,
			Detail: fmt.Sprintf("ngrok exited (code %d)", proc.getExitCode()),
		}
	}
	st.Installed = installed
	return st
}

// SyncFromConfig reconciles the running ngrok process with wolfeden.json.
// Starts/restarts only when configuration changed or the process is stopped;
// stops cleanly when disabled or blocked by OAuth guardrails.
func (n *NgrokSupervisor) SyncFromConfig(cfg map[string]interface{}) NgrokStatus {
	if isNgrokDisabledByEnv() {
		n.Stop()
		return n.Status()
	}

	n.mu.Lock()
	port := n.opts.PublicPort
	key := parseNgrokRunKey(cfg, port)
	if !key.enabled {
		n.mu.Unlock()
		n.Stop()
		return n.Status()
	}
	var expectedURL *string
	if key.domain != "" {
		expectedURL = stringPtr("https://" + key.domain)
	}
	if !key.allowUnauth && (key.oauthProv == "" || key.oauthEmail == "") {
		n.stopLocked()
		n.activeKey = key
		n.hasKey = true
		n.status = NgrokStatus{
			State:  "blocked",
			URL:    expectedURL,
			Detail: "Set an OAuth provider + allowed email (recommended) before opening a public tunnel",
		}
		st := n.status
		n.mu.Unlock()
		st.Installed = n.opts.FindBinary() != ""
		return st
	}
	// If already running with the exact same effective config, leave the tunnel untouched.
	if n.hasKey && n.activeKey == key && n.proc != nil && !n.proc.isExited() &&
		(n.status.State == "starting" || n.status.State == "running") {
		st := n.status
		n.mu.Unlock()
		st.Installed = n.opts.FindBinary() != ""
		return st
	}
	n.stopLocked()
	n.activeKey = key
	n.hasKey = true
	n.mu.Unlock()

	bin := n.opts.FindBinary()
	if bin == "" {
		n.mu.Lock()
		n.status = NgrokStatus{
			State:  "error",
			URL:    nil,
			Detail: "ngrok not installed (run: winget install Ngrok.Ngrok)",
		}
		st := n.status
		n.mu.Unlock()
		st.Installed = false
		return st
	}

	args := buildNgrokArgs(key)
	n.mu.Lock()
	n.generation++
	gen := n.generation
	stopCh := make(chan struct{})
	n.stopCh = stopCh
	n.recent = nil
	n.mu.Unlock()

	proc, err := n.spawnProcess(bin, args)
	if err != nil {
		n.mu.Lock()
		if n.generation == gen {
			n.status = NgrokStatus{
				State:  "error",
				URL:    nil,
				Detail: fmt.Sprintf("Failed to launch ngrok: %v", err),
			}
		}
		st := n.status
		n.mu.Unlock()
		st.Installed = true
		return st
	}

	n.mu.Lock()
	if n.generation != gen {
		n.mu.Unlock()
		n.terminateProc(proc)
		return n.Status()
	}
	n.proc = proc
	n.status = NgrokStatus{
		State:  "starting",
		URL:    expectedURL,
		Detail: "Starting ngrok tunnel...",
	}
	st := n.status
	n.mu.Unlock()

	go n.watchLoop(proc, bin, args, key.port, expectedURL, gen, stopCh)
	st.Installed = true
	return st
}

func buildNgrokArgs(key ngrokRunKey) []string {
	args := []string{"http", fmt.Sprintf("127.0.0.1:%d", key.port), "--log=stdout"}
	if key.domain != "" {
		args = append(args, "--url=https://"+key.domain)
	}
	if key.oauthProv != "" && key.oauthEmail != "" {
		args = append(args, "--oauth="+key.oauthProv, "--oauth-allow-email="+key.oauthEmail)
	}
	return args
}

// Stop terminates any managed ngrok process and clears its PID file.
func (n *NgrokSupervisor) Stop() NgrokStatus {
	disabled := isNgrokDisabledByEnv()
	n.mu.Lock()
	proc := n.stopLocked()
	if disabled {
		n.status = NgrokStatus{
			State:    "disabled",
			URL:      nil,
			Detail:   "Disabled in test/isolated environment",
			Disabled: true,
		}
	} else {
		n.status = NgrokStatus{
			State:  "stopped",
			URL:    nil,
			Detail: "Off",
		}
	}
	st := n.status
	n.mu.Unlock()

	if proc != nil {
		n.terminateProc(proc)
	}
	if !disabled {
		_ = os.Remove(n.pidPath)
	}
	st.Installed = !disabled && n.opts.FindBinary() != ""
	return st
}

func (n *NgrokSupervisor) stopLocked() *ngrokProc {
	n.generation++
	if n.stopCh != nil {
		close(n.stopCh)
		n.stopCh = nil
	}
	proc := n.proc
	n.proc = nil
	n.hasKey = false
	return proc
}

func (n *NgrokSupervisor) terminateProc(p *ngrokProc) {
	if p == nil || p.cmd == nil || p.cmd.Process == nil {
		return
	}
	if p.isExited() {
		return
	}
	_ = p.cmd.Process.Kill()
	select {
	case <-p.exited:
	case <-time.After(3 * time.Second):
	}
}

func (n *NgrokSupervisor) spawnProcess(bin string, args []string) (*ngrokProc, error) {
	if isNgrokDisabledByEnv() {
		return nil, fmt.Errorf("ngrok spawning is disabled in test/isolated environment")
	}
	r, w, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	cmd := n.opts.BuildCommand(bin, args)
	cmd.Stdin = nil
	cmd.Stdout = w
	cmd.Stderr = w

	if err := cmd.Start(); err != nil {
		_ = r.Close()
		_ = w.Close()
		return nil, err
	}
	if n.opts.AssignChild != nil {
		if aerr := n.opts.AssignChild(cmd); aerr != nil && n.opts.Logf != nil {
			n.opts.Logf("ngrok child job assign warning: %v", aerr)
		}
	}
	_ = w.Close()

	np := &ngrokProc{
		cmd:       cmd,
		exited:    make(chan error, 1),
		drainDone: make(chan struct{}),
	}

	if cmd.Process != nil {
		_ = os.MkdirAll(filepath.Dir(n.pidPath), 0o755)
		_ = os.WriteFile(n.pidPath, []byte(strconv.Itoa(cmd.Process.Pid)), 0o644)
	}

	go n.drainOutput(r, np)
	go func() {
		waitErr := cmd.Wait()
		code := 0
		if cmd.ProcessState != nil {
			code = cmd.ProcessState.ExitCode()
		} else if waitErr != nil {
			code = -1
		}
		np.mu.Lock()
		np.exitErr = waitErr
		np.exitCode = code
		np.done = true
		np.mu.Unlock()
		np.exited <- waitErr
		close(np.exited)
	}()

	return np, nil
}

func (n *NgrokSupervisor) drainOutput(r *os.File, np *ngrokProc) {
	defer close(np.drainDone)
	defer r.Close()

	_ = os.MkdirAll(filepath.Dir(n.logPath), 0o755)
	rotateLogIfOversized(n.logPath, ngrokLogMaxBytes)
	fh, _ := openAppendLog(n.logPath)
	if fh != nil {
		defer fh.Close()
	}

	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 4096), 256*1024)
	for sc.Scan() {
		line := strings.TrimRight(sc.Text(), "\r\n")
		if fh != nil {
			_, _ = fh.WriteString(line + "\n")
		}
		n.mu.Lock()
		n.recent = append(n.recent, line)
		if len(n.recent) > ngrokRecentLinesMax {
			n.recent = append([]string(nil), n.recent[len(n.recent)-ngrokRecentLinesMax:]...)
		}
		n.mu.Unlock()
	}
}

func (n *NgrokSupervisor) recentSnapshot() []string {
	n.mu.Lock()
	defer n.mu.Unlock()
	out := make([]string, len(n.recent))
	copy(out, n.recent)
	return out
}

func (n *NgrokSupervisor) pollTunnel(p *ngrokProc, port int, expectedURL *string, gen int, stopCh <-chan struct{}) bool {
	deadline := time.Now().Add(n.opts.PollTimeout)
	client := &http.Client{Timeout: 1200 * time.Millisecond}
	portStr := strconv.Itoa(port)

	for time.Now().Before(deadline) {
		select {
		case <-stopCh:
			return false
		default:
		}
		n.mu.Lock()
		stale := n.generation != gen || n.proc != p
		n.mu.Unlock()
		if stale {
			return false
		}
		if p.isExited() {
			<-waitChanWithTimeout(p.drainDone, 200*time.Millisecond)
			msg := extractNgrokError(p.getExitCode(), n.recentSnapshot())
			n.mu.Lock()
			if n.generation == gen && n.proc == p {
				n.status = NgrokStatus{State: "error", URL: nil, Detail: msg}
			}
			n.mu.Unlock()
			return false
		}

		resp, err := client.Get(n.opts.PollURL)
		if err == nil {
			var body struct {
				Tunnels []struct {
					PublicURL string `json:"public_url"`
					Config    struct {
						Addr string `json:"addr"`
					} `json:"config"`
				} `json:"tunnels"`
			}
			decErr := json.NewDecoder(resp.Body).Decode(&body)
			_ = resp.Body.Close()
			if decErr == nil {
				for _, t := range body.Tunnels {
					if strings.HasPrefix(t.PublicURL, "https://") &&
						(t.Config.Addr == "" || strings.Contains(t.Config.Addr, portStr)) {
						n.mu.Lock()
						if n.generation == gen && n.proc == p {
							n.status = NgrokStatus{
								State:  "running",
								URL:    stringPtr(t.PublicURL),
								Detail: "Tunnel active",
							}
						}
						n.mu.Unlock()
						return true
					}
				}
			}
		}

		select {
		case <-stopCh:
			return false
		case <-time.After(n.opts.PollInterval):
		}
	}

	n.mu.Lock()
	if n.generation == gen && n.proc == p && n.status.State == "starting" {
		if expectedURL != nil {
			n.status = NgrokStatus{
				State:  "running",
				URL:    expectedURL,
				Detail: "Tunnel active",
			}
		} else {
			n.status = NgrokStatus{
				State:  "starting",
				URL:    nil,
				Detail: "Starting tunnel (check ngrok auth if unreachable)",
			}
		}
	}
	n.mu.Unlock()
	return true
}

func (n *NgrokSupervisor) watchLoop(p *ngrokProc, bin string, args []string, port int, expectedURL *string, gen int, stopCh <-chan struct{}) {
	consecutiveFailures := 0
	startedAt := time.Now()
	n.pollTunnel(p, port, expectedURL, gen, stopCh)

	ticker := time.NewTicker(n.opts.WatchInterval)
	defer ticker.Stop()

	for {
		select {
		case <-stopCh:
			return
		case <-p.exited:
			// Process exited; handle below.
		case <-ticker.C:
			n.mu.Lock()
			stale := n.generation != gen || n.proc != p
			n.mu.Unlock()
			if stale {
				return
			}
			if !p.isExited() {
				if time.Since(startedAt) >= n.opts.HealthyReset {
					consecutiveFailures = 0
				}
				continue
			}
		}

		n.mu.Lock()
		stale := n.generation != gen || n.proc != p
		n.mu.Unlock()
		if stale {
			return
		}

		<-waitChanWithTimeout(p.drainDone, 200*time.Millisecond)
		msg := extractNgrokError(p.getExitCode(), n.recentSnapshot())
		_ = os.Remove(n.pidPath)

		if isPermanentNgrokError(msg) {
			n.mu.Lock()
			if n.generation == gen && n.proc == p {
				n.status = NgrokStatus{State: "error", URL: nil, Detail: msg}
			}
			n.mu.Unlock()
			return
		}

		consecutiveFailures++
		if consecutiveFailures > n.opts.MaxFailures {
			n.mu.Lock()
			if n.generation == gen && n.proc == p {
				n.status = NgrokStatus{
					State:  "error",
					URL:    nil,
					Detail: fmt.Sprintf("%s (stopped after %d retries)", msg, n.opts.MaxFailures),
				}
			}
			n.mu.Unlock()
			return
		}

		idx := consecutiveFailures - 1
		if idx >= len(n.opts.Backoff) {
			idx = len(n.opts.Backoff) - 1
		}
		delay := n.opts.Backoff[idx]
		shortMsg := msg
		if len(shortMsg) > 120 {
			shortMsg = shortMsg[:120]
		}
		n.mu.Lock()
		if n.generation == gen && n.proc == p {
			n.status = NgrokStatus{
				State:  "starting",
				URL:    expectedURL,
				Detail: fmt.Sprintf("ngrok exited (%s); restarting in %s...", shortMsg, delay),
			}
		}
		n.mu.Unlock()

		select {
		case <-stopCh:
			return
		case <-time.After(delay):
		}

		n.mu.Lock()
		if n.generation != gen || n.proc != p {
			n.mu.Unlock()
			return
		}
		n.recent = nil
		n.mu.Unlock()

		if isNgrokDisabledByEnv() {
			return
		}

		newProc, err := n.spawnProcess(bin, args)
		if err != nil {
			n.mu.Lock()
			if n.generation == gen && n.proc == p {
				n.status = NgrokStatus{
					State:  "error",
					URL:    nil,
					Detail: fmt.Sprintf("Failed to launch ngrok: %v", err),
				}
			}
			n.mu.Unlock()
			return
		}

		n.mu.Lock()
		if n.generation != gen || n.proc != p {
			n.mu.Unlock()
			n.terminateProc(newProc)
			return
		}
		p = newProc
		n.proc = newProc
		n.status = NgrokStatus{
			State:  "starting",
			URL:    expectedURL,
			Detail: "Restarting ngrok tunnel...",
		}
		n.mu.Unlock()

		startedAt = time.Now()
		n.pollTunnel(p, port, expectedURL, gen, stopCh)
	}
}

func waitChanWithTimeout(ch <-chan struct{}, d time.Duration) <-chan struct{} {
	out := make(chan struct{})
	go func() {
		defer close(out)
		select {
		case <-ch:
		case <-time.After(d):
		}
	}()
	return out
}
