package runner

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"sync"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// safeShellPatterns are the commands a headless Pup may run for free. Nothing
// here writes to a remote or deletes: destructive or remote-mutating verbs
// (git push/reset/clean/commit/merge, rm, ...) stay out on purpose, because a
// headless Pup must never be handed them for free. Each pattern is granted on
// both shells; the HTTP pair is separate because Bash and PowerShell spell it
// differently.
var safeShellPatterns = []string{
	"python -m unittest *",
	"python -m pytest *",
	"pytest *",
	"python scripts/check.py *",
	"python scripts/*",
	"python scripts\\*",
	"python -m *",
	"python -B -m *",
	"python -B scripts/*",
	"python -B scripts\\*",
	"python -B .wolfepack-tmp/*",
	"python -B .wolfepack-tmp\\*",
	"go test *",
	"go vet *",
	"go build *",
	"go version",
	"go -C * test *",
	"go -C * vet *",
	"go -C * build *",
	"ruff *",
	"deno task *",
	"git status*",
	"git diff*",
	"git -C * status*",
	"git -C * diff*",
	"git --no-pager status*",
	"git --no-pager diff*",
	"git --no-pager log*",
	"git --no-pager show*",
	"git log*",
	"git show*",
	"git -C * log*",
	"git -C * show*",
	"gofmt -l *",
	"gofmt -d *",
	"go fmt *",
	"python -m mypy*",
	"mypy *",
	"git rev-parse *",
	"git -C * rev-parse *",
	"git rev-list *",
	"git -C * rev-list *",
	"git branch --show-current",
	"git -C * branch --show-current",
	"git branch --list*",
	"git -C * branch --list*",
	"git ls-files*",
	"git -C * ls-files*",
	"python .wolfepack-tmp/*",
	"python .wolfepack-tmp\\*",
}

// DefaultAllowedTools mirrors packrun.ps1's pre-approved read/edit/test/git tools.
var DefaultAllowedTools = buildDefaultAllowedTools()

func buildDefaultAllowedTools() []string {
	tools := []string{"Read", "Edit", "Write", "Glob", "Grep"}
	for _, pattern := range safeShellPatterns {
		tools = append(tools, "Bash("+pattern+")", "PowerShell("+pattern+")")
	}
	return append(tools, "Bash(curl *)", "PowerShell(Invoke-RestMethod *)")
}

// shellRuleTwins lists the rules whose other-shell spelling is not a straight
// prefix swap: PowerShell reaches HTTP through Invoke-RestMethod, not curl.
var shellRuleTwins = map[string]string{
	"Bash(curl *)":                    "PowerShell(Invoke-RestMethod *)",
	"PowerShell(Invoke-RestMethod *)": "Bash(curl *)",
}

// mirrorShellRule returns the same rule expressed for the other shell, or ""
// for a rule that names no shell.
func mirrorShellRule(tool string) string {
	if twin, ok := shellRuleTwins[tool]; ok {
		return twin
	}
	switch {
	case strings.HasPrefix(tool, "Bash("):
		return "PowerShell(" + strings.TrimPrefix(tool, "Bash(")
	case strings.HasPrefix(tool, "PowerShell("):
		return "Bash(" + strings.TrimPrefix(tool, "PowerShell(")
	}
	return ""
}

// ResolveAllowedTools merges extra tools onto base (or the defaults when base
// is empty), trimming blanks and deduplicating while preserving order. The
// result always names both the Bash and PowerShell form of every rule, so a
// tool granted on one shell is never silently unavailable on the other.
func ResolveAllowedTools(base, extra []string) []string {
	out := make([]string, 0, len(base)+len(extra))
	if len(base) > 0 {
		out = append(out, base...)
	} else {
		out = append(out, DefaultAllowedTools...)
	}
	seen := make(map[string]bool, len(out))
	for _, tool := range out {
		seen[tool] = true
	}
	for _, tool := range extra {
		tool = strings.TrimSpace(tool)
		if tool == "" || seen[tool] {
			continue
		}
		seen[tool] = true
		out = append(out, tool)
	}
	return ensureAllPlatforms(out)
}

func ensureAllPlatforms(tools []string) []string {
	out := make([]string, 0, len(tools)*2)
	seen := make(map[string]bool, len(tools)*2)
	add := func(tool string) {
		if tool == "" || seen[tool] {
			return
		}
		seen[tool] = true
		out = append(out, tool)
	}
	for _, tool := range tools {
		add(tool)
		add(mirrorShellRule(tool))
	}
	return out
}

var (
	// blockedBareWildcardRe matches blanket shell grants like Bash(*) or
	// PowerShell(*) that pre-approve arbitrary commands.
	blockedBareWildcardRe = regexp.MustCompile(`^(?::?\*+|\*+:?)$`)
	// blockedBroadGitRe matches bare or wildcard git rules (`git`, `git *`,
	// `git:*`, `git -C *`, `git --no-pager *`) that omit an explicit subcommand.
	blockedBroadGitRe = regexp.MustCompile(`(?i)^git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|'[^']+'|\S+)|--no-pager))*(?:\s*(?:\*+|:?\*+))?$`)
	// blockedBroadPythonRe matches bare or wildcard python rules (`python`,
	// `python *`, `python:*`, `python -*`, `python -B *`, `python3 *`, `py *`)
	// that would implicitly allow inline `python -c` execution.
	blockedBroadPythonRe = regexp.MustCompile(`(?i)^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?(?:\s+-[BuIEsvqO]+)*(?:\s*(?:-?\*+|:?\*+))?$`)
	// blockedPythonInlineRe matches inline `python -c` / `python3 -c` / `py -c`
	// (including preceding flags like `-B -c` or attached `-Bc`) and heredoc
	// `python - <<` invocations, which bypass file-based review and trip the
	// Pup approval guard.
	blockedPythonInlineRe = regexp.MustCompile(`(?i)(?:^|[\s/\\])(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?\s+(?:-[A-Za-z]+\s+)*(?:-[A-Za-z]*c(?:[\s:*]|$)|-\s*<<)`)
	// blockedCompoundShellRe matches shell chaining operators (&&, ||, ;) that
	// bypass single-command allowlist boundaries.
	blockedCompoundShellRe = regexp.MustCompile(`(&&|\|\||;)`)
	// blockedDestructiveGitRe matches mutating or remote git subcommands even
	// behind -C <dir> or --no-pager.
	blockedDestructiveGitRe = regexp.MustCompile(`(?i)(?:^|\s)git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|'[^']+'|\S+)|--no-pager))*\s+(?:push|reset|clean|commit|merge|rebase|fetch|pull|checkout|switch|cherry-pick|rm|restore|stash|worktree|tag|remote)(?:[\s:*]|$)`)
	// blockedDestructiveGitBranchRe matches mutating git branch flags (-d/-D/-m/-M/-f).
	blockedDestructiveGitBranchRe = regexp.MustCompile(`(?i)(?:^|\s)git(?:\.exe)?(?:\s+(?:-C\s+(?:"[^"]+"|'[^']+'|\S+)|--no-pager))*\s+branch\s+(?:[^\s]*\s+)*(?:-[dDmMf]|--delete|--move|--force)(?:[\s:*]|$)`)
	// blockedDeleteCmdRe matches destructive file-removal commands.
	blockedDeleteCmdRe = regexp.MustCompile(`(?i)(?:^|\s)(?:rm|rd|del|erase|rmdir|remove-item)(?:[\s:*]|$)|(?:^|\s)find(?:\.exe)?\s+.*\s-delete(?:[\s:*]|$)`)
)

// unwrapShellTool strips a Bash(...) or PowerShell(...) wrapper if present.
func unwrapShellTool(tool string) string {
	t := strings.TrimSpace(tool)
	for _, prefix := range []string{"Bash(", "PowerShell("} {
		if strings.HasPrefix(t, prefix) && strings.HasSuffix(t, ")") {
			return strings.TrimSpace(strings.TrimSuffix(strings.TrimPrefix(t, prefix), ")"))
		}
	}
	return t
}

// ValidateAllowedToolPattern rejects shell allowlist entries that weaken
// Tier-3 boundaries (blanket wildcards, bare git/python wildcards, inline
// `python -c` / heredocs, compound shell chaining, mutating/remote git verbs,
// or destructive delete commands) and guides callers toward safe
// workspace-local `.wolfepack-tmp/*.py` scripts or single commands.
func ValidateAllowedToolPattern(tool string) error {
	inner := unwrapShellTool(tool)
	if inner == "" {
		return nil
	}
	if blockedBareWildcardRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: blanket shell wildcard grants are disallowed; name an explicit safe command prefix",
			tool,
		)
	}
	if blockedCompoundShellRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: compound shell chaining (&&, ||, ;) is disallowed; run one command per call (use `git -C <dir>` or `go -C <dir>` instead of `cd ... && ...`)",
			tool,
		)
	}
	if blockedPythonInlineRe.MatchString(inner) || blockedBroadPythonRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: inline `python -c` / heredoc and blanket `python *` grants are disallowed; write a script under `.wolfepack-tmp/<name>.py` and run `python .wolfepack-tmp/<name>.py` instead",
			tool,
		)
	}
	if blockedBroadGitRe.MatchString(inner) || blockedDestructiveGitRe.MatchString(inner) || blockedDestructiveGitBranchRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: blanket `git` grants and mutating/remote git subcommands stay outside Pup auto-approval; only explicit read-only git inspection is allowed",
			tool,
		)
	}
	if blockedDeleteCmdRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: destructive file-removal commands stay outside Pup auto-approval",
			tool,
		)
	}
	return nil
}

// ValidateAllowedTools validates every entry in an effective allowed-tools list.
func ValidateAllowedTools(tools []string) error {
	for _, tool := range tools {
		if err := ValidateAllowedToolPattern(tool); err != nil {
			return err
		}
	}
	return nil
}

// headlessGuardrailHint steers headless Pups away from shell pipelines that
// trip approval denials, and away from denial-retry loops.
const headlessGuardrailHint = "[HEADLESS PUP GUARDRAIL: Prefer native Read, Grep, and Glob tools over shell pipelines for searching/inspecting files. If a shell command is denied for approval, never retry it more than once — switch to native tools or report the limitation. On unexpected errors, missing files/dependencies, ambiguous requirements, or 2 failed attempts on the same fix/test, STOP immediately instead of spinning wheels. Preserve partial work and end your turn with a concise structured block starting with STATUS: BLOCKED containing: 1. Done so far: what was completed 2. Blocker: exact error / unexpected finding 3. Question for Beta: concrete 1-2 questions or options needed to proceed. Bash discipline:\n1) Run one command per Bash call (never chain with &&, ||, or ;; use git -C <dir> or go -C <dir> instead of cd ... && ...).\n2) NEVER run python -c (or python - <<) one-liners — they are blocked by the approval guard; write scratch scripts in .wolfepack-tmp/ inside the worktree (never %TEMP% or /tmp) and run via python .wolfepack-tmp/<script>.py.\n3) When scripts/source-index.py exists in the repo, run python scripts/source-index.py <file> before Reading any Python, HTML, or JS file >400 lines.]"

