package runner

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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
	"unicode"
)

const (
	// LANM4ModelAlias is the deprecated compat --model alias for a $0 lan_compute
	// node (wp-1j5.x). It resolves like the "lan" pool selector but prefers
	// LANM4CompatNodeID when that node is registered and enabled.
	LANM4ModelAlias = "lan-m4"
	// LANM4DefaultResolvedModel is the normalized model route recorded in meta for
	// the compat alias when no served model is known.
	LANM4DefaultResolvedModel = "lan-m4/qwen4-35b-a3b"
	// LANPoolAlias is the node-agnostic selector for "the best healthy $0
	// lan_compute node"; LANPoolAliasAlt ("lan-pool") is its second spelling.
	LANPoolAlias    = "lan"
	LANPoolAliasAlt = "lan-pool"
	// LANNodeSelectorPrefix pins one run to one named node: "node:<node_id>[/model]".
	LANNodeSelectorPrefix = "node:"
	// LANM4CompatNodeID is the node the deprecated "lan-m4" alias prefers.
	LANM4CompatNodeID = "m4-pro-48g"
	// LANPoolDefaultRoute is the meta route prefix recorded for a "lan"/"lan-pool"
	// selection (the "node:<id>" and "lan-m4" selectors keep their own prefix).
	LANPoolDefaultRoute = "lan"

	// LANMinSlots / LANMaxSlotsCap bound a node's operator-configured concurrency
	// (wp-pi2.1 parity). wp-pi2.2 removed the old hard LANM4MaxSlotsCap = 2 so a
	// 48GB node can serve the 16 Pups its operator configured.
	LANMinSlots    = 1
	LANMaxSlotsCap = 16
	// LANDefaultSlots is used when a node record omits or misstates max_slots.
	LANDefaultSlots = 2
	// LANModelsCacheTTL bounds how long a discovered /v1/models listing is reused.
	LANModelsCacheTTL = 5 * time.Minute
	// LANModelsMaxBytes caps a discovery response body (same 1 MiB read cap as the probe).
	LANModelsMaxBytes = 1 << 20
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
	// wp-pi2.2 strict-pin refusals (node:<id>). These never fall back silently.
	SpilloverReasonNodeNotFound      = "node_not_found"
	SpilloverReasonNodeNotLANCompute = "node_not_lan_compute"
	SpilloverReasonNodeDisabled      = "node_disabled"
	SpilloverReasonNodeSpendLocked   = "node_spend_locked"
	SpilloverReasonSelectorInvalid   = "compute_selector_invalid"
)

// Selector kinds returned by ParseComputeModelSelector (wp-pi2.2).
const (
	SelectorKindLAN     = "lan"
	SelectorKindLocal   = "local"
	SelectorKindLANM4   = "lan_m4"
	SelectorKindNode    = "node"
	SelectorKindInvalid = "invalid"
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

	// wp-pi2.2 node-agnostic selector grammar. The node id is a lower-case
	// registry key; the model id allows only the characters a served-model id
	// legitimately uses (no whitespace, control characters or shell/URL
	// metacharacters), so a selector can never inject into a CLI arg or URL.
	lanNodeIDRe    = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{0,63}$`)
	lanSafeModelRe = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$`)
	lanLocalAlias  = map[string]bool{"local": true, "local-primary": true}
	lanPoolAlias   = map[string]bool{LANPoolAlias: true, LANPoolAliasAlt: true}

	lanModelsMu    sync.Mutex
	lanModelsCache = map[string]lanModelsCacheEntry{}
)

// lanModelsCacheEntry is one cached /v1/models discovery result (wp-pi2.2).
// Only the parsed ids are cached: never the bearer token, never a failure.
type lanModelsCacheEntry struct {
	at  time.Time
	ids []string
}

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

// ComputeModelSelector is the parsed form of a node-agnostic compute selector
// (wp-pi2.2). It is pure routing data: it never carries a credential.
type ComputeModelSelector struct {
	// Kind is one of SelectorKindLAN, SelectorKindLocal, SelectorKindLANM4,
	// SelectorKindNode or SelectorKindInvalid.
	Kind string
	// NodeID is the pinned node id ("node:<id>") or the compat preference
	// ("lan-m4" -> "m4-pro-48g"); "" for pool and local selectors.
	NodeID string
	// Model is the explicit served-model id from "<selector>/<model>"; "" when
	// the selector did not name one.
	Model string
	// Raw is the selector exactly as supplied (untrimmed, unlowered).
	Raw string
	// Error is non-empty only when Kind == SelectorKindInvalid.
	Error string
}

