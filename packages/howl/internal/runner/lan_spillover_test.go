package runner

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

func writeTestRemoteNodes(t *testing.T, dir string, nodes []RemoteNodeEntry) string {
	t.Helper()
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", dir, err)
	}
	path := filepath.Join(dir, "remote-nodes.json")
	b, err := json.Marshal(map[string]interface{}{
		"version": 1,
		"nodes":   nodes,
	})
	if err != nil {
		t.Fatalf("marshal remote-nodes.json: %v", err)
	}
	if err := os.WriteFile(path, b, 0o600); err != nil {
		t.Fatalf("write remote-nodes.json: %v", err)
	}
	return path
}

func writeTestRunMeta(t *testing.T, runsDir, runID, nodeID string) {
	t.Helper()
	meta := map[string]interface{}{
		"run_id":      runID,
		"model":       "lan-m4",
		"status":      "running",
		"pid":         os.Getpid(),
		"lan_node_id": nodeID,
	}
	b, _ := json.Marshal(meta)
	if err := os.WriteFile(filepath.Join(runsDir, runID+".meta.json"), b, 0o644); err != nil {
		t.Fatalf("write %s.meta.json: %v", runID, err)
	}
}

func intPtr(v int) *int { return &v }

func TestIsLANM4ModelAndPlatform(t *testing.T) {
	if !IsLANM4Model("lan-m4") || !IsLANM4Model("lan-m4/qwen4-35b-a3b") || !IsLANM4Model(" LAN-M4 ") {
		t.Fatal("expected lan-m4 aliases to match IsLANM4Model")
	}
	if IsLANM4Model("local-basalt") || IsLANM4Model("helium") {
		t.Fatal("non-lan-m4 model matched IsLANM4Model")
	}
	if got := ModelPlatform("lan-m4"); got != "lan-m4" {
		t.Fatalf("ModelPlatform(lan-m4) = %q, want lan-m4", got)
	}
}

func TestValidateLANComputeURL(t *testing.T) {
	allowed := []string{
		"http://127.0.0.1:8086",
		"http://10.0.0.5:8086",
		"http://172.16.0.9:8086",
		"http://192.168.1.42:8086",
		"http://100.88.12.34:8086",
		"http://m4.tailnet.ts.net:8086",
		"http://macbook.local:8086",
		"https://100.64.1.1:8443",
	}
	for _, u := range allowed {
		if _, err := ValidateLANComputeURL(u); err != nil {
			t.Errorf("ValidateLANComputeURL(%q) unexpectedly failed: %v", u, err)
		}
	}

	rejected := []string{
		"",
		"file:///etc/passwd",
		"ftp://192.168.1.42:21",
		"http://8.8.8.8:8086",
		"https://api.openai.com",
		"http://169.254.169.254/latest/meta-data",
		"http://metadata.google.internal",
		"http://user:pass@192.168.1.42:8086",
		"http://192.168.1.42:8086?x=1",
		"http://192.168.1.42:8086#frag",
		"http://0x7f000001:8086",
		"http://0.0.0.0:8086",
		"http://[fe80::1]:8086",
		"http://[fd00::1]:8086",
	}
	for _, u := range rejected {
		if _, err := ValidateLANComputeURL(u); err == nil {
			t.Errorf("ValidateLANComputeURL(%q) expected error, got nil", u)
		}
	}
}

func TestSelectLANComputeSpilloverIgnoresRentedAndEnforcesCap(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	// Rented GPU must always be ignored even when enabled and spend_locked=false.
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{
			NodeID:      "runpod-5090",
			Label:       "RunPod",
			NodeClass:   "rented_gpu",
			BaseURL:     "https://pod.example.com",
			Enabled:     true,
			SpendLocked: false,
		},
	})
	res := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "docs-update",
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			t.Fatal("probe must not be called for rented_gpu")
			return false, ""
		},
	})
	if res.Selected || res.Reason != SpilloverReasonNoEnabledLANNode || res.Fallback != "helium" {
		t.Fatalf("unexpected rented_gpu result: %+v", res)
	}

	// wp-pi2.2: the old hard LANM4MaxSlotsCap = 2 is gone. An enabled
	// lan_compute node with max_slots=8 serves up to 8 Pups, so 2 active runs
	// no longer fill it and the target reports the operator's cap.
	reg = writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{
			NodeID:           "m4-pro-48g",
			Label:            "M4 Pro 48GB",
			NodeClass:        "lan_compute",
			BaseURL:          "http://100.88.12.34:8086",
			MaxSlots:         8,
			CredentialEnvRef: "WOLFEPACK_LAN_M4_TOKEN",
			Enabled:          true,
		},
	})
	runsDir := filepath.Join(dir, "runs")
	if err := os.MkdirAll(runsDir, 0o755); err != nil {
		t.Fatal(err)
	}
	writeTestRunMeta(t, runsDir, "run-lan-1", "")
	writeTestRunMeta(t, runsDir, "run-lan-2", "")
	if got := CountActiveLANM4Runs(runsDir, ""); got != 2 {
		t.Fatalf("CountActiveLANM4Runs = %d, want 2", got)
	}
	healthy := LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "ui-polish",
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return true, ""
		},
	}
	twoRes := SelectLANComputeSpillover(healthy)
	if !twoRes.Selected || twoRes.Target == nil || twoRes.Target.MaxSlots != 8 {
		t.Fatalf("wp-pi2.2 must honour max_slots=8 (no hard 2-cap), got %+v", twoRes)
	}

	// The operator cap still binds: an 8-slot node at 8 active runs is full and
	// still falls back to $0 helium.
	fullRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		RunsDir:      runsDir,
		Role:         "pup",
		Label:        "ui-polish",
		ActiveSlots:  intPtr(8),
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return true, ""
		},
	})
	if fullRes.Selected || fullRes.Reason != SpilloverReasonLANSlotsFull || fullRes.Fallback != "helium" {
		t.Fatalf("expected lan_slots_full fallback to helium, got %+v", fullRes)
	}

	// A node the operator gave a single slot refuses at 1 active run, and a
	// misstated max_slots clamps into 1..16.
	single := writeTestRemoteNodes(t, filepath.Join(dir, "single"), []RemoteNodeEntry{
		{
			NodeID:    "studio-1slot",
			NodeClass: "lan_compute",
			BaseURL:   "http://192.168.1.99:8086",
			MaxSlots:  1,
			Enabled:   true,
		},
	})
	singleRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: single,
		Role:         "pup",
		Label:        "docs-pass",
		ActiveSlots:  intPtr(1),
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return true, ""
		},
	})
	if singleRes.Selected || singleRes.Reason != SpilloverReasonLANSlotsFull {
		t.Fatalf("expected a 1-slot node at 1 active run to be full, got %+v", singleRes)
	}
	if got := parseLANNodeSlots(RemoteNodeEntry{MaxSlots: 99}); got != LANMaxSlotsCap {
		t.Fatalf("parseLANNodeSlots(99) = %d, want the %d cap", got, LANMaxSlotsCap)
	}
	if got := parseLANNodeSlots(RemoteNodeEntry{MaxSlots: 0}); got != LANDefaultSlots {
		t.Fatalf("parseLANNodeSlots(0) = %d, want the %d default", got, LANDefaultSlots)
	}
	// A nonsense (negative) cap is unconfigured, not "1 slot": it falls back to
	// the default, matching _parse_node_slots in remote_basalt_adapter.py.
	if got := parseLANNodeSlots(RemoteNodeEntry{MaxSlots: -4}); got != LANDefaultSlots {
		t.Fatalf("parseLANNodeSlots(-4) = %d, want the %d default", got, LANDefaultSlots)
	}
	if got := parseLANNodeSlots(RemoteNodeEntry{MaxSlots: LANMinSlots}); got != LANMinSlots {
		t.Fatalf("parseLANNodeSlots(%d) = %d, want the floor honoured", LANMinSlots, got)
	}

	// With 1 active slot and valid token env, selection succeeds carrying the
	// operator's cap, the token, and its fingerprint.
	one := 1
	secret := "tok_m4_secret_abc"
	okRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "authoring-docs",
		ActiveSlots:  &one,
		GetEnv: func(k string) string {
			if k == "WOLFEPACK_LAN_M4_TOKEN" {
				return secret
			}
			return ""
		},
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return bearerToken == secret && timeout <= LANM4ProbeTimeout, ""
		},
	})
	if !okRes.Selected || okRes.Target == nil {
		t.Fatalf("expected selected target, got %+v", okRes)
	}
	if okRes.Target.MaxSlots != 8 || okRes.Target.BearerToken != secret || !strings.HasPrefix(okRes.Target.TokenFingerprint, "sha256:") {
		t.Fatalf("unexpected target: %+v", okRes.Target)
	}
	if strings.Contains(okRes.Detail, secret) {
		t.Fatalf("secret leaked in detail: %q", okRes.Detail)
	}
}