// applyHeadlessGuardrail prepends the headless guardrail hint once for fresh
// non-plan runs: plan mode has no tools to deny, and resumed sessions already
// carry the hint (or their own contracts) from the first invocation.
func applyHeadlessGuardrail(promptText, permMode, resumeSessionID string) string {
	if permMode == "plan" || resumeSessionID != "" || strings.Contains(promptText, "HEADLESS PUP GUARDRAIL") {
		return promptText
	}
	return headlessGuardrailHint + "\n\n" + promptText
}

// buildWrapUpArgs builds the tool-free single-turn args for the MaxTurns
// wrap-up call. `--tools ""` disables all built-in tools without entering plan
// mode (plan mode would write plan files and refuse the report turn).
func buildWrapUpArgs(sessionID, effort string) []string {
	args := []string{
		"-p", "--resume", sessionID,
		"--tools", "",
		"--max-turns", "1",
		"--output-format", "stream-json",
		"--verbose",
	}
	if effort != "" {
		args = append(args, "--effort", effort)
	}
	return args
}

// resolveFinalStatus maps the run outcome onto meta.status. A MaxTurns run
// whose wrap-up still produced a report is "partial", not "failed": the work
// happened, only the turn budget ran out.
func resolveFinalStatus(exitCode int, hitMaxTurns, wrapAttempted bool, wrapExitCode int, resolvedOut string) string {
	out := strings.TrimSpace(resolvedOut)
	usableWrap := hitMaxTurns && out != "" && (!wrapAttempted || wrapExitCode == 0)
	cleanExit := exitCode == 0 && out != ""
	if (cleanExit && !hitMaxTurns) || usableWrap {
		if _, blocked := extractBlockedSummary(out); blocked {
			return "blocked"
		}
	}
	if usableWrap {
		return "partial"
	}
	if cleanExit {
		return "done"
	}
	return "failed"
}

// blockedLineRe matches an explicit escalation marker: a line whose first
// content is STATUS: BLOCKED (optionally wrapped in markdown bold). Prose that
// merely mentions the marker mid-sentence is deliberately not a match.
var blockedLineRe = regexp.MustCompile(`(?i)^\s*(?:\*\*)?STATUS:\s*BLOCKED(?:\*\*)?\s*:?\s*(.*)$`)

// whitespaceRunRe collapses the newlines and indentation the summary inherits
// from the report it was lifted out of.
var whitespaceRunRe = regexp.MustCompile(`\s+`)

// extractBlockedSummary pulls the escalation block a PUP emitted out of its
// final report: the tail of the STATUS: BLOCKED line plus every non-empty line
// after it, flattened to one short line for the meta file so the Beta sees the
// blocker without opening the full transcript.
func extractBlockedSummary(text string) (string, bool) {
	if text == "" {
		return "", false
	}
	lines := strings.Split(strings.ReplaceAll(text, "\r\n", "\n"), "\n")
	found := false
	var body []string
	for _, line := range lines {
		if !found {
			m := blockedLineRe.FindStringSubmatch(line)
			if m == nil {
				continue
			}
			found = true
			if rest := strings.TrimSpace(m[1]); rest != "" {
				body = append(body, rest)
			}
			continue
		}
		if t := strings.TrimSpace(line); t != "" {
			body = append(body, t)
		}
	}
	if !found {
		return "", false
	}
	summary := strings.Join(body, " ")
	summary = whitespaceRunRe.ReplaceAllString(summary, " ")
	summary = strings.TrimSpace(strings.TrimLeft(strings.TrimSpace(summary), ":-* "))
	if summary == "" {
		summary = "Blocked (see final report)"
	}
	if r := []rune(summary); len(r) > 240 {
		summary = string(r[:237]) + "..."
	}
	return summary, true
}

const (
	usageTokens        = "input_tokens"
	usageCacheCreation = "cache_creation_input_tokens"
	usageCacheRead     = "cache_read_input_tokens"
	usageOutput        = "output_tokens"
)

// usageInt reads a token counter from m, preferring the nested "usage" object
// (the shape Claude emits and WolfeDen reads) and falling back to m itself.
// Values may be JSON numbers (float64) or counters this package already
// accumulated (int64), so chained merges never silently reset to zero.
func usageInt(m map[string]interface{}, key string) int64 {
	wrap, _ := m["usage"].(map[string]interface{})
	if wrap == nil {
		wrap = m
	}
	switch v := wrap[key].(type) {
	case float64:
		return int64(v)
	case int64:
		return v
	}
	return 0
}

// mergeResultUsage accumulates usage across multiple `result` events (the main
// run's error_max_turns followed by the wrap-up call's success) instead of
// letting the wrap-up overwrite the main run's counters.
func mergeResultUsage(prev, ev map[string]interface{}, hitMaxTurns bool) map[string]interface{} {
	if prev == nil {
		out := map[string]interface{}{
			"total_cost_usd": ev["total_cost_usd"],
			"num_turns":      ev["num_turns"],
			"duration_ms":    ev["duration_ms"],
			"is_error":       ev["is_error"],
			"subtype":        ev["subtype"],
		}
		// Clone the event's usage map: the accumulator must never share a
		// pointer with the parsed event (or with the live counters a later
		// incremental flush writes), so later merges cannot alias-mutate it.
		if rawUsage, ok := ev["usage"].(map[string]interface{}); ok {
			usage := make(map[string]interface{}, len(rawUsage)+1)
			for k, v := range rawUsage {
				usage[k] = v
			}
			out["usage"] = usage
		}
		if hitMaxTurns {
			out["hit_max_turns"] = true
			out["subtype"] = "error_max_turns"
		}
		return out
	}

	out := make(map[string]interface{}, len(prev)+2)
	for k, v := range prev {
		out[k] = v
	}

	// Token counters belong inside the nested "usage" object, so make sure it
	// exists (and is a copy, never the event's own map) before accumulating.
	wrap, ok := out["usage"].(map[string]interface{})
	if !ok {
		wrap = map[string]interface{}{}
		out["usage"] = wrap
	} else {
		merged := make(map[string]interface{}, len(wrap)+4)
		for k, v := range wrap {
			merged[k] = v
		}
		wrap = merged
		out["usage"] = merged
	}
	for _, key := range []string{usageTokens, usageCacheCreation, usageCacheRead, usageOutput} {
		wrap[key] = usageInt(out, key) + usageInt(ev, key)
	}

	// Wrap-up sessions resume the same Claude session, so its result carries
	// cumulative turns/duration; sum regardless so nothing undercounts.
	out["num_turns"] = numVal(prev["num_turns"]) + numVal(ev["num_turns"])
	out["duration_ms"] = numVal(prev["duration_ms"]) + numVal(ev["duration_ms"])

	// Claude --resume reports cumulative session cost: take ev's cost when it
	// grew on its own, otherwise sum so nothing undercounts. The original value
	// is kept verbatim whenever no summing is needed.
	evCost, hasEvCost := ev["total_cost_usd"]
	switch {
	case !hasEvCost:
		out["total_cost_usd"] = prev["total_cost_usd"]
	case numVal(evCost) >= numVal(prev["total_cost_usd"]):
		out["total_cost_usd"] = evCost
	default:
		out["total_cost_usd"] = numVal(prev["total_cost_usd"]) + numVal(evCost)
	}

	if hitMaxTurns {
		out["hit_max_turns"] = true
		if sub, _ := out["subtype"].(string); sub != "error_max_turns" {
			out["subtype"] = "error_max_turns"
		}
	}
	if isErr, ok := ev["is_error"]; ok {
		out["is_error"] = isErr
	}
	return out
}

// numVal coerces a JSON number (float64), a counter this package accumulated
// (int / int64), a json.Number, or nil into float64 for summing. The int and
// int64 cases matter: flushIncrementalMeta writes live turn counts as plain
// ints, and a merge that read them as 0 would collapse 46+1 down to 1.
func numVal(v interface{}) float64 {
	switch n := v.(type) {
	case float64:
		return n
	case int:
		return float64(n)
	case int64:
		return float64(n)
	case json.Number:
		if f, err := n.Float64(); err == nil {
			return f
		}
	}
	return 0
}

var (
	validCustomModelRe = regexp.MustCompile(`^(OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(\[1m\])?|vLLM/[A-Za-z0-9._:-]+|basalt/[A-Za-z0-9._:-]+|Basalt/[A-Za-z0-9._:-]+|Qwen4-35B-A3B-NVFP4|qwen4-35b-a3b-nvfp4)$`)
	validPerms         = map[string]bool{"acceptEdits": true, "plan": true, "default": true}
	validRoles         = map[string]bool{"": true, "alpha": true, "beta": true, "pup": true, "reviewer": true, "wolfe": true, "manager": true, "worker": true}
	validEfforts       = map[string]bool{"": true, "low": true, "medium": true, "high": true, "xhigh": true, "max": true}
)

// Turn-budget defaults. Max-effort Pup runs get a larger budget because they
// spend more turns per tool call; an explicit --max-turns always wins.
const (
	DefaultMaxTurns          = 30
	DefaultMaxTurnsEffortMax = 50
)

// ResolveMaxTurns picks the turn budget for one run. An explicit value (the
// CLI flag was passed, or a direct caller set MaxTurnsExplicit) always wins,
// including an explicit default. Without one, a non-default struct value from
// a direct Go caller is preserved, --effort max raises the budget to
// DefaultMaxTurnsEffortMax, and everything else gets DefaultMaxTurns.
func ResolveMaxTurns(maxTurns int, maxTurnsExplicit bool, effort string) int {
	if maxTurnsExplicit {
		if maxTurns <= 0 {
			return DefaultMaxTurns
		}
		return maxTurns
	}
	if maxTurns > 0 && maxTurns != DefaultMaxTurns {
		return maxTurns
	}
	if strings.EqualFold(strings.TrimSpace(effort), "max") {
		return DefaultMaxTurnsEffortMax
	}
	return DefaultMaxTurns
}

// Options configures one `howl run` Pup execution.
type Options struct {
	Model             string
	ModelExplicit     bool
	Task              string
	TaskFile          string
	Cwd               string
	PermissionMode    string
	Label             string
	RunID             string
	ResumeSessionID   string
	Sender            string
	ParentSessionID   string
	ProjectID         string
	Role              string
	Effort            string
	ReviewTier        string
	ForceModel        bool
	MaxTurns          int
	MaxTurnsExplicit  bool
	BasaltWaitTimeout time.Duration
	AllowedTools      []string
	ExtraAllowedTools []string

	// Paths overrides (auto-resolved if empty).
	RepoRoot       string
	ClaudeHome     string
	RunsDir        string
	WolfedenCfg    string
	FleetPolicyCfg string
	CCRBinary      string
	ClaudeBinary   string
}