func invalidComputeSelector(raw, errMsg string) ComputeModelSelector {
	return ComputeModelSelector{Kind: SelectorKindInvalid, Raw: raw, Error: errMsg}
}

// ParseComputeModelSelector parses the node-agnostic compute routing grammar
// (wp-pi2.2). It never panics and never returns an error value: an unrecognised
// or unsafe selector comes back as Kind == SelectorKindInvalid with Error set,
// so callers can report it instead of crashing a launch.
//
//	lan | lan-pool         best healthy $0 lan_compute node, least loaded first
//	node:<node_id>         strict pin to one registered node
//	node:<node_id>/<model> pin plus an explicit served-model id
//	local | local-primary  highest-priority local engine (Basalt or vLLM)
//	lan-m4[/<model>]       deprecated compat alias; prefers m4-pro-48g
//
// The grammar is routing only. It never bypasses the SSRF guard, the
// P0/security/auth/billing/migration workload block, the per-node slot cap, the
// health probe, the circuit breaker, or RENTED_GPU_SPEND_LOCKED.
func ParseComputeModelSelector(model string) ComputeModelSelector {
	raw := model
	stripped := strings.TrimSpace(raw)
	if stripped == "" {
		return invalidComputeSelector(raw, "empty model selector")
	}
	for _, r := range stripped {
		if unicode.IsSpace(r) || r < 0x20 || r == 0x7f {
			return invalidComputeSelector(raw, "model selector must not contain whitespace or control characters")
		}
	}
	low := strings.ToLower(stripped)
	switch {
	case lanLocalAlias[low]:
		return ComputeModelSelector{Kind: SelectorKindLocal, Raw: raw}
	case lanPoolAlias[low]:
		return ComputeModelSelector{Kind: SelectorKindLAN, Raw: raw}
	case low == LANM4ModelAlias, strings.HasPrefix(low, LANM4ModelAlias+"/"):
		_, tail, hadModel := strings.Cut(stripped, "/")
		explicit := ""
		if hadModel {
			explicit = strings.TrimSpace(tail)
			if !lanSafeModelRe.MatchString(explicit) {
				return invalidComputeSelector(raw, "unsafe model id in lan-m4/<model> selector")
			}
		}
		return ComputeModelSelector{Kind: SelectorKindLANM4, NodeID: LANM4CompatNodeID, Model: explicit, Raw: raw}
	case len(low) > len(LANNodeSelectorPrefix) && strings.HasPrefix(low, LANNodeSelectorPrefix):
		// ASCII lowering cannot shift the prefix offset, so slicing `stripped`
		// at len(prefix) is safe here.
		rest := stripped[len(LANNodeSelectorPrefix):]
		nodePart, modelPart, hadModel := strings.Cut(rest, "/")
		nodeID := strings.ToLower(strings.TrimSpace(nodePart))
		if nodeID == "" || !lanNodeIDRe.MatchString(nodeID) {
			return invalidComputeSelector(raw, "invalid node id in node:<node_id>[/model] selector")
		}
		explicit := ""
		if hadModel {
			explicit = strings.TrimSpace(modelPart)
			if !lanSafeModelRe.MatchString(explicit) {
				return invalidComputeSelector(raw, "unsafe model id in node:<node_id>/<model> selector")
			}
		}
		return ComputeModelSelector{Kind: SelectorKindNode, NodeID: nodeID, Model: explicit, Raw: raw}
	}
	return invalidComputeSelector(raw, "unknown model selector")
}

// IsLANComputeModel reports whether model routes onto a $0 lan_compute node
// (wp-pi2.2): "lan"/"lan-pool", "node:<node_id>[/<model>]", or the deprecated
// "lan-m4"[/<model>] compat alias. "local"/"local-primary" are compute
// selectors too, but they may run on a local engine, so they are NOT
// lan_compute — use IsComputeModelSelector for the whole grammar.
func IsLANComputeModel(model string) bool {
	switch ParseComputeModelSelector(model).Kind {
	case SelectorKindLAN, SelectorKindLANM4, SelectorKindNode:
		return true
	}
	return false
}

