package runner

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

const (
	// LANM4ModelAlias is the explicit --model alias for the $0 M4 Pro LAN node.
	LANM4ModelAlias = "lan-m4"
	// LANM4DefaultResolvedModel is the normalized model route recorded in meta.
	LANM4DefaultResolvedModel = "lan-m4/qwen4-35b-a3b"
	// LANM4MaxSlotsCap hard-caps concurrent Pups per lan_compute node to avoid swap thrash.
	LANM4MaxSlotsCap = 2
	// LANM4ProbeTimeout bounds the liveness check so a sleeping Mac never stalls Pups.
	LANM4ProbeTimeout = 2 * time.Second
	// LANM4CircuitFailureThreshold opens the breaker after consecutive probe/dispatch failures.
	LANM4CircuitFailureThreshold = 2
	// LANM4CircuitCooldown keeps the breaker open before allowing a retry probe.
	LANM4CircuitCooldown = 60 * time.Second

	SpilloverReasonLANSlotsFull       = "lan_slots_full"
	SpilloverReasonLANCircuitOpen     = "lan_circuit_open"
	SpilloverReasonLANUnreachable     = "lan_unreachable"
	SpilloverReasonNoEnabledLANNode   = "no_enabled_lan_node"
	SpilloverReasonLANWorkloadBlocked = "workload_blocked"
)

var (
	lanEnvVarRe         = regexp.MustCompile(`^[A-Z][A-Z0-9_]{0,127}$`)
	lanBlockedKeywordRe = regexp.MustCompile(`(?i)\b(?:p0|security|oauth|auth|billing|payment|stripe|secrets?|credentials?|cve|rbac|tier[-_ ]?3|migration)\b`)
	lanBearerRe         = regexp.MustCompile(`(?i)(Bearer\s+)[^\s,;"']+`)
	lanNumericLabelRe   = regexp.MustCompile(`^(?:0[xX][0-9a-fA-F]+|[0-9]+)$`)

	lanBlockedMetadataHosts = map[string]bool{
		"169.254.169.254":          true,
		"169.254.170.2":            true,
		"metadata.google.internal": true,
		"metadata.goog":            true,
		"metadata":                 true,
		"fd00:ec2::254":            true,
	}

	lanAllowedCIDRs = mustParseCIDRs(
		"10.0.0.0/8",
		"172.16.0.0/12",
		"192.168.0.0/16",
		"100.64.0.0/10", // Tailscale CGNAT (RFC 6598)
	)
	lanLinkLocalCIDRs = mustParseCIDRs(
		"169.254.0.0/16",
		"fe80::/10",
	)
	lanULACIDR = mustParseCIDR("fc00::/7")

	lanCircuitMu    sync.Mutex
	lanCircuitState = map[string]*lanCircuitEntry{}
)

type lanCircuitEntry struct {
	failures  int
	openUntil time.Time
}

func mustParseCIDR(s string) *net.IPNet {
	_, n, err := net.ParseCIDR(s)
	if err != nil {
		panic(err)
	}
	return n
}

func mustParseCIDRs(list ...string) []*net.IPNet {
	out := make([]*net.IPNet, 0, len(list))
	for _, s := range list {
		out = append(out, mustParseCIDR(s))
	}
	return out
}

// IsLANM4Model reports whether model targets the $0 Apple M4 Pro LAN compute node.
func IsLANM4Model(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	return m == LANM4ModelAlias || strings.HasPrefix(m, LANM4ModelAlias+"/")
}

// RemoteNodeEntry matches a node record in ~/.wolfepack/remote-nodes.json.
type RemoteNodeEntry struct {
	NodeID           string `json:"node_id"`
	Label            string `json:"label"`
	NodeClass        string `json:"node_class"`
	BaseURL          string `json:"base_url"`
	Engine           string `json:"engine"`
	MaxSlots         int    `json:"max_slots"`
	ContextCeiling   int    `json:"context_ceiling"`
	CredentialEnvRef string `json:"credential_env_ref"`
	AuthTokenEnv     string `json:"auth_token_env"`
	Enabled          bool   `json:"enabled"`
	SpendLocked      bool   `json:"spend_locked"`
}

// LANSpilloverTarget holds the validated runtime connection details for an
// eligible $0 lan_compute node. BearerToken must NEVER be logged or persisted.
type LANSpilloverTarget struct {
	NodeID           string
	Label            string
	NodeClass        string
	BaseURL          string
	Engine           string
	MaxSlots         int
	ContextCeiling   int
	AuthTokenEnv     string
	BearerToken      string
	TokenFingerprint string
}