// Meta mirrors <RunId>.meta.json expected by WolfeDen server.py.
type Meta struct {
	RunID             string                 `json:"run_id"`
	Label             string                 `json:"label"`
	Model             string                 `json:"model"`
	ResolvedModel     string                 `json:"resolved_model"`
	Transport         string                 `json:"transport,omitempty"`
	BillingSource     string                 `json:"billing_source,omitempty"`
	BillingLabel      string                 `json:"billing_label,omitempty"`
	Cwd               string                 `json:"cwd"`
	PermissionMode    string                 `json:"permission_mode"`
	Sender            string                 `json:"sender"`
	ParentSessionID   *string                `json:"parent_session_id"`
	ProjectID         *string                `json:"project_id,omitempty"`
	Role              *string                `json:"role"`
	Effort            *string                `json:"effort"`
	Status            string                 `json:"status"`
	PID               int                    `json:"pid"`
	StartedAt         string                 `json:"started_at"`
	UpdatedAt         string                 `json:"updated_at"`
	FinishedAt        *string                `json:"finished_at"`
	ExitCode          *int                   `json:"exit_code"`
	DurationS         *float64               `json:"duration_s"`
	LowSpendMode      bool                   `json:"low_spend_mode"`
	MaintenanceMode   bool                   `json:"maintenance_mode"`
	BuilderMaxRetries *int                   `json:"builder_max_retries"`
	ReviewerScopeGate bool                   `json:"reviewer_scope_gate"`
	SessionID         *string                `json:"session_id"`
	Usage             map[string]interface{} `json:"usage"`
	HitMaxTurns       bool                   `json:"hit_max_turns,omitempty"`
	BlockerSummary    string                 `json:"blocker_summary,omitempty"`

	// Local-basalt cap spillover telemetry: set when a local-basalt run found
	// the concurrency cap reached and was routed to an OpenRouter fallback
	// instead, so WolfeDen can show where the run actually went and why.
	SpilloverFrom             string   `json:"spillover_from,omitempty"`
	SpilloverTo               string   `json:"spillover_to,omitempty"`
	SpilloverReason           string   `json:"spillover_reason,omitempty"`
	LocalBasaltActiveAtLaunch *int     `json:"local_basalt_active_at_launch,omitempty"`
	LocalBasaltCap            *int     `json:"local_basalt_cap,omitempty"`
	SpilloverChainAttempted   []string `json:"spillover_chain_attempted,omitempty"`

	// Tiered reviewer routing telemetry (wp-4yc.7): records whether a Reviewer
	// Pup took the routine $0 local-basalt path or deep glm-pro path, and why.
	ReviewTier        string `json:"review_tier,omitempty"`
	ReviewRouteReason string `json:"review_route_reason,omitempty"`
}

// Result captures the final outcome of a Pup run.
type Result struct {
	RunID      string
	SessionID  string
	ExitCode   int
	OutputText string
	MetaPath   string
	EventsPath string
	Duration   time.Duration
}

// IsValidModel checks whether model is a built-in alias or valid OpenRouter/basalt/vLLM route.
func IsValidModel(model string) bool {
	if _, ok := config.BuiltinRouteKeys[model]; ok {
		return true
	}
	return validCustomModelRe.MatchString(model)
}

// ResolveModel maps a short key (e.g. "deepseek") to its concrete provider route.
func ResolveModel(model string) string {
	if mapped, ok := config.BuiltinRouteKeys[model]; ok {
		return mapped
	}
	// The NVFP4 quant is a bare Basalt model name, so it needs the provider
	// prefix the other local routes get from BuiltinRouteKeys.
	if strings.EqualFold(model, "Qwen4-35B-A3B-NVFP4") {
		return "basalt/Qwen4-35B-A3B-NVFP4"
	}
	return model
}

// IsNativeClaudeModel reports whether model names one of the native Claude
// aliases (claude-opus, claude-sonnet, claude-haiku, or their Anthropic/
// route spellings): those run the native `claude` CLI directly, bypassing CCR.
func IsNativeClaudeModel(model string) bool {
	return NativeClaudeCLIModel(model) != ""
}

// NativeClaudeCLIModel maps a native Claude alias to the --model value the
// native `claude` CLI accepts ("opus", "sonnet", "haiku"), or "" when model
// is not a native Claude alias. Matching trims whitespace and ignores case,
// and accepts both the short alias and the Anthropic/ route spelling.
func NativeClaudeCLIModel(model string) string {
	m := strings.ToLower(strings.TrimSpace(model))
	if cliModel, ok := config.NativeClaudeCLIModels[m]; ok {
		return cliModel
	}
	if rest, found := strings.CutPrefix(m, "anthropic/"); found {
		if cliModel, ok := config.NativeClaudeCLIModels[rest]; ok {
			return cliModel
		}
	}
	return ""
}

// RouteDecision holds the post-guardrail model, permission mode, and prompt contracts.
type RouteDecision struct {
	Model          string
	ResolvedModel  string
	PermissionMode string
	LowSpendActive bool
	LowSpendScope  string
	Maintenance    bool
	Warnings       []string
	PromptPrefix   string
}

// ModelPlatform maps a model name to the platform key the scoped Low-Spend
// rules reason about (claude, antigravity, codex, local-basalt, local-vllm,
// openrouter). Matching trims whitespace and ignores case; "" means the model
// is not recognised as belonging to a scoped platform.
func ModelPlatform(model string) string {
	m := strings.ToLower(strings.TrimSpace(model))
	switch {
	case strings.HasPrefix(m, "claude-"), strings.HasPrefix(m, "anthropic/"):
		return "claude"
	case m == "opus", m == "sonnet", m == "haiku", m == "fable":
		return "claude"
	case strings.HasPrefix(m, "antigravity-"), strings.HasPrefix(m, "openrouter/google/"):
		return "antigravity"
	case strings.Contains(m, "gemini"), strings.Contains(m, "neon"), strings.Contains(m, "carbon"),
		strings.Contains(m, "argon"), strings.Contains(m, "hydrogen"):
		return "antigravity"
	case strings.HasPrefix(m, "codex-"), strings.HasPrefix(m, "openai/"),
		strings.HasPrefix(m, "openrouter/openai/"), strings.HasPrefix(m, "gpt-"):
		return "codex"
	case m == "local-basalt", strings.HasPrefix(m, "basalt/"), m == "qwen4-35b-a3b-nvfp4":
		return "local-basalt"
	case m == "local-vllm", strings.HasPrefix(m, "vllm/"):
		return "local-vllm"
	case m == "qwen4", m == "deepseek", m == "glm", m == "glm-pro", strings.HasPrefix(m, "openrouter/"):
		return "openrouter"
	}
	return ""
}

// ApplyGuardrails enforces Low-Spend and Maintenance Mode rules cleanly without executing anything.
// It is the legacy global-only entry point: lowSpend selects the global scope.
func ApplyGuardrails(model, perm, role, label string, explicitModel, forceModel, lowSpend, maintenance bool) (RouteDecision, error) {
	scope := "none"
	if lowSpend {
		scope = "global"
	}
	return ApplyScopedGuardrails(model, perm, role, label, explicitModel, forceModel, config.LowSpendConfig{
		LowSpend:    lowSpend,
		Maintenance: maintenance,
		Scope:       scope,
	})
}

// ApplyScopedGuardrails enforces Low-Spend and Maintenance Mode rules with
// pack/platform scoping, without executing anything. Global Low-Spend (scope
// "" or "global") keeps the historical routing; a standby_exhausted or
// platform:<name> scope only redirects runs whose model belongs to an
// exhausted platform, leaving healthy primary-pack models untouched.
func ApplyScopedGuardrails(model, perm, role, label string, explicitModel, forceModel bool, cfg config.LowSpendConfig) (RouteDecision, error) {
	scope := strings.ToLower(strings.TrimSpace(cfg.Scope))

	exhaustedSet := map[string]bool{}
	for _, p := range cfg.ExhaustedPlatforms {
		if p = strings.ToLower(strings.TrimSpace(p)); p != "" {
			exhaustedSet[p] = true
		}
	}
	if rest, found := strings.CutPrefix(scope, "platform:"); found {
		if rest = strings.ToLower(strings.TrimSpace(rest)); rest != "" {
			exhaustedSet[rest] = true
		}
	}

	globalLowSpend := cfg.LowSpend && (scope == "" || scope == "global")
	modelPlat := ModelPlatform(model)
	scopedBlocked := !globalLowSpend &&
		(scope == "standby_exhausted" || strings.HasPrefix(scope, "platform:")) &&
		modelPlat != "" && exhaustedSet[modelPlat]

	scopeDisplay := scope
	if scope == "" {
		scopeDisplay = "none"
		if globalLowSpend {
			scopeDisplay = "global"
		}
	}

	dec := RouteDecision{
		Model:          model,
		PermissionMode: perm,
		LowSpendActive: globalLowSpend || scopedBlocked,
		LowSpendScope:  scopeDisplay,
		Maintenance:    cfg.Maintenance && globalLowSpend,
	}

	roleLow := strings.ToLower(strings.TrimSpace(role))
	labelLow := strings.ToLower(strings.TrimSpace(label))

	if dec.Maintenance && !forceModel {
		isIncident := strings.Contains(roleLow, "incident") || strings.Contains(labelLow, "incident")
		if !isIncident {
			return dec, errors.New("maintenance mode is active in ~/.claude/wolfeden.json: non-incident task runs are paused (pass --force-model or label as incident-watch to override)")
		}
		dec.PromptPrefix = "[MAINTENANCE MODE — INCIDENT-WATCH ONLY: Pause all normal feature/task work and only run incident-watch.]"
	}

	if globalLowSpend && !forceModel {
		origModel := dec.Model
		origPerm := dec.PermissionMode

		switch {
		case roleLow == "reviewer":
			dec.Model = "glm-pro"
			dec.PermissionMode = "plan"
		case roleLow == "beta" || roleLow == "manager":
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[low-spend] Betas should remain idle in Alpha-gated Low-Spend Mode (only <=10-line handoffs for WIP). Routing %s -> glm-pro (plan).", origModel))
			if dec.Model != "local-vllm" && dec.Model != "local-basalt" {
				dec.Model = "glm-pro"
			}
			dec.PermissionMode = "plan"
		case dec.PermissionMode == "plan":
			if dec.Model != "local-vllm" && dec.Model != "local-basalt" && dec.Model != "glm-pro" {
				dec.Model = "local-vllm"
			}
		default:
			if dec.Model == "local-vllm" || dec.Model == "local-basalt" {
				dec.Warnings = append(dec.Warnings,
					fmt.Sprintf("[low-spend] Local Qwen4 (%s) is read-only/tests only in Low-Spend Mode; routing build -> qwen4 (OpenRouter fallback: qwen4 -> deepseek -> glm; pass --force-model to bypass).", dec.Model))
				dec.Model = "qwen4"
			} else if dec.Model != "qwen4" && dec.Model != "deepseek" && dec.Model != "glm" {
				dec.Model = "qwen4"
			}
		}

		if explicitModel && (origModel != dec.Model || origPerm != dec.PermissionMode) {
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[low-spend] Routed %s (%s) -> %s (%s) (pass --force-model to bypass).", origModel, origPerm, dec.Model, dec.PermissionMode))
		}
		dec.Warnings = append(dec.Warnings,
			fmt.Sprintf("[low-spend] Alpha-gated Low-Spend Mode active (Builders->qwen4/deepseek/glm max 2 retries, Reviewers->glm-pro plan git-status gate, Qwen4->read-only/tests; running %s/%s).", dec.Model, dec.PermissionMode))

		var contracts []string
		if roleLow == "reviewer" {
			contracts = append(contracts, "[LOW-SPEND REVIEWER CONTRACT: Read-only first pass. Run 'git status' to flag any stray scratch files or out-of-scope edits, then end with ONLY: Must-fix / Scope-check / Verified.]")
		} else if roleLow != "beta" && roleLow != "manager" && dec.PermissionMode != "plan" {
			contracts = append(contracts, "[LOW-SPEND BUILDER GUARDRAIL: Never run git fetch/commit/merge/push. Cap retries at 2 failed attempts on the same error, then stop and report the blocker cleanly for escalation (qwen4 -> deepseek -> glm -> Alpha).]")
		}
		if dec.PromptPrefix != "" {
			contracts = append([]string{dec.PromptPrefix}, contracts...)
		}
		dec.PromptPrefix = strings.Join(contracts, "\n\n")
	}

	if scopedBlocked && !forceModel {
		origModel := dec.Model
		origPerm := dec.PermissionMode

		switch {
		case roleLow == "reviewer":
			dec.Model = "glm-pro"
			dec.PermissionMode = "plan"
		case roleLow == "beta" || roleLow == "manager":
			dec.Model = "glm-pro"
			dec.PermissionMode = "plan"
		case dec.PermissionMode == "plan":
			dec.Model = "local-vllm"
		default:
			dec.Model = "qwen4"
		}

		dec.Warnings = append(dec.Warnings,
			fmt.Sprintf("[low-spend:%s] Platform %s is exhausted (scope=%s); routing %s (%s) -> %s (%s) (pass --force-model to bypass).",
				modelPlat, modelPlat, scope, origModel, origPerm, dec.Model, dec.PermissionMode))

		var contracts []string
		if roleLow == "reviewer" {
			contracts = append(contracts, "[LOW-SPEND REVIEWER CONTRACT: Read-only first pass. Run 'git status' to flag any stray scratch files or out-of-scope edits, then end with ONLY: Must-fix / Scope-check / Verified.]")
		} else if roleLow != "beta" && roleLow != "manager" && dec.PermissionMode != "plan" {
			contracts = append(contracts, "[LOW-SPEND BUILDER GUARDRAIL: Never run git fetch/commit/merge/push. Cap retries at 2 failed attempts on the same error, then stop and report the blocker cleanly for escalation (qwen4 -> deepseek -> glm -> Alpha).]")
		}
		if dec.PromptPrefix != "" {
			contracts = append([]string{dec.PromptPrefix}, contracts...)
		}
		dec.PromptPrefix = strings.Join(contracts, "\n\n")
	}

	dec.ResolvedModel = ResolveModel(dec.Model)
	return dec, nil
}

