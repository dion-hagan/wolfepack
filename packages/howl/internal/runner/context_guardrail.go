package runner

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// DefaultToolLoopOverheadTokens reserves room for system prompt, tool schemas,
// and initial tool-loop turns when estimating whether a Pup fits vLLM's 64k
// context window.
const DefaultToolLoopOverheadTokens = 4000

const (
	maxContextEstimateFileBytes = 64 * 1024 * 1024
	maxPerFileContextTokens     = 262144
	tokensPerEstimatedLine      = 15
	maxContextTokenLen          = 320
)

var (
	ctxTokenSplitRe = regexp.MustCompile("[" + `\s` + "`" + `"'()\[\]{}<>,;]+`)
	ctxLineRangeRe  = regexp.MustCompile(`(?i)^(.+?)(?:(?::(\d+)(?:-(\d+))?)|(?:#L(\d+)(?:-L?(\d+))?))?$`)
	ctxFileExts     = []string{
		".py", ".html", ".htm", ".js", ".jsx", ".ts", ".tsx", ".go", ".md",
		".json", ".yaml", ".yml", ".ps1", ".css", ".txt", ".sql", ".sh", ".toml",
	}
)

func hasContextFileExt(path string) bool {
	low := strings.ToLower(path)
	for _, ext := range ctxFileExts {
		if strings.HasSuffix(low, ext) {
			return true
		}
	}
	return false
}

// resolveContainedRegularFile resolves rawPath strictly inside absCwd so a
// prompt can never probe existence or size of files outside the Pup's workspace.
func resolveContainedRegularFile(rawPath, absCwd string) (string, os.FileInfo, bool) {
	if absCwd == "" {
		return "", nil, false
	}
	var cand string
	if filepath.IsAbs(rawPath) {
		cand = filepath.Clean(rawPath)
	} else {
		cand = filepath.Clean(filepath.Join(absCwd, rawPath))
	}
	absCand, err := filepath.Abs(cand)
	if err != nil {
		return "", nil, false
	}
	// Resolve symlinks when possible so symlink escapes outside cwd are also blocked.
	realCwd := absCwd
	if evalCwd, err := filepath.EvalSymlinks(absCwd); err == nil {
		realCwd = evalCwd
	}
	realCand := absCand
	if evalCand, err := filepath.EvalSymlinks(absCand); err == nil {
		realCand = evalCand
	}
	rel, err := filepath.Rel(realCwd, realCand)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) || filepath.IsAbs(rel) {
		return "", nil, false
	}
	info, err := os.Stat(realCand)
	if err != nil || !info.Mode().IsRegular() {
		return "", nil, false
	}
	return strings.ToLower(realCand), info, true
}

// ContextEstimate breaks down the estimated initial context footprint of a Pup
// prompt and the regular files it references.
type ContextEstimate struct {
	TotalTokens           int
	PromptTokens          int
	ReferencedFilesTokens int
	OverheadTokens        int
	ReferencedFiles       []string
}

// ContextGuardrailResult describes the outcome of EvaluateVLLMContextGuardrail.
type ContextGuardrailResult struct {
	Triggered           bool
	Action              string // "allow", "routed_to_spillover", "warned_low_spend"
	EstimatedTokens     int
	ThresholdTokens     int
	ReferencedFiles     []string
	TargetModel         string
	SpilloverChain      []string
	SpilloverSkipped    []string
	SpilloverSkipReason string
	Warning             string
	PromptPrefix        string
}

// EstimatePupContextTokens approximates how many tokens a Pup will consume
// before hitting its tool loop: prompt bytes/4 + referenced regular files
// inside cwd (bytes/4, or (end-start+1)*15 when a line range is specified) +
// DefaultToolLoopOverheadTokens. Matches Python's basalt_slots.estimate_pup_context_tokens.
func EstimatePupContextTokens(promptText, cwd string) ContextEstimate {
	est := ContextEstimate{
		PromptTokens:   (len(promptText) + 3) / 4,
		OverheadTokens: DefaultToolLoopOverheadTokens,
	}

	absCwd := ""
	if trimmedCwd := strings.TrimSpace(cwd); trimmedCwd != "" {
		if a, err := filepath.Abs(trimmedCwd); err == nil {
			if info, serr := os.Stat(a); serr == nil && info.IsDir() {
				absCwd = a
			}
		}
	}

	seen := map[string]bool{}
	for _, rawTok := range ctxTokenSplitRe.Split(promptText, -1) {
		tok := strings.TrimRight(strings.TrimSpace(rawTok), ".:!?")
		if tok == "" || len(tok) > maxContextTokenLen || !strings.Contains(tok, ".") {
			continue
		}
		m := ctxLineRangeRe.FindStringSubmatch(tok)
		if len(m) == 0 {
			continue
		}
		rawPath := strings.TrimSpace(m[1])
		if rawPath == "" || !hasContextFileExt(rawPath) {
			continue
		}
		normKey, info, ok := resolveContainedRegularFile(rawPath, absCwd)
		if !ok || seen[normKey] {
			continue
		}
		seen[normKey] = true

		l1, l2 := m[2], m[3]
		if l1 == "" {
			l1, l2 = m[4], m[5]
		}
		var fileTokens int
		if l1 != "" {
			startLine, sErr := strconv.Atoi(l1)
			if sErr == nil && startLine > 0 {
				endLine := startLine + 40
				if l2 != "" {
					if parsedEnd, eErr := strconv.Atoi(l2); eErr == nil && parsedEnd >= startLine {
						endLine = parsedEnd
					}
				}
				fileTokens = (endLine - startLine + 1) * tokensPerEstimatedLine
			}
		} else if info.Size() > maxContextEstimateFileBytes {
			// Oversized files (>64 MiB) always count at the per-file ceiling so a
			// brief referencing a giant file never reads as small.
			fileTokens = maxPerFileContextTokens
		} else if info.Size() > 0 {
			fileTokens = int((info.Size() + 3) / 4)
		}
		if fileTokens > maxPerFileContextTokens {
			fileTokens = maxPerFileContextTokens
		}
		est.ReferencedFilesTokens += fileTokens
		est.ReferencedFiles = append(est.ReferencedFiles, rawPath)
	}

	est.TotalTokens = est.PromptTokens + est.ReferencedFilesTokens + est.OverheadTokens
	return est
}

