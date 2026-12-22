package runner

import (
	"fmt"
	"strings"
)

// Turn-budget defaults & hard safety ceiling for Builder Pups (wp-vvg.5,
// wp-8zf.3). Local RTX 5090 Basalt runs cost $0 and carry a 256k context
// window, so Builder Pups get 80 turns by default (eliminating the 30/45/50
// partial cutoff cliff on 1-3 file briefs). OpenRouter Cloud Flash Builders
// (qwen4/deepseek/glm, 128k-262k context) get 70, so a Basalt builder that
// spilled over to Cloud Flash lands on a full budget instead of starving at
// 30. Explicit --max-turns values are clamped to MaxTurnsHardCeiling and
// fast-escalation (2 failed attempts -> STATUS: BLOCKED) stays intact.
const (
	DefaultBasaltBuilderMaxTurns     = 80
	DefaultCloudFlashBuilderMaxTurns = 70
	MaxTurnsHardCeiling              = 120
)

// ClampMaxTurns enforces the hard safety ceiling on positive turn budgets so
// neither defaults nor explicit overrides can run unbounded.
func ClampMaxTurns(n int) int {
	if n > MaxTurnsHardCeiling {
		return MaxTurnsHardCeiling
	}
	return n
}

// IsBasaltBuilderRun reports whether a run is a Builder Pup executing on $0
// local-basalt (256k context) in a non-plan permission mode. Reviewers,
// read-only plan explorers, lead seats (alpha/beta/wolfe/manager/den_lead),
// and local-vllm (64k context) stay on their tighter defaults.
func IsBasaltBuilderRun(role, model, permMode string) bool {
	if ModelPlatform(model) != "local-basalt" {
		return false
	}
	if strings.EqualFold(strings.TrimSpace(permMode), "plan") {
		return false
	}
	return IsBuilderPupRole(role)
}

// cloudFlashModelAliases are the bare howl model keys of the non-GPU
// OpenRouter Cloud Flash Builder pack (the qwen4 -> deepseek -> glm spillover
// chain). glm-pro and every frontier model are deliberately absent so their
// reviewer caps and budgets stay untouched.
var cloudFlashModelAliases = map[string]bool{
	"qwen4":    true,
	"deepseek": true,
	"glm":      true,
}

// cloudFlashModelRoutes are the fully-qualified OpenRouter route spellings of
// the same Cloud Flash pack. ResolveModel appends a [1m] context suffix to the
// deepseek/glm routes, so matching strips any trailing bracket suffix.
var cloudFlashModelRoutes = map[string]bool{
	"openrouter/qwen/qwen4-35b-a3b":           true,
	"openrouter/deepseek/deepseek-v4.1-flash": true,
	"openrouter/z-ai/glm-5.3-flash":           true,
}

// IsCloudFlashModel reports whether a model names one of the non-GPU
// OpenRouter Cloud Flash Builder models: the bare qwen4/deepseek/glm aliases
// or their OpenRouter route spellings (case-insensitive, whitespace-trimmed,
// optional [1m] suffix stripped). glm-pro / OpenRouter/z-ai/glm-5.4 and
// frontier models never match.
func IsCloudFlashModel(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	if m == "" {
		return false
	}
	m = strings.TrimSuffix(m, "[1m]")
	if IsGLMProModel(m) {
		return false
	}
	return cloudFlashModelAliases[m] || cloudFlashModelRoutes[m]
}

// IsCloudFlashBuilderRun reports whether a run is a Builder Pup executing on
// the non-GPU OpenRouter Cloud Flash pack (qwen4/deepseek/glm and their
// OpenRouter routes) in a non-plan permission mode. glm-pro reviewers,
// read-only plan explorers, lead seats (alpha/beta/wolfe/manager/den_lead),
// and every other platform stay on their tighter defaults.
func IsCloudFlashBuilderRun(role, model, permMode string) bool {
	if !IsCloudFlashModel(model) {
		return false
	}
	if strings.EqualFold(strings.TrimSpace(permMode), "plan") {
		return false
	}
	return IsBuilderPupRole(role)
}

