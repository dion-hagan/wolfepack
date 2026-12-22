package runner

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

// Reviewer tiering & GLM-5.4 budget defaults (wp-4yc.7 / wp-vvg.8).
const (
	DefaultReviewerGLMProMaxTurns = 12
)

var validReviewTiers = map[string]bool{
	"":        true,
	"auto":    true,
	"routine": true,
	"deep":    true,
}

// highRiskKeywordRe matches priority/domain tokens in a Reviewer's label or
// task brief that always require deep glm-pro review instead of $0
// local-basalt / helium. Strictly limited to P0 and security/auth/billing/
// migration domains so routine P1/P2/P3 reviews stay $0.
var highRiskKeywordRe = regexp.MustCompile(`(?i)\b(p0|security|auth|oauth|billing|payment|payments|stripe|migration|migrations|secret|secrets|credential|credentials|cve|rbac|tier-?3)\b`)

// highRiskPathTokens are lowercased slash-normalized path fragments that always
// route a Reviewer to deep glm-pro review.
var highRiskPathTokens = []string{
	"security",
	"auth",
	"oauth",
	"billing",
	"payment",
	"stripe",
	"migration",
	"secret",
	"credential",
	"cve",
	"rbac",
	"tier-3",
	"tier3",
}

// ReviewDiffStats summarizes a git diff for smart reviewer tiering.
type ReviewDiffStats struct {
	Files        []string
	AddedLines   int
	DeletedLines int
	HasBinary    bool
	Source       string // "working_tree", "main_branch", "head_parent", "none"
	Err          error
}

// TotalLOC returns total changed lines (added + deleted) so large in-place
// rewrites (+200/-200) are never mistaken for zero-LOC diffs.
func (d ReviewDiffStats) TotalLOC() int {
	return d.AddedLines + d.DeletedLines
}

// inspectReviewDiff is the git diff probe used by smart reviewer tiering. It is
// a package variable so unit tests can inject deterministic diffs.
var inspectReviewDiff = gitInspectReviewDiff

// IsValidReviewTier reports whether tier is empty, auto, routine, or deep.
func IsValidReviewTier(tier string) bool {
	return validReviewTiers[strings.ToLower(strings.TrimSpace(tier))]
}

// IsGLMProModel reports whether model names glm-pro or its OpenRouter GLM-5.4 route.
func IsGLMProModel(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	return m == "glm-pro" || m == "openrouter/z-ai/glm-5.4" || strings.HasPrefix(m, "openrouter/z-ai/glm-5.4[")
}

// ResolveReviewerDefaults settles the reasoning effort for Reviewer Pups:
//   - glm-pro / OpenRouter/z-ai/glm-5.4: empty effort defaults to "medium";
//     "max" is clamped to "medium" with a stderr warning unless forceModel is
//     true; explicit "high" (deep security audits), "low", "medium", "xhigh"
//     are preserved.
//   - local-basalt: empty effort defaults to "max".
func ResolveReviewerDefaults(model, role, effort string, forceModel bool) (resolvedEffort string, warnings []string) {
	if !strings.EqualFold(strings.TrimSpace(role), "reviewer") {
		return effort, nil
	}
	eff := strings.ToLower(strings.TrimSpace(effort))
	if IsGLMProModel(model) {
		if eff == "" {
			return "medium", nil
		}
		if eff == "max" && !forceModel {
			return "medium", []string{
				"[reviewer-effort] Clamped --effort max -> medium for glm-pro reviewer to avoid max-effort overthinking/partial runs (pass --effort high for deep security audits, or --force-model to override).",
			}
		}
		return eff, nil
	}
	if ModelPlatform(model) == "local-basalt" {
		if eff == "" {
			return "max", nil
		}
		return eff, nil
	}
	if IsNativeAgyModel(model) {
		if eff == "" {
			return "medium", nil
		}
		return eff, nil
	}
	return effort, nil
}