// Run executes a Pup run end-to-end, streaming WolfeDen logs cleanly.
func Run(opts Options) (Result, error) {
	t := theme.Default()
	res := Result{ExitCode: 1}

	if !IsValidReviewTier(opts.ReviewTier) {
		return res, fmt.Errorf("invalid --review-tier %q: expected auto|routine|deep", opts.ReviewTier)
	}
	if strings.TrimSpace(opts.ReviewTier) != "" {
		if strings.TrimSpace(opts.Role) == "" {
			opts.Role = "reviewer"
		} else if !strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
			return res, fmt.Errorf("--review-tier %q is only supported with --role reviewer", opts.ReviewTier)
		}
	}
	if opts.Model == "" {
		opts.Model = "qwen4"
	}
	if strings.EqualFold(strings.TrimSpace(opts.Model), "auto") {
		if !strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
			return res, errors.New("--model auto is only supported with --role reviewer")
		}
		opts.Model = "auto"
	} else if !IsValidModel(opts.Model) {
		return res, fmt.Errorf("invalid --model %q: expected qwen4|deepseek|glm|glm-pro|claude-opus|claude-sonnet|claude-haiku|local-vllm|local-basalt|antigravity-*|codex-* or OpenRouter/<org>/<model>", opts.Model)
	}
	if opts.PermissionMode == "" {
		opts.PermissionMode = "acceptEdits"
	}
	if !validPerms[opts.PermissionMode] {
		return res, fmt.Errorf("invalid --permission-mode %q: expected acceptEdits|plan|default", opts.PermissionMode)
	}
	if !validRoles[opts.Role] {
		return res, fmt.Errorf("invalid --role %q", opts.Role)
	}
	if !validEfforts[opts.Effort] {
		return res, fmt.Errorf("invalid --effort %q", opts.Effort)
	}
	if opts.Sender == "" {
		opts.Sender = "orchestrator"
	}
	opts.AllowedTools = ResolveAllowedTools(opts.AllowedTools, opts.ExtraAllowedTools)
	if err := ValidateAllowedTools(opts.AllowedTools); err != nil {
		return res, err
	}
	if opts.Cwd == "" {
		wd, err := os.Getwd()
		if err != nil {
			return res, err
		}
		opts.Cwd = wd
	}
	if info, err := os.Stat(opts.Cwd); err != nil || !info.IsDir() {
		return res, fmt.Errorf("working directory not found: %s", opts.Cwd)
	}

	var promptText string
	switch {
	case opts.TaskFile != "":
		b, err := os.ReadFile(opts.TaskFile)
		if err != nil {
			return res, fmt.Errorf("task-file not found (%s): %w", opts.TaskFile, err)
		}
		promptText = strings.TrimPrefix(string(b), "\xef\xbb\xbf")
	case opts.Task != "":
		promptText = opts.Task
	default:
		return res, errors.New("provide either --task or --task-file")
	}

	paths, err := config.ResolvePaths(opts.RepoRoot, opts.ClaudeHome)
	if err != nil {
		return res, err
	}
	if opts.RunsDir != "" {
		paths.RunsDir = opts.RunsDir
	}
	if opts.WolfedenCfg != "" {
		paths.WolfedenCfg = opts.WolfedenCfg
	}
	if opts.FleetPolicyCfg != "" {
		paths.FleetPolicyCfg = opts.FleetPolicyCfg
	}
	if opts.CCRBinary != "" {
		paths.CCRCmd = opts.CCRBinary
	}
	if opts.ClaudeBinary != "" {
		paths.ClaudeCmd = opts.ClaudeBinary
	}

	if opts.RunID == "" {
		opts.RunID = generateRunID()
	}
	res.RunID = opts.RunID

	if opts.Label == "" {
		oneLine := strings.Join(strings.Fields(promptText), " ")
		if len(oneLine) > 60 {
			oneLine = oneLine[:60]
		}
		opts.Label = oneLine
	}

	if err := os.MkdirAll(paths.RunsDir, 0o755); err != nil {
		return res, err
	}
	metaPath := filepath.Join(paths.RunsDir, opts.RunID+".meta.json")
	eventsPath := filepath.Join(paths.RunsDir, opts.RunID+".events.jsonl")
	res.MetaPath = metaPath
	res.EventsPath = eventsPath

	// prevUsage carries the previous invocation's accumulated usage into a
	// --resume run so num_turns, tokens, duration and cost add up across
	// invocations instead of being overwritten by the resume call's result.
	var prevUsage map[string]interface{}
	startStamp := isoNow()
	if opts.ResumeSessionID != "" {
		if prevBytes, err := os.ReadFile(metaPath); err == nil {
			var prev Meta
			if json.Unmarshal(prevBytes, &prev) == nil {
				if prev.StartedAt != "" {
					startStamp = prev.StartedAt
				}
				if opts.Label == "" && prev.Label != "" {
					opts.Label = prev.Label
				}
				if opts.ParentSessionID == "" && prev.ParentSessionID != nil {
					opts.ParentSessionID = *prev.ParentSessionID
				}
				if opts.ProjectID == "" && prev.ProjectID != nil {
					opts.ProjectID = *prev.ProjectID
				}
				if opts.Role == "" && prev.Role != nil {
					opts.Role = *prev.Role
				}
				if opts.Effort == "" && prev.Effort != nil {
					opts.Effort = *prev.Effort
				}
				// Only a meta that recorded a real result event may seed the
				// accumulator (checked again below): an interrupted run's live
				// counters must not double-count into the resumed run's result.
				if prev.Usage != nil && (prev.Usage["subtype"] != nil || prev.Usage["usage"] != nil) {
					prevUsage = prev.Usage
				}
			}
		}
	}

	capCfg := config.ReadLocalBasaltCapConfig(paths)

	// Smart reviewer tiering (wp-4yc.7): route routine small diffs to $0
	// local-basalt (--effort max) when a Basalt reviewer slot is free, and
	// deep/high-risk diffs to glm-pro (--effort medium, --max-turns 25).
	reviewRoute := SelectReviewerRoute(opts, paths.RunsDir, capCfg, promptText)
	opts.Model = reviewRoute.Model
	reviewTier := reviewRoute.ReviewTier
	reviewRouteReason := reviewRoute.ReviewRouteReason

	lowSpendCfg := config.ReadLowSpendConfig(paths.WolfedenCfg)
	dec, err := ApplyScopedGuardrails(opts.Model, opts.PermissionMode, opts.Role, opts.Label, opts.ModelExplicit && !reviewRoute.AutoSelected, opts.ForceModel, lowSpendCfg)
	if err != nil {
		return res, err
	}
	opts.Model = dec.Model
	opts.PermissionMode = dec.PermissionMode
	if len(reviewRoute.Warnings) > 0 {
		dec.Warnings = append(reviewRoute.Warnings, dec.Warnings...)
	}
	if strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") && dec.LowSpendActive && IsGLMProModel(opts.Model) && reviewTier == "routine" {
		reviewTier = "deep"
		reviewRouteReason = "low_spend_reviewer_glm_pro"
	}

	// Reviewer effort & turn-budget defaults (wp-4yc.7): resolved after resume
	// restores inherited effort/role and after smart reviewer tiering +
	// guardrails settle the model.
	effortWasEmpty := strings.TrimSpace(opts.Effort) == ""
	resolvedEffort, effortWarnings := ResolveReviewerDefaults(opts.Model, opts.Role, opts.Effort, opts.ForceModel)
	opts.Effort = resolvedEffort
	if len(effortWarnings) > 0 {
		dec.Warnings = append(dec.Warnings, effortWarnings...)
	}
	opts.MaxTurns = ResolveRunMaxTurns(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model)

	// Role-aware local-basalt concurrency cap (wp-4yc.5): 2 Builders + 2
	// Reviewers (combined hard cap <= 4). Claim a slot before launch; if full,
	// optionally wait up to BasaltWaitTimeout, then spill over or fail fast.
	var basaltLease *BasaltSlotLease
	var spilloverChain []string
	spilledOver := false
	spilloverFrom := ""
	spilloverReason := SpilloverReasonCapReached
	activeAtLaunch := 0
	basaltCap := 0
	if ModelPlatform(opts.Model) == "local-basalt" {
		waitTimeout := opts.BasaltWaitTimeout
		if waitTimeout <= 0 && capCfg.WaitSeconds > 0 {
			waitTimeout = time.Duration(capCfg.WaitSeconds) * time.Second
		}
		outcome, serr := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
			RunsDir:     paths.RunsDir,
			RunID:       opts.RunID,
			Model:       opts.Model,
			Role:        opts.Role,
			TotalCap:    capCfg.MaxConcurrent,
			BuilderCap:  capCfg.MaxBuilders,
			ReviewerCap: capCfg.MaxReviewers,
			WaitTimeout: waitTimeout,
			OnWait: func(o BasaltSlotOutcome) {
				roleLabel := "local-basalt"
				cur, limit := o.ActiveTotal, o.TotalCap
				if o.DeniedReason == SpilloverReasonBuilderCapReached {
					roleLabel = "local-basalt builder"
					cur, limit = o.ActiveRole, o.RoleCap
				} else if o.DeniedReason == SpilloverReasonReviewerCapReached {
					roleLabel = "local-basalt reviewer"
					cur, limit = o.ActiveRole, o.RoleCap
				}
				fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(fmt.Sprintf("[local-basalt-cap] %d/%d %s slots in use; queueing up to %s for a free $0 local-basalt slot.", cur, limit, roleLabel, waitTimeout.Round(time.Second))))
			},
		})
		if serr != nil {
			return res, fmt.Errorf("failed to acquire local-basalt slot: %w", serr)
		}
		if outcome.Acquired {
			basaltLease = outcome.Lease
			defer basaltLease.Release()
			activeAtLaunch = outcome.ActiveTotal
			basaltCap = outcome.TotalCap
		} else {
			spilloverReason = outcome.DeniedReason
			if spilloverReason == "" {
				spilloverReason = SpilloverReasonCapReached
			}
			slotKind := "local-basalt"
			activeAtLaunch = outcome.ActiveTotal
			basaltCap = outcome.TotalCap
			if spilloverReason == SpilloverReasonBuilderCapReached {
				slotKind = "local-basalt builder"
				activeAtLaunch = outcome.ActiveRole
				basaltCap = outcome.RoleCap
			} else if spilloverReason == SpilloverReasonReviewerCapReached {
				slotKind = "local-basalt reviewer"
				activeAtLaunch = outcome.ActiveRole
				basaltCap = outcome.RoleCap
			}
			if !capCfg.AllowOpenRouterSpillover {
				res.ExitCode = 2
				return res, fmt.Errorf("%s concurrent cap reached (%d/%d active, reason=%s) and OpenRouter spillover is disabled in fleet policy", slotKind, activeAtLaunch, basaltCap, spilloverReason)
			}
			// Queue-first Builder policy (wp-4yc.5): do not silently spill excess
			// Builders to Flash models (qwen4/deepseek/glm) unless fleet policy
			// opts into builder_spillover_policy="spillover" or --force-model is passed.
			if spilloverReason == SpilloverReasonBuilderCapReached &&
				capCfg.BuilderSpilloverPolicy == "queue" &&
				!opts.ForceModel {
				res.ExitCode = 2
				return res, fmt.Errorf("%s concurrent cap reached (%d/%d active, reason=%s): builder_spillover_policy=queue blocks Flash spillover — pass --basalt-wait <sec> to queue for a free $0 local-basalt slot, or pass --force-model / set builder_spillover_policy=spillover", slotKind, activeAtLaunch, basaltCap, spilloverReason)
			}
			spilledOver = true
			spilloverFrom = opts.Model
			if strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
				spilloverChain = []string{"glm-pro"}
				opts.Model = "glm-pro"
				reviewTier = "deep"
				if spilloverReason == SpilloverReasonReviewerCapReached {
					reviewRouteReason = "routine_diff_basalt_reviewer_slots_full"
				} else {
					reviewRouteReason = "routine_diff_basalt_slots_full"
				}
				// Re-apply glm-pro reviewer effort/max-turns defaults after fallback.
				if effortWasEmpty {
					opts.Effort = ""
				}
				resolvedEff, effWarns := ResolveReviewerDefaults(opts.Model, opts.Role, opts.Effort, opts.ForceModel)
				opts.Effort = resolvedEff
				dec.Warnings = append(dec.Warnings, effWarns...)
				opts.MaxTurns = ResolveRunMaxTurns(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model)
			} else {
				spilloverChain = capCfg.EffectiveSpilloverChain()
				opts.Model = spilloverChain[0]
			}
			dec.Model = opts.Model
			dec.ResolvedModel = ResolveModel(opts.Model)
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[local-basalt-cap] %d/%d %s slots in use; spilling over %s -> %s (%s) (fallback chain: %s).", activeAtLaunch, basaltCap, slotKind, spilloverFrom, opts.Model, dec.ResolvedModel, strings.Join(spilloverChain, " -> ")))
		}
	}

	if dec.PromptPrefix != "" && !strings.Contains(promptText, "LOW-SPEND") && !strings.Contains(promptText, "INCIDENT-WATCH ONLY") {
		promptText = dec.PromptPrefix + "\n\n" + promptText
	}
	promptText = applyHeadlessGuardrail(promptText, opts.PermissionMode, opts.ResumeSessionID)

	opts.ProjectID = strings.TrimSpace(opts.ProjectID)
	if opts.ProjectID == "" {
		opts.ProjectID = strings.TrimSpace(os.Getenv("WOLFEDEN_PROJECT_ID"))
	}

	nowStamp := isoNow()
	meta := Meta{
		RunID:             opts.RunID,
		Label:             opts.Label,
		Model:             opts.Model,
		ResolvedModel:     dec.ResolvedModel,
		Cwd:               opts.Cwd,
		PermissionMode:    opts.PermissionMode,
		Sender:            opts.Sender,
		ParentSessionID:   strPtrOrNil(opts.ParentSessionID),
		ProjectID:         strPtrOrNil(opts.ProjectID),
		Role:              strPtrOrNil(opts.Role),
		Effort:            strPtrOrNil(opts.Effort),
		Status:            "running",
		PID:               os.Getpid(),
		StartedAt:         startStamp,
		UpdatedAt:         nowStamp,
		LowSpendMode:      dec.LowSpendActive,
		MaintenanceMode:   dec.Maintenance,
		ReviewerScopeGate: dec.LowSpendActive,
		SessionID:         strPtrOrNil(opts.ResumeSessionID),
	}
	if spilledOver {
		meta.SpilloverFrom = spilloverFrom
		meta.SpilloverTo = opts.Model
		meta.SpilloverReason = spilloverReason
		act := activeAtLaunch
		meta.LocalBasaltActiveAtLaunch = &act
		capVal := basaltCap
		meta.LocalBasaltCap = &capVal
		meta.SpilloverChainAttempted = []string{opts.Model}
	}
	if reviewTier != "" {
		meta.ReviewTier = reviewTier
		meta.ReviewRouteReason = reviewRouteReason
	}
	// Native Claude runs bypass CCR entirely: stamp the transport and billing
	// source so WolfeDen's billing card matches what actually ran. Checked
	// after the guardrails, so a Low-Spend redirect (claude-* -> glm-pro /
	// qwen4) is never stamped as claude_cli. Direct-Anthropic runs (the claude
	// CLI pointed straight at ANTHROPIC_BASE_URL, no local CCR) stamp their
	// own transport; a native Claude alias keeps priority over both.
	if IsNativeClaudeModel(opts.Model) {
		meta.Transport = "claude_cli"
		if strings.TrimSpace(os.Getenv("ANTHROPIC_API_KEY")) != "" {
			meta.BillingSource = "claude_api"
			meta.BillingLabel = "Claude API"
		} else {
			meta.BillingSource = "plan"
			meta.BillingLabel = "Claude Plan"
		}
	} else if isDirectAnthropicMode(os.Environ()) {
		meta.Transport = "direct_anthropic"
	}
	if dec.LowSpendActive {
		two := 2
		meta.BuilderMaxRetries = &two
	}

	if err := writeMeta(metaPath, &meta); err != nil {
		return res, err
	}

	// Synthetic user turn so WolfeDen renders the brief before upstream output arrives.
	firstTurn, _ := json.Marshal(map[string]interface{}{
		"type":      "harness_user",
		"timestamp": nowStamp,
		"sender":    opts.Sender,
		"text":      promptText,
	})
	if opts.ResumeSessionID != "" {
		if _, err := os.Stat(eventsPath); err == nil {
			_ = appendLine(eventsPath, string(firstTurn))
		} else {
			_ = os.WriteFile(eventsPath, append(firstTurn, '\n'), 0o644)
		}
	} else {
		_ = os.WriteFile(eventsPath, append(firstTurn, '\n'), 0o644)
	}

	// Warnings are logged after the synthetic first turn: a fresh run creates
	// the events file with a truncating write, so anything appended before
	// that would be wiped instead of reaching WolfeDen.
	for _, w := range dec.Warnings {
		fmt.Fprintln(os.Stderr, t.Gold.Render(w))
		_ = appendStderrEvent(eventsPath, w)
	}

	claudeArgs := []string{
		"-p",
		"--permission-mode", opts.PermissionMode,
		"--max-turns", fmt.Sprintf("%d", opts.MaxTurns),
		"--output-format", "stream-json",
		"--verbose",
	}
	if opts.ResumeSessionID != "" {
		claudeArgs = append(claudeArgs, "--resume", opts.ResumeSessionID)
	} else if os.Getenv("WOLFEPACK_BENCHMARK_MODE") == "1" && os.Getenv("HOWL_ALLOW_SESSION_PERSISTENCE") != "1" {
		// Host benchmark runs skip session persistence. An isolated container
		// sandbox (HOWL_ALLOW_SESSION_PERSISTENCE=1) keeps it: its
		// CLAUDE_CONFIG_DIR is a throwaway dir, and the MaxTurns wrap-up's
		// --resume only works if the session was persisted in that dir.
		claudeArgs = append(claudeArgs, "--no-session-persistence")
	}
	if opts.Effort != "" {
		claudeArgs = append(claudeArgs, "--effort", opts.Effort)
	}
	if opts.PermissionMode != "plan" && len(opts.AllowedTools) > 0 {
		claudeArgs = append(claudeArgs, "--allowedTools", strings.Join(opts.AllowedTools, ","))
	}

	tag := dec.ResolvedModel
	fmt.Fprintf(os.Stderr, "%s\n", t.Cyan.Render(fmt.Sprintf("[howl] model=%s mode=%s cwd=%s", tag, opts.PermissionMode, opts.Cwd)))

	startTime := time.Now()
	state := newStreamState()
	state.startTime = startTime
	if prevUsage != nil {
		meta.Usage = prevUsage
		state.usage = prevUsage
		// Seed the accumulator only when the previous invocation actually
		// produced a result: its num_turns/usage then sum on top instead of
		// a resumed run's live tokens double-counting into the new result.
		if prevUsage["subtype"] != nil {
			state.accumulatedUsage = prevUsage
		}
	}
	exitCode := invokeWorkerCLI(paths, opts, dec.ResolvedModel, promptText, claudeArgs, metaPath, eventsPath, &meta, state)

	// A spilled-over run that dies before its first turn is a failed candidate:
	// walk the rest of the fleet policy's fallback chain (qwen4 -> deepseek ->
	// glm by default), re-stamping the meta at every step so WolfeDen follows
	// the run live. A worker that already produced turns or a result ran for
	// real, so its output stands; a credential/config failure cannot be fixed
	// by another model, so the run stops at the first one instead of burning
	// the rest of the chain.
	if spilledOver && exitCode != 0 && state.turns == 0 && strings.TrimSpace(state.finalResultText) == "" {
		if paths.CCRCmd == "" || isOpenRouterConfigOrAuthFailure(state.stderrSnapshot()) {
			msg := "[local-basalt-cap] OpenRouter spillover failed due to missing OpenRouter API key or CCR configuration; not retrying fallback chain."
			fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
			_ = appendStderrEvent(eventsPath, msg)
		} else {
			for idx := 1; idx < len(spilloverChain); idx++ {
				nextModel := spilloverChain[idx]
				nextResolved := ResolveModel(nextModel)
				msg := fmt.Sprintf("[local-basalt-cap] Spillover candidate %s failed before first turn (exit=%d); falling back to %s (%s).", opts.Model, exitCode, nextModel, nextResolved)
				fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
				_ = appendStderrEvent(eventsPath, msg)

				opts.Model = nextModel
				dec.Model = nextModel
				dec.ResolvedModel = nextResolved
				meta.Model = nextModel
				meta.ResolvedModel = nextResolved
				meta.SpilloverTo = nextModel
				meta.SpilloverChainAttempted = append(meta.SpilloverChainAttempted, nextModel)
				meta.UpdatedAt = isoNow()
				_ = writeMeta(metaPath, &meta)

				state.resetStderrLines()
				exitCode = invokeWorkerCLI(paths, opts, dec.ResolvedModel, promptText, claudeArgs, metaPath, eventsPath, &meta, state)
				if exitCode == 0 || state.turns > 0 || strings.TrimSpace(state.finalResultText) != "" || isOpenRouterConfigOrAuthFailure(state.stderrSnapshot()) {
					break
				}
			}
		}
	}

	wrapAttempted := false
	wrapExitCode := 0
	if state.hitMaxTurns && strings.TrimSpace(state.finalResultText) == "" {
		msg := fmt.Sprintf("Worker reached MaxTurns (%d) without a final report — requesting a read-only wrap-up summary.", opts.MaxTurns)
		_ = appendStderrEvent(eventsPath, msg)
		fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render("[howl] "+msg))
		if meta.SessionID != nil && *meta.SessionID != "" {
			wrapAttempted = true
			wrapArgs := buildWrapUpArgs(*meta.SessionID, opts.Effort)
			wrapPrompt := fmt.Sprintf("You reached your turn limit (%d turns). Without calling any more tools, write a concise final report: (1) what you completed, (2) files modified, (3) test/check results so far, and (4) anything still unfinished.", opts.MaxTurns)
			wrapExitCode = invokeWorkerCLI(paths, opts, dec.ResolvedModel, wrapPrompt, wrapArgs, metaPath, eventsPath, &meta, state)
		}
		if gs := gitShortStatus(opts.Cwd); gs != "" {
			footer := fmt.Sprintf("\n\n[howl] Note: hit MaxTurns (%d). Working tree status:\n%s", opts.MaxTurns, gs)
			if state.finalResultText != "" {
				state.finalResultText = strings.TrimRight(state.finalResultText, "\n") + footer
			} else if state.lastAssistantText != "" {
				state.lastAssistantText = strings.TrimRight(state.lastAssistantText, "\n") + footer
			} else {
				state.finalResultText = strings.TrimLeft(footer, "\n")
			}
		}
	}

	resolvedOut := strings.TrimSpace(state.finalResultText)
	if resolvedOut == "" {
		resolvedOut = strings.TrimSpace(state.lastAssistantText)
	}
	if exitCode == 0 && resolvedOut == "" {
		emptyMsg := "Worker exited 0 with empty output (possible upstream stream drop)."
		_ = appendStderrEvent(eventsPath, emptyMsg)
		fmt.Fprintf(os.Stderr, "%s\n", t.Rose.Render("[howl] ERROR: "+emptyMsg))
		exitCode = 3
	}

	elapsed := time.Since(startTime)
	endStamp := isoNow()
	meta.Status = resolveFinalStatus(exitCode, state.hitMaxTurns, wrapAttempted, wrapExitCode, resolvedOut)
	if meta.Status == "blocked" {
		meta.BlockerSummary, _ = extractBlockedSummary(resolvedOut)
	} else {
		meta.BlockerSummary = ""
	}
	meta.HitMaxTurns = state.hitMaxTurns
	meta.FinishedAt = &endStamp
	meta.UpdatedAt = endStamp
	meta.ExitCode = &exitCode
	durSec := float64(int(elapsed.Seconds()*10+0.5)) / 10.0
	meta.DurationS = &durSec
	if state.usage != nil {
		meta.Usage = state.usage
	} else {
		// The run ended (or crashed) before any result event: flush the live
		// counters so the stopped run keeps its usage instead of having it
		// overwritten with nil.
		state.flushIncrementalMeta(metaPath, &meta, true)
	}
	_ = writeMeta(metaPath, &meta)

	fmt.Fprintf(os.Stderr, "%s\n", t.Muted.Render(fmt.Sprintf("[howl] finished in %.1fs (status=%s, exit=%d)", durSec, meta.Status, exitCode)))

	outText := state.finalResultText
	if outText == "" {
		outText = state.lastAssistantText
	}
	if outText != "" {
		fmt.Println(outText)
	}

	if meta.SessionID != nil {
		res.SessionID = *meta.SessionID
	}
	res.ExitCode = exitCode
	res.OutputText = outText
	res.Duration = elapsed
	if exitCode != 0 {
		return res, fmt.Errorf("worker exited with code %d", exitCode)
	}
	return res, nil
}

