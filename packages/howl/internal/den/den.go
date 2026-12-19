package den

import (
	"encoding/json"
	"fmt"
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

// ngrokPIDPath is where WolfeDen records the PID of its ngrok tunnel process
// (~/.claude/wolfeden-ngrok.pid, honouring CLAUDE_HOME like config.ResolvePaths).
func ngrokPIDPath() string {
	home := strings.TrimSpace(os.Getenv("CLAUDE_HOME"))
	if home == "" {
		h, err := os.UserHomeDir()
		if err != nil || h == "" {
			h = "."
		}
		home = filepath.Join(h, ".claude")
	}
	return filepath.Join(home, "wolfeden-ngrok.pid")
}

// Status describes live WolfeDen health & config.
type Status struct {
	Running      bool   `json:"running"`
	URL          string `json:"url"`
	Port         int    `json:"port"`
	Sessions     int    `json:"sessions,omitempty"`
	NgrokEnabled bool   `json:"ngrok_enabled"`
	NgrokDomain  string `json:"ngrok_domain,omitempty"`
	DefaultCwd   string `json:"default_cwd,omitempty"`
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
			return st
		}
	}
	st.Running = HealthCheck(host, port)
	return st
}

// Start ensures WolfeDen is running, spawning server.py detached if necessary.
func Start(paths config.Paths, listenHost string, port int, defaultCwd string, extraRunsDirs []string) (Status, error) {
	if port <= 0 {
		port = config.DefaultPort
	}
	if listenHost == "" {
		listenHost = "127.0.0.1"
	}
	if HealthCheck(listenHost, port) {
		return GetStatus(paths, listenHost, port), nil
	}
	if paths.RepoRoot == "" {
		return Status{}, fmt.Errorf("wolfepack repo root not found; pass --repo <path>")
	}
	serverPy := filepath.Join(paths.RepoRoot, "packages", "wolfeden", "server.py")
	if _, err := os.Stat(serverPy); err != nil {
		return Status{}, fmt.Errorf("WolfeDen server.py not found at %s", serverPy)
	}

	pyBin, pyPrefix := findPython()
	if pyBin == "" {
		return Status{}, fmt.Errorf("python 3 not found on PATH")
	}
	args := append([]string{}, pyPrefix...)
	args = append(args, serverPy, "--host", listenHost, "--port", fmt.Sprintf("%d", port))
	if defaultCwd != "" {
		args = append(args, "--default-cwd", defaultCwd)
	}
	for _, d := range extraRunsDirs {
		if d != "" {
			args = append(args, "--extra-runs-dir", d)
		}
	}

	_ = os.MkdirAll(paths.ClaudeHome, 0o755)
	stdoutPath := filepath.Join(paths.ClaudeHome, "wolfeden-server.log")
	stderrPath := filepath.Join(paths.ClaudeHome, "wolfeden-server.err.log")
	rotateLogIfOversized(stdoutPath, maxServerLogBytes)
	rotateLogIfOversized(stderrPath, maxServerLogBytes)
	stdoutLog, _ := os.OpenFile(stdoutPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	stderrLog, _ := os.OpenFile(stderrPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)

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
		return Status{}, err
	}
	_ = cmd.Process.Release()

	deadline := time.Now().Add(12 * time.Second)
	for time.Now().Before(deadline) {
		if HealthCheck(listenHost, port) {
			return GetStatus(paths, listenHost, port), nil
		}
		time.Sleep(200 * time.Millisecond)
	}
	return Status{}, fmt.Errorf("WolfeDen did not respond on port %d within 12s (see %s)", port, filepath.Join(paths.ClaudeHome, "wolfeden-server.err.log"))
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