func TestSelectLANComputeSpilloverCircuitBreakerAndRedaction(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	secret := "tok_ultra_secret_xyz"
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{
			NodeID:       "m4-pro-48g",
			NodeClass:    "lan_compute",
			BaseURL:      "http://192.168.1.42:8086",
			AuthTokenEnv: "WOLFEPACK_LAN_M4_TOKEN",
			Enabled:      true,
		},
	})
	now := time.Unix(1000, 0)
	calls := 0
	req := LANSpilloverRequest{
		RegistryPath:     reg,
		Role:             "pup",
		Label:            "routine-task",
		FailureThreshold: 2,
		Cooldown:         60 * time.Second,
		Now:              func() time.Time { return now },
		GetEnv:           func(k string) string { return secret },
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			calls++
			return false, "HTTP 401 Authorization: Bearer " + secret
		},
	}

	r1 := SelectLANComputeSpillover(req)
	if r1.Selected || r1.Reason != SpilloverReasonLANUnreachable || calls != 1 {
		t.Fatalf("r1 = %+v calls=%d", r1, calls)
	}
	if strings.Contains(r1.Detail, secret) || !strings.Contains(r1.Detail, "[REDACTED-SECRET]") {
		t.Fatalf("token not redacted in r1.Detail: %q", r1.Detail)
	}

	r2 := SelectLANComputeSpillover(req)
	if r2.Selected || r2.Reason != SpilloverReasonLANCircuitOpen || calls != 2 {
		t.Fatalf("r2 = %+v calls=%d", r2, calls)
	}

	now = now.Add(30 * time.Second)
	r3 := SelectLANComputeSpillover(req)
	if r3.Selected || r3.Reason != SpilloverReasonLANCircuitOpen || calls != 2 {
		t.Fatalf("expected breaker to short-circuit probe inside cooldown: r3=%+v calls=%d", r3, calls)
	}

	now = now.Add(31 * time.Second)
	req.ProbeFn = func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
		return true, ""
	}
	r4 := SelectLANComputeSpillover(req)
	if !r4.Selected {
		t.Fatalf("expected recovery after cooldown: %+v", r4)
	}
}

func TestLANWorkloadBlocksAndPostScrubEnv(t *testing.T) {
	blocked := []string{
		"P0-hotfix",
		"security-audit",
		"oauth-refresh",
		"auth-fix",
		"billing-cron",
		"payment-retry",
		"stripe-webhook",
		"secret-rotation",
		"credentials-leak",
		"cve-2026-0001",
		"rbac-check",
		"tier-3-gate",
	}
	for _, lbl := range blocked {
		if ok, _ := IsLANComputeWorkloadBlocked("pup", lbl); !ok {
			t.Errorf("expected label %q to be blocked", lbl)
		}
	}
	if ok, _ := IsLANComputeWorkloadBlocked("pup", "authoring-docs"); ok {
		t.Error("expected benign authoring-docs label to be allowed")
	}

	baseEnv := []string{
		"PATH=/usr/bin",
		"ANTHROPIC_BASE_URL=http://127.0.0.1:9999",
		"ANTHROPIC_API_KEY=stale-key",
		"ANTHROPIC_AUTH_TOKEN=stale-tok",
	}
	updated := ApplyLANM4EnvPostScrub(baseEnv, "http://100.88.12.34:8086", "fresh-lan-tok")
	envMap := map[string]string{}
	for _, kv := range updated {
		parts := strings.SplitN(kv, "=", 2)
		if len(parts) == 2 {
			envMap[parts[0]] = parts[1]
		}
	}
	if envMap["ANTHROPIC_BASE_URL"] != "http://100.88.12.34:8086" {
		t.Fatalf("ANTHROPIC_BASE_URL = %q", envMap["ANTHROPIC_BASE_URL"])
	}
	if envMap["ANTHROPIC_AUTH_TOKEN"] != "fresh-lan-tok" {
		t.Fatalf("ANTHROPIC_AUTH_TOKEN = %q", envMap["ANTHROPIC_AUTH_TOKEN"])
	}
	if _, exists := envMap["ANTHROPIC_API_KEY"]; exists {
		t.Fatalf("stale ANTHROPIC_API_KEY should have been stripped: %v", envMap)
	}
}