type streamState struct {
	mu                sync.Mutex
	finalResultText   string
	lastAssistantText string
	usage             map[string]interface{}
	hitMaxTurns       bool

	// lastStderrLines keeps the most recent raw (non-JSON) stderr lines,
	// bounded to stderrLineLimit, so the local-basalt spillover fallback can
	// tell an OpenRouter credential/config failure from a per-model failure.
	// Guarded by mu: stdout and stderr are scanned by two goroutines.
	lastStderrLines []string

	// metaMu serialises meta.json read-modify-writes: stdout and stderr are
	// scanned concurrently and both call writeMeta.
	metaMu sync.Mutex

	// Live progress / incremental usage tracking.
	startTime         time.Time
	lastProgressEmit  time.Time
	lastMetaFlush     time.Time
	turns             int
	lastTool          string
	thinkingTokens    int64
	seenMessageIDs    map[string]bool
	liveTokens        map[string]tokenCounts
	accumulatedUsage  map[string]interface{}
	progressWriter    io.Writer
	progressInterval  time.Duration
	heartbeatInterval time.Duration

	// Live output-token estimation for providers that stream
	// output_tokens: 0 on intermediate assistant events (Basalt/CCR):
	// characters seen in thinking, text and tool_use content blocks.
	thinkingBlockChars int64
	estTextToolChars   int64
}

