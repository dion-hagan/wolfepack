package runner

import (
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func TestEstimatePupContextTokens(t *testing.T) {
	dir := t.TempDir()

	// ~20KB file -> ~5000 tokens
	smallFile := filepath.Join(dir, "small.go")
	if err := os.WriteFile(smallFile, []byte(strings.Repeat("a", 20000)), 0o644); err != nil {
		t.Fatal(err)
	}
	// ~200KB file -> ~50000 tokens
	bigFile := filepath.Join(dir, "big.py")
	if err := os.WriteFile(bigFile, []byte(strings.Repeat("b", 200000)), 0o644); err != nil {
		t.Fatal(err)
	}

	t.Run("plain prompt includes overhead only", func(t *testing.T) {
		est := EstimatePupContextTokens("hello world!", dir)
		if est.PromptTokens != 3 {
			t.Errorf("PromptTokens = %d, want 3", est.PromptTokens)
		}
		if est.OverheadTokens != DefaultToolLoopOverheadTokens {
			t.Errorf("OverheadTokens = %d, want %d", est.OverheadTokens, DefaultToolLoopOverheadTokens)
		}
		if est.ReferencedFilesTokens != 0 || len(est.ReferencedFiles) != 0 {
			t.Errorf("unexpected file tokens: %+v", est)
		}
		if est.TotalTokens != 3+DefaultToolLoopOverheadTokens {
			t.Errorf("TotalTokens = %d, want %d", est.TotalTokens, 3+DefaultToolLoopOverheadTokens)
		}
	})

	t.Run("whole-file relative and absolute refs deduplicated", func(t *testing.T) {
		prompt := fmt.Sprintf("Read small.go and %s and missing.py and small.go again", smallFile)
		est := EstimatePupContextTokens(prompt, dir)
		if len(est.ReferencedFiles) != 1 {
			t.Errorf("ReferencedFiles = %v, want 1 deduplicated entry", est.ReferencedFiles)
		}
		if est.ReferencedFilesTokens != 5000 {
			t.Errorf("ReferencedFilesTokens = %d, want 5000", est.ReferencedFilesTokens)
		}
	})

	t.Run("line ranges estimate 15 tokens per line instead of whole file", func(t *testing.T) {
		prompt1 := "Inspect `big.py:10-29` carefully."
		est1 := EstimatePupContextTokens(prompt1, dir)
		// 20 lines * 15 = 300 tokens
		if est1.ReferencedFilesTokens != 300 {
			t.Errorf("colon range tokens = %d, want 300", est1.ReferencedFilesTokens)
		}

		prompt2 := "Inspect `big.py#L100-L119` carefully."
		est2 := EstimatePupContextTokens(prompt2, dir)
		if est2.ReferencedFilesTokens != 300 {
			t.Errorf("#L range tokens = %d, want 300", est2.ReferencedFilesTokens)
		}

		// Whole-file big.py exceeds 48k guardrail.
		promptWhole := "Read big.py in full."
		estWhole := EstimatePupContextTokens(promptWhole, dir)
		if estWhole.ReferencedFilesTokens != 50000 {
			t.Errorf("whole-file tokens = %d, want 50000", estWhole.ReferencedFilesTokens)
		}
	})

	t.Run("directories matching extension are ignored", func(t *testing.T) {
		fakeDir := filepath.Join(dir, "pkg.go")
		if err := os.MkdirAll(fakeDir, 0o755); err != nil {
			t.Fatal(err)
		}
		est := EstimatePupContextTokens("Check pkg.go", dir)
		if len(est.ReferencedFiles) != 0 || est.ReferencedFilesTokens != 0 {
			t.Errorf("directory must be ignored, got %+v", est)
		}
	})

	t.Run("path containment rejects files outside cwd and open line ranges match python", func(t *testing.T) {
		outsideDir := t.TempDir()
		outsideFile := filepath.Join(outsideDir, "secret.py")
		if err := os.WriteFile(outsideFile, []byte(strings.Repeat("z", 220000)), 0o644); err != nil {
			t.Fatal(err)
		}
		estOut := EstimatePupContextTokens(fmt.Sprintf("Inspect %s and ../secret.py", outsideFile), dir)
		if len(estOut.ReferencedFiles) != 0 || estOut.ReferencedFilesTokens != 0 {
			t.Errorf("files outside cwd must be ignored, got %+v", estOut)
		}

		// Open single-line reference (:10 -> 41 lines * 15 = 615 tokens, matching Python)
		estOpen := EstimatePupContextTokens("Look at big.py:10", dir)
		if estOpen.ReferencedFilesTokens != 615 {
			t.Errorf("open line ref tokens = %d, want 615", estOpen.ReferencedFilesTokens)
		}
	})
}

func TestEvaluateVLLMContextGuardrail(t *testing.T) {
	dir := t.TempDir()
	bigFile := filepath.Join(dir, "monolith.html")
	if err := os.WriteFile(bigFile, []byte(strings.Repeat("x", 220000)), 0o644); err != nil {
		t.Fatal(err)
	}
	t.Setenv("WOLFE_AGY_DISABLE", "1")
	t.Setenv("WOLFE_ANTIGRAVITY_QUOTA_PCT", "")

	perfCfg := config.LocalBasaltCapConfig{
		EngineMode:             config.EngineModePerformance,
		EngineModeExplicit:     true,
		ActiveLocalModel:       "local-vllm",
		ContextWindow:          config.VLLMContextWindowTokens,
		ContextGuardrailTokens: config.DefaultVLLMContextGuardrailTokens,
		MaxNumSeqs:             config.VLLMMaxNumSeqs,
		SpilloverStrategy:      "optional_burst",
		SpilloverModel:         config.DefaultSpilloverModel,
		SpilloverChain:         config.DefaultSpilloverChain,
	}

	t.Run("allows small prompt under threshold", func(t *testing.T) {
		res := EvaluateVLLMContextGuardrail("local-vllm", "Fix typo in monolith.html:1-20", dir, perfCfg, config.LowSpendConfig{}, config.Paths{}, false)
		if res.Triggered || res.Action != "allow" {
			t.Errorf("got %+v, want allow/not triggered", res)
		}
		if res.ThresholdTokens != 48000 {
			t.Errorf("ThresholdTokens = %d, want 48000", res.ThresholdTokens)
		}
	})

	t.Run("routes oversized prompt to helium when agy available and not low-spend", func(t *testing.T) {
		paths := config.Paths{AgyCmd: "fake-agy"}
		res := EvaluateVLLMContextGuardrail("local-vllm", "Rewrite monolith.html completely", dir, perfCfg, config.LowSpendConfig{}, paths, false)
		if !res.Triggered || res.Action != "routed_to_spillover" {
			t.Fatalf("got %+v, want routed_to_spillover", res)
		}
		if res.TargetModel != "helium" {
			t.Errorf("TargetModel = %q, want helium", res.TargetModel)
		}
		if !strings.Contains(res.Warning, "48k") || !strings.Contains(res.Warning, "helium") {
			t.Errorf("unexpected warning: %q", res.Warning)
		}
	})

	t.Run("falls through helium to qwen4 when agy unavailable", func(t *testing.T) {
		paths := config.Paths{AgyCmd: ""}
		res := EvaluateVLLMContextGuardrail("local-vllm", "Rewrite monolith.html completely", dir, perfCfg, config.LowSpendConfig{}, paths, false)
		if !res.Triggered || res.Action != "routed_to_spillover" {
			t.Fatalf("got %+v, want routed_to_spillover", res)
		}
		if res.TargetModel != "qwen4" || res.SpilloverSkipReason != SpilloverSkipReasonAgyUnavailable {
			t.Errorf("target=%q skipReason=%q, want qwen4 / %s", res.TargetModel, res.SpilloverSkipReason, SpilloverSkipReasonAgyUnavailable)
		}
	})

	t.Run("warns without spillover in global low-spend mode", func(t *testing.T) {
		lowSpend := config.LowSpendConfig{LowSpend: true, Scope: "global"}
		paths := config.Paths{AgyCmd: "fake-agy"}
		res := EvaluateVLLMContextGuardrail("local-vllm", "Rewrite monolith.html completely", dir, perfCfg, lowSpend, paths, false)
		if !res.Triggered || res.Action != "warned_low_spend" {
			t.Fatalf("got %+v, want warned_low_spend", res)
		}
		if res.TargetModel != "" {
			t.Errorf("TargetModel = %q, want empty in low-spend", res.TargetModel)
		}
		if !strings.Contains(res.Warning, "Low-Spend") || !strings.Contains(res.PromptPrefix, "VLLM 64K CONTEXT GUARDRAIL") {
			t.Errorf("unexpected warning/prefix: %q / %q", res.Warning, res.PromptPrefix)
		}
	})

	t.Run("skips evaluation when forceModel is true or in quality mode for local-basalt", func(t *testing.T) {
		paths := config.Paths{AgyCmd: "fake-agy"}
		resForce := EvaluateVLLMContextGuardrail("local-vllm", "Rewrite monolith.html", dir, perfCfg, config.LowSpendConfig{}, paths, true)
		if resForce.Triggered || resForce.Action != "allow" {
			t.Errorf("forceModel should bypass guardrail, got %+v", resForce)
		}

		qualityCfg := perfCfg
		qualityCfg.EngineMode = config.EngineModeQuality
		qualityCfg.ActiveLocalModel = "local-basalt"
		resQual := EvaluateVLLMContextGuardrail("local-basalt", "Rewrite monolith.html", dir, qualityCfg, config.LowSpendConfig{}, paths, false)
		if resQual.Triggered || resQual.Action != "allow" {
			t.Errorf("quality mode local-basalt should bypass guardrail, got %+v", resQual)
		}
	})
}