// IsLANM4Model is the deprecated compat alias for IsLANComputeModel (wp-1j5.x
// callers). It keeps matching "lan-m4"[/<model>] and now also recognises the
// other node-agnostic $0 lan_compute selectors, so slot accounting and the
// lan_compute transport cover a direct "lan" / "node:<id>" launch too.
func IsLANM4Model(model string) bool { return IsLANComputeModel(model) }

// IsComputeModelSelector reports whether model is ANY well-formed compute
// selector, "local"/"local-primary" included.
func IsComputeModelSelector(model string) bool {
	return ParseComputeModelSelector(model).Kind != SelectorKindInvalid
}

// ComputeSelectorRoute returns the meta route prefix a selector records:
// "node:<node_id>" for a pin, "lan-m4" for the compat alias, and "lan" for the
// pool selector. It returns "" for an invalid selector or a local engine.
func ComputeSelectorRoute(sel ComputeModelSelector) string {
	switch sel.Kind {
	case SelectorKindNode:
		return LANNodeSelectorPrefix + sel.NodeID
	case SelectorKindLANM4:
		return LANM4ModelAlias
	case SelectorKindLAN:
		return LANPoolDefaultRoute
	}
	return ""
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
	// Priority ranks nodes for least-loaded selection (wp-pi2.2): higher wins.
	Priority int `json:"priority"`
	// ModelID is the model this node is configured to serve; "auto" (or "")
	// means "discover it from /v1/models" (wp-pi2.2).
	ModelID string `json:"model_id"`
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
	// ConfiguredModelID is the node's configured model_id, "" when the node says
	// "auto" or omits one (wp-pi2.2).
	ConfiguredModelID string
	// ServedModel is the model id the node actually serves: the explicit
	// "<selector>/<model>", else the configured model_id, else the first id
	// discovered from /v1/models. "" when nothing is known, in which case
	// callers keep the route alias. NEVER contains a credential.
	ServedModel string
	// ResolvedModel is the normalized "<route>/<served model>" meta string
	// (wp-pi2.2), e.g. "node:m4-pro-48g/qwen4-35b-a3b".
	ResolvedModel string
}

// LANSpilloverRequest configures one LAN compute spillover selection check.
type LANSpilloverRequest struct {
	RegistryPath string
	RunsDir      string
	RunID        string
	Role         string
	Label        string
	// Priority is the task priority; "p0" (case-insensitive) is hard-blocked
	// from $0 lan_compute exactly like Python /api/runs/launch (wp-pi2.2
	// security review). An innocent label never overrides it.
	Priority string
	// WorkloadClass is the task's workload class; the hard-blocked classes
	// (security/auth/oauth/billing/payment/stripe/migration/secret/credential/
	// cve/rbac/tier-3) are ALWAYS refused on $0 lan_compute.
	WorkloadClass    string
	ActiveSlots      *int // optional override for tests
	SkipHealthProbe  bool
	ProbeTimeout     time.Duration
	ProbeFn          func(baseURL, bearerToken string, timeout time.Duration) (bool, string)
	GetEnv           func(key string) string
	Now              func() time.Time
	FailureThreshold int
	Cooldown         time.Duration
	// PinNodeID strictly pins selection to one node id ("node:<node_id>"). An
	// unknown, disabled, spend-locked or non-lan_compute node refuses cleanly
	// with Fallback == "" instead of silently spilling (wp-pi2.2).
	PinNodeID string
	// PreferNodeID softly prefers one node first (the deprecated "lan-m4"
	// compat preference); it falls through to the least-loaded pool when that
	// node is not registered and enabled (wp-pi2.2).
	PreferNodeID string
	// ExplicitModel is the served-model id from "<selector>/<model>" (wp-pi2.2).
	ExplicitModel string
	// ActiveSlotsByNode overrides the per-node active counts used for
	// least-loaded ordering; a nil map falls back to the single ActiveSlots
	// count for every candidate (wp-pi2.2).
	ActiveSlotsByNode map[string]int
	// ModelsFn discovers served model ids from a node (GET /v1/models). nil
	// disables discovery so hermetic tests never make a network call (wp-pi2.2).
	ModelsFn func(baseURL, bearerToken, nodeID string, timeout time.Duration) []string
}

