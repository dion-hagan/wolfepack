package den

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// maxServerLogBytes is the size at which `howl den start` rotates a server log.
const maxServerLogBytes = 10 * 1024 * 1024 // 10 MB

// rotateLogIfOversized moves an oversized log to path+".1" so a fresh server
// run starts from an empty log. Best-effort: rotation problems never block start.
func rotateLogIfOversized(path string, maxBytes int64) {
	info, err := os.Stat(path)
	if err != nil || info.Size() <= maxBytes {
		return
	}
	_ = os.Remove(path + ".1")
	_ = os.Rename(path, path+".1")
}

// claudeHomeDir resolves CLAUDE_HOME (defaulting to ~/.claude).
func claudeHomeDir() string {
	home := strings.TrimSpace(os.Getenv("CLAUDE_HOME"))
	if home == "" {
		h, err := os.UserHomeDir()
		if err != nil || h == "" {
			h = "."
		}
		home = filepath.Join(h, ".claude")
	}
	return home
}

// ngrokPIDPath is where WolfeDen records the PID of its ngrok tunnel process
// (~/.claude/wolfeden-ngrok.pid, honouring CLAUDE_HOME like config.ResolvePaths).
func ngrokPIDPath() string {
	return filepath.Join(claudeHomeDir(), "wolfeden-ngrok.pid")
}

// Status describes live WolfeDen health & config.
type Status struct {
	Running       bool   `json:"running"`
	URL           string `json:"url"`
	Port          int    `json:"port"`
	Sessions      int    `json:"sessions,omitempty"`
	NgrokEnabled  bool   `json:"ngrok_enabled"`
	NgrokDomain   string `json:"ngrok_domain,omitempty"`
	DefaultCwd    string `json:"default_cwd,omitempty"`
	ProxyMode     bool   `json:"proxy_mode,omitempty"`
	ProxyPID      int    `json:"proxy_pid,omitempty"`
	BackendPID    int    `json:"backend_pid,omitempty"`
	BackendPort   int    `json:"backend_port,omitempty"`
	BootSHA       string `json:"boot_sha,omitempty"`
	CutoverCount  int    `json:"cutover_count,omitempty"`
	LastCutoverAt string `json:"last_cutover_at,omitempty"`

	// Packaged-bundle metadata (wp-kzl.2): how WolfeDen resources resolved.
	RepoRoot         string `json:"repo_root,omitempty"`
	WolfedenDir      string `json:"wolfeden_dir,omitempty"`
	ServerScriptPath string `json:"server_script_path,omitempty"`
	IsPackagedBundle bool   `json:"is_packaged_bundle"`
}

// wolfedenServerScript returns the WolfeDen server.py path for paths: the
// resolved bundle/checkout script when metadata is present, else the classic
// checkout layout under RepoRoot (wp-kzl.2). Empty when neither is known.
func wolfedenServerScript(paths config.Paths) string {
	if s := strings.TrimSpace(paths.ServerScriptPath); s != "" {
		return s
	}
	if r := strings.TrimSpace(paths.RepoRoot); r != "" {
		return filepath.Join(r, "packages", "wolfeden", "server.py")
	}
	return ""
}

// StartOptions configures `howl den start`.
type StartOptions struct {
	ListenHost    string
	Port          int
	DefaultCwd    string
	ExtraRunsDirs []string
	NoProxy       bool
	ExplicitHost  bool
}

// HealthCheck probes http://127.0.0.1:<port>/api/health (falling back to /api/config on 404) within 2s.
func HealthCheck(host string, port int) bool {
	if host == "" || host == "0.0.0.0" {
		host = "127.0.0.1"
	}
	client := &http.Client{Timeout: 2000 * time.Millisecond}
	resp, err := client.Get(fmt.Sprintf("http://%s:%d/api/health", host, port))
	if err != nil {
		return false
	}
	_ = resp.Body.Close()
	if resp.StatusCode >= 200 && resp.StatusCode < 400 {
		return true
	}
	if resp.StatusCode == http.StatusNotFound {
		fb, fbErr := client.Get(fmt.Sprintf("http://%s:%d/api/config", host, port))
		if fbErr != nil {
			return false
		}
		_ = fb.Body.Close()
		return fb.StatusCode >= 200 && fb.StatusCode < 400
	}
	return false
}

