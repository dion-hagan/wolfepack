package runner

import (
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestIsBasaltEndpointURL(t *testing.T) {
	t.Setenv("WOLFEPACK_BASALT_URL", "")
	t.Setenv("BASALT_URL", "")

	cases := []struct {
		raw  string
		want bool
	}{
		{"http://127.0.0.1:8085", true},
		{"http://127.0.0.1:8085/v1", true},
		{"http://localhost:8085/v1/models", true},
		{"127.0.0.1:8085", true},
		{"http://127.0.0.1:8100/v1", false},
		{"http://127.0.0.1:3456", false},
		{"https://openrouter.ai/api/v1", false},
		{"", false},
	}
	for _, tc := range cases {
		if got := IsBasaltEndpointURL(tc.raw); got != tc.want {
			t.Errorf("IsBasaltEndpointURL(%q) = %v, want %v", tc.raw, got, tc.want)
		}
	}

	t.Setenv("WOLFEPACK_BASALT_URL", "http://192.168.1.99:9095/v1")
	if !IsBasaltEndpointURL("http://192.168.1.99:9095/v1/chat/completions") {
		t.Errorf("expected custom WOLFEPACK_BASALT_URL host:port to match as Basalt endpoint")
	}
	if IsBasaltEndpointURL("http://192.168.1.99:8100/v1") {
		t.Errorf("expected non-matching port on custom host not to match as Basalt endpoint")
	}
}

func TestNormalizeBasaltModelID(t *testing.T) {
	cases := []struct {
		name               string
		raw                string
		requestedModel     string
		resolvedModel      string
		providerOrEndpoint string
		want               string
	}{
		{
			name:           "bare qwen4 on local-basalt gets basalt prefix",
			raw:            "qwen4-35b-a3b",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/qwen4-35b-a3b",
			want:           "basalt/qwen4-35b-a3b",
		},
		{
			name:           "bare qwen4 with only requested local-basalt",
			raw:            "qwen4-35b-a3b",
			requestedModel: "local-basalt",
			want:           "basalt/qwen4-35b-a3b",
		},
		{
			name:           "preserves non-qwen model suffix served by basalt",
			raw:            "mistral-5-nano",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/qwen4-35b-a3b",
			want:           "basalt/mistral-5-nano",
		},
		{
			name:           "already lowercase basalt prefix preserved",
			raw:            "basalt/Qwen4-35B-A3B-NVFP4",
			requestedModel: "local-basalt",
			want:           "basalt/Qwen4-35B-A3B-NVFP4",
		},
		{
			name:           "mixed case Basalt prefix normalized to lowercase basalt/",
			raw:            "Basalt/qwen4-35b-a3b",
			requestedModel: "local-basalt",
			want:           "basalt/qwen4-35b-a3b",
		},
		{
			name:               "basalt :8085 endpoint normalizes bare model id",
			raw:                "qwen4-35b-a3b",
			providerOrEndpoint: "http://127.0.0.1:8085/v1",
			want:               "basalt/qwen4-35b-a3b",
		},
		{
			name:               "basalt provider name normalizes bare model id",
			raw:                "gemma-4-27b",
			providerOrEndpoint: "Basalt",
			want:               "basalt/gemma-4-27b",
		},
		{
			name:           "alias local-basalt normalizes to resolved basalt route",
			raw:            "local-basalt",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/mistral-5-nano",
			want:           "basalt/mistral-5-nano",
		},
		{
			name:           "local-vllm bare qwen4 stays untouched",
			raw:            "qwen4-35b-a3b",
			requestedModel: "local-vllm",
			resolvedModel:  "vLLM/qwen4-35b-a3b",
			want:           "qwen4-35b-a3b",
		},
		{
			name:           "genuine cloud mismatch claude-opus is preserved",
			raw:            "claude-opus-4-6",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/qwen4-35b-a3b",
			want:           "claude-opus-4-6",
		},
		{
			name:           "genuine OpenRouter mismatch is preserved",
			raw:            "OpenRouter/deepseek/deepseek-v4.1-flash",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/qwen4-35b-a3b",
			want:           "OpenRouter/deepseek/deepseek-v4.1-flash",
		},
		{
			name:           "synthetic model ignored",
			raw:            "<synthetic>",
			requestedModel: "local-basalt",
			resolvedModel:  "basalt/qwen4-35b-a3b",
			want:           "",
		},
		{
			name:               "leaked basalt endpoint vetoed for known OpenRouter platform",
			raw:                "deepseek-v3.2",
			requestedModel:     "qwen4",
			resolvedModel:      "OpenRouter/qwen/qwen4-35b-a3b",
			providerOrEndpoint: "http://127.0.0.1:8085/v1",
			want:               "deepseek-v3.2",
		},
		{
			name:               "leaked basalt endpoint vetoed for local-vllm platform",
			raw:                "qwen4-35b-a3b",
			requestedModel:     "local-vllm",
			resolvedModel:      "vLLM/qwen4-35b-a3b",
			providerOrEndpoint: "http://127.0.0.1:8085/v1",
			want:               "qwen4-35b-a3b",
		},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := NormalizeBasaltModelID(tc.raw, tc.requestedModel, tc.resolvedModel, tc.providerOrEndpoint)
			if got != tc.want {
				t.Errorf("NormalizeBasaltModelID(%q, %q, %q, %q) = %q, want %q",
					tc.raw, tc.requestedModel, tc.resolvedModel, tc.providerOrEndpoint, got, tc.want)
			}
		})
	}
}