// tokenCounts holds the per-message usage maxima WolfeDen also tracks
// (streaming chunks repeat a message id with growing output_tokens).
type tokenCounts struct {
	inputTokens   int64
	cacheCreation int64
	cacheRead     int64
	outputTokens  int64
}

func newStreamState() *streamState {
	return &streamState{
		seenMessageIDs:    map[string]bool{},
		liveTokens:        map[string]tokenCounts{},
		progressWriter:    os.Stderr,
		progressInterval:  15 * time.Second,
		heartbeatInterval: 30 * time.Second,
	}
}

// buildNativeClaudeEnv returns a copy of environ with the CCR-injected proxy
// variables removed, so a native `claude` CLI run signs in with the user's own
// plan (or ANTHROPIC_API_KEY) instead of being silently routed through a
// local CCR/Basalt proxy. ANTHROPIC_AUTH_TOKEN is stripped only when the base
// URL pointed at a local host: that keeps CCR's dummy token from interfering
// with native plan OAuth, while a remote proxy's credentials stay untouched.
// Key matching is case-insensitive, as Windows environment keys are.
func buildNativeClaudeEnv(environ []string) []string {
	baseURL := ""
	hadBaseURL := false
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 && strings.EqualFold(kv[:i], "ANTHROPIC_BASE_URL") {
			baseURL = kv[i+1:]
			hadBaseURL = true
		}
	}
	stripAuthToken := false
	if hadBaseURL {
		lower := strings.ToLower(baseURL)
		if strings.Contains(lower, "127.0.0.1") || strings.Contains(lower, "localhost") {
			stripAuthToken = true
		}
	}
	out := make([]string, 0, len(environ))
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			key := kv[:i]
			if strings.EqualFold(key, "ANTHROPIC_BASE_URL") || strings.EqualFold(key, "CLAUDECODE") {
				continue
			}
			if stripAuthToken && strings.EqualFold(key, "ANTHROPIC_AUTH_TOKEN") {
				continue
			}
		}
		out = append(out, kv)
	}
	return out
}

// isDirectAnthropicMode reports whether the run should invoke the `claude`
// CLI straight against the endpoint in ANTHROPIC_BASE_URL instead of routing
// through the local CCR proxy. Both variables must be present: the flag alone
// leaves the CLI pointing at the default Anthropic endpoint, and a base URL
// alone is ordinary CCR setup. The flag counts as on only for 1, true or yes
// (trimmed, case-insensitive). Key matching is case-insensitive, as Windows
// environment keys are, and the last duplicate entry wins.
func isDirectAnthropicMode(environ []string) bool {
	flag, baseURL := "", ""
	haveFlag, haveBaseURL := false, false
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			if strings.EqualFold(kv[:i], "HOWL_DIRECT_ANTHROPIC") {
				flag, haveFlag = kv[i+1:], true
			} else if strings.EqualFold(kv[:i], "ANTHROPIC_BASE_URL") {
				baseURL, haveBaseURL = kv[i+1:], true
			}
		}
	}
	if !haveFlag || !haveBaseURL {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(flag)) {
	case "1", "true", "yes":
		return strings.TrimSpace(baseURL) != ""
	}
	return false
}