// ResolveBuilderEffortDefaults settles the reasoning effort for Builder Pups
// (wp-8zf.3):
//   - Explicit effort is never overridden — it passes straight through.
//   - Reviewers keep ResolveReviewerDefaults' budgets (a reviewer role is not
//     a builder seat, so this function leaves them alone).
//   - Read-only plan explorers and lead seats (alpha/beta/wolfe/manager/
//     den_lead) are untouched.
//   - local-basalt builders (256k context, $0) default to "max".
//   - OpenRouter Cloud Flash builders (qwen4/deepseek/glm, 128k-262k context)
//     default to "high", giving non-GPU Pups first-class effort parity
//     without touching glm-pro reviewer caps.
//   - Any other model (frontier cloud, local-vllm, helium) keeps the empty
//     effort so ResolveMaxTurns / CLI defaults still apply.
func ResolveBuilderEffortDefaults(model, role, effort, permMode string) string {
	if strings.TrimSpace(effort) != "" {
		return effort
	}
	if !IsBuilderPupRole(role) {
		return effort
	}
	if strings.EqualFold(strings.TrimSpace(permMode), "plan") {
		return effort
	}
	if IsBasaltBuilderRun(role, model, permMode) {
		return "max"
	}
	if IsCloudFlashBuilderRun(role, model, permMode) {
		return "high"
	}
	return effort
}

// ResolveRunMaxTurns picks the turn budget for one run, delegating to
// ResolveRunMaxTurnsWithMode with an empty permission mode (keeping glm-pro
// reviewers at 12, local-basalt builders at 80, OpenRouter Cloud Flash
// builders at 70, local-basalt reviewers at 50, and explicit --max-turns
// overrides clamped to MaxTurnsHardCeiling).
func ResolveRunMaxTurns(maxTurns int, maxTurnsExplicit bool, effort, role, model string) int {
	return ResolveRunMaxTurnsWithMode(maxTurns, maxTurnsExplicit, effort, role, model, "")
}

func isHighRiskReviewPath(path string) bool {
	norm := strings.ToLower(filepath.ToSlash(strings.TrimSpace(path)))
	if norm == "" {
		return false
	}
	base := filepath.Base(norm)
	for _, tok := range highRiskPathTokens {
		if strings.HasSuffix(tok, "/") {
			if strings.Contains(norm, tok) || strings.HasPrefix(norm, tok) {
				return true
			}
			continue
		}
		if strings.Contains(tok, ".") {
			if base == tok || strings.HasSuffix(norm, "/"+tok) {
				return true
			}
			continue
		}
		if strings.Contains(tok, "-") {
			for _, seg := range strings.Split(norm, "/") {
				for _, part := range strings.FieldsFunc(seg, func(r rune) bool {
					return r == '_' || r == '.'
				}) {
					if part == tok || part == tok+"s" {
						return true
					}
				}
			}
			continue
		}
		// Match path segments or word-delimited tokens so e.g. "auth" hits
		// "pkg/auth/jwt.go" or "oauth_handler.py" without matching "author.md".
		for _, seg := range strings.Split(norm, "/") {
			for _, part := range strings.FieldsFunc(seg, func(r rune) bool {
				return r == '_' || r == '-' || r == '.'
			}) {
				if part == tok || part == tok+"s" {
					return true
				}
			}
		}
	}
	return false
}

// ReviewerRouteResult is the routing decision recorded into meta.json for a
// Reviewer Pup run.
type ReviewerRouteResult struct {
	Model             string
	ReviewTier        string // "routine", "deep", or ""
	ReviewRouteReason string
	Warnings          []string
	AutoSelected      bool
}

