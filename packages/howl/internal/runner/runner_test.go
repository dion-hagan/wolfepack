package runner

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestResolveModel2026Frontier(t *testing.T) {
	cases := map[string]string{
		"deepseek":               "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
		"glm":                    "OpenRouter/z-ai/glm-5.3-flash[1m]",
		"glm-pro":                "OpenRouter/z-ai/glm-5.4",
		"antigravity-pro":        "OpenRouter/google/gemini-4-neon",
		"antigravity-flash":      "OpenRouter/google/gemini-4-argon",
		"antigravity-flash-lite": "OpenRouter/google/gemini-4-hydrogen",
		"codex-gpt":              "OpenRouter/openai/gpt-6.2-sol",
		"codex-mini":             "OpenRouter/openai/gpt-6-luna",
		"local-vllm":             "vLLM/qwen4-35b-a3b",
		"local-qwen":             "ollama/qwen4:35b-a3b",
		"OpenRouter/x-ai/grok-4.7": "OpenRouter/x-ai/grok-4.7",
	}
	for in, want := range cases {
		if !IsValidModel(in) {
			t.Fatalf("expected IsValidModel(%q) = true", in)
		}
		if got := ResolveModel(in); got != want {
			t.Errorf("ResolveModel(%q) = %q, want %q", in, got, want)
		}
	}
	if IsValidModel("invalid model space") {
		t.Errorf("expected invalid model string to be rejected")
	}
}

func TestApplyGuardrailsLowSpendAndMaintenance(t *testing.T) {
	// Reviewer in low-spend routes to glm-pro + plan with contract.
	dec, err := ApplyGuardrails("deepseek", "acceptEdits", "reviewer", "Review PR", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "glm-pro" || dec.PermissionMode != "plan" {
		t.Fatalf("expected glm-pro/plan for reviewer, got %s/%s", dec.Model, dec.PermissionMode)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND REVIEWER CONTRACT") {
		t.Fatalf("missing reviewer contract: %q", dec.PromptPrefix)
	}

	// Non-plan Qwen4 build in low-spend redirects to deepseek.
	dec, err = ApplyGuardrails("local-vllm", "acceptEdits", "pup", "Build parser", true, false, true, false)
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if dec.Model != "deepseek" {
		t.Fatalf("expected qwen4 build redirect to deepseek, got %s", dec.Model)
	}
	if !strings.Contains(dec.PromptPrefix, "LOW-SPEND BUILDER GUARDRAIL") {
		t.Fatalf("missing builder guardrail: %q", dec.PromptPrefix)
	}

	// Maintenance mode blocks normal task runs unless ForceModel is set or role/label is incident-watch.
	_, err = ApplyGuardrails("deepseek", "acceptEdits", "pup", "Add feature", true, false, true, true)
	if err == nil {
		t.Fatalf("expected maintenance mode error for feature task")
	}
	dec, err = ApplyGuardrails("deepseek", "plan", "pup", "incident-watch alert", true, false, true, true)
	if err != nil {
		t.Fatalf("expected incident-watch to be permitted in maintenance mode: %v", err)
	}
}

func TestStreamLineWritesMetaAndEventsJSONL(t *testing.T) {
	dir := t.TempDir()
	metaPath := filepath.Join(dir, "test-run.meta.json")
	eventsPath := filepath.Join(dir, "test-run.events.jsonl")
	meta := &Meta{
		RunID:     "test-run",
		Label:     "Smoke test",
		Model:     "deepseek",
		Status:    "running",
		StartedAt: isoNow(),
	}
	if err := writeMeta(metaPath, meta); err != nil {
		t.Fatal(err)
	}
	state := &streamState{}

	handleStreamLine(`{"type":"assistant","session_id":"sess-123","message":{"content":[{"type":"text","text":"Working..."}]}}`, metaPath, eventsPath, meta, state)
	handleStreamLine(`{"type":"result","subtype":"success","session_id":"sess-123","result":"All tests passed.","total_cost_usd":0.012,"num_turns":3,"duration_ms":1500,"is_error":false}`, metaPath, eventsPath, meta, state)

	if meta.SessionID == nil || *meta.SessionID != "sess-123" {
		t.Fatalf("expected session_id sess-123, got %v", meta.SessionID)
	}
	if state.finalResultText != "All tests passed." {
		t.Fatalf("unexpected finalResultText: %q", state.finalResultText)
	}
	evData, err := os.ReadFile(eventsPath)
	if err != nil {
		t.Fatal(err)
	}
	lines := strings.Split(strings.TrimSpace(string(evData)), "\n")
	if len(lines) != 2 {
		t.Fatalf("expected 2 NDJSON lines, got %d", len(lines))
	}
	metaBytes, err := os.ReadFile(metaPath)
	if err != nil {
		t.Fatal(err)
	}
	var loaded Meta
	if err := json.Unmarshal(metaBytes, &loaded); err != nil {
		t.Fatal(err)
	}
	if loaded.Usage["total_cost_usd"] != 0.012 {
		t.Fatalf("expected total_cost_usd 0.012 in meta, got %v", loaded.Usage["total_cost_usd"])
	}
}