func TestProbeLANNodeHealthFallbackToModels(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-lan-tok" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		if r.URL.Path == "/health" {
			http.NotFound(w, r)
			return
		}
		if r.URL.Path == "/v1/models" {
			w.WriteHeader(http.StatusOK)
			_, _ = w.Write([]byte(`{"data":[{"id":"qwen4-35b-a3b"}]}`))
			return
		}
		http.NotFound(w, r)
	}))
	defer srv.Close()

	ok, errMsg := ProbeLANNodeHealth(srv.URL, "test-lan-tok", time.Second)
	if !ok || errMsg != "" {
		t.Fatalf("expected healthy fallback to /v1/models, got ok=%v err=%q", ok, errMsg)
	}
	ok2, errMsg2 := ProbeLANNodeHealth(srv.URL, "wrong-tok", time.Second)
	if ok2 || strings.Contains(errMsg2, "wrong-tok") {
		t.Fatalf("expected failure with redacted token, got ok=%v err=%q", ok2, errMsg2)
	}
}

// --- wp-pi2.2 node-agnostic routing ---------------------------------------

func TestParseComputeModelSelector(t *testing.T) {
	valid := []struct {
		in     string
		kind   string
		nodeID string
		model  string
	}{
		{"lan", SelectorKindLAN, "", ""},
		{"LAN", SelectorKindLAN, "", ""},
		{" lan-pool ", SelectorKindLAN, "", ""},
		{"local", SelectorKindLocal, "", ""},
		{"local-primary", SelectorKindLocal, "", ""},
		{"node:m4-pro-48g", SelectorKindNode, "m4-pro-48g", ""},
		// Node ids cannot contain "/", so the first "/" always separates the
		// node from its model: this pins studio.a_1 and asks for node-2.
		{"node:studio.a_1/node-2", SelectorKindNode, "studio.a_1", "node-2"},
		{"node:studio.a_1-2", SelectorKindNode, "studio.a_1-2", ""},
		{"node:m4-pro-48g/qwen4-35b-a3b", SelectorKindNode, "m4-pro-48g", "qwen4-35b-a3b"},
		{"node:m4-pro-48g/llama-3.1-8b-instruct:q4", SelectorKindNode, "m4-pro-48g", "llama-3.1-8b-instruct:q4"},
		{"lan-m4", SelectorKindLANM4, LANM4CompatNodeID, ""},
		{"lan-m4/qwen4-35b-a3b", SelectorKindLANM4, LANM4CompatNodeID, "qwen4-35b-a3b"},
	}
	for _, c := range valid {
		got := ParseComputeModelSelector(c.in)
		if got.Kind != c.kind || got.NodeID != c.nodeID || got.Model != c.model || got.Error != "" {
			t.Errorf("ParseComputeModelSelector(%q) = %+v, want kind=%q node=%q model=%q", c.in, got, c.kind, c.nodeID, c.model)
		}
	}

	invalid := []string{
		"",
		"   ",
		"helium",
		"local-basalt",
		"openrouter/qwen/qwen4",
		"node:",
		"node:-bad",
		"node:bad id",
		"node:m4/../etc",
		"lan node",
		"node:m4\x00/model",
		"node:m4/model name",
		"lan-m4/../secret",
		"lan-m4/-bad model",
	}
	for _, in := range invalid {
		got := ParseComputeModelSelector(in)
		if got.Kind != SelectorKindInvalid || got.Error == "" {
			t.Errorf("ParseComputeModelSelector(%q) = %+v, want an invalid kind with an error", in, got)
		}
		if IsComputeModelSelector(in) || IsLANComputeModel(in) {
			t.Errorf("%q must not be a compute selector", in)
		}
	}
}

func TestIsLANComputeModelCompatAliases(t *testing.T) {
	for _, m := range []string{"lan", "lan-pool", "node:m4-pro-48g", "node:m4-pro-48g/qwen4-35b-a3b", "lan-m4", "lan-m4/qwen4-35b-a3b", " LAN-M4 "} {
		if !IsLANComputeModel(m) || !IsLANM4Model(m) {
			t.Errorf("%q must match IsLANComputeModel and its IsLANM4Model compat alias", m)
		}
	}
	for _, m := range []string{"local", "local-primary", "local-basalt", "helium", "", "qwen4"} {
		if IsLANComputeModel(m) || IsLANM4Model(m) {
			t.Errorf("%q must not be lan_compute", m)
		}
	}
	// "local" is a compute selector but not a lan_compute one.
	if !IsComputeModelSelector("local") || IsLANComputeModel("local") {
		t.Error("local must be a compute selector but not lan_compute")
	}
	if got := ModelPlatform("lan"); got != "lan-m4" {
		t.Errorf("ModelPlatform(lan) = %q, want lan-m4", got)
	}
	if got := ModelPlatform("node:m4-pro-48g"); got != "lan-m4" {
		t.Errorf("ModelPlatform(node:...) = %q, want lan-m4", got)
	}
	if !IsValidModel("lan") || !IsValidModel("node:m4-pro-48g/qwen4-35b-a3b") || !IsValidModel("local") {
		t.Error("IsValidModel must accept the node-agnostic compute selectors")
	}
	if IsValidModel("node:-bad") || IsValidModel("") {
		t.Error("IsValidModel must reject malformed selectors")
	}
	if got := ComputeSelectorRoute(ParseComputeModelSelector("node:m4-pro-48g")); got != "node:m4-pro-48g" {
		t.Errorf("ComputeSelectorRoute = %q", got)
	}
	if got := ComputeSelectorRoute(ParseComputeModelSelector("lan")); got != "lan" {
		t.Errorf("ComputeSelectorRoute(lan) = %q", got)
	}
	if got := ComputeSelectorRoute(ParseComputeModelSelector("local")); got != "" {
		t.Errorf("ComputeSelectorRoute(local) = %q, want empty", got)
	}
}

func TestLANSpilloverResolvedModel(t *testing.T) {
	cases := []struct{ route, served, want string }{
		{"node:m4-pro-48g", "qwen4-35b-a3b", "node:m4-pro-48g/qwen4-35b-a3b"},
		{"lan", "llama-3.1-8b", "lan/llama-3.1-8b"},
		{"", "x", "lan/x"},
		{"lan-m4", "", LANM4DefaultResolvedModel},
		{"lan", "", "lan/default"},
		{"node:m4", "  ", "node:m4/default"},
	}
	for _, c := range cases {
		if got := LANSpilloverResolvedModel(c.route, c.served); got != c.want {
			t.Errorf("LANSpilloverResolvedModel(%q, %q) = %q, want %q", c.route, c.served, got, c.want)
		}
	}
}

// wantsNode asserts a successful selection landed on the expected node.
func wantsNode(t *testing.T, res LANSpilloverResult, want string) *LANSpilloverTarget {
	t.Helper()
	if !res.Selected || res.Target == nil {
		t.Fatalf("expected a selection of %q, got %+v", want, res)
	}
	if res.Target.NodeID != want {
		t.Fatalf("expected node %q, got %+v (detail %q)", want, res.Target, res.Detail)
	}
	return res.Target
}

