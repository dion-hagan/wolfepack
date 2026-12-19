package hardware

import (
	"strings"
	"testing"
)

// After the Ollama removal every recommendation slot must point at the
// Basalt/vLLM local routes, never at an ollama/* or local-qwen model.
func TestRecommendPrefersBasaltAndNeverOllama(t *testing.T) {
	// Scout: local Basalt on a >=20 GB GPU, qwen4 (OpenRouter) below it.
	if rec := Recommend(Specs{VRAMGB: 24}, "medium", "claude", 20); !strings.HasPrefix(rec.Slots["scout"], "local-basalt") {
		t.Errorf("expected a local-basalt scout at 24 GB VRAM, got %q", rec.Slots["scout"])
	}
	rec := Recommend(Specs{VRAMGB: 15}, "medium", "claude", 20)
	if !strings.HasPrefix(rec.Slots["scout"], "qwen4") {
		t.Errorf("expected a qwen4 scout at 15 GB VRAM, got %q", rec.Slots["scout"])
	}
	// The default hybrid pack routes Pups through qwen4 -> deepseek -> glm.
	pup := rec.Slots["pup"]
	if !strings.HasPrefix(pup, "qwen4") {
		t.Errorf("expected the pup slot to lead with qwen4, got %q", pup)
	}
	if !strings.Contains(pup, "deepseek") || !strings.Contains(pup, "glm") {
		t.Errorf("expected the pup slot to carry the deepseek/glm fallbacks, got %q", pup)
	}

	// local_only slots prefer Basalt and never mention Ollama, at any VRAM.
	for _, vram := range []int{8, 15, 20, 24, 32} {
		rec := Recommend(Specs{VRAMGB: vram}, "medium", "local_only", 0)
		for slot, model := range rec.Slots {
			lower := strings.ToLower(model)
			if strings.Contains(lower, "ollama") || strings.Contains(lower, "local-qwen") {
				t.Errorf("local_only %s slot at %d GB VRAM still references Ollama: %q", slot, vram, model)
			}
		}
		if !strings.HasPrefix(rec.Slots["alpha"], "local-basalt") {
			t.Errorf("expected a local-basalt alpha at %d GB VRAM, got %q", vram, rec.Slots["alpha"])
		}
	}
}