// buildDirectAnthropicEnv returns a copy of environ for a direct-Anthropic
// `claude` CLI run. CLAUDECODE is stripped (it marks a nested Claude Code
// session the CLI must not see); everything else — the endpoint URL, any
// caller-supplied credential, CLAUDE_CONFIG_DIR — is preserved. When neither
// ANTHROPIC_API_KEY nor ANTHROPIC_AUTH_TOKEN carries a value, a placeholder
// ANTHROPIC_API_KEY is injected (replacing any empty one) so the CLI skips its
// interactive OAuth login against the custom endpoint. Key matching is
// case-insensitive, and the input slice is never mutated.
func buildDirectAnthropicEnv(environ []string) []string {
	hasCredential := false
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			key := kv[:i]
			if (strings.EqualFold(key, "ANTHROPIC_API_KEY") || strings.EqualFold(key, "ANTHROPIC_AUTH_TOKEN")) &&
				strings.TrimSpace(kv[i+1:]) != "" {
				hasCredential = true
			}
		}
	}
	injectPlaceholder := !hasCredential
	out := make([]string, 0, len(environ)+1)
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			key := kv[:i]
			if strings.EqualFold(key, "CLAUDECODE") {
				continue
			}
			if injectPlaceholder && strings.EqualFold(key, "ANTHROPIC_API_KEY") {
				// Drop the empty entry so the placeholder is the only key.
				continue
			}
		}
		out = append(out, kv)
	}
	if injectPlaceholder {
		out = append(out, "ANTHROPIC_API_KEY=howl-direct-local")
	}
	return out
}