func TestSelectLANComputeSpilloverLeastLoadedMultiNode(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	pick := func(regPath string, active map[string]int) LANSpilloverResult {
		return SelectLANComputeSpillover(LANSpilloverRequest{
			RegistryPath:      regPath,
			Role:              "pup",
			Label:             "docs-pass",
			ActiveSlotsByNode: active,
			ProbeFn:           healthy,
		})
	}
	lanNode := func(idx int, id string, slots, prio int) RemoteNodeEntry {
		return RemoteNodeEntry{
			NodeID: id, Label: id, NodeClass: "lan_compute",
			BaseURL:  "http://192.168.1." + strconv.Itoa(10+idx) + ":8086",
			MaxSlots: slots, Priority: prio, Enabled: true,
		}
	}

	// (1) Priority beats load: ccc-prio is 3/4 busy and still wins.
	prioReg := writeTestRemoteNodes(t, filepath.Join(dir, "prio"), []RemoteNodeEntry{
		lanNode(1, "aaa-idle", 4, 0), lanNode(2, "bbb-busy", 4, 0), lanNode(3, "ccc-prio", 4, 5),
	})
	wantsNode(t, pick(prioReg, map[string]int{"aaa-idle": 0, "bbb-busy": 1, "ccc-prio": 3}), "ccc-prio")

	// (2) Equal priority: the lower active/max ratio beats the alphabetically
	// first node.
	ratioReg := writeTestRemoteNodes(t, filepath.Join(dir, "ratio"), []RemoteNodeEntry{
		lanNode(4, "aaa-busy", 4, 0), lanNode(5, "mmm-idle", 4, 0),
	})
	wantsNode(t, pick(ratioReg, map[string]int{"aaa-busy": 3, "mmm-idle": 0}), "mmm-idle")

	// (3) Equal priority and ratio: fewer active slots wins.
	activeReg := writeTestRemoteNodes(t, filepath.Join(dir, "active"), []RemoteNodeEntry{
		lanNode(6, "aaa-a", 4, 0), lanNode(7, "zzz-z", 2, 0),
	})
	wantsNode(t, pick(activeReg, map[string]int{"aaa-a": 2, "zzz-z": 1}), "zzz-z")

	// (4) Equal priority, ratio and active: node_id breaks the tie.
	tieReg := writeTestRemoteNodes(t, filepath.Join(dir, "tie"), []RemoteNodeEntry{
		lanNode(8, "zzz-same", 4, 0), lanNode(9, "aaa-same", 4, 0),
	})
	wantsNode(t, pick(tieReg, map[string]int{"zzz-same": 1, "aaa-same": 1}), "aaa-same")

	// (5) A full node is skipped for a healthier one, and the cap reported is the
	// operator's (up to 16), not a hard 2.
	capReg := writeTestRemoteNodes(t, filepath.Join(dir, "cap"), []RemoteNodeEntry{
		lanNode(10, "aaa-full", 2, 0), lanNode(11, "bbb-free", 8, 0),
	})
	got := wantsNode(t, pick(capReg, map[string]int{"aaa-full": 2, "bbb-free": 0}), "bbb-free")
	if got.MaxSlots != 8 {
		t.Fatalf("expected the configured 8-slot cap, got %d", got.MaxSlots)
	}

	// (6) Every node full: a clean lan_slots_full with the $0 helium fallback.
	allFull := pick(capReg, map[string]int{"aaa-full": 2, "bbb-free": 8})
	if allFull.Selected || allFull.Reason != SpilloverReasonLANSlotsFull || allFull.Fallback != "helium" {
		t.Fatalf("expected lan_slots_full, got %+v", allFull)
	}

	// (7) Per-node load read from runsDir metas, attributed by lan_node_id.
	runsDir := filepath.Join(dir, "runs")
	if err := os.MkdirAll(runsDir, 0o755); err != nil {
		t.Fatalf("mkdir %s: %v", runsDir, err)
	}
	writeTestRunMeta(t, runsDir, "run-a", "aaa-idle")
	writeTestRunMeta(t, runsDir, "run-b", "aaa-idle")
	writeTestRunMeta(t, runsDir, "run-c", "bbb-busy")
	byNode := CountActiveLANRunsByNode(runsDir, "")
	if byNode["aaa-idle"] != 2 || byNode["bbb-busy"] != 1 {
		t.Fatalf("CountActiveLANRunsByNode = %v", byNode)
	}
	diskReg := writeTestRemoteNodes(t, filepath.Join(dir, "disk"), []RemoteNodeEntry{
		lanNode(12, "aaa-idle", 4, 0), lanNode(13, "bbb-busy", 4, 0), lanNode(14, "ccc-free", 4, 0),
	})
	diskRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: diskReg,
		RunsDir:      runsDir,
		Role:         "pup",
		Label:        "docs-pass",
		ProbeFn:      healthy,
	})
	wantsNode(t, diskRes, "ccc-free")

	// (8) A run whose meta records no lan_node_id counts against every node, so
	// the cap still binds for metas written before wp-pi2.2.
	writeTestRunMeta(t, runsDir, "run-d", "")
	tightReg := writeTestRemoteNodes(t, filepath.Join(dir, "tight"), []RemoteNodeEntry{
		lanNode(15, "aaa-tight", 1, 0),
	})
	tight := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: tightReg,
		RunsDir:      runsDir,
		Role:         "pup",
		Label:        "docs-pass",
		ProbeFn:      healthy,
	})
	if tight.Selected || tight.Reason != SpilloverReasonLANSlotsFull {
		t.Fatalf("expected an unattributed run to bind the cap, got %+v", tight)
	}
}