// SelectReviewerRoute decides whether a Reviewer Pup runs on $0 local-basalt
// (routine, spilling to $0 helium when Basalt 2R slots are full) or glm-pro
// (deep, strictly for P0/security/auth/billing/migrations), based on
// --review-tier, --model auto, changed paths, label/task keywords, and live
// Basalt reviewer slot availability. Routine/P1/P2/P3 diffs NEVER spill to
// paid glm-pro.
func SelectReviewerRoute(opts Options, runsDir string, capCfg config.LocalBasaltCapConfig, taskText string) ReviewerRouteResult {
	res := ReviewerRouteResult{Model: opts.Model}
	if !strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
		return res
	}

	tierReq := strings.ToLower(strings.TrimSpace(opts.ReviewTier))
	isAutoModel := strings.EqualFold(strings.TrimSpace(opts.Model), "auto")
	autoTier := tierReq == "auto" || isAutoModel

	switch tierReq {
	case "deep":
		if !opts.ModelExplicit || isAutoModel {
			res.Model = "glm-pro"
		}
		res.ReviewTier = "deep"
		res.ReviewRouteReason = "explicit_deep_tier"
		res.AutoSelected = true
		return res

	case "routine":
		if HasFreeBasaltReviewerSlot(runsDir, opts.RunID, capCfg.MaxConcurrent, capCfg.MaxReviewers) {
			res.Model = "local-basalt"
			res.ReviewTier = "routine"
			res.ReviewRouteReason = "explicit_routine_basalt_free"
			res.AutoSelected = true
			return res
		}
		res.Model = "helium"
		res.ReviewTier = "routine"
		res.ReviewRouteReason = "explicit_routine_basalt_reviewer_slots_full_helium"
		res.AutoSelected = true
		res.Warnings = append(res.Warnings, "[reviewer-tier] Requested routine local-basalt review, but Basalt reviewer slots are full; spilling over to $0 helium (native agy, --effort medium).")
		return res
	}

	if !autoTier {
		if IsGLMProModel(opts.Model) {
			res.ReviewTier = "deep"
			res.ReviewRouteReason = "explicit_model_glm_pro"
		} else if ModelPlatform(opts.Model) == "local-basalt" {
			res.ReviewTier = "routine"
			res.ReviewRouteReason = "explicit_model_local_basalt"
		} else if IsHeliumModel(opts.Model) {
			res.ReviewTier = "routine"
			res.ReviewRouteReason = "explicit_model_helium"
		} else if IsNativeClaudeModel(opts.Model) {
			res.ReviewTier = "deep"
			res.ReviewRouteReason = "explicit_model_native_claude"
		}
		return res
	}

	// Smart auto tiering (wp-vvg.8): escalate to paid glm-pro strictly on P0 or
	// security/auth/billing/migration keywords or paths. All routine/P1/P2/P3
	// diffs (regardless of file count or LOC) route to $0 local-basalt
	// (--effort max), spilling to $0 helium (native agy) when Basalt 2R slots
	// are full.
	res.AutoSelected = true
	if kw := matchHighRiskKeyword(opts.Label, taskText); kw != "" {
		res.Model = "glm-pro"
		res.ReviewTier = "deep"
		res.ReviewRouteReason = "high_risk_keyword:" + kw
		return res
	}

	diff := inspectReviewDiff(opts.Cwd)
	if diff.Err == nil {
		for _, f := range diff.Files {
			if isHighRiskReviewPath(f) {
				res.Model = "glm-pro"
				res.ReviewTier = "deep"
				res.ReviewRouteReason = "high_risk_path:" + filepath.ToSlash(f)
				return res
			}
		}
	}

	if HasFreeBasaltReviewerSlot(runsDir, opts.RunID, capCfg.MaxConcurrent, capCfg.MaxReviewers) {
		res.Model = "local-basalt"
		res.ReviewTier = "routine"
		if diff.Err != nil {
			res.ReviewRouteReason = "routine_diff_basalt_free:git_unavailable"
		} else {
			res.ReviewRouteReason = fmt.Sprintf("routine_diff_basalt_free:%df_%dloc", len(diff.Files), diff.TotalLOC())
		}
		return res
	}
	res.Model = "helium"
	res.ReviewTier = "routine"
	res.ReviewRouteReason = "routine_diff_basalt_reviewer_slots_full_helium"
	res.Warnings = append(res.Warnings, fmt.Sprintf("[reviewer-tier] Routine diff (%d file(s), %d LOC) qualifies for $0 local-basalt, but Basalt reviewer slots are full; spilling over to $0 helium (native agy, --effort medium).", len(diff.Files), diff.TotalLOC()))
	return res
}

// matchHighRiskKeyword checks the review label and the first non-empty line
// (title/header) of the task brief for high-risk priority/domain keywords.
// Multi-paragraph checklist boilerplate in --task-file briefs (e.g. "Verify no
// secrets or security regressions") is intentionally not scanned here so
// routine docs/copy diffs are not false-positived onto glm-pro; actual changed
// files are inspected authoritatively via isHighRiskReviewPath on git diff.
func matchHighRiskKeyword(label, taskText string) string {
	firstLine := ""
	for _, raw := range strings.Split(strings.ReplaceAll(taskText, "\r\n", "\n"), "\n") {
		trimmed := strings.TrimSpace(strings.TrimLeft(strings.TrimSpace(raw), "#-* "))
		if trimmed != "" {
			firstLine = trimmed
			break
		}
	}
	for _, text := range []string{label, firstLine} {
		if m := highRiskKeywordRe.FindString(text); m != "" {
			return strings.ToLower(strings.TrimSpace(m))
		}
	}
	return ""
}