func TestHandleStreamLineNormalizesBasaltActualModelInMeta(t *testing.T) {
	t.Setenv("ANTHROPIC_BASE_URL", "")
	t.Setenv("OPENAI_BASE_URL", "")

	runCase := func(t *testing.T, meta *Meta, lines []string, wantActual string) {
		t.Helper()
		dir := t.TempDir()
		metaPath := filepath.Join(dir, "run.meta.json")
		eventsPath := filepath.Join(dir, "run.events.jsonl")
		if err := writeMeta(metaPath, meta); err != nil {
			t.Fatalf("writeMeta: %v", err)
		}
		state := newStreamState()
		state.startTime = time.Now()
		state.progressWriter = io.Discard
		for _, line := range lines {
			handleStreamLine(line, metaPath, eventsPath, meta, state)
		}
		raw, err := os.ReadFile(metaPath)
		if err != nil {
			t.Fatalf("ReadFile meta: %v", err)
		}
		var loaded Meta
		if err := json.Unmarshal(raw, &loaded); err != nil {
			t.Fatalf("Unmarshal meta: %v", err)
		}
		if loaded.ActualModel != wantActual {
			t.Errorf("meta.json actual_model = %q, want %q", loaded.ActualModel, wantActual)
		}
	}

	t.Run("local-basalt bare qwen4 normalized to basalt/qwen4-35b-a3b", func(t *testing.T) {
		meta := &Meta{RunID: "r1", Model: "local-basalt", ResolvedModel: "basalt/qwen4-35b-a3b", Status: "running"}
		runCase(t, meta, []string{
			`{"type":"system","subtype":"init","session_id":"s1","model":"qwen4-35b-a3b"}`,
			`{"type":"assistant","message":{"id":"m1","model":"qwen4-35b-a3b","role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":10,"output_tokens":5}}}`,
		}, "basalt/qwen4-35b-a3b")
	})

	t.Run("local-basalt alternate model suffix preserved", func(t *testing.T) {
		meta := &Meta{RunID: "r2", Model: "local-basalt", ResolvedModel: "basalt/qwen4-35b-a3b", Status: "running"}
		runCase(t, meta, []string{
			`{"type":"assistant","message":{"id":"m1","model":"mistral-5-nano","role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":10,"output_tokens":5}}}`,
		}, "basalt/mistral-5-nano")
	})

	t.Run("local-vllm bare qwen4 is not prefixed with basalt", func(t *testing.T) {
		meta := &Meta{RunID: "r3", Model: "local-vllm", ResolvedModel: "vLLM/qwen4-35b-a3b", Status: "running"}
		runCase(t, meta, []string{
			`{"type":"assistant","message":{"id":"m1","model":"qwen4-35b-a3b","role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":10,"output_tokens":5}}}`,
		}, "qwen4-35b-a3b")
	})

	t.Run("genuine cloud mismatch overrides init hint without basalt prefix", func(t *testing.T) {
		meta := &Meta{RunID: "r4", Model: "local-basalt", ResolvedModel: "basalt/qwen4-35b-a3b", Status: "running"}
		runCase(t, meta, []string{
			`{"type":"system","subtype":"init","session_id":"s4","model":"qwen4-35b-a3b"}`,
			`{"type":"assistant","message":{"id":"m1","model":"claude-sonnet-4-5","role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":10,"output_tokens":5}}}`,
		}, "claude-sonnet-4-5")
	})

	t.Run("basalt :8085 ANTHROPIC_BASE_URL normalizes bare model", func(t *testing.T) {
		t.Setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:8085/v1")
		meta := &Meta{RunID: "r5", Model: "qwen4-35b-a3b", ResolvedModel: "qwen4-35b-a3b", Status: "running"}
		runCase(t, meta, []string{
			`{"type":"assistant","message":{"id":"m1","model":"qwen4-35b-a3b","role":"assistant","content":[{"type":"text","text":"ok"}],"usage":{"input_tokens":10,"output_tokens":5}}}`,
		}, "basalt/qwen4-35b-a3b")
	})
}