// LANSpilloverRequest configures one LAN compute spillover selection check.
type LANSpilloverRequest struct {
	RegistryPath       string
	RunsDir            string
	RunID              string
	Role               string
	Label              string
	ActiveSlots        *int // optional override for tests
	SkipHealthProbe    bool
	ProbeTimeout       time.Duration
	ProbeFn            func(baseURL, bearerToken string, timeout time.Duration) (bool, string)
	GetEnv             func(key string) string
	Now                func() time.Time
	FailureThreshold   int
	Cooldown           time.Duration
}

// LANSpilloverResult describes the outcome of SelectLANComputeSpillover.
type LANSpilloverResult struct {
	Selected bool
	Target   *LANSpilloverTarget
	Reason   string
	Detail   string
	Fallback string
}

// ResolveRemoteNodesPath returns WOLFEPACK_REMOTE_NODES_PATH if set, else
// ~/.wolfepack/remote-nodes.json.
func ResolveRemoteNodesPath() string {
	if env := strings.TrimSpace(os.Getenv("WOLFEPACK_REMOTE_NODES_PATH")); env != "" {
		return env
	}
	home, err := os.UserHomeDir()
	if err != nil || strings.TrimSpace(home) == "" {
		return filepath.Join(".wolfepack", "remote-nodes.json")
	}
	return filepath.Join(home, ".wolfepack", "remote-nodes.json")
}

// RedactSecretToken removes any occurrence of token and Bearer credentials from text.
func RedactSecretToken(text, token string) string {
	out := text
	if trimmed := strings.TrimSpace(token); trimmed != "" {
		out = strings.ReplaceAll(out, trimmed, "[REDACTED-SECRET]")
	}
	return lanBearerRe.ReplaceAllString(out, "${1}[REDACTED-SECRET]")
}

// IsLANComputeWorkloadBlocked blocks P0, security, auth/oauth, billing/payment/stripe,
// secret/credential, CVE, RBAC, migration, and tier-3 tasks from lan_compute.
func IsLANComputeWorkloadBlocked(role, label string) (bool, string) {
	if m := lanBlockedKeywordRe.FindString(label); m != "" {
		return true, "label:" + strings.ToLower(m)
	}
	if m := lanBlockedKeywordRe.FindString(role); m != "" {
		return true, "role:" + strings.ToLower(m)
	}
	return false, ""
}

func looksLikeObfuscatedIPv4(host string) bool {
	if strings.Contains(host, ":") {
		return false
	}
	parts := strings.Split(host, ".")
	if len(parts) == 0 || len(parts) > 4 {
		return false
	}
	for _, p := range parts {
		if p == "" || !lanNumericLabelRe.MatchString(p) {
			return false
		}
	}
	if len(parts) < 4 {
		return true
	}
	for _, p := range parts {
		if strings.HasPrefix(strings.ToLower(p), "0x") {
			return true
		}
		if len(p) > 1 && strings.HasPrefix(p, "0") {
			return true
		}
	}
	return false
}

func isBlockedLANIP(ip net.IP) bool {
	if ip == nil {
		return true
	}
	if v4 := ip.To4(); v4 != nil {
		ip = v4
	}
	if ip.IsUnspecified() || ip.IsMulticast() || ip.IsLinkLocalUnicast() || ip.IsLinkLocalMulticast() {
		return true
	}
	for _, n := range lanLinkLocalCIDRs {
		if n.Contains(ip) {
			return true
		}
	}
	if ip.To4() == nil && lanULACIDR.Contains(ip) {
		return true
	}
	return false
}