func TestSelectLANComputeSpilloverNodePin(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{NodeID: "m4-pro-48g", Label: "M4 Pro 48GB", NodeClass: "lan_compute", BaseURL: "http://100.88.12.34:8086", MaxSlots: 4, Enabled: true},
		{NodeID: "runpod-5090", NodeClass: "rented_gpu", BaseURL: "https://pod.example.com", Enabled: true, SpendLocked: false},
		{NodeID: "off-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.50:8086", Enabled: false},
		{NodeID: "locked-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.51:8086", Enabled: true, SpendLocked: true},
	})
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	pinned := func(nodeID string) LANSpilloverResult {
		return SelectLANComputeSpillover(LANSpilloverRequest{
			RegistryPath: reg,
			Role:         "pup",
			Label:        "docs-pass",
			PinNodeID:    nodeID,
			ProbeFn:      healthy,
		})
	}

	cases := []struct{ nodeID, reason string }{
		{"ghost-node", SpilloverReasonNodeNotFound},
		{"runpod-5090", SpilloverReasonNodeNotLANCompute},
		{"off-node", SpilloverReasonNodeDisabled},
		{"locked-node", SpilloverReasonNodeSpendLocked},
	}
	for _, c := range cases {
		res := pinned(c.nodeID)
		if res.Selected || res.Reason != c.reason {
			t.Errorf("pin %q: reason = %q (selected=%v), want %q", c.nodeID, res.Reason, res.Selected, c.reason)
		}
		// A strict pin never silently spills onto another node or to helium.
		if res.Fallback != "" {
			t.Errorf("pin %q must not offer a fallback, got %q", c.nodeID, res.Fallback)
		}
		if res.Target != nil {
			t.Errorf("pin %q must not return a target, got %+v", c.nodeID, res.Target)
		}
	}

	ok := pinned("m4-pro-48g")
	if !ok.Selected || ok.Target == nil || ok.Target.NodeID != "m4-pro-48g" {
		t.Fatalf("expected the pinned node, got %+v", ok)
	}

	// The workload block still runs before a pin: a P0 label is refused.
	blocked := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "P0-hotfix",
		PinNodeID:    "m4-pro-48g",
		ProbeFn:      healthy,
	})
	if blocked.Selected || blocked.Reason != SpilloverReasonLANWorkloadBlocked {
		t.Fatalf("expected the workload block to win over a pin, got %+v", blocked)
	}

	// A pinned node that is unhealthy refuses without probing another node.
	down := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "docs-pass",
		PinNodeID:    "m4-pro-48g",
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return false, "connection refused"
		},
	})
	if down.Selected || down.Reason != SpilloverReasonLANUnreachable {
		t.Fatalf("expected lan_unreachable for the pinned node, got %+v", down)
	}
}

func TestLANM4CompatPrefersHistoricalNode(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }

	// Both nodes idle and equal priority: the alphabetical order would pick
	// "aaa-studio", so landing on m4-pro-48g proves the compat preference.
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{NodeID: "aaa-studio", NodeClass: "lan_compute", BaseURL: "http://192.168.1.21:8086", MaxSlots: 4, Enabled: true},
		{NodeID: LANM4CompatNodeID, Label: "M4 Pro 48GB", NodeClass: "lan_compute", BaseURL: "http://192.168.1.22:8086", MaxSlots: 4, Enabled: true},
	})
	sel := ParseComputeModelSelector("lan-m4")
	compat := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "docs-pass",
		PreferNodeID: sel.NodeID,
		ProbeFn:      healthy,
	})
	if !compat.Selected || compat.Target == nil || compat.Target.NodeID != LANM4CompatNodeID {
		t.Fatalf("lan-m4 must prefer %s, got %+v", LANM4CompatNodeID, compat)
	}
	pool := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		Role:         "pup",
		Label:        "docs-pass",
		ProbeFn:      healthy,
	})
	if !pool.Selected || pool.Target == nil || pool.Target.NodeID != "aaa-studio" {
		t.Fatalf("the lan pool must fall through to the least loaded node, got %+v", pool)
	}

	// The preferred node missing from the registry degrades to the pool, not a refusal.
	missing := writeTestRemoteNodes(t, filepath.Join(dir, "missing"), []RemoteNodeEntry{
		{NodeID: "aaa-studio", NodeClass: "lan_compute", BaseURL: "http://192.168.1.21:8086", MaxSlots: 4, Enabled: true},
	})
	fallback := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: missing,
		Role:         "pup",
		Label:        "docs-pass",
		PreferNodeID: LANM4CompatNodeID,
		ProbeFn:      healthy,
	})
	if !fallback.Selected || fallback.Target == nil || fallback.Target.NodeID != "aaa-studio" {
		t.Fatalf("a missing preferred node must fall through to the pool, got %+v", fallback)
	}

	// Preference leads over operator priority: "lan-m4" is an explicit caller
	// instruction, so it keeps reaching its historical node even at a lower
	// priority — that is the zero-breakage promise for existing lan-m4 callers.
	prioReg := writeTestRemoteNodes(t, filepath.Join(dir, "prio"), []RemoteNodeEntry{
		{NodeID: "aaa-studio", NodeClass: "lan_compute", BaseURL: "http://192.168.1.41:8086", MaxSlots: 4, Priority: 9, Enabled: true},
		{NodeID: LANM4CompatNodeID, Label: "M4 Pro 48GB", NodeClass: "lan_compute", BaseURL: "http://192.168.1.42:8086", MaxSlots: 4, Enabled: true},
	})
	prioRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: prioReg,
		Role:         "pup",
		Label:        "docs-pass",
		PreferNodeID: LANM4CompatNodeID,
		ProbeFn:      healthy,
	})
	if !prioRes.Selected || prioRes.Target == nil || prioRes.Target.NodeID != LANM4CompatNodeID {
		t.Fatalf("lan-m4 preference must lead over priority, got %+v", prioRes)
	}

	// ...but a full preferred node falls through instead of oversubscribing it.
	fullRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath:      prioReg,
		Role:              "pup",
		Label:             "docs-pass",
		PreferNodeID:      LANM4CompatNodeID,
		ActiveSlotsByNode: map[string]int{LANM4CompatNodeID: 4, "aaa-studio": 0},
		ProbeFn:           healthy,
	})
	if !fullRes.Selected || fullRes.Target == nil || fullRes.Target.NodeID != "aaa-studio" {
		t.Fatalf("a full preferred node must fall through to the pool, got %+v", fullRes)
	}
}