func invokeWorkerCLI(paths config.Paths, opts Options, resolvedModel, promptBody string, cliArgs []string, metaPath, eventsPath string, meta *Meta, state *streamState) int {
	// Native Claude aliases run the real `claude` CLI directly: never the CCR
	// wrapper, and never with CCR's proxy environment inherited.
	nativeClaude := IsNativeClaudeModel(opts.Model) || IsNativeClaudeModel(resolvedModel)
	// Direct-Anthropic mode runs the same `claude` CLI against the endpoint in
	// ANTHROPIC_BASE_URL with no local CCR in the path; a native Claude alias
	// always wins so plan billing keeps its own transport and env.
	directAnthropic := !nativeClaude && isDirectAnthropicMode(os.Environ())
	var binPath, cliModel string
	if nativeClaude {
		binPath = paths.ClaudeCmd
		if binPath == "" {
			errMsg := "claude CLI not found on PATH or in ~/.local/bin. Install Claude Code before using --model claude-opus|claude-sonnet|claude-haiku."
			_ = appendStderrEvent(eventsPath, errMsg)
			state.recordStderrLine(errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		cliModel = NativeClaudeCLIModel(opts.Model)
		if cliModel == "" {
			cliModel = NativeClaudeCLIModel(resolvedModel)
		}
	} else if directAnthropic {
		binPath = paths.ClaudeCmd
		if binPath == "" {
			errMsg := "claude CLI not found on PATH or in ~/.local/bin (required when HOWL_DIRECT_ANTHROPIC=1)."
			_ = appendStderrEvent(eventsPath, errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		cliModel = resolvedModel
	} else {
		binPath = paths.CCRCmd
		if binPath == "" {
			errMsg := "CCR wrapper not found. Install Claude Code Router (`npm install -g @musistudio/claude-code-router`) and configure your OpenRouter profile first."
			_ = appendStderrEvent(eventsPath, errMsg)
			state.recordStderrLine(errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		cliModel = resolvedModel
	}
	fullArgs := append([]string{"--model", cliModel}, cliArgs...)
	var cmd *exec.Cmd
	if runtime.GOOS == "windows" {
		lower := strings.ToLower(binPath)
		// CCR ships as .cmd; a claude install (native or direct-Anthropic)
		// may be .cmd or .bat, both of which need cmd.exe to launch.
		if strings.HasSuffix(lower, ".cmd") || ((nativeClaude || directAnthropic) && strings.HasSuffix(lower, ".bat")) {
			cmd = exec.Command("cmd.exe", append([]string{"/c", binPath}, fullArgs...)...)
		} else {
			cmd = exec.Command(binPath, fullArgs...)
		}
	} else {
		cmd = exec.Command(binPath, fullArgs...)
	}
	if nativeClaude {
		cmd.Env = buildNativeClaudeEnv(os.Environ())
	} else if directAnthropic {
		cmd.Env = buildDirectAnthropicEnv(os.Environ())
	}
	// The worker CLI is a console program: never let it flash a window when
	// howl itself runs headless (no-op outside Windows).
	procutil.HideWindow(cmd)

	cmd.Dir = opts.Cwd
	cmd.Stdin = strings.NewReader(promptBody)

	stdoutPipe, err := cmd.StdoutPipe()
	if err != nil {
		_ = appendStderrEvent(eventsPath, err.Error())
		return 1
	}
	stderrPipe, err := cmd.StderrPipe()
	if err != nil {
		_ = appendStderrEvent(eventsPath, err.Error())
		return 1
	}
	if err := cmd.Start(); err != nil {
		_ = appendStderrEvent(eventsPath, err.Error())
		return 1
	}

	stopHB := make(chan struct{})
	defer close(stopHB)
	go runHeartbeat(state, stopHB)

	var wg sync.WaitGroup
	wg.Add(2)
	scan := func(r io.Reader) {
		defer wg.Done()
		sc := bufio.NewScanner(r)
		sc.Buffer(make([]byte, 64*1024), 4*1024*1024)
		for sc.Scan() {
			handleStreamLine(sc.Text(), metaPath, eventsPath, meta, state)
		}
	}
	go scan(stdoutPipe)
	go scan(stderrPipe)
	wg.Wait()

	if err := cmd.Wait(); err != nil {
		var exitErr *exec.ExitError
		if errors.As(err, &exitErr) {
			return exitErr.ExitCode()
		}
		return 1
	}
	return 0
}

func handleStreamLine(line, metaPath, eventsPath string, meta *Meta, state *streamState) {
	trimmed := strings.TrimSpace(line)
	if trimmed == "" {
		return
	}
	if strings.HasPrefix(trimmed, "[claude-code:unrecognized_model]") ||
		strings.Contains(trimmed, "We're changing auto mode to no longer charge for classifier") {
		return
	}

	if strings.HasPrefix(trimmed, "{") {
		var ev map[string]interface{}
		if json.Unmarshal([]byte(trimmed), &ev) == nil {
			state.mu.Lock()
			defer state.mu.Unlock()
			// stdout and stderr are scanned by two goroutines; serialise the
			// shared meta.json read-modify-write so neither clobbers the other.
			state.metaMu.Lock()
			defer state.metaMu.Unlock()

			_ = appendLine(eventsPath, line)
			if sid, ok := ev["session_id"].(string); ok && sid != "" {
				if meta.SessionID == nil || *meta.SessionID != sid {
					meta.SessionID = &sid
					meta.UpdatedAt = isoNow()
					_ = writeMeta(metaPath, meta)
				}
			}
			evType, _ := ev["type"].(string)
			switch evType {
			case "assistant":
				state.trackAssistantEvent(ev)
				state.emitProgress()
				state.flushIncrementalMeta(metaPath, meta, false)
			case "system":
				if subtype, _ := ev["subtype"].(string); subtype == "thinking_tokens" {
					if delta, ok := ev["estimated_tokens_delta"].(float64); ok && delta > 0 {
						state.thinkingTokens += int64(delta)
					}
				}
			case "result":
				subtype, _ := ev["subtype"].(string)
				if subtype == "error_max_turns" {
					state.hitMaxTurns = true
				}
				if resStr, ok := ev["result"].(string); ok && resStr != "" {
					state.finalResultText = resStr
				}
				state.accumulatedUsage = mergeResultUsage(state.accumulatedUsage, ev, state.hitMaxTurns)
				// The streamed assistant messages are the ground truth for
				// turns: a result that undercounts (a wrap-up reporting 1 turn
				// for a 46-turn session) must never collapse the accumulated
				// total below the messages actually seen.
				if floor := float64(len(state.seenMessageIDs)); numVal(state.accumulatedUsage["num_turns"]) < floor {
					state.accumulatedUsage["num_turns"] = floor
				}
				// The result carries the authoritative output_tokens: clear any
				// live estimation flag, and keep the thinking estimate visible.
				state.accumulatedUsage["output_tokens_estimated"] = false
				if state.thinkingTokens > 0 && state.accumulatedUsage["estimated_thinking_tokens"] == nil {
					state.accumulatedUsage["estimated_thinking_tokens"] = state.thinkingTokens
				}
				state.usage = state.accumulatedUsage
				meta.Usage = state.usage
				meta.HitMaxTurns = state.hitMaxTurns
				meta.UpdatedAt = isoNow()
				_ = writeMeta(metaPath, meta)
			}
			return
		}
	}

	_ = appendStderrEvent(eventsPath, line)
	state.recordStderrLine(line)
	state.writeStderr(line)
}

// trackAssistantEvent records turns, the last tool name, and per-message usage
// maxima from one `assistant` stream event.
func (s *streamState) trackAssistantEvent(ev map[string]interface{}) {
	msg, _ := ev["message"].(map[string]interface{})
	if msg == nil {
		return
	}
	msgID, _ := msg["id"].(string)

	if msgID != "" {
		if !s.seenMessageIDs[msgID] {
			s.seenMessageIDs[msgID] = true
			s.turns++
		}
	} else {
		// Streaming chunks without an id still mark activity.
		s.turns++
	}

	if u, ok := msg["usage"].(map[string]interface{}); ok {
		key := msgID
		if key == "" {
			key = fmt.Sprintf("anon-%d", len(s.liveTokens))
		}
		prev := s.liveTokens[key]
		next := tokenCounts{
			inputTokens:   maxInt64(prev.inputTokens, intFromJSON(u["input_tokens"])),
			cacheCreation: maxInt64(prev.cacheCreation, intFromJSON(u["cache_creation_input_tokens"])),
			cacheRead:     maxInt64(prev.cacheRead, intFromJSON(u["cache_read_input_tokens"])),
			outputTokens:  maxInt64(prev.outputTokens, intFromJSON(u["output_tokens"])),
		}
		s.liveTokens[key] = next
	}

	if content, ok := msg["content"].([]interface{}); ok {
		var sb strings.Builder
		for _, raw := range content {
			blk, ok := raw.(map[string]interface{})
			if !ok {
				continue
			}
			switch blk["type"] {
			case "thinking":
				if th, ok := blk["thinking"].(string); ok {
					s.thinkingBlockChars += int64(len(th))
				}
			case "text":
				if txt, ok := blk["text"].(string); ok {
					sb.WriteString(txt)
					s.estTextToolChars += int64(len(txt))
				}
			case "tool_use":
				if name, ok := blk["name"].(string); ok {
					s.estTextToolChars += int64(len(name))
					if name != "" {
						s.lastTool = name
					}
				}
				if inp := blk["input"]; inp != nil {
					if b, err := json.Marshal(inp); err == nil {
						s.estTextToolChars += int64(len(b))
					}
				}
			}
		}
		if sb.Len() > 0 {
			s.lastAssistantText = sb.String()
		}
	}
}

// liveTokenTotals sums the per-message maxima into one totals view.
func (s *streamState) liveTokenTotals() tokenCounts {
	var tot tokenCounts
	for _, c := range s.liveTokens {
		tot.inputTokens += c.inputTokens
		tot.cacheCreation += c.cacheCreation
		tot.cacheRead += c.cacheRead
		tot.outputTokens += c.outputTokens
	}
	return tot
}

// estimatedLiveOutputTokens approximates output tokens while streaming:
// Basalt/CCR report output_tokens: 0 on intermediate assistant events and
// only reveal the real count in the final result, so fall back to a chars/4
// estimate of the thinking, text and tool_use content seen so far.
func (s *streamState) estimatedLiveOutputTokens() int64 {
	thinkingEst := maxInt64(s.thinkingTokens, (s.thinkingBlockChars+3)/4)
	textToolEst := (s.estTextToolChars + 3) / 4
	return thinkingEst + textToolEst
}

// emitProgress writes a throttled stderr progress line for the current turn.
func (s *streamState) emitProgress() {
	now := time.Now()
	if !s.lastProgressEmit.IsZero() && now.Sub(s.lastProgressEmit) < s.progressInterval {
		return
	}
	s.lastProgressEmit = now
	s.writeProgress(fmt.Sprintf("[howl] turn %d · %s · %ds elapsed", s.turns, s.progressLabel(), int(now.Sub(s.startTime).Seconds())))
}

// writeProgress emits one progress line to the injected writer (stderr).
func (s *streamState) writeProgress(text string) {
	w := s.progressWriter
	if w == nil {
		w = os.Stderr
	}
	fmt.Fprintln(w, text)
}

// writeStderr echoes a raw non-JSON line from the worker to the same writer
// the progress lines use (stderr in production), replacing the process-global
// stream so the two goroutines share one destination.
func (s *streamState) writeStderr(text string) {
	s.writeProgress(text)
}

// stderrLineLimit bounds how many raw stderr lines the spillover fallback
// decision inspects: enough to catch the fatal line a worker prints right
// before it exits, small enough to stay cheap on chatty workers.
const stderrLineLimit = 20

// recordStderrLine remembers one raw stderr line for the spillover fallback
// check, keeping only the last stderrLineLimit of them.
func (s *streamState) recordStderrLine(line string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lastStderrLines = append(s.lastStderrLines, line)
	if len(s.lastStderrLines) > stderrLineLimit {
		s.lastStderrLines = s.lastStderrLines[len(s.lastStderrLines)-stderrLineLimit:]
	}
}

// stderrSnapshot returns a copy of the remembered raw stderr lines.
func (s *streamState) stderrSnapshot() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]string, len(s.lastStderrLines))
	copy(out, s.lastStderrLines)
	return out
}

// resetStderrLines forgets the remembered stderr lines before a fallback
// retry, so the next candidate is judged on its own output alone.
func (s *streamState) resetStderrLines() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.lastStderrLines = nil
}

// openRouterFailureMarkers are the lowercased stderr fragments that mean the
// spillover target itself is unreachable — a missing or rejected OpenRouter
// credential, or a CCR that is not installed — rather than one model failing.
// Retrying the rest of the fallback chain cannot fix those, so a spilled run
// stops at the first one instead of burning every candidate.
var openRouterFailureMarkers = []string{
	"ccr wrapper not found",
	"api key",
	"missing key",
	"unauthorized",
	"401",
	"openrouter provider is not configured",
	"invalid credentials",
}

// isOpenRouterConfigOrAuthFailure reports whether any remembered stderr line
// marks an OpenRouter credential or CCR configuration failure.
func isOpenRouterConfigOrAuthFailure(stderrLines []string) bool {
	for _, line := range stderrLines {
		lower := strings.ToLower(line)
		for _, marker := range openRouterFailureMarkers {
			if strings.Contains(lower, marker) {
				return true
			}
		}
	}
	return false
}

// progressLabel picks what to show for the current turn.
func (s *streamState) progressLabel() string {
	if s.lastTool != "" {
		return s.lastTool
	}
	return "waiting"
}

// flushIncrementalMeta writes live turns/duration/token counts into meta.json
// so stopped runs keep their usage. It only applies to runs that have not
// produced a `result` event yet: once authoritative usage has arrived it is
// final and the live counters must never inflate or overwrite it (a
// wrap-up turn flushing after the main result would otherwise raise
// input_tokens to the summed live total while keeping cache reads,
// double-counting both). Live values only ever raise existing keys, and a
// full flush only happens when there is live data (or force is set and
// nothing was written yet).
func (s *streamState) flushIncrementalMeta(metaPath string, meta *Meta, force bool) {
	// Authoritative result usage is final: leave it untouched.
	if s.accumulatedUsage != nil {
		return
	}

	now := time.Now()
	if !force && !s.lastMetaFlush.IsZero() && now.Sub(s.lastMetaFlush) < 10*time.Second {
		return
	}
	s.lastMetaFlush = now

	if meta.Usage == nil {
		meta.Usage = map[string]interface{}{}
	}
	tot := s.liveTokenTotals()
	// Output tokens: the real per-message maxima when the worker reports
	// them; while Basalt/CCR stream output_tokens: 0 on intermediate
	// assistant events, a chars/4 estimate of the thinking and text/tool_use
	// content keeps the live counter moving, flagged as estimated.
	estOut := s.estimatedLiveOutputTokens()
	if tot.inputTokens == 0 && tot.cacheCreation == 0 && tot.cacheRead == 0 && tot.outputTokens == 0 && s.thinkingTokens == 0 && estOut == 0 {
		if !force || meta.Usage["num_turns"] != nil {
			return
		}
	}
	meta.Usage["num_turns"] = s.turns
	meta.Usage["duration_ms"] = now.Sub(s.startTime).Milliseconds()
	if s.thinkingTokens > 0 {
		meta.Usage["estimated_thinking_tokens"] = s.thinkingTokens
	}
	if wrap, ok := meta.Usage["usage"].(map[string]interface{}); ok {
		// Never overwrite accumulated result usage with zeros.
		mergeLiveTokens(wrap, tot)
		switch {
		case tot.outputTokens > 0:
			meta.Usage["output_tokens_estimated"] = false
		case estOut > 0:
			if intFromJSON(wrap[usageOutput]) < estOut {
				wrap[usageOutput] = estOut
			}
			meta.Usage["output_tokens_estimated"] = true
		}
	} else if tot.inputTokens > 0 || tot.cacheCreation > 0 || tot.cacheRead > 0 || tot.outputTokens > 0 || estOut > 0 {
		liveOutput := tot.outputTokens
		estimated := false
		if liveOutput == 0 && estOut > 0 {
			liveOutput = estOut
			estimated = true
		}
		meta.Usage["usage"] = map[string]interface{}{
			usageTokens:        tot.inputTokens,
			usageCacheCreation: tot.cacheCreation,
			usageCacheRead:     tot.cacheRead,
			usageOutput:        liveOutput,
		}
		meta.Usage["output_tokens_estimated"] = estimated
	}
	meta.UpdatedAt = isoNow()
	_ = writeMeta(metaPath, meta)
}

// mergeLiveTokens raises each usage key to at least the live total.
func mergeLiveTokens(wrap map[string]interface{}, tot tokenCounts) {
	for key, val := range map[string]int64{
		usageTokens:        tot.inputTokens,
		usageCacheCreation: tot.cacheCreation,
		usageCacheRead:     tot.cacheRead,
		usageOutput:        tot.outputTokens,
	} {
		if val <= 0 {
			continue
		}
		if cur, ok := wrap[key].(float64); ok && int64(cur) >= val {
			continue
		}
		wrap[key] = val
	}
}

// runHeartbeat emits a keep-alive line whenever no progress line has fired
// recently, so watchers can tell a hung run from a busy one.
func runHeartbeat(state *streamState, stop <-chan struct{}) {
	interval := state.heartbeatInterval
	if interval <= 0 {
		interval = 30 * time.Second
	}
	ticker := time.NewTicker(interval)
	defer ticker.Stop()
	for {
		select {
		case <-stop:
			return
		case <-ticker.C:
		}
		state.mu.Lock()
		idle := time.Since(state.lastProgressEmit)
		if state.lastProgressEmit.IsZero() {
			idle = time.Since(state.startTime)
		}
		if idle < interval {
			state.mu.Unlock()
			continue
		}
		state.lastProgressEmit = time.Now()
		label := state.progressLabel()
		turns := state.turns
		elapsed := int(time.Since(state.startTime).Seconds())
		state.mu.Unlock()
		state.writeProgress(fmt.Sprintf("[howl] heartbeat · turn %d · %s · %ds elapsed", turns, label, elapsed))
	}
}

func maxInt64(a, b int64) int64 {
	if a > b {
		return a
	}
	return b
}

func intFromJSON(v interface{}) int64 {
	switch n := v.(type) {
	case float64:
		return int64(n)
	case int:
		return int64(n)
	case int64:
		return n
	case json.Number:
		if f, err := n.Float64(); err == nil {
			return int64(f)
		}
	}
	return 0
}

func writeMeta(path string, meta *Meta) error {
	b, err := json.MarshalIndent(meta, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(b, '\n'), 0o644)
}

func appendStderrEvent(eventsPath, text string) error {
	b, _ := json.Marshal(map[string]interface{}{
		"type":      "harness_stderr",
		"timestamp": isoNow(),
		"text":      text,
	})
	return appendLine(eventsPath, string(b))
}

func appendLine(path, line string) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o644)
	if err != nil {
		return err
	}
	defer f.Close()
	_, err = f.WriteString(line + "\n")
	return err
}

func gitShortStatus(cwd string) string {
	cmd := exec.Command("git", "-C", cwd, "status", "--short")
	procutil.HideWindow(cmd)
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return ""
	}
	return strings.TrimSpace(out.String())
}

func isoNow() string {
	return time.Now().UTC().Format("2006-01-02T15:04:05.000Z")
}

func generateRunID() string {
	var b [3]byte
	_, _ = rand.Read(b[:])
	return time.Now().Format("20060102-150405") + "-" + hex.EncodeToString(b[:])
}

func strPtrOrNil(s string) *string {
	if strings.TrimSpace(s) == "" {
		return nil
	}
	v := s
	return &v
}