// ValidateLANComputeURL strictly allows HTTP(S) only to loopback, RFC1918,
// Tailscale CGNAT (100.64.0.0/10), *.ts.net, or *.local hosts. Rejects all
// public IPs, public hostnames, cloud metadata endpoints, userinfo, and
// obfuscated numeric IPv4 forms.
func ValidateLANComputeURL(rawURL string) (string, error) {
	trimmed := strings.TrimSpace(rawURL)
	if trimmed == "" {
		return "", errors.New("base_url must be an absolute http(s) URL")
	}
	for _, r := range trimmed {
		if r < 0x20 || r == 0x7f {
			return "", errors.New("base_url must not contain control characters")
		}
	}
	parsed, err := url.Parse(trimmed)
	if err != nil {
		return "", fmt.Errorf("invalid base_url: %w", err)
	}
	if parsed.Scheme != "http" && parsed.Scheme != "https" {
		return "", fmt.Errorf("base_url scheme must be http or https (got %q)", parsed.Scheme)
	}
	if parsed.User != nil {
		return "", errors.New("base_url must not carry userinfo")
	}
	if parsed.RawQuery != "" || parsed.Fragment != "" {
		return "", errors.New("base_url must not contain query parameters or fragments")
	}
	host := strings.ToLower(strings.TrimSuffix(strings.TrimSpace(parsed.Hostname()), "."))
	if host == "" {
		return "", errors.New("base_url must include a host")
	}
	if lanBlockedMetadataHosts[host] {
		return "", fmt.Errorf("base_url host %q is a blocked metadata endpoint (SSRF guard)", host)
	}
	if looksLikeObfuscatedIPv4(host) {
		return "", fmt.Errorf("obfuscated numeric IPv4 host rejected: %q", host)
	}
	if ip := net.ParseIP(host); ip != nil {
		if isBlockedLANIP(ip) {
			return "", fmt.Errorf("base_url host %q is in a blocked link-local/unspecified/multicast/ULA range (SSRF guard)", host)
		}
		if ip.IsLoopback() {
			return strings.TrimRight(trimmed, "/"), nil
		}
		allowed := false
		checkIP := ip
		if v4 := ip.To4(); v4 != nil {
			checkIP = v4
		}
		for _, n := range lanAllowedCIDRs {
			if n.Contains(checkIP) {
				allowed = true
				break
			}
		}
		if !allowed {
			return "", fmt.Errorf("lan_compute host %q is not in loopback, RFC1918, or Tailscale (100.64.0.0/10)", host)
		}
		return strings.TrimRight(trimmed, "/"), nil
	}
	if host == "localhost" ||
		(strings.HasSuffix(host, ".ts.net") && len(host) > len(".ts.net")) ||
		(strings.HasSuffix(host, ".local") && len(host) > len(".local")) {
		return strings.TrimRight(trimmed, "/"), nil
	}
	return "", fmt.Errorf("lan_compute host %q is not an allowed loopback, RFC1918, .ts.net, or .local host", host)
}

// ResetLANCircuitBreaker clears in-memory circuit-breaker state for all LAN nodes.
func ResetLANCircuitBreaker() {
	lanCircuitMu.Lock()
	defer lanCircuitMu.Unlock()
	lanCircuitState = map[string]*lanCircuitEntry{}
}

// IsLANCircuitOpen reports whether nodeID is currently inside its failure cooldown window.
func IsLANCircuitOpen(nodeID string, now time.Time) bool {
	nid := strings.ToLower(strings.TrimSpace(nodeID))
	lanCircuitMu.Lock()
	defer lanCircuitMu.Unlock()
	entry, ok := lanCircuitState[nid]
	if !ok || entry == nil {
		return false
	}
	if entry.openUntil.After(now) {
		return true
	}
	if !entry.openUntil.IsZero() && !entry.openUntil.After(now) {
		entry.openUntil = time.Time{}
		entry.failures = 0
	}
	return false
}

// RecordLANNodeSuccess resets consecutive failure tracking for nodeID.
func RecordLANNodeSuccess(nodeID string) {
	nid := strings.ToLower(strings.TrimSpace(nodeID))
	lanCircuitMu.Lock()
	defer lanCircuitMu.Unlock()
	lanCircuitState[nid] = &lanCircuitEntry{}
}

// RecordLANNodeFailure increments nodeID's failure count and returns true if the circuit opens.
func RecordLANNodeFailure(nodeID string, now time.Time, threshold int, cooldown time.Duration) bool {
	nid := strings.ToLower(strings.TrimSpace(nodeID))
	if threshold <= 0 {
		threshold = LANM4CircuitFailureThreshold
	}
	if cooldown < 0 {
		cooldown = LANM4CircuitCooldown
	}
	lanCircuitMu.Lock()
	defer lanCircuitMu.Unlock()
	entry := lanCircuitState[nid]
	if entry == nil {
		entry = &lanCircuitEntry{}
		lanCircuitState[nid] = entry
	}
	entry.failures++
	if entry.failures >= threshold {
		entry.openUntil = now.Add(cooldown)
		return true
	}
	return false
}