func parseGitNumstat(raw string) (files []string, added, deleted int, hasBinary bool) {
	seen := map[string]bool{}
	for _, line := range strings.Split(strings.ReplaceAll(raw, "\r\n", "\n"), "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		parts := strings.SplitN(line, "\t", 3)
		if len(parts) < 3 {
			continue
		}
		path := strings.TrimSpace(parts[2])
		if path != "" && !seen[path] {
			seen[path] = true
			files = append(files, path)
		}
		if parts[0] == "-" || parts[1] == "-" {
			hasBinary = true
			continue
		}
		if a, err := strconv.Atoi(parts[0]); err == nil && a > 0 {
			added += a
		}
		if d, err := strconv.Atoi(parts[1]); err == nil && d > 0 {
			deleted += d
		}
	}
	return files, added, deleted, hasBinary
}

func runGitCommand(cwd string, args ...string) (string, error) {
	full := append([]string{"-C", cwd}, args...)
	cmd := exec.Command("git", full...)
	cmd.Env = StripHumanOnlyEnv(os.Environ())
	procutil.HideWindow(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return "", err
	}
	return out.String(), nil
}

func gitInspectReviewDiff(cwd string) ReviewDiffStats {
	if _, err := runGitCommand(cwd, "rev-parse", "--is-inside-work-tree"); err != nil {
		return ReviewDiffStats{Err: err, Source: "none"}
	}

	// 1. Working tree (staged + unstaged vs HEAD) plus untracked files.
	wtOut, wtErr := runGitCommand(cwd, "diff", "--numstat", "HEAD")
	if wtErr != nil {
		// Unborn branch: fall back to staged diff.
		wtOut, _ = runGitCommand(cwd, "diff", "--numstat", "--cached")
	}
	files, added, deleted, hasBin := parseGitNumstat(wtOut)
	seen := map[string]bool{}
	for _, f := range files {
		seen[f] = true
	}
	if porcelain, err := runGitCommand(cwd, "status", "--porcelain"); err == nil {
		for _, line := range strings.Split(strings.ReplaceAll(porcelain, "\r\n", "\n"), "\n") {
			if !strings.HasPrefix(line, "?? ") {
				continue
			}
			rel := strings.TrimSpace(strings.TrimPrefix(line, "?? "))
			if rel == "" || seen[rel] {
				continue
			}
			seen[rel] = true
			files = append(files, rel)
			if b, rerr := os.ReadFile(filepath.Join(cwd, filepath.FromSlash(rel))); rerr == nil {
				if bytes.IndexByte(b, 0) >= 0 {
					hasBin = true
				} else if len(b) > 0 {
					added += bytes.Count(b, []byte("\n"))
					if b[len(b)-1] != '\n' {
						added++
					}
				}
			}
		}
	}
	if len(files) > 0 {
		return ReviewDiffStats{
			Files:        files,
			AddedLines:   added,
			DeletedLines: deleted,
			HasBinary:    hasBin,
			Source:       "working_tree",
		}
	}

	// 2. Clean working tree: inspect committed branch diff against main / origin/main / HEAD~1.
	for _, candidate := range []struct {
		spec   string
		source string
	}{
		{"main...HEAD", "main_branch"},
		{"origin/main...HEAD", "main_branch"},
		{"HEAD~1..HEAD", "head_parent"},
	} {
		out, err := runGitCommand(cwd, "diff", "--numstat", candidate.spec)
		if err != nil {
			continue
		}
		f, a, d, bin := parseGitNumstat(out)
		if len(f) > 0 {
			return ReviewDiffStats{
				Files:        f,
				AddedLines:   a,
				DeletedLines: d,
				HasBinary:    bin,
				Source:       candidate.source,
			}
		}
	}

	return ReviewDiffStats{Source: "none"}
}