func TestSelectLANComputeSpilloverModelResolution(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{NodeID: "auto-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.31:8086", MaxSlots: 4, ModelID: "auto", Enabled: true},
		{NodeID: "cfg-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.32:8086", MaxSlots: 4, ModelID: "configured-model", Enabled: true},
	})
	selectOn := func(nodeID, explicit string, modelsFn func(string, string, string, time.Duration) []string) LANSpilloverResult {
		return SelectLANComputeSpillover(LANSpilloverRequest{
			RegistryPath:  reg,
			Role:          "pup",
			Label:         "docs-pass",
			PinNodeID:     nodeID,
			ExplicitModel: explicit,
			ModelsFn:      modelsFn,
			ProbeFn:       healthy,
		})
	}
	discovered := func(string, string, string, time.Duration) []string { return []string{"discovered-1", "discovered-2"} }
	neverCalled := func(string, string, string, time.Duration) []string {
		t.Error("discovery must not run when a model is already known")
		return nil
	}

	// (1) explicit "<selector>/<model>" wins over everything.
	if res := selectOn("auto-node", "explicit-model", neverCalled); !res.Selected || res.Target.ServedModel != "explicit-model" {
		t.Fatalf("explicit model must win, got %+v", res)
	}
	// (2) the node's configured model_id beats discovery.
	if res := selectOn("cfg-node", "", neverCalled); !res.Selected || res.Target.ServedModel != "configured-model" || res.Target.ConfiguredModelID != "configured-model" {
		t.Fatalf("configured model_id must beat discovery, got %+v", res)
	}
	// (3) model_id "auto" means discover from /v1/models.
	if res := selectOn("auto-node", "", discovered); !res.Selected || res.Target.ServedModel != "discovered-1" || res.Target.ConfiguredModelID != "" {
		t.Fatalf("discovery must fill an auto node, got %+v", res)
	}
	// (4) no model anywhere: the resolved route degrades cleanly, never to a token.
	if res := selectOn("auto-node", "", func(string, string, string, time.Duration) []string { return nil }); !res.Selected || res.Target.ServedModel != "" {
		t.Fatalf("expected an empty served model, got %+v", res)
	}
	if got := LANSpilloverResolvedModel("node:auto-node", ""); got != "node:auto-node/default" {
		t.Fatalf("resolved route = %q", got)
	}
	// Discovery never receives a credential it could log, and never sees the pin.
	if res := selectOn("auto-node", "", func(baseURL, token, nodeID string, timeout time.Duration) []string {
		if nodeID != "auto-node" {
			t.Errorf("discovery got nodeID %q", nodeID)
		}
		if timeout > LANM4ProbeTimeout {
			t.Errorf("discovery timeout %v exceeds the probe bound", timeout)
		}
		return []string{"m"}
	}); !res.Selected {
		t.Fatalf("expected selection, got %+v", res)
	}
}