// CountActiveLANM4Runs counts live running lan-m4 runs recorded in runsDir/*.meta.json.
func CountActiveLANM4Runs(runsDir, excludeRunID string) int {
	if strings.TrimSpace(runsDir) == "" {
		return 0
	}
	entries, err := os.ReadDir(runsDir)
	if err != nil {
		return 0
	}
	count := 0
	for _, de := range entries {
		if de.IsDir() || !strings.HasSuffix(de.Name(), ".meta.json") {
			continue
		}
		b, err := os.ReadFile(filepath.Join(runsDir, de.Name()))
		if err != nil {
			continue
		}
		var m legacyRunMeta
		if err := json.Unmarshal(b, &m); err != nil {
			continue
		}
		if m.Status != "running" {
			continue
		}
		if excludeRunID != "" && m.RunID == excludeRunID {
			continue
		}
		if !IsLANM4Model(m.Model) && !IsLANM4Model(m.ResolvedModel) {
			continue
		}
		if m.PID > 0 && !isPIDAlive(m.PID) {
			continue
		}
		count++
	}
	return count
}

// ProbeLANNodeHealth performs a fast SSRF-validated GET /health (fallback GET /v1/models on 404).
func ProbeLANNodeHealth(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
	validated, err := ValidateLANComputeURL(baseURL)
	if err != nil {
		return false, RedactSecretToken(err.Error(), bearerToken)
	}
	if timeout <= 0 || timeout > LANM4ProbeTimeout {
		timeout = LANM4ProbeTimeout
	}
	client := &http.Client{
		Timeout: timeout,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	lastErr := "health probe failed"
	for _, path := range []string{"/health", "/v1/models"} {
		req, err := http.NewRequest(http.MethodGet, validated+path, nil)
		if err != nil {
			return false, RedactSecretToken(err.Error(), bearerToken)
		}
		req.Header.Set("Accept", "application/json")
		if tok := strings.TrimSpace(bearerToken); tok != "" {
			req.Header.Set("Authorization", "Bearer "+tok)
		}
		resp, err := client.Do(req)
		if err != nil {
			return false, RedactSecretToken(err.Error(), bearerToken)
		}
		_ = resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			return true, ""
		}
		lastErr = fmt.Sprintf("HTTP %d", resp.StatusCode)
		if resp.StatusCode == http.StatusNotFound && path == "/health" {
			continue
		}
		return false, RedactSecretToken(lastErr, bearerToken)
	}
	return false, RedactSecretToken(lastErr, bearerToken)
}