// LANSpilloverResult describes the outcome of SelectLANComputeSpillover.
type LANSpilloverResult struct {
	Selected bool
	Target   *LANSpilloverTarget
	Reason   string
	Detail   string
	Fallback string
	// Warnings carries concise operator-facing notices (wp-pi2.2 security
	// review: /v1/models discovery failed and the route falls back without a
	// discovered model id). Never contains a credential.
	Warnings []string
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

// lanHardBlockWorkloadClasses are the workload classes ALWAYS blocked from $0
// lan_compute regardless of label/role (wp-pi2.2 security review; mirrors
// Python remote_basalt_adapter.HARD_BLOCK_WORKLOAD_CLASSES plus the review's
// oauth/stripe/cve/rbac/tier-3 spellings).
var lanHardBlockWorkloadClasses = map[string]struct{}{
	"p0": {}, "security": {}, "auth": {}, "oauth": {}, "billing": {},
	"payment": {}, "stripe": {}, "migration": {}, "secret": {}, "secrets": {},
	"credential": {}, "credentials": {}, "cve": {}, "rbac": {},
	"tier-3": {}, "tier_3": {}, "tier3": {},
}

// IsLANComputeWorkloadBlockedFull is IsLANComputeWorkloadBlocked extended with
// the explicit priority and workload-class fields (wp-pi2.2 security review):
// priority "p0" (case-insensitive) and hard-blocked workload classes are ALWAYS
// refused on $0 lan_compute — exactly like Python /api/runs/launch — and an
// innocent label never overrides them.
func IsLANComputeWorkloadBlockedFull(role, label, priority, workloadClass string) (bool, string) {
	if wl := strings.ToLower(strings.TrimSpace(workloadClass)); wl != "" {
		if _, ok := lanHardBlockWorkloadClasses[wl]; ok {
			return true, "workload_class:" + wl
		}
	}
	if strings.EqualFold(strings.TrimSpace(priority), "p0") {
		return true, "priority:p0"
	}
	for _, f := range []struct{ name, value string }{
		{"workload_class", workloadClass},
		{"priority", priority},
		{"label", label},
		{"role", role},
	} {
		if m := lanBlockedKeywordRe.FindString(f.value); m != "" {
			return true, f.name + ":" + strings.ToLower(m)
		}
	}
	return false, ""
}

// IsLANComputeWorkloadBlocked blocks P0, security, auth/oauth, billing/payment/stripe,
// secret/credential, CVE, RBAC, migration, and tier-3 tasks from lan_compute.
// Kept for callers that only carry a role/label; prefer
// IsLANComputeWorkloadBlockedFull when the priority and workload class are known.
func IsLANComputeWorkloadBlocked(role, label string) (bool, string) {
	return IsLANComputeWorkloadBlockedFull(role, label, "", "")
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

// activeLANRuns scans runsDir for live $0 lan_compute run metas, skipping
// excludeRunID and any run whose recorded pid is set but no longer alive
// (stale after a server restart).
func activeLANRuns(runsDir, excludeRunID string) []legacyRunMeta {
	if strings.TrimSpace(runsDir) == "" {
		return nil
	}
	entries, err := os.ReadDir(runsDir)
	if err != nil {
		return nil
	}
	out := []legacyRunMeta{}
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
		if !IsLANComputeModel(m.Model) && !IsLANComputeModel(m.ResolvedModel) {
			continue
		}
		if m.PID > 0 && !isPIDAlive(m.PID) {
			continue
		}
		out = append(out, m)
	}
	return out
}

// CountActiveLANM4Runs counts live running lan-m4 runs recorded in runsDir/*.meta.json.
func CountActiveLANM4Runs(runsDir, excludeRunID string) int {
	return len(activeLANRuns(runsDir, excludeRunID))
}

// CountActiveLANRunsByNode counts live running $0 lan_compute runs per node_id
// so multi-node selection can order by real per-node load (wp-pi2.2). A run
// whose meta records no lan_node_id lands in the "" bucket.
func CountActiveLANRunsByNode(runsDir, excludeRunID string) map[string]int {
	runs := activeLANRuns(runsDir, excludeRunID)
	counts := make(map[string]int, len(runs)+1)
	for _, m := range runs {
		counts[strings.ToLower(strings.TrimSpace(m.LANNodeID))]++
	}
	return counts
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

// parseLANNodeSlots clamps a node's operator-configured max_slots to 1..16
// (wp-pi2.2, wp-pi2.1 parity). The old hard LANM4MaxSlotsCap = 2 is gone: a
// 48GB node serves as many Pups as its operator configured. A record that
// omits or misstates the field falls back to LANDefaultSlots.
func parseLANNodeSlots(entry RemoteNodeEntry) int {
	slots := entry.MaxSlots
	if slots <= 0 {
		slots = LANDefaultSlots
	}
	if slots < LANMinSlots {
		slots = LANMinSlots
	}
	if slots > LANMaxSlotsCap {
		slots = LANMaxSlotsCap
	}
	return slots
}

// lanLoadKey is the wp-pi2.2 multi-node ordering: the soft-preferred node
// first (the deprecated "lan-m4" compat target), then the highest priority,
// then the least loaded node (active/max ratio), then the fewest active runs,
// then the node id so the choice is deterministic.
//
// Preference leads so an explicit "lan-m4" request keeps reaching its
// historical node instead of being reordered by load. A full, down or absent
// preferred node still falls through to the pool, because the candidate loop
// skips whatever it cannot use.
type lanLoadKey struct {
	prefer   int
	priority int
	ratio    float64
	active   int
	nodeID   string
}

func (k lanLoadKey) less(o lanLoadKey) bool {
	switch {
	case k.prefer != o.prefer:
		return k.prefer > o.prefer
	case k.priority != o.priority:
		return k.priority > o.priority
	case k.ratio != o.ratio:
		return k.ratio < o.ratio
	case k.active != o.active:
		return k.active < o.active
	default:
		return k.nodeID < o.nodeID
	}
}

func lanLoadKeyFor(entry RemoteNodeEntry, active int, prefer string) lanLoadKey {
	slots := parseLANNodeSlots(entry)
	ratio := 1.0
	if slots > 0 {
		ratio = float64(active) / float64(slots)
	}
	nodeID := strings.ToLower(strings.TrimSpace(entry.NodeID))
	preferRank := 0
	if prefer != "" && nodeID == prefer {
		preferRank = 1
	}
	return lanLoadKey{
		prefer:   preferRank,
		priority: entry.Priority,
		ratio:    ratio,
		active:   active,
		nodeID:   nodeID,
	}
}

// DiscoverLANNodeModels performs a best-effort SSRF-validated GET /v1/models for
// one lan_compute node and returns the served model ids (wp-pi2.2 dynamic model
// discovery). It never fails a launch: an SSRF refusal, redirect, timeout,
// non-2xx status or non-JSON body all return nil, and the caller falls back to
// the node's configured model_id or the route default. Successful listings are
// cached per node for LANModelsCacheTTL; the bearer token is never cached,
// logged or returned.
func DiscoverLANNodeModels(baseURL, bearerToken, nodeID string, timeout time.Duration) []string {
	return discoverLANNodeModels(baseURL, bearerToken, nodeID, timeout, true)
}

// ResetLANModelsCache drops the /v1/models discovery cache (hermetic tests).
func ResetLANModelsCache() {
	lanModelsMu.Lock()
	defer lanModelsMu.Unlock()
	lanModelsCache = map[string]lanModelsCacheEntry{}
}

func discoverLANNodeModels(baseURL, bearerToken, nodeID string, timeout time.Duration, useCache bool) []string {
	key := strings.ToLower(strings.TrimSpace(nodeID))
	if key == "" {
		key = strings.ToLower(strings.TrimSpace(baseURL))
	}
	now := time.Now()
	if useCache && key != "" {
		lanModelsMu.Lock()
		hit, ok := lanModelsCache[key]
		lanModelsMu.Unlock()
		if ok && now.Sub(hit.at) < LANModelsCacheTTL {
			return append([]string(nil), hit.ids...)
		}
	}
	// Same SSRF guard as the health probe: discovery must never reach a public
	// host, a cloud metadata endpoint or an obfuscated IPv4 form.
	validated, err := ValidateLANComputeURL(baseURL)
	if err != nil {
		return nil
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
	req, err := http.NewRequest(http.MethodGet, validated+"/v1/models", nil)
	if err != nil {
		return nil
	}
	req.Header.Set("Accept", "application/json")
	if tok := strings.TrimSpace(bearerToken); tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		return nil
	}
	body, err := io.ReadAll(io.LimitReader(resp.Body, LANModelsMaxBytes))
	if err != nil {
		return nil
	}
	var payload struct {
		Data []struct {
			ID string `json:"id"`
		} `json:"data"`
	}
	if err := json.Unmarshal(body, &payload); err != nil {
		return nil
	}
	ids := make([]string, 0, len(payload.Data))
	for _, item := range payload.Data {
		// wp-pi2.2 security review: a discovered id is untrusted server output.
		// Only the same strict safe-model charset accepted for explicit
		// <selector>/<model> ids is allowed through, so whitespace, newlines,
		// control characters and a leading dash can never reach the meta route,
		// the worker env or a log line.
		if lanSafeModelRe.MatchString(item.ID) {
			ids = append(ids, item.ID)
		}
	}
	if useCache && key != "" {
		lanModelsMu.Lock()
		lanModelsCache[key] = lanModelsCacheEntry{at: now, ids: append([]string(nil), ids...)}
		lanModelsMu.Unlock()
	}
	return ids
}

// SelectLANComputeSpillover picks an eligible $0 lan_compute node from
// remote-nodes.json. Strictly ignores rented_gpu nodes (RENTED_GPU_SPEND_LOCKED)
// and blocks P0/security/secret workloads.
//
// wp-pi2.2 node-agnostic routing:
//   - req.PinNodeID ("node:<node_id>") pins strictly; an unknown, disabled,
//     spend-locked or non-lan_compute node refuses cleanly with Fallback == ""
//     instead of silently spilling onto another node.
//   - req.PreferNodeID is the soft deprecated "lan-m4" compat preference.
//   - Candidates are ordered by (priority desc, active/max, active, node_id) so
//     the least loaded healthy node wins across a multi-node fleet.
//   - Each node's operator max_slots is honoured clamped to 1..16.
//   - The served model resolves from req.ExplicitModel > the node's configured
//     model_id > req.ModelsFn (/v1/models discovery).
func SelectLANComputeSpillover(req LANSpilloverRequest) LANSpilloverResult {
	if blocked, detail := IsLANComputeWorkloadBlockedFull(req.Role, req.Label, req.Priority, req.WorkloadClass); blocked {
		return LANSpilloverResult{
			Selected: false,
			Reason:   SpilloverReasonLANWorkloadBlocked,
			Detail:   detail,
			Fallback: "helium",
		}
	}

	entries := loadRemoteNodeEntries(req.RegistryPath)
	pin := strings.ToLower(strings.TrimSpace(req.PinNodeID))
	prefer := strings.ToLower(strings.TrimSpace(req.PreferNodeID))
	var candidates []RemoteNodeEntry

	if pin != "" {
		found := false
		for _, e := range entries {
			if !strings.EqualFold(strings.TrimSpace(e.NodeID), pin) {
				continue
			}
			found = true
			ncls := strings.ToLower(strings.TrimSpace(e.NodeClass))
			if ncls != "lan_compute" {
				// Hard rule: rented_gpu (and any other class) is spend-locked.
				class := ncls
				if class == "" {
					class = "unknown"
				}
				return LANSpilloverResult{
					Selected: false,
					Reason:   SpilloverReasonNodeNotLANCompute,
					Detail:   fmt.Sprintf("node %s is class %s; only $0 lan_compute nodes are routable", pin, class),
				}
			}
			if !e.Enabled {
				return LANSpilloverResult{
					Selected: false,
					Reason:   SpilloverReasonNodeDisabled,
					Detail:   fmt.Sprintf("node %s is registered but disabled", pin),
				}
			}
			if e.SpendLocked {
				return LANSpilloverResult{
					Selected: false,
					Reason:   SpilloverReasonNodeSpendLocked,
					Detail:   fmt.Sprintf("node %s is spend-locked; $0 lan_compute only", pin),
				}
			}
			candidates = append(candidates, e)
			break
		}
		if !found {
			return LANSpilloverResult{
				Selected: false,
				Reason:   SpilloverReasonNodeNotFound,
				Detail:   fmt.Sprintf("node %s is not registered in the remote-nodes registry", pin),
			}
		}
	} else {
		for _, e := range entries {
			// Hard rule: never spill onto rented_gpu.
			if !strings.EqualFold(strings.TrimSpace(e.NodeClass), "lan_compute") {
				continue
			}
			if !e.Enabled {
				continue
			}
			// wp-pi2.2 security review: a spend-locked node is never a pool
			// candidate either — the strict-pin refusal above is not the only
			// path a locked node must stay off (lan / lan-m4 pools included).
			if e.SpendLocked {
				continue
			}
			candidates = append(candidates, e)
		}
		// Deprecated lan-m4 compat: the preferred node is ordered first by
		// lanLoadKeyFor below, so it wins while it is healthy and the loop falls
		// through to the least-loaded pool when it is not registered, enabled,
		// full or unreachable.
	}
	if len(candidates) == 0 {
		return LANSpilloverResult{
			Selected: false,
			Reason:   SpilloverReasonNoEnabledLANNode,
			Detail:   "no enabled lan_compute node configured in remote-nodes.json",
			Fallback: "helium",
		}
	}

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

	// Per-node active load. A run whose meta records no lan_node_id cannot be
	// attributed to a node, so it counts against EVERY candidate: oversubscribing
	// a node is worse than being conservative about one, and this keeps the cap
	// binding for metas written before wp-pi2.2.
	var diskCounts map[string]int
	if req.ActiveSlots == nil && req.ActiveSlotsByNode == nil {
		diskCounts = CountActiveLANRunsByNode(req.RunsDir, req.RunID)
	}
	unattributed := diskCounts[""]
	activeOf := func(e RemoteNodeEntry) int {
		if req.ActiveSlots != nil {
			return *req.ActiveSlots
		}
		nid := strings.ToLower(strings.TrimSpace(e.NodeID))
		if req.ActiveSlotsByNode != nil {
			return req.ActiveSlotsByNode[nid]
		}
		return diskCounts[nid] + unattributed
	}

	sort.SliceStable(candidates, func(i, j int) bool {
		return lanLoadKeyFor(candidates[i], activeOf(candidates[i]), prefer).less(
			lanLoadKeyFor(candidates[j], activeOf(candidates[j]), prefer))
	})

	lastReason := SpilloverReasonNoEnabledLANNode
	lastDetail := ""

	for _, e := range candidates {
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
		effCap := parseLANNodeSlots(e)
		activeCount := activeOf(e)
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
		// wp-pi2.2 dynamic model resolution: explicit <model> > configured
		// model_id (never "auto") > first id discovered from /v1/models.
		configured := strings.TrimSpace(e.ModelID)
		if strings.EqualFold(configured, "auto") {
			configured = ""
		}
		served := strings.TrimSpace(req.ExplicitModel)
		if served == "" {
			served = configured
		}
		var warnings []string
		if served == "" && req.ModelsFn != nil {
			for _, mid := range req.ModelsFn(baseURL, token, nodeID, probeTimeout) {
				id := strings.TrimSpace(mid)
				// Defence in depth: a hostile or buggy ModelsFn can never
				// smuggle an unsafe id into the route either.
				if id != "" && lanSafeModelRe.MatchString(id) {
					served = id
					break
				}
			}
			if served == "" {
				// wp-pi2.2 security review: surface the discovery failure —
				// the node routes, but without a served model id the meta
				// route degrades to "<route>/default".
				warnings = append(warnings, fmt.Sprintf(
					"node %s: /v1/models discovery found no usable model id; routing without a served model", nodeID))
			}
		}
		return LANSpilloverResult{
			Selected: true,
			Reason:   "lan_compute_selected",
			Detail:   fmt.Sprintf("selected %s (%d/%d slots)", nodeID, activeCount, effCap),
			Warnings: warnings,
			Target: &LANSpilloverTarget{
				NodeID:            nodeID,
				Label:             label,
				NodeClass:         "lan_compute",
				BaseURL:           baseURL,
				Engine:            engine,
				MaxSlots:          effCap,
				ContextCeiling:    ctxCeiling,
				AuthTokenEnv:      envRef,
				BearerToken:       token,
				TokenFingerprint:  tokenFP,
				ConfiguredModelID: configured,
				ServedModel:       served,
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

// LANSpilloverResolvedModel builds the normalized meta route string for a
// selected target (wp-pi2.2): "<route>/<served model>" when a model is known,
// else the deprecated lan-m4 default or a clean "<route>/default". `route` is
// usually ComputeSelectorRoute(sel); pass "" to derive it from the target.
func LANSpilloverResolvedModel(route, servedModel string) string {
	route = strings.TrimSpace(route)
	if route == "" {
		route = LANPoolDefaultRoute
	}
	if served := strings.TrimSpace(servedModel); served != "" {
		return route + "/" + served
	}
	if route == LANM4ModelAlias {
		return LANM4DefaultResolvedModel
	}
	return route + "/default"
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