// GetStatus inspects live WolfeDen reachability, session count, and wolfeden.json tunnel settings.
func GetStatus(paths config.Paths, host string, port int) Status {
	if host == "" || host == "0.0.0.0" {
		host = "127.0.0.1"
	}
	if port <= 0 {
		port = config.DefaultPort
	}
	st := Status{
		URL:  fmt.Sprintf("http://%s:%d/", host, port),
		Port: port,
	}
	// Packaged-bundle metadata (wp-kzl.2) is reported even when offline, so
	// `howl den status` can say whether WolfeDen resolves from a checkout or a
	// packaged desktop bundle. Paths alone are reported — never secrets.
	st.RepoRoot = paths.RepoRoot
	st.WolfedenDir = paths.WolfedenDir
	st.ServerScriptPath = paths.ServerScriptPath
	st.IsPackagedBundle = paths.IsPackagedBundle
	raw, _ := config.LoadWolfedenRaw(paths.WolfedenCfg)
	if v, ok := raw["ngrok_enabled"].(bool); ok {
		st.NgrokEnabled = v
	}
	if v, ok := raw["ngrok_domain"].(string); ok {
		st.NgrokDomain = v
	}
	if v, ok := raw["default_cwd"].(string); ok {
		st.DefaultCwd = v
	}

	client := &http.Client{Timeout: 1500 * time.Millisecond}
	resp, err := client.Get(fmt.Sprintf("http://%s:%d/api/sessions", host, port))
	if err == nil {
		defer resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 400 {
			st.Running = true
			var body struct {
				Sessions []interface{} `json:"sessions"`
			}
			if json.NewDecoder(resp.Body).Decode(&body) == nil {
				st.Sessions = len(body.Sessions)
			}
		}
	}
	if !st.Running {
		st.Running = HealthCheck(host, port)
	}

	if ps, perr := LoadProxyState(paths.ClaudeHome); perr == nil && (ps.PublicPort == port || ps.PublicPort == 0) {
		st.ProxyMode = true
		st.ProxyPID = ps.ProxyPID
		st.BackendPID = ps.BackendPID
		st.BackendPort = ps.BackendPort
		st.BootSHA = ps.BootSHA
		st.CutoverCount = ps.CutoverCount
		st.LastCutoverAt = ps.LastCutoverAt

		req, rerr := http.NewRequest(http.MethodGet, strings.TrimRight(ps.CtlURL, "/")+"/_ctl/status", nil)
		if rerr == nil {
			req.Header.Set("Authorization", "Bearer "+ps.Token)
			if cResp, cerr := client.Do(req); cerr == nil {
				defer cResp.Body.Close()
				if cResp.StatusCode == http.StatusOK {
					var live ProxyStatus
					if json.NewDecoder(cResp.Body).Decode(&live) == nil {
						st.ProxyPID = live.ProxyPID
						st.BackendPID = live.BackendPID
						st.BackendPort = live.BackendPort
						st.BootSHA = live.BootSHA
						st.CutoverCount = live.CutoverCount
						st.LastCutoverAt = live.LastCutoverAt
					}
				}
			}
		}
	}
	return st
}

// Start ensures WolfeDen is running via the howl proxy supervisor by default.
func Start(paths config.Paths, listenHost string, port int, defaultCwd string, extraRunsDirs []string) (Status, error) {
	return StartWithOptions(paths, StartOptions{
		ListenHost:    listenHost,
		Port:          port,
		DefaultCwd:    defaultCwd,
		ExtraRunsDirs: extraRunsDirs,
		NoProxy:       false,
	})
}

// isLoopbackHost reports whether host is empty, localhost, or a loopback IP.
func isLoopbackHost(host string) bool {
	h := strings.TrimSpace(strings.ToLower(host))
	if h == "" || h == "localhost" {
		return true
	}
	h = strings.TrimPrefix(strings.TrimSuffix(h, "]"), "[")
	if i := strings.IndexByte(h, '%'); i >= 0 {
		h = h[:i]
	}
	ip := net.ParseIP(h)
	return ip != nil && ip.IsLoopback()
}

func buildDirectServerArgs(serverPy string, pyPrefix []string, listenHost string, port int, opts StartOptions) []string {
	args := append([]string{}, pyPrefix...)
	args = append(args, serverPy, "--port", fmt.Sprintf("%d", port))
	if opts.ExplicitHost || !isLoopbackHost(listenHost) {
		args = append(args, "--host", listenHost)
		if opts.ExplicitHost {
			args = append(args, "--explicit-host")
		}
	}
	if opts.DefaultCwd != "" {
		args = append(args, "--default-cwd", opts.DefaultCwd)
	}
	for _, d := range opts.ExtraRunsDirs {
		if d != "" {
			args = append(args, "--extra-runs-dir", d)
		}
	}
	return args
}