func TestDiscoverLANNodeModels(t *testing.T) {
	ResetLANModelsCache()
	defer ResetLANModelsCache()

	secret := "tok_discover_secret"
	hits := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits++
		if r.URL.Path == "/redirect" {
			http.Redirect(w, r, "/v1/models", http.StatusFound)
			return
		}
		if r.URL.Path != "/v1/models" {
			http.NotFound(w, r)
			return
		}
		if r.Header.Get("Authorization") != "Bearer "+secret {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"data":[{"id":"qwen4-35b-a3b"},{"id":""},{"id":"llama-3.1-8b"}]}`))
	}))
	defer srv.Close()

	ids := DiscoverLANNodeModels(srv.URL, secret, "disc-node", time.Second)
	if len(ids) != 2 || ids[0] != "qwen4-35b-a3b" || ids[1] != "llama-3.1-8b" {
		t.Fatalf("discovery = %v", ids)
	}
	if hits != 1 {
		t.Fatalf("expected one request, got %d", hits)
	}
	// A second discovery is served from the per-node cache.
	if again := DiscoverLANNodeModels(srv.URL, secret, "disc-node", time.Second); len(again) != 2 || hits != 1 {
		t.Fatalf("cached discovery = %v (hits=%d)", again, hits)
	}
	// The cache holds parsed ids only: never the bearer token.
	lanModelsMu.Lock()
	cached := append([]string(nil), lanModelsCache["disc-node"].ids...)
	lanModelsMu.Unlock()
	for _, id := range cached {
		if strings.Contains(id, secret) {
			t.Fatalf("token cached: %v", cached)
		}
	}
	// An unauthorised probe is a failure: nothing is cached, so a retry re-probes.
	if bad := DiscoverLANNodeModels(srv.URL, "wrong-tok", "bad-node", time.Second); len(bad) != 0 {
		t.Fatalf("expected no ids on 401, got %v", bad)
	}
	lanModelsMu.Lock()
	_, cachedBad := lanModelsCache["bad-node"]
	lanModelsMu.Unlock()
	if cachedBad {
		t.Fatal("a failed discovery must never be cached")
	}
	if hits != 2 {
		t.Fatalf("expected the 401 to re-probe, hits=%d", hits)
	}
	// Redirects are refused, not followed (SSRF guard).
	if r := DiscoverLANNodeModels(srv.URL+"/redirect", secret, "redir", time.Second); len(r) != 0 {
		t.Fatalf("expected a refused redirect, got %v", r)
	}
	// The same SSRF guard as the health probe: a public host is never contacted.
	if pub := DiscoverLANNodeModels("http://8.8.8.8:8086", secret, "pub", time.Second); pub != nil {
		t.Fatalf("expected a public host to be refused, got %v", pub)
	}
	if meta := DiscoverLANNodeModels("http://169.254.169.254", secret, "meta", time.Second); meta != nil {
		t.Fatalf("expected the metadata endpoint to be refused, got %v", meta)
	}
}

// --- wp-pi2.2 security review regressions ----------------------------------

// Must-fix #1: priority "p0" and hard-blocked workload classes block on the Go
// howl side exactly like Python /api/runs/launch — an innocent label never
// overrides them — and the two-arg wrapper stays backwards compatible.
func TestIsLANComputeWorkloadBlockedFullPriorityAndClass(t *testing.T) {
	if ok, detail := IsLANComputeWorkloadBlockedFull("pup", "docs-pass", "p0", ""); !ok || detail != "priority:p0" {
		t.Fatalf("priority p0 must block, got %v %q", ok, detail)
	}
	if ok, _ := IsLANComputeWorkloadBlockedFull("pup", "docs-pass", "P0", ""); !ok {
		t.Fatal("priority p0 must be case-insensitive")
	}
	if ok, _ := IsLANComputeWorkloadBlockedFull("reviewer", "release-notes", " p0 ", ""); !ok {
		t.Fatal("a padded priority p0 must still block")
	}
	for _, wl := range []string{
		"security", "auth", "oauth", "billing", "payment", "stripe", "migration",
		"secret", "secrets", "credential", "credentials", "cve", "rbac",
		"tier-3", "tier_3", "tier3", "tier 3", "p0", "P0", " Security ",
	} {
		ok, detail := IsLANComputeWorkloadBlockedFull("pup", "docs-pass", "", wl)
		if !ok {
			t.Errorf("workload_class %q must block even with an innocent label", wl)
			continue
		}
		// Every value above is refused on the workload_class field itself.
		if !strings.HasPrefix(detail, "workload_class:") {
			t.Errorf("workload_class %q blocked with unexpected detail %q", wl, detail)
		}
	}
	if ok, detail := IsLANComputeWorkloadBlockedFull("pup", "docs-pass", "p2", "feature"); ok {
		t.Fatalf("a benign priority/class must pass, got %v %q", ok, detail)
	}
	// The kept two-arg wrapper behaves exactly as before.
	if ok, _ := IsLANComputeWorkloadBlocked("pup", "billing-fix"); !ok {
		t.Error("the wrapper must still block a billing label")
	}
	if ok, _ := IsLANComputeWorkloadBlocked("pup", "authoring-docs"); ok {
		t.Error("the wrapper must pass a benign label")
	}
}

// Must-fix #1 at the selection level: SelectLANComputeSpillover honours the
// new request fields, and the block runs before any probe.
func TestSelectLANComputeSpilloverBlocksPriorityAndWorkloadClass(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{NodeID: "m4-pro-48g", Label: "M4 Pro 48GB", NodeClass: "lan_compute", BaseURL: "http://100.88.12.34:8086", MaxSlots: 4, Enabled: true},
	})
	screaming := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
		t.Error("the probe must not run for a blocked workload")
		return true, ""
	}
	cases := []struct {
		name          string
		priority      string
		workloadClass string
	}{
		{"priority-p0", "p0", ""},
		{"priority-padded-P0", " P0 ", ""},
		{"class-billing", "", "billing"},
		{"class-security", "", "security"},
		{"class-tier3", "", "tier3"},
		{"class-credential", "", "credential"},
	}
	for _, c := range cases {
		res := SelectLANComputeSpillover(LANSpilloverRequest{
			RegistryPath:  reg,
			Role:          "pup",
			Label:         "docs-pass", // innocent label: priority/class must still block
			Priority:      c.priority,
			WorkloadClass: c.workloadClass,
			ProbeFn:       screaming,
		})
		if res.Selected || res.Reason != SpilloverReasonLANWorkloadBlocked {
			t.Errorf("%s: expected workload_blocked, got %+v", c.name, res)
		}
		if res.Fallback != "helium" {
			t.Errorf("%s: expected the $0 helium fallback, got %q", c.name, res.Fallback)
		}
	}
	// A benign priority/class still routes to the node.
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	ok := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg, Role: "pup", Label: "docs-pass",
		Priority: "p2", WorkloadClass: "feature", ProbeFn: healthy,
	})
	if !ok.Selected {
		t.Fatalf("a benign priority/class must route, got %+v", ok)
	}
}

// Must-fix #3: the lan / lan-m4 pool filter skips spend-locked nodes too —
// not only the explicit-pin path.
func TestSelectLANComputeSpilloverPoolSkipsSpendLocked(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	nodes := []RemoteNodeEntry{
		// Ranks first by priority but must never be picked.
		{NodeID: "aaa-locked", NodeClass: "lan_compute", BaseURL: "http://192.168.1.61:8086", MaxSlots: 4, Priority: 9, Enabled: true, SpendLocked: true},
		{NodeID: "mmm-free", NodeClass: "lan_compute", BaseURL: "http://192.168.1.62:8086", MaxSlots: 4, Enabled: true},
	}
	mixed := writeTestRemoteNodes(t, filepath.Join(dir, "mixed"), nodes)

	// (1) Plain "lan" pool: the locked node is skipped even at top priority.
	wantsNode(t, SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: mixed, Role: "pup", Label: "docs-pass", ProbeFn: healthy,
	}), "mmm-free")

	// (2) Deprecated "lan-m4" preference does not resurrect a locked node.
	wantsNode(t, SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: mixed, Role: "pup", Label: "docs-pass",
		PreferNodeID: "aaa-locked", ProbeFn: healthy,
	}), "mmm-free")

	// (3) A locked node alone: a clean no_enabled_lan_node with $0 helium fallback.
	onlyLocked := writeTestRemoteNodes(t, filepath.Join(dir, "locked"), []RemoteNodeEntry{
		{NodeID: "aaa-locked", NodeClass: "lan_compute", BaseURL: "http://192.168.1.61:8086", MaxSlots: 4, Enabled: true, SpendLocked: true},
	})
	res := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: onlyLocked, Role: "pup", Label: "docs-pass", ProbeFn: healthy,
	})
	if res.Selected || res.Reason != SpilloverReasonNoEnabledLANNode || res.Fallback != "helium" {
		t.Fatalf("expected no_enabled_lan_node with helium, got %+v", res)
	}
}

// Should-fix #4: a discovered /v1/models id is untrusted server output; only
// the strict safe-model charset survives (whitespace, newlines, control
// characters, leading dash and over-long ids are all skipped).
func TestDiscoverLANNodeModelsRejectsUnsafeIDs(t *testing.T) {
	ResetLANModelsCache()
	defer ResetLANModelsCache()

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusOK)
		// The \n / \u0000 escapes are decoded by the JSON parser into real
		// newline / NUL characters inside the ids below.
		_, _ = w.Write([]byte("{\"data\":[" +
			"{\"id\":\"qwen\\n4\"}," +
			"{\"id\":\"-leading-dash\"}," +
			"{\"id\":\"has space\"}," +
			"{\"id\":\"trail\\n\"}," +
			"{\"id\":\"ctrl\\u0000x\"}," +
			"{\"id\":\"" + strings.Repeat("x", 129) + "\"}," +
			"{\"id\":\"good-model_1:q4/v2\"}]}"))
	}))
	defer srv.Close()

	ids := DiscoverLANNodeModels(srv.URL, "tok", "unsafe-node", time.Second)
	if len(ids) != 1 || ids[0] != "good-model_1:q4/v2" {
		t.Fatalf("expected only the safe id, got %q", ids)
	}
	// The cache holds the filtered ids only: nothing unsafe is ever replayed.
	lanModelsMu.Lock()
	cached := append([]string(nil), lanModelsCache["unsafe-node"].ids...)
	lanModelsMu.Unlock()
	if len(cached) != 1 || cached[0] != "good-model_1:q4/v2" {
		t.Fatalf("cache = %q", cached)
	}
}

// Should-fix #5 + defence in depth: a node whose discovery yields no usable
// model id still routes, but the result carries a concise warning; and a
// hostile ModelsFn id never becomes the served model.
func TestSelectLANComputeSpilloverDiscoveryWarningAndUnsafeModelsFn(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	dir := t.TempDir()
	healthy := func(baseURL, bearerToken string, timeout time.Duration) (bool, string) { return true, "" }
	reg := writeTestRemoteNodes(t, dir, []RemoteNodeEntry{
		{NodeID: "auto-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.71:8086", MaxSlots: 4, ModelID: "auto", Enabled: true},
	})
	pinAuto := func(modelsFn func(string, string, string, time.Duration) []string) LANSpilloverResult {
		return SelectLANComputeSpillover(LANSpilloverRequest{
			RegistryPath: reg, Role: "pup", Label: "docs-pass",
			PinNodeID: "auto-node", ModelsFn: modelsFn, ProbeFn: healthy,
		})
	}

	// (1) Discovery finds nothing: the route selects without a served model
	// and warns about it.
	res := pinAuto(func(string, string, string, time.Duration) []string { return nil })
	if !res.Selected || res.Target.ServedModel != "" {
		t.Fatalf("expected a served-model-less selection, got %+v", res)
	}
	if len(res.Warnings) != 1 || !strings.Contains(res.Warnings[0], "/v1/models") {
		t.Fatalf("expected one discovery warning, got %v", res.Warnings)
	}

	// (2) A hostile ModelsFn cannot smuggle an unsafe id into the route.
	res2 := pinAuto(func(string, string, string, time.Duration) []string {
		return []string{"bad id\n", "-dash", "ctrl\u0000x"}
	})
	if !res2.Selected || res2.Target.ServedModel != "" {
		t.Fatalf("unsafe discovered ids must not become the served model, got %+v", res2.Target)
	}
	if len(res2.Warnings) != 1 {
		t.Fatalf("expected the discovery warning, got %v", res2.Warnings)
	}

	// (3) A configured model_id needs no discovery and no warning.
	cfgReg := writeTestRemoteNodes(t, filepath.Join(dir, "cfg"), []RemoteNodeEntry{
		{NodeID: "cfg-node", NodeClass: "lan_compute", BaseURL: "http://192.168.1.72:8086", MaxSlots: 4, ModelID: "configured-model", Enabled: true},
	})
	cfg := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: cfgReg, Role: "pup", Label: "docs-pass", PinNodeID: "cfg-node",
		ModelsFn: func(string, string, string, time.Duration) []string {
			t.Error("discovery must not run when a model is already known")
			return nil
		},
		ProbeFn: healthy,
	})
	if !cfg.Selected || cfg.Target.ServedModel != "configured-model" || len(cfg.Warnings) != 0 {
		t.Fatalf("a configured model must route silently, got %+v", cfg)
	}
}

// Must-fix #2 at the Run() level: a strict "node:<id>" pin refused by the
// registry (spend-locked / unknown) stops the launch with exit code 2 and
// NEVER spills onto $0 helium or any other model — the worker (CCR) must not
// run at all.
func TestRunNodePinRefusalNeverSpillsToHelium(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
	// newBasaltRunEnv points WOLFEPACK_REMOTE_NODES_PATH at tmp/remote-nodes.json.
	writeTestRemoteNodes(t, tmp, []RemoteNodeEntry{
		{NodeID: "locked-node", Label: "Locked", NodeClass: "lan_compute", BaseURL: "http://192.168.1.81:8086", MaxSlots: 4, Enabled: true, SpendLocked: true},
	})

	cases := []struct{ model, reason string }{
		{"node:locked-node", SpilloverReasonNodeSpendLocked},
		{"node:missing-node", SpilloverReasonNodeNotFound},
	}
	for _, c := range cases {
		t.Run(c.model, func(t *testing.T) {
			res, err := Run(Options{
				Model:       c.model,
				Role:        "pup",
				Task:        "pin refusal must never spill: " + c.reason,
				Cwd:         tmp,
				RunID:       "run-pin-" + strings.ReplaceAll(c.reason, "_", "-"),
				RunsDir:     runsDir,
				ClaudeHome:  filepath.Dir(cfgPath),
				WolfedenCfg: cfgPath,
				CCRBinary:   poisonCCR,
			})
			if err == nil {
				t.Fatal("expected a clean refusal error for the pinned node")
			}
			if res.ExitCode != 2 {
				t.Errorf("exit code = %d, want 2", res.ExitCode)
			}
			if !strings.Contains(err.Error(), c.reason) {
				t.Errorf("error %q must name %q", err, c.reason)
			}
			if !strings.Contains(err.Error(), "never falls back") {
				t.Errorf("error %q must state that a pin never falls back", err)
			}
			// NEVER spills to helium: the worker (CCR) must not run at all.
			if _, statErr := os.Stat(ccrMarker); statErr == nil {
				t.Error("a refused node:<id> pin must never reach the worker/CCR")
			}
		})
	}
}

// Must-fix #1 at the Run() level: the WOLFEPACK_PRIORITY /
// WOLFEPACK_WORKLOAD_CLASS env parity with Python /api/runs/launch blocks a
// $0 lan_compute launch even with an innocent label. The hermetic env disables
// agy, so the $0 helium fallback is unavailable and the run fails closed
// (exit 2) instead of ever routing to a LAN node or reaching the CCR worker.
func TestRunEnvPriorityAndWorkloadClassBlockLANCompute(t *testing.T) {
	ResetLANCircuitBreaker()
	defer ResetLANCircuitBreaker()

	tmp, runsDir, cfgPath := newBasaltRunEnv(t)
	poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
	// A healthy, enabled node: if the env block ever regresses, the run would
	// select it — which is exactly what these cases must never see.
	writeTestRemoteNodes(t, tmp, []RemoteNodeEntry{
		{NodeID: "healthy-node", Label: "Healthy", NodeClass: "lan_compute", BaseURL: "http://192.168.1.91:8086", MaxSlots: 4, Enabled: true},
	})

	cases := []struct {
		name          string
		model         string
		priority      string
		workloadClass string
	}{
		{"lan-pool-p0", "lan", "p0", ""},
		{"lan-pool-billing", "lan", "", "billing"},
		{"node-pin-p0", "node:healthy-node", "p0", ""},
		{"node-pin-security", "node:healthy-node", "", "security"},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			t.Setenv("WOLFEPACK_PRIORITY", c.priority)
			t.Setenv("WOLFEPACK_WORKLOAD_CLASS", c.workloadClass)
			res, err := Run(Options{
				Model:       c.model,
				Role:        "pup",
				Label:       "docs-pass", // innocent label: priority/class must still block
				Task:        "innocent docs task " + c.name,
				Cwd:         tmp,
				RunID:       "run-env-block-" + c.name,
				RunsDir:     runsDir,
				ClaudeHome:  filepath.Dir(cfgPath),
				WolfedenCfg: cfgPath,
				CCRBinary:   poisonCCR,
			})
			if err == nil {
				t.Fatal("expected the blocked workload to fail closed")
			}
			if res.ExitCode != 2 {
				t.Errorf("exit code = %d, want 2", res.ExitCode)
			}
			if !strings.Contains(err.Error(), SpilloverReasonLANWorkloadBlocked) {
				t.Errorf("error %q must name the workload-block reason", err)
			}
			if _, statErr := os.Stat(ccrMarker); statErr == nil {
				t.Error("a blocked workload must never reach the worker/CCR")
			}
		})
	}
}