// ResolveRunMaxTurnsWithMode picks the turn budget for one run across all
// roles, models, and permission modes:
//   - Explicit --max-turns always wins (clamped to MaxTurnsHardCeiling; <=0
//     falls back to DefaultMaxTurns).
//   - glm-pro reviewers default to DefaultReviewerGLMProMaxTurns (12), even
//     when an auto DefaultBasaltBuilderMaxTurns (80) or
//     DefaultCloudFlashBuilderMaxTurns (70) budget was passed in.
//   - local-basalt non-reviewer, non-plan Builder Pups default to
//     DefaultBasaltBuilderMaxTurns (80).
//   - OpenRouter Cloud Flash (qwen4/deepseek/glm) non-reviewer, non-plan
//     Builder Pups default to DefaultCloudFlashBuilderMaxTurns (70), so a
//     Basalt builder that spilled over to Cloud Flash lands on a full budget
//     instead of starving at 30.
//   - All other runs (frontier cloud, local-vllm, reviewers, plan explorers)
//     follow ResolveMaxTurns (30 default, 50 with --effort max), dropping any
//     earlier auto-applied DefaultBasaltBuilderMaxTurns or
//     DefaultCloudFlashBuilderMaxTurns if routing/spillover moved the run off
//     those platforms.
func ResolveRunMaxTurnsWithMode(maxTurns int, maxTurnsExplicit bool, effort, role, model, permMode string) int {
	if maxTurnsExplicit {
		if maxTurns <= 0 {
			return DefaultMaxTurns
		}
		return ClampMaxTurns(maxTurns)
	}
	if strings.EqualFold(strings.TrimSpace(role), "reviewer") && IsGLMProModel(model) {
		if maxTurns <= 0 || maxTurns == DefaultMaxTurns || maxTurns == DefaultMaxTurnsEffortMax || maxTurns == DefaultBasaltBuilderMaxTurns || maxTurns == DefaultCloudFlashBuilderMaxTurns {
			return DefaultReviewerGLMProMaxTurns
		}
		return ClampMaxTurns(maxTurns)
	}
	if IsBasaltBuilderRun(role, model, permMode) {
		if maxTurns <= 0 || maxTurns == DefaultMaxTurns || maxTurns == DefaultMaxTurnsEffortMax {
			return DefaultBasaltBuilderMaxTurns
		}
		return ClampMaxTurns(maxTurns)
	}
	if IsCloudFlashBuilderRun(role, model, permMode) {
		if maxTurns <= 0 || maxTurns == DefaultMaxTurns || maxTurns == DefaultMaxTurnsEffortMax || maxTurns == DefaultBasaltBuilderMaxTurns {
			return DefaultCloudFlashBuilderMaxTurns
		}
		return ClampMaxTurns(maxTurns)
	}
	if maxTurns == DefaultBasaltBuilderMaxTurns || maxTurns == DefaultCloudFlashBuilderMaxTurns {
		maxTurns = DefaultMaxTurns
	}
	return ClampMaxTurns(ResolveMaxTurns(maxTurns, false, effort))
}

// ApplyTurnBudgetPacingHint prepends a compact turn-budget pacing reminder once
// for fresh non-plan Builder Pup runs so Pups finish discovery early, batch
// reads/edits, and reserve turns for verification instead of hitting
// hit_max_turns mid-edit. Reviewers and lead seats (alpha/beta/wolfe/manager)
// are skipped, and the 2-failed-attempt STATUS: BLOCKED fast-escalation rule
// remains in effect.
func ApplyTurnBudgetPacingHint(promptText, permMode, role, resumeSessionID string, maxTurns int) string {
	if permMode == "plan" || !IsBuilderPupRole(role) || resumeSessionID != "" || maxTurns <= 0 || strings.Contains(promptText, "TURN-BUDGET PACING") {
		return promptText
	}
	discoveryTurns := maxTurns / 5
	if discoveryTurns < 5 {
		discoveryTurns = 5
	}
	reserveTurns := 10
	if maxTurns <= 25 {
		reserveTurns = 5
	}
	hint := fmt.Sprintf(
		"[TURN-BUDGET PACING (max %d turns): Keep initial discovery within ~%d turns using exact paths/anchors, batch independent reads and edits, run the scoped verification command once edits are in place, and reserve the final ~%d turns to finish checks and write a concise report. Preserve the 2-failed-attempt STATUS: BLOCKED fast-escalation rule — stop early if stuck rather than burning turns.]",
		maxTurns, discoveryTurns, reserveTurns,
	)
	return hint + "\n\n" + promptText
}