func buildProxyDaemonArgs(paths config.Paths, opts StartOptions, listenHost string, port int) []string {
	args := []string{
		"den", "serve",
		"--port", fmt.Sprintf("%d", port),
	}
	if opts.ExplicitHost || !isLoopbackHost(listenHost) {
		args = append(args, "--host", listenHost)
	}
	if opts.ExplicitHost {
		args = append(args, "--explicit-host")
	}
	if paths.RepoRoot != "" {
		args = append(args, "--repo", paths.RepoRoot)
	}
	if opts.DefaultCwd != "" {
		args = append(args, "--default-cwd", opts.DefaultCwd)
	}
	for _, d := range opts.ExtraRunsDirs {
		if d != "" {
			args = append(args, "--extra-runs-dir", d)
		}
	}
	return args
}

// StartWithOptions ensures WolfeDen is running, launching either the detached
// `howl den serve` proxy supervisor (default) or legacy direct `python server.py`
// when opts.NoProxy is true.
func StartWithOptions(paths config.Paths, opts StartOptions) (Status, error) {
	port := opts.Port
	if port <= 0 {
		port = config.DefaultPort
	}
	listenHost := opts.ListenHost
	if listenHost == "" {
		listenHost = "127.0.0.1"
	}
	if HealthCheck(listenHost, port) {
		return GetStatus(paths, listenHost, port), nil
	}
	// Resolve server.py from the packaged-bundle metadata when present, else
	// the classic checkout layout (wp-kzl.2). An unresolvable root fails
	// closed with an actionable message.
	serverPy := wolfedenServerScript(paths)
	if serverPy == "" {
		return Status{}, fmt.Errorf("wolfepack repo root not found; pass --repo <path> or set %s", config.EnvBundleRoot)
	}
	if _, err := os.Stat(serverPy); err != nil {
		return Status{}, fmt.Errorf("WolfeDen server.py not found at %s", serverPy)
	}

	_ = os.MkdirAll(paths.ClaudeHome, 0o755)
	if !opts.NoProxy {
		return startProxyDaemon(paths, opts, listenHost, port)
	}

	pyBin, pyPrefix := findPython()
	if pyBin == "" {
		return Status{}, fmt.Errorf("python 3 not found on PATH")
	}
	args := buildDirectServerArgs(serverPy, pyPrefix, listenHost, port, opts)

	stdoutPath := filepath.Join(paths.ClaudeHome, "wolfeden-server.log")
	stderrPath := filepath.Join(paths.ClaudeHome, "wolfeden-server.err.log")
	rotateLogIfOversized(stdoutPath, maxServerLogBytes)
	rotateLogIfOversized(stderrPath, maxServerLogBytes)
	stdoutLog, _ := openAppendLog(stdoutPath)
	stderrLog, _ := openAppendLog(stderrPath)

	cmd := exec.Command(pyBin, args...)
	cmd.Dir = filepath.Dir(serverPy)
	if stdoutLog != nil {
		cmd.Stdout = stdoutLog
	}
	if stderrLog != nil {
		cmd.Stderr = stderrLog
	}
	detachCmd(cmd)
	if err := cmd.Start(); err != nil {
		if stdoutLog != nil {
			_ = stdoutLog.Close()
		}
		if stderrLog != nil {
			_ = stderrLog.Close()
		}
		return Status{}, err
	}
	if stdoutLog != nil {
		_ = stdoutLog.Close()
	}
	if stderrLog != nil {
		_ = stderrLog.Close()
	}
	_ = cmd.Process.Release()

	deadline := time.Now().Add(12 * time.Second)
	for time.Now().Before(deadline) {
		if HealthCheck(listenHost, port) {
			return GetStatus(paths, listenHost, port), nil
		}
		time.Sleep(200 * time.Millisecond)
	}
	return Status{}, fmt.Errorf("WolfeDen did not respond on port %d within 12s (see %s)", port, stderrPath)
}

func startProxyDaemon(paths config.Paths, opts StartOptions, listenHost string, port int) (Status, error) {
	selfBin, err := os.Executable()
	if err != nil {
		return Status{}, fmt.Errorf("resolve howl executable: %w", err)
	}
	args := buildProxyDaemonArgs(paths, opts, listenHost, port)

	proxyLogPath := filepath.Join(paths.ClaudeHome, "wolfeden-proxy.log")
	rotateLogIfOversized(proxyLogPath, maxServerLogBytes)
	proxyLog, _ := openAppendLog(proxyLogPath)

	cmd := exec.Command(selfBin, args...)
	// The serve supervisor runs from the resolved root; when only bundle
	// metadata is set (no RepoRoot), fall back to the script's directory.
	cmdDir := paths.RepoRoot
	if cmdDir == "" {
		if sp := wolfedenServerScript(paths); sp != "" {
			cmdDir = filepath.Dir(sp)
		}
	}
	cmd.Dir = cmdDir
	if proxyLog != nil {
		cmd.Stdout = proxyLog
		cmd.Stderr = proxyLog
	}
	detachCmd(cmd)
	if err := cmd.Start(); err != nil {
		if proxyLog != nil {
			_ = proxyLog.Close()
		}
		return Status{}, err
	}
	if proxyLog != nil {
		_ = proxyLog.Close()
	}
	_ = cmd.Process.Release()

	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if HealthCheck(listenHost, port) {
			return GetStatus(paths, listenHost, port), nil
		}
		time.Sleep(200 * time.Millisecond)
	}
	return Status{}, fmt.Errorf("WolfeDen proxy did not respond on port %d within 15s (see %s)", port, proxyLogPath)
}

