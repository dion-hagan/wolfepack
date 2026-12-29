package runner

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func writeTestRemoteNodes(t *testing.T, dir string, nodes []RemoteNodeEntry) string {
	t.Helper()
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

	// Enabled lan_compute with max_slots=8 must still be capped at 2.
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
	for _, id := range []string{"run-lan-1", "run-lan-2"} {
		meta := map[string]interface{}{
			"run_id": id,
			"model":  "lan-m4",
			"status": "running",
			"pid":    os.Getpid(),
		}
		b, _ := json.Marshal(meta)
		if err := os.WriteFile(filepath.Join(runsDir, id+".meta.json"), b, 0o644); err != nil {
			t.Fatal(err)
		}
	}
	if got := CountActiveLANM4Runs(runsDir, ""); got != 2 {
		t.Fatalf("CountActiveLANM4Runs = %d, want 2", got)
	}
	fullRes := SelectLANComputeSpillover(LANSpilloverRequest{
		RegistryPath: reg,
		RunsDir:      runsDir,
		Role:         "pup",
		Label:        "ui-polish",
		ProbeFn: func(baseURL, bearerToken string, timeout time.Duration) (bool, string) {
			return true, ""
		},
	})
	if fullRes.Selected || fullRes.Reason != SpilloverReasonLANSlotsFull || fullRes.Fallback != "helium" {
		t.Fatalf("expected lan_slots_full fallback to helium, got %+v", fullRes)
	}

	// With 1 active slot and valid token env, selection succeeds with cap=2.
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
	if okRes.Target.MaxSlots != 2 || okRes.Target.BearerToken != secret || !strings.HasPrefix(okRes.Target.TokenFingerprint, "sha256:") {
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