func loadRemoteNodeEntries(path string) []RemoteNodeEntry {
	if strings.TrimSpace(path) == "" {
		path = ResolveRemoteNodesPath()
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	var payload struct {
		Nodes []RemoteNodeEntry `json:"nodes"`
	}
	if err := json.Unmarshal(b, &payload); err != nil {
		return nil
	}
	return payload.Nodes
}

// SelectLANComputeSpillover picks an enabled, healthy, non-full $0 lan_compute
// node from remote-nodes.json. Strictly ignores rented_gpu nodes and blocks
// P0/security/secret workloads.
func SelectLANComputeSpillover(req LANSpilloverRequest) LANSpilloverResult {
	if blocked, detail := IsLANComputeWorkloadBlocked(req.Role, req.Label); blocked {
		return LANSpilloverResult{
			Selected: false,
			Reason:   SpilloverReasonLANWorkloadBlocked,
			Detail:   detail,
			Fallback: "helium",
		}
	}

	entries := loadRemoteNodeEntries(req.RegistryPath)
	var enabled []RemoteNodeEntry
	for _, e := range entries {
		// Hard rule: never spill onto rented_gpu.
		if !strings.EqualFold(strings.TrimSpace(e.NodeClass), "lan_compute") {
			continue
		}
		if !e.Enabled {
			continue
		}
		enabled = append(enabled, e)
	}
	if len(enabled) == 0 {
		return LANSpilloverResult{
			Selected: false,
			Reason:   SpilloverReasonNoEnabledLANNode,
			Detail:   "no enabled lan_compute node configured in remote-nodes.json",
			Fallback: "helium",
		}
	}
	sort.Slice(enabled, func(i, j int) bool {
		return strings.ToLower(enabled[i].NodeID) < strings.ToLower(enabled[j].NodeID)
	})

	getEnv := req.GetEnv
	if getEnv == nil {
		getEnv = os.Getenv
	}
	nowFn := req.Now
	if nowFn == nil {
		nowFn = time.Now
	}
	probeFn := req.ProbeFn
	if probeFn == nil {
		probeFn = ProbeLANNodeHealth
	}
	probeTimeout := req.ProbeTimeout
	if probeTimeout <= 0 || probeTimeout > LANM4ProbeTimeout {
		probeTimeout = LANM4ProbeTimeout
	}
	activeCount := 0
	if req.ActiveSlots != nil {
		activeCount = *req.ActiveSlots
	} else {
		activeCount = CountActiveLANM4Runs(req.RunsDir, req.RunID)
	}

	lastReason := SpilloverReasonNoEnabledLANNode
	lastDetail := ""

	for _, e := range enabled {
		nodeID := strings.ToLower(strings.TrimSpace(e.NodeID))
		if nodeID == "" {
			continue
		}
		baseURL, err := ValidateLANComputeURL(e.BaseURL)
		if err != nil {
			lastReason = SpilloverReasonNoEnabledLANNode
			lastDetail = RedactSecretToken(fmt.Sprintf("node %s: %v", nodeID, err), "")
			continue
		}
		effCap := e.MaxSlots
		if effCap <= 0 || effCap > LANM4MaxSlotsCap {
			effCap = LANM4MaxSlotsCap
		}
		if activeCount >= effCap {
			lastReason = SpilloverReasonLANSlotsFull
			lastDetail = fmt.Sprintf("node %s at %d/%d active slots", nodeID, activeCount, effCap)
			continue
		}
		now := nowFn()
		if IsLANCircuitOpen(nodeID, now) {
			lastReason = SpilloverReasonLANCircuitOpen
			lastDetail = fmt.Sprintf("circuit open for node %s", nodeID)
			continue
		}
		envRef := strings.TrimSpace(e.CredentialEnvRef)
		if envRef == "" {
			envRef = strings.TrimSpace(e.AuthTokenEnv)
		}
		if envRef != "" && !lanEnvVarRe.MatchString(envRef) {
			envRef = ""
		}
		token := ""
		tokenFP := ""
		if envRef != "" {
			token = strings.TrimSpace(getEnv(envRef))
			if token != "" {
				sum := sha256.Sum256([]byte(token))
				tokenFP = "sha256:" + hex.EncodeToString(sum[:])[:12]
			}
		}
		if !req.SkipHealthProbe {
			ok, errMsg := probeFn(baseURL, token, probeTimeout)
			if !ok {
				opened := RecordLANNodeFailure(nodeID, now, req.FailureThreshold, req.Cooldown)
				if opened {
					lastReason = SpilloverReasonLANCircuitOpen
				} else {
					lastReason = SpilloverReasonLANUnreachable
				}
				lastDetail = RedactSecretToken(fmt.Sprintf("node %s unreachable: %s", nodeID, errMsg), token)
				continue
			}
			RecordLANNodeSuccess(nodeID)
		}
		ctxCeiling := e.ContextCeiling
		if ctxCeiling <= 0 {
			ctxCeiling = 65536
		}
		label := strings.TrimSpace(e.Label)
		if label == "" {
			label = nodeID
		}
		engine := strings.ToLower(strings.TrimSpace(e.Engine))
		if engine == "" {
			engine = "llama-cpp"
		}
		return LANSpilloverResult{
			Selected: true,
			Reason:   "lan_compute_selected",
			Detail:   fmt.Sprintf("selected %s (%d/%d slots)", nodeID, activeCount, effCap),
			Target: &LANSpilloverTarget{
				NodeID:           nodeID,
				Label:            label,
				NodeClass:        "lan_compute",
				BaseURL:          baseURL,
				Engine:           engine,
				MaxSlots:         effCap,
				ContextCeiling:   ctxCeiling,
				AuthTokenEnv:     envRef,
				BearerToken:      token,
				TokenFingerprint: tokenFP,
			},
		}
	}

	return LANSpilloverResult{
		Selected: false,
		Reason:   lastReason,
		Detail:   lastDetail,
		Fallback: "helium",
	}
}

// ApplyLANM4EnvPostScrub injects ANTHROPIC_BASE_URL and the Bearer auth token
// (ANTHROPIC_AUTH_TOKEN) strictly AFTER ScrubPupEnv has scrubbed host secrets.
func ApplyLANM4EnvPostScrub(environ []string, baseURL, bearerToken string) []string {
	out := make([]string, 0, len(environ)+2)
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			k := kv[:i]
			if strings.EqualFold(k, "ANTHROPIC_BASE_URL") ||
				strings.EqualFold(k, "ANTHROPIC_AUTH_TOKEN") ||
				strings.EqualFold(k, "ANTHROPIC_API_KEY") {
				continue
			}
		}
		out = append(out, kv)
	}
	if strings.TrimSpace(baseURL) != "" {
		out = append(out, "ANTHROPIC_BASE_URL="+strings.TrimSpace(baseURL))
	}
	if tok := strings.TrimSpace(bearerToken); tok != "" {
		out = append(out, "ANTHROPIC_AUTH_TOKEN="+tok)
	} else {
		out = append(out, "ANTHROPIC_API_KEY=howl-lan-local")
	}
	return out
}