// Restart triggers a zero-downtime standby-then-promote cutover through the
// running howl proxy supervisor on port.
func Restart(paths config.Paths, port int, reason string) error {
	if port <= 0 {
		port = config.DefaultPort
	}
	ps, err := LoadProxyState(paths.ClaudeHome)
	if err != nil {
		return fmt.Errorf("proxy state unavailable (is WolfeDen running under howl proxy?): %w", err)
	}
	if ps.PublicPort > 0 && ps.PublicPort != port {
		return fmt.Errorf("proxy state is for port %d, not %d", ps.PublicPort, port)
	}
	body, _ := json.Marshal(ReloadRequest{
		Reason: reason,
		Source: "cli",
		Sync:   true,
	})
	client := &http.Client{Timeout: 45 * time.Second}
	req, err := http.NewRequest(http.MethodPost, strings.TrimRight(ps.CtlURL, "/")+"/_ctl/reload", bytes.NewReader(body))
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "Bearer "+ps.Token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := client.Do(req)
	if err != nil {
		return fmt.Errorf("proxy reload request failed: %w", err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(io.LimitReader(resp.Body, 64*1024))
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return fmt.Errorf("proxy reload failed (HTTP %d): %s", resp.StatusCode, strings.TrimSpace(string(raw)))
	}
	var payload struct {
		OK     bool         `json:"ok"`
		Error  string       `json:"error"`
		Status *ProxyStatus `json:"status"`
	}
	if json.Unmarshal(raw, &payload) == nil {
		if payload.Error != "" {
			return fmt.Errorf("proxy reload error: %s", payload.Error)
		}
		if payload.Status != nil && payload.Status.LastCutoverError != "" {
			return fmt.Errorf("proxy reload completed with error: %s", payload.Status.LastCutoverError)
		}
	}
	return nil
}

// tryGracefulProxyShutdown requests a graceful shutdown from a running proxy
// supervisor matching port and waits up to 5s for the proxy PID to exit.
func tryGracefulProxyShutdown(port int) bool {
	claudeHome := claudeHomeDir()
	statePath := ProxyStatePath(claudeHome)
	ps, err := LoadProxyState(claudeHome)
	if err != nil {
		return false
	}
	if port > 0 && ps.PublicPort > 0 && ps.PublicPort != port {
		return false
	}
	client := &http.Client{Timeout: 5 * time.Second}
	req, err := http.NewRequest(http.MethodPost, strings.TrimRight(ps.CtlURL, "/")+"/_ctl/shutdown", nil)
	if err != nil {
		return false
	}
	req.Header.Set("Authorization", "Bearer "+ps.Token)
	resp, err := client.Do(req)
	if err == nil {
		_ = resp.Body.Close()
		if resp.StatusCode < 200 || resp.StatusCode >= 300 {
			return false
		}
	} else {
		return false
	}
	if ps.ProxyPID > 0 {
		deadline := time.Now().Add(5 * time.Second)
		for time.Now().Before(deadline) {
			if !pidAlive(ps.ProxyPID) {
				break
			}
			time.Sleep(100 * time.Millisecond)
		}
	}
	_ = os.Remove(statePath)
	return true
}

// Open ensures WolfeDen is running and opens it in Edge/Chrome app mode or the OS browser.
func Open(paths config.Paths, listenHost string, port int, defaultCwd string) (Status, error) {
	st, err := Start(paths, listenHost, port, defaultCwd, nil)
	if err != nil {
		return st, err
	}
	return st, openAppBrowser(st.URL, port)
}

func findPython() (string, []string) {
	cands := []string{"python3", "python", "py"}
	if runtime.GOOS == "windows" {
		cands = []string{"python", "python3", "py"}
	}
	for _, name := range cands {
		if p := config.LookPathSimple(name); p != "" {
			if name == "py" {
				return p, []string{"-3"}
			}
			return p, nil
		}
	}
	return "", nil
}