// EvaluateVLLMContextGuardrail protects Performance Mode (vLLM 64k context)
// runs from mid-loop truncation by estimating prompt + referenced-file size
// against capCfg.ContextGuardrailTokens (default 48k). Oversized runs route
// to Helium/plan spillover normally, or emit a warning + scope guardrail
// prefix when global Low-Spend Mode is active.
func EvaluateVLLMContextGuardrail(
	model, promptText, cwd string,
	capCfg config.LocalBasaltCapConfig,
	lowSpendCfg config.LowSpendConfig,
	paths config.Paths,
	forceModel bool,
) ContextGuardrailResult {
	if forceModel {
		return ContextGuardrailResult{Triggered: false, Action: "allow"}
	}
	isVLLMTarget := ModelPlatform(model) == "local-vllm" ||
		(capCfg.EngineMode == config.EngineModePerformance && IsLocalGPUModel(model))
	if !isVLLMTarget {
		return ContextGuardrailResult{Triggered: false, Action: "allow"}
	}

	threshold := capCfg.ContextGuardrailTokens
	if threshold <= 0 {
		threshold = config.DefaultVLLMContextGuardrailTokens
	}

	est := EstimatePupContextTokens(promptText, cwd)
	if est.TotalTokens <= threshold {
		return ContextGuardrailResult{
			Triggered:       false,
			Action:          "allow",
			EstimatedTokens: est.TotalTokens,
			ThresholdTokens: threshold,
			ReferencedFiles: est.ReferencedFiles,
		}
	}

	scope := strings.TrimSpace(lowSpendCfg.Scope)
	globalLowSpend := lowSpendCfg.LowSpend && (scope == "" || strings.EqualFold(scope, "global"))
	if globalLowSpend {
		return ContextGuardrailResult{
			Triggered:       true,
			Action:          "warned_low_spend",
			EstimatedTokens: est.TotalTokens,
			ThresholdTokens: threshold,
			ReferencedFiles: est.ReferencedFiles,
			Warning: fmt.Sprintf(
				"[vllm-ctx-guardrail] WARNING (Low-Spend): Estimated Pup context ~%dk tokens exceeds %dk Performance (vLLM 64k) safety net; trim file scope or switch to Quality (Basalt 256k) to avoid mid-loop truncation.",
				(est.TotalTokens+999)/1000,
				threshold/1000,
			),
			PromptPrefix: "[VLLM 64K CONTEXT GUARDRAIL: Active local engine is vLLM (64k ctx). Use targeted line ranges or source-index instead of reading entire monolith files to avoid context truncation.]",
		}
	}

	chain, skipped, skipReason, _ := SelectQuotaAwareSpilloverChain(
		capCfg.EffectiveSpilloverChain(), paths, capCfg, lowSpendCfg,
	)
	target := chain[0]
	return ContextGuardrailResult{
		Triggered:           true,
		Action:              "routed_to_spillover",
		EstimatedTokens:     est.TotalTokens,
		ThresholdTokens:     threshold,
		ReferencedFiles:     est.ReferencedFiles,
		TargetModel:         target,
		SpilloverChain:      chain,
		SpilloverSkipped:    skipped,
		SpilloverSkipReason: skipReason,
		Warning: fmt.Sprintf(
			"[vllm-ctx-guardrail] Estimated Pup context ~%dk tokens exceeds %dk Performance (vLLM 64k) safety net; routing %s -> %s to prevent mid-loop truncation.",
			(est.TotalTokens+999)/1000,
			threshold/1000,
			model,
			target,
		),
	}
}
