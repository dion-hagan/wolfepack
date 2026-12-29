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
	"net/url"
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
// both shells.
//
// Gate 0 (wp-h9q.1 / H3): remote-HTTP rules (curl / Invoke-RestMethod) and
// every broad python wildcard (`python -m *`, `python scripts/*`,
// `python .wolfepack-tmp/*`, ...) are gone. The free surface is only
// explicitly bounded test/lint/compile/inspection commands: a python rule
// names the exact module or script it allows, so `python -m <anything>` can
// never ride a wildcard into a Pup's auto-approval.
//
// Gate 0 (wp-8zf.1): the bounded verification surface a Pup needs for
// source-index / scratch-script checks — `.py`-scoped `.wolfepack-tmp` rules
// and syntax-only `node --check`. Inline eval (`python -c`, `node -e`), the
// blanket `python scripts/*` directory wildcard and bare `node *` stay
// blocked by ValidateAllowedToolPattern.
var safeShellPatterns = []string{
	"python -m unittest *",
	"python -m pytest *",
	"python -m ruff *",
	"python -m mypy*",
	"python -m py_compile *",
	"python -B -m unittest *",
	"python -B -m pytest *",
	"python -B -m ruff *",
	"python -B -m mypy*",
	"python -B -m py_compile *",
	"pytest *",
	"ruff *",
	"mypy *",
	"python scripts/check.py *",
	"python -B scripts/check.py *",
	"python scripts/source-index.py *",
	"python -B scripts/source-index.py *",
	"python scripts/set-preview.py *",
	"python -B scripts/set-preview.py *",
	"python .wolfepack-tmp/*.py",
	"python .wolfepack-tmp/*.py *",
	"python -B .wolfepack-tmp/*.py",
	"python -B .wolfepack-tmp/*.py *",
	"go test *",
	"go vet *",
	"go build *",
	"go version",
	"go -C * test *",
	"go -C * vet *",
	"go -C * build *",
	"deno task *",
	"node --check *",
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
}

// DefaultAllowedTools mirrors packrun.ps1's pre-approved read/edit/test/git
// tools. Gate 0 (wp-h9q.1 / H3) keeps the free surface to explicitly bounded
// local commands only: no remote HTTP (curl / Invoke-RestMethod) and no broad
// python wildcards. A Pup that genuinely needs HTTP gets it from a human via
// --extra-allowed-tools, never for free.
var DefaultAllowedTools = buildDefaultAllowedTools()

func buildDefaultAllowedTools() []string {
	tools := []string{"Read", "Edit", "Write", "Glob", "Grep"}
	for _, pattern := range safeShellPatterns {
		tools = append(tools, "Bash("+pattern+")", "PowerShell("+pattern+")")
	}
	return tools
}

// shellRuleTwins lists the rules whose other-shell spelling is not a straight
// prefix swap: PowerShell reaches HTTP through Invoke-RestMethod, not curl.
// Gate 0 (wp-h9q.1 / H3) keeps these rules out of the defaults; the twins only
// apply when a caller explicitly grants an HTTP rule via --extra-allowed-tools,
// so mirroring still spells it sanely on the other shell instead of emitting
// the nonsense cross-spelling (PowerShell(curl *)).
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
	// blockedBroadPythonModuleRe matches blanket `python -m *` module wildcards
	// (`python -m *`, `python -B -m *`, `python3 -m *`, `python -m:*`, `py -m *`)
	// that would let a Pup import and execute any installed module for free.
	// Gate 0 (wp-h9q.1 / H3): only explicitly named modules with their
	// arguments (`python -m pytest *`, `python -m py_compile *`, ...) stay
	// allowed.
	blockedBroadPythonModuleRe = regexp.MustCompile(`(?i)^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?(?:\s+-[BuIEsvqO]+)*\s+-m(?:\s*(?:\*+|:?\*+))?$`)
	// blockedBroadPythonScriptsRe matches blanket `python scripts/*` directory
	// wildcards (`python scripts/*`, `python scripts\*`, `python -B scripts/*`,
	// `python3 scripts/*`, ...) that would let a Pup run ANY script under
	// scripts/ for free (wp-8zf.1). Only explicitly named scripts
	// (`python scripts/check.py *`, `python scripts/source-index.py *`, ...)
	// stay allowed.
	blockedBroadPythonScriptsRe = regexp.MustCompile(`(?i)^(?:python(?:3(?:\.\d+)?)?|py)(?:\.exe)?(?:\s+-[BuIEsvqO]+)*\s+scripts[/\\]?\*+(?:\s*:\*+)?$`)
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

// nodeRuleUnsafe reports whether a node allowlist pattern grants anything
// beyond the syntax-only `node --check <file>` form (wp-8zf.1). Uses a strict
// allow-list: the program token must be exactly `node` or `node.exe` (never
// prefix-matching unrelated tools like `nodemon`), the first argument must be
// `--check` (or `--check:*`), and every subsequent token must be a non-flag
// path or `*` (blocking combined short flags like `-pe` and any executing or
// future flag by default).
func nodeRuleUnsafe(inner string) bool {
	fields := strings.Fields(strings.ToLower(strings.TrimSpace(inner)))
	if len(fields) == 0 {
		return false
	}
	prog := fields[0]
	if strings.HasPrefix(prog, "node:") || strings.HasPrefix(prog, "node.exe:") {
		return true // bare `node:*` / `node.exe:*`
	}
	if prog != "node" && prog != "node.exe" {
		return false
	}
	if len(fields) < 2 {
		return true // bare `node` / `node.exe`
	}
	first := fields[1]
	if strings.HasPrefix(first, "--check:") {
		suffix := strings.TrimPrefix(first, "--check:")
		if suffix == "" || strings.HasPrefix(suffix, "-") {
			return true
		}
		for _, tok := range fields[2:] {
			if strings.HasPrefix(tok, "-") {
				return true
			}
		}
		return false
	}
	if first != "--check" {
		return true
	}
	if len(fields) < 3 {
		return true // bare `node --check` without target
	}
	for _, tok := range fields[2:] {
		if strings.HasPrefix(tok, "-") {
			return true
		}
	}
	return false
}

// tmpScratchRuleUnsafe reports whether a Python allowlist rule referencing
// `.wolfepack-tmp` attempts path traversal (`..`), nested subdirectories, or
// non-`.py` execution (wp-8zf.1). Only single-segment `.wolfepack-tmp/<name>.py`
// (or `.wolfepack-tmp/*.py`) grants pass.
func tmpScratchRuleUnsafe(inner string) bool {
	fields := strings.Fields(strings.ToLower(strings.TrimSpace(inner)))
	if len(fields) < 2 {
		return false
	}
	prog := strings.TrimSuffix(fields[0], ".exe")
	isPy := prog == "python" || prog == "python3" || prog == "py" || strings.HasPrefix(prog, "python3.")
	if !isPy {
		return false
	}
	idx := 1
	for idx < len(fields) && strings.HasPrefix(fields[idx], "-") {
		idx++
	}
	if idx >= len(fields) {
		return false
	}
	script := strings.Trim(fields[idx], `"'`)
	script = strings.TrimPrefix(script, "./")
	script = strings.TrimPrefix(script, `.\`)
	var rest string
	switch {
	case strings.HasPrefix(script, ".wolfepack-tmp/"):
		rest = strings.TrimPrefix(script, ".wolfepack-tmp/")
	case strings.HasPrefix(script, `.wolfepack-tmp\`):
		rest = strings.TrimPrefix(script, `.wolfepack-tmp\`)
	case script == ".wolfepack-tmp":
		return true
	default:
		return false
	}
	// Strip optional Claude rule colon-wildcard suffix (e.g. `*.py:*`)
	if colon := strings.IndexByte(rest, ':'); colon >= 0 {
		rest = rest[:colon]
	}
	if rest == "" || strings.Contains(rest, "..") || strings.ContainsAny(rest, `/\`) {
		return true
	}
	return !strings.HasSuffix(rest, ".py")
}

// ValidateAllowedToolPattern rejects shell allowlist entries that weaken
// Tier-3 boundaries (blanket wildcards, bare git/python wildcards, blanket
// `python -m *` module wildcards, blanket `python scripts/*` directory
// wildcards, inline `python -c` / heredocs, node grants that are not the
// syntax-only `node --check` form, compound shell chaining, mutating/remote
// git verbs, or destructive delete commands) and guides callers toward safe
// explicitly bounded commands or single scripts.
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
	if blockedBroadPythonModuleRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: blanket `python -m *` module wildcards are disallowed (Gate 0); name the explicit module and arguments instead, e.g. `python -m pytest *` or `python -m py_compile *`",
			tool,
		)
	}
	if blockedBroadPythonScriptsRe.MatchString(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: blanket `python scripts/*` directory wildcards are disallowed (Gate 0); name the explicit script instead, e.g. `python scripts/check.py *` or `python scripts/source-index.py *`",
			tool,
		)
	}
	if tmpScratchRuleUnsafe(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: `.wolfepack-tmp` rules must target a single-segment `.py` script with no `..` or nested path separators, e.g. `python .wolfepack-tmp/*.py`",
			tool,
		)
	}
	if nodeRuleUnsafe(inner) {
		return fmt.Errorf(
			"blocked allowed-tool pattern %q: node rules are only allowed as the syntax-only `node --check <file>` form; bare `node *`, inline `node -e` / `--eval`, module hooks (`-r` / `--require` / `--import` / `--loader`) and debugger flags execute code and stay disallowed",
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

// --- Gate 0 (wp-h9q.1 / H2): fail-closed PreToolUse hook injection ---------

// gate0HookRelPath is the repo-relative path of the fail-closed PreToolUse
// hook every Pup launch must carry. The hook itself is the Python side of
// wp-h9q.1 (hooks/pretooluse-gate0.py); the Go side only ever points
// --settings at it.
const gate0HookRelPath = "pretooluse-gate0.py"

// ResolveGate0HookPath returns the Gate 0 hook path for a repo root. An empty
// root (no wolfepack checkout found) falls back to the repo-relative spelling
// so the settings JSON still names the hook consistently.
func ResolveGate0HookPath(repoRoot string) string {
	if strings.TrimSpace(repoRoot) != "" {
		return filepath.Join(repoRoot, "hooks", gate0HookRelPath)
	}
	return filepath.Join("hooks", gate0HookRelPath)
}

// BuildGate0Settings builds the minimal isolated settings object a Pup run
// passes via --settings. It is deliberately NOT merged with any ambient
// ~/.claude/settings.json: the only rules it carries are the deny entries
// protecting secret files and the one PreToolUse hook that enforces Gate 0.
// pythonExe defaults to "python" when empty; both it and hookPath are
// forward-slash normalized inside their double quotes so the command string
// works on Windows and POSIX alike. policyPath (when non-empty) is handed to
// the hook through WOLFEPACK_GATE0_POLICY_PATH.
func BuildGate0Settings(hookPath, pythonExe, policyPath string) map[string]interface{} {
	return BuildGate0SettingsWithCCRAuth(hookPath, pythonExe, policyPath, "")
}

// BuildGate0SettingsWithCCRAuth builds the isolated Gate 0 settings object and,
// when ccrAPIKeyHelper is non-empty, attaches ONLY CCR's validated local
// apiKeyHelper command so CCR-wrapped runs (which clear ANTHROPIC_AUTH_TOKEN
// and run under --setting-sources project) can still authenticate against the
// local 127.0.0.1 CCR proxy without loading ambient user settings.
func BuildGate0SettingsWithCCRAuth(hookPath, pythonExe, policyPath, ccrAPIKeyHelper string) map[string]interface{} {
	if strings.TrimSpace(pythonExe) == "" {
		pythonExe = "python"
	}
	command := fmt.Sprintf("\"%s\" \"%s\"",
		filepath.ToSlash(strings.TrimSpace(pythonExe)),
		filepath.ToSlash(strings.TrimSpace(hookPath)))
	settings := map[string]interface{}{
		"permissions": map[string]interface{}{
			"deny": []string{
				"Read(//**/.env)",
				"Read(//**/staging.env)",
			},
		},
		"hooks": map[string]interface{}{
			"PreToolUse": []map[string]interface{}{
				{
					"matcher": ".*",
					"hooks": []map[string]interface{}{
						{
							"type":    "command",
							"command": command,
							"timeout": 10,
						},
					},
				},
			},
		},
	}
	if strings.TrimSpace(policyPath) != "" {
		settings["env"] = map[string]interface{}{
			"WOLFEPACK_GATE0_POLICY_PATH": filepath.ToSlash(strings.TrimSpace(policyPath)),
		}
	}
	if helper := strings.TrimSpace(ccrAPIKeyHelper); helper != "" {
		settings["apiKeyHelper"] = helper
	}
	return settings
}

// validateCCRAPIKeyHelperCandidate verifies that raw names a real CCR local
// profile apiKeyHelper file residing directly inside expectedBinDir, with no
// shell metacharacters or symlink escapes. Returns the quoted helper command
// string matching CCR's own settings.json format, or "" on any rejection.
func validateCCRAPIKeyHelperCandidate(raw, expectedBinDir string) string {
	s := strings.TrimSpace(raw)
	if len(s) >= 2 && s[0] == '"' && s[len(s)-1] == '"' {
		s = strings.TrimSpace(s[1 : len(s)-1])
	}
	if s == "" {
		return ""
	}
	if strings.ContainsAny(s, "&|;<>`$()%!\r\n\"'") {
		return ""
	}
	cleaned := filepath.Clean(s)
	if !filepath.IsAbs(cleaned) {
		return ""
	}
	wantBin := filepath.Clean(expectedBinDir)
	sameDir := func(a, b string) bool {
		if runtime.GOOS == "windows" {
			return strings.EqualFold(a, b)
		}
		return a == b
	}
	if !sameDir(filepath.Dir(cleaned), wantBin) {
		return ""
	}
	base := strings.ToLower(filepath.Base(cleaned))
	if !strings.HasPrefix(base, "ccr-claude-code-api-key") {
		return ""
	}
	info, err := os.Stat(cleaned)
	if err != nil || info.IsDir() {
		return ""
	}
	// Resolve symlinks fail-closed to ensure the helper cannot point outside CCR's bin dir.
	realHelper, err := filepath.EvalSymlinks(cleaned)
	if err != nil {
		return ""
	}
	realBin, err := filepath.EvalSymlinks(wantBin)
	if err != nil {
		return ""
	}
	if !sameDir(filepath.Dir(filepath.Clean(realHelper)), filepath.Clean(realBin)) {
		return ""
	}
	return fmt.Sprintf("\"%s\"", cleaned)
}

// ResolveCCRAPIKeyHelper locates and validates the local CCR profile
// apiKeyHelper associated with a CCR wrapper binary (e.g.
// `<ccrRoot>/bin/ccr-claude-code-wrapper-<profile>.cmd`). Returns "" when
// ccrCmd is not a CCR wrapper or when no validated local helper exists.
func ResolveCCRAPIKeyHelper(ccrCmd string) string {
	cmdPath := strings.TrimSpace(ccrCmd)
	if cmdPath == "" {
		return ""
	}
	cleanedCmd := filepath.Clean(cmdPath)
	base := filepath.Base(cleanedCmd)
	lowerBase := strings.ToLower(base)
	const wrapperPrefix = "ccr-claude-code-wrapper-"
	if !strings.HasPrefix(lowerBase, wrapperPrefix) {
		return ""
	}
	rest := base[len(wrapperPrefix):]
	if rest == "" {
		return ""
	}
	binDir := filepath.Dir(cleanedCmd)
	ccrRoot := filepath.Dir(binDir)
	profile := strings.TrimSuffix(rest, filepath.Ext(rest))

	// 1. Prefer the profile's own settings.json apiKeyHelper if present and valid.
	if profile != "" && !strings.Contains(profile, "..") && !strings.ContainsAny(profile, `/\`) {
		settingsFile := filepath.Join(ccrRoot, "profiles", profile, "claude", "settings.json")
		if rawBytes, err := os.ReadFile(settingsFile); err == nil {
			var parsed struct {
				APIKeyHelper string `json:"apiKeyHelper"`
			}
			if json.Unmarshal(rawBytes, &parsed) == nil && strings.TrimSpace(parsed.APIKeyHelper) != "" {
				if valid := validateCCRAPIKeyHelperCandidate(parsed.APIKeyHelper, binDir); valid != "" {
					return valid
				}
			}
		}
	}

	// 2. Fallback to the direct sibling helper next to the CCR wrapper binary.
	sibling := filepath.Join(binDir, "ccr-claude-code-api-key-"+rest)
	return validateCCRAPIKeyHelperCandidate(sibling, binDir)
}

// writeGate0TempJSON marshals payload to a fresh `prefix*.json` file directly
// under os.TempDir() — never inside a git working tree — and returns its path.
func writeGate0TempJSON(prefix string, payload interface{}) (string, error) {
	f, err := os.CreateTemp("", prefix+"*.json")
	if err != nil {
		return "", fmt.Errorf("failed to create Gate 0 temp file %s*.json: %w", prefix, err)
	}
	data, err := json.MarshalIndent(payload, "", "  ")
	if err != nil {
		f.Close()
		os.Remove(f.Name())
		return "", fmt.Errorf("failed to serialize Gate 0 temp JSON: %w", err)
	}
	if _, err := f.Write(append(data, '\n')); err != nil {
		f.Close()
		os.Remove(f.Name())
		return "", fmt.Errorf("failed to write Gate 0 temp JSON: %w", err)
	}
	if err := f.Close(); err != nil {
		os.Remove(f.Name())
		return "", fmt.Errorf("failed to close Gate 0 temp JSON: %w", err)
	}
	return f.Name(), nil
}

// writeGate0IsolatedSettings writes the Gate 0 settings JSON (and, when no
// project ID is known, a fallback write-fence policy JSON for the hook) to
// temp files under os.TempDir() and returns the settings path plus a cleanup
// func that removes both. The caller defers cleanupGate0() so nothing leaks
// into the temp dir after the run, and the files are never placed inside the
// run's cwd or any git working tree.
func writeGate0IsolatedSettings(repoRoot, cwd, projectID string) (settingsPath string, cleanup func(), err error) {
	return writeGate0IsolatedSettingsWithCCRAuth(repoRoot, cwd, projectID, "")
}

func writeGate0IsolatedSettingsWithCCRAuth(repoRoot, cwd, projectID, ccrAPIKeyHelper string) (settingsPath string, cleanup func(), err error) {
	none := func() {}
	var policyPath string
	cleanup = func() {
		if settingsPath != "" {
			_ = os.Remove(settingsPath)
		}
		if policyPath != "" {
			_ = os.Remove(policyPath)
		}
	}

	// Without a project the hook cannot resolve a project manifest, so hand it
	// a minimal write-fence policy anchored at the run's cwd instead.
	if strings.TrimSpace(projectID) == "" && strings.TrimSpace(cwd) != "" {
		policy := map[string]interface{}{
			"id":             "howl-cwd-fence",
			"root_cwd":       strings.TrimSpace(cwd),
			"isolation_mode": "write_fenced",
			"permission_delegation": map[string]interface{}{
				"presets": []string{"git-readonly", "python-dev", "go-dev", "web-deno-node"},
			},
		}
		if policyPath, err = writeGate0TempJSON("howl-gate0-policy-", policy); err != nil {
			cleanup()
			return "", none, err
		}
	}

	settings := BuildGate0SettingsWithCCRAuth(ResolveGate0HookPath(repoRoot), "", policyPath, ccrAPIKeyHelper)
	if settingsPath, err = writeGate0TempJSON("howl-gate0-settings-", settings); err != nil {
		cleanup()
		return "", none, err
	}
	return settingsPath, cleanup, nil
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
// CLI flag was passed, or a direct caller set MaxTurnsExplicit) wins up to
// MaxTurnsHardCeiling, including an explicit default. Without one, a
// non-default struct value from a direct Go caller is preserved (clamped to
// MaxTurnsHardCeiling), --effort max raises the budget to
// DefaultMaxTurnsEffortMax, and everything else gets DefaultMaxTurns.
func ResolveMaxTurns(maxTurns int, maxTurnsExplicit bool, effort string) int {
	if maxTurnsExplicit {
		if maxTurns <= 0 {
			return DefaultMaxTurns
		}
		return ClampMaxTurns(maxTurns)
	}
	if maxTurns > 0 && maxTurns != DefaultMaxTurns {
		return ClampMaxTurns(maxTurns)
	}
	if strings.EqualFold(strings.TrimSpace(effort), "max") {
		return DefaultMaxTurnsEffortMax
	}
	return DefaultMaxTurns
}

// Options configures one `howl run` Pup execution.
type Options struct {
	Model           string
	ModelExplicit   bool
	Task            string
	TaskFile        string
	Cwd             string
	PermissionMode  string
	Label           string
	RunID           string
	ResumeSessionID string
	Sender          string
	ParentSessionID string
	ProjectID       string
	Role            string
	// Priority is the task priority ("p0" is hard-blocked from $0 lan_compute)
	// and WorkloadClass the task's workload class (security/auth/billing/... are
	// hard-blocked); empty falls back to WOLFEPACK_PRIORITY /
	// WOLFEPACK_WORKLOAD_CLASS (wp-pi2.2 security review, parity with Python
	// /api/runs/launch).
	Priority          string
	WorkloadClass     string
	Effort            string
	ReviewTier        string
	ForceModel        bool
	AllowDuplicate    bool
	Force             bool
	MaxTurns          int
	MaxTurnsExplicit  bool
	BasaltWaitTimeout time.Duration
	AllowedTools      []string
	ExtraAllowedTools []string

	// Paths overrides (auto-resolved if empty).
	RepoRoot            string
	ClaudeHome          string
	RunsDir             string
	WolfedenCfg         string
	FleetPolicyCfg      string
	AntigravityQuotaCfg string
	CCRBinary           string
	ClaudeBinary        string
	AgyBinary           string

	// lanTarget carries the validated $0 lan_compute target when routed to lan-m4.
	// Kept unexported and never persisted to meta.json (BearerToken is secret).
	lanTarget *LANSpilloverTarget
}

// Meta mirrors <RunId>.meta.json expected by WolfeDen server.py.
type Meta struct {
	RunID         string `json:"run_id"`
	Label         string `json:"label"`
	Model         string `json:"model"`
	ResolvedModel string `json:"resolved_model"`
	ActualModel   string `json:"actual_model,omitempty"`
	Transport     string `json:"transport,omitempty"`
	BillingSource string `json:"billing_source,omitempty"`
	BillingLabel  string `json:"billing_label,omitempty"`
	// LANNodeID attributes a $0 lan_compute run to its node so per-node slot
	// accounting and least-loaded selection work across a multi-node fleet
	// (wp-pi2.2). Never carries a credential.
	LANNodeID         string                 `json:"lan_node_id,omitempty"`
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
	MaxTurns          int                    `json:"max_turns,omitempty"`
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
	SpilloverSkipped          []string `json:"spillover_skipped,omitempty"`
	SpilloverSkipReason       string   `json:"spillover_skip_reason,omitempty"`

	// Dynamic local engine preset & 64k context guardrail telemetry (wp-vvg.2).
	EngineMode                string `json:"engine_mode,omitempty"`
	ContextGuardrailAction    string `json:"context_guardrail_action,omitempty"`
	EstimatedContextTokens    *int   `json:"estimated_context_tokens,omitempty"`
	ContextGuardrailThreshold *int   `json:"context_guardrail_threshold,omitempty"`

	// Tiered reviewer routing telemetry (wp-4yc.7): records whether a Reviewer
	// Pup took the routine $0 local-basalt path or deep glm-pro path, and why.
	ReviewTier        string `json:"review_tier,omitempty"`
	ReviewRouteReason string `json:"review_route_reason,omitempty"`

	// TaskHash is the normalized prompt hash used by the Pup spawn storm guard (wp-dcu.8).
	TaskHash string `json:"task_hash,omitempty"`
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
	// wp-pi2.2 node-agnostic compute selectors: "lan"/"lan-pool",
	// "node:<node_id>[/<model>]", "local"/"local-primary" and the deprecated
	// "lan-m4"[/<model>] compat alias.
	if IsComputeModelSelector(model) {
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

// isQualifiedAgySlug reports whether model is already an effort-qualified
// native `agy --model` identifier (`gemini-helium-*` or `gemini-4-neon-*` with
// an explicit low|medium|high|xhigh tier suffix).
func isQualifiedAgySlug(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	for _, base := range []string{"gemini-helium", "gemini-4-neon"} {
		for _, suffix := range []string{"-low", "-medium", "-high", "-xhigh"} {
			if m == base+suffix {
				return true
			}
		}
	}
	return false
}

// IsNativeAgyModel reports whether model targets the native Antigravity CLI
// (`agy`) directly (Gemini 4 Helium and Gemini 4 Neon aliases/variants) with
// zero CCR/OpenRouter dependency.
func IsNativeAgyModel(model string) bool {
	return IsHeliumModel(model) || IsNeonModel(model)
}

// ResolveAgyCLIModel maps a native Antigravity alias (Gemini 4 Helium or
// Gemini 4 Neon) + effort onto the exact `agy --model` identifier
// (`gemini-helium-low|medium|high|xhigh` or `gemini-4-neon-low|medium|high|xhigh`).
func ResolveAgyCLIModel(model, effort string) string {
	m := strings.ToLower(strings.TrimSpace(model))
	if isQualifiedAgySlug(m) {
		return m
	}
	tier := "high"
	switch strings.ToLower(strings.TrimSpace(effort)) {
	case "low":
		tier = "low"
	case "medium":
		tier = "medium"
	case "xhigh", "max":
		tier = "xhigh"
	}
	if IsNeonModel(m) {
		return "gemini-4-neon-" + tier
	}
	return "gemini-helium-" + tier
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
		strings.Contains(m, "helium"), strings.Contains(m, "argon"), strings.Contains(m, "hydrogen"):
		return "antigravity"
	case strings.HasPrefix(m, "codex-"), strings.HasPrefix(m, "openai/"),
		strings.HasPrefix(m, "openrouter/openai/"), strings.HasPrefix(m, "gpt-"):
		return "codex"
	case m == "local-basalt", strings.HasPrefix(m, "basalt/"), m == "qwen4-35b-a3b-nvfp4":
		return "local-basalt"
	case m == "local-vllm", strings.HasPrefix(m, "vllm/"):
		return "local-vllm"
	case IsLANComputeModel(m):
		return "lan-m4"
	case m == "qwen4", m == "deepseek", m == "glm", m == "glm-pro", strings.HasPrefix(m, "openrouter/"):
		return "openrouter"
	}
	return ""
}

// LocalPrimaryModel returns the highest-priority local engine the
// "local"/"local-primary" compute selector routes to (wp-pi2.2): vLLM while the
// Performance preset is active, Basalt otherwise. A local engine that is down
// or capped still falls through the normal local->lan spillover chain below.
func LocalPrimaryModel(paths config.Paths) string {
	if mode, _ := config.ReadEngineMode(paths); mode == config.EngineModePerformance {
		return "local-vllm"
	}
	return "local-basalt"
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
		return res, fmt.Errorf("invalid --model %q: expected helium|gemini-helium|antigravity-helium|qwen4|deepseek|glm|glm-pro|claude-opus|claude-sonnet|claude-haiku|local-vllm|local-basalt|lan-m4|antigravity-*|codex-* or OpenRouter/<org>/<model>", opts.Model)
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
	if opts.AntigravityQuotaCfg != "" {
		paths.AntigravityQuotaCfg = opts.AntigravityQuotaCfg
	}
	if opts.CCRBinary != "" {
		paths.CCRCmd = opts.CCRBinary
	}
	if opts.ClaudeBinary != "" {
		paths.ClaudeCmd = opts.ClaudeBinary
	}
	if opts.AgyBinary != "" {
		paths.AgyCmd = opts.AgyBinary
	}

	if opts.RunID == "" {
		opts.RunID = generateRunID()
	}
	res.RunID = opts.RunID

	rawPromptText := promptText
	rawLabel := strings.TrimSpace(opts.Label)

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

	pupGuardCfg := config.ReadPupGuardConfig(paths)
	pupGuardLease, gerr := AcquirePupGuard(PupGuardRequest{
		RunsDir:              paths.RunsDir,
		RunID:                opts.RunID,
		ParentID:             opts.ParentSessionID,
		Role:                 opts.Role,
		Label:                rawLabel,
		Prompt:               rawPromptText,
		MaxPupsPerBeta:       pupGuardCfg.MaxPupsPerBeta,
		MaxTotalActiveAgents: pupGuardCfg.MaxTotalActiveAgents,
		DedupeWindow:         time.Duration(pupGuardCfg.DedupeWindowSeconds) * time.Second,
		AllowDuplicate:       opts.AllowDuplicate,
		Force:                opts.Force,
	})
	if gerr != nil {
		res.ExitCode = 2
		return res, gerr
	}
	if pupGuardLease != nil {
		defer pupGuardLease.Release()
	}

	capCfg := config.ReadLocalBasaltCapConfig(paths)

	// Smart reviewer tiering (wp-4yc.7 / wp-vvg.8): route routine/P1/P2/P3
	// diffs to $0 local-basalt (--effort max) with $0 helium spillover when
	// Basalt 2R slots are full; reserve glm-pro (--effort medium, --max-turns
	// 12) strictly for P0/security/auth/billing/migrations.
	reviewRoute := SelectReviewerRoute(opts, paths.RunsDir, capCfg, promptText)
	opts.Model = reviewRoute.Model
	reviewTier := reviewRoute.ReviewTier
	reviewRouteReason := reviewRoute.ReviewRouteReason

	lowSpendCfg := config.ReadLowSpendConfig(paths.WolfedenCfg)
	if strings.HasSuffix(reviewRouteReason, "_slots_full_helium") && IsHeliumModel(opts.Model) {
		gate := EvaluateHeliumSpilloverGate(paths, capCfg, lowSpendCfg)
		if !gate.Eligible {
			res.ExitCode = 2
			return res, fmt.Errorf("local-basalt reviewer slots are full and $0 helium reviewer spillover is unavailable (%s); pass --basalt-wait <sec> to queue for a free $0 local-basalt reviewer slot, or --model glm-pro for a deep paid review", gate.Reason)
		}
	}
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
	// Builder effort defaults (wp-8zf.3): Builder Pups get first-class
	// reasoning-effort parity — $0 local-basalt builders run at "max" and
	// OpenRouter Cloud Flash builders (qwen4/deepseek/glm) at "high" — unless
	// --effort was set explicitly. Reviewers, plan explorers, and lead seats
	// are untouched. Engine flips, context-guardrail routing, and slot
	// spillover below can change opts.Model, so reapplyBuilderEffort
	// re-resolves the default under the original effortWasEmpty guard.
	opts.Effort = ResolveBuilderEffortDefaults(opts.Model, opts.Role, opts.Effort, opts.PermissionMode)
	reapplyBuilderEffort := func() {
		if !effortWasEmpty || !IsBuilderPupRole(opts.Role) {
			return
		}
		opts.Effort = ResolveBuilderEffortDefaults(opts.Model, opts.Role, "", opts.PermissionMode)
	}
	opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
	if IsNativeAgyModel(opts.Model) {
		dec.ResolvedModel = ResolveAgyCLIModel(opts.Model, opts.Effort)
	}

	// Dynamic local route flip (wp-vvg.2): align local-basalt <-> local-vllm
	// requests with the active engine preset unless --force-model was passed or
	// we are resuming an existing session bound to the original engine.
	if !opts.ForceModel && strings.TrimSpace(opts.ResumeSessionID) == "" {
		if capCfg.EngineMode == config.EngineModePerformance && ModelPlatform(opts.Model) == "local-basalt" {
			origLocal := opts.Model
			opts.Model = "local-vllm"
			dec.Model = "local-vllm"
			dec.ResolvedModel = ResolveModel("local-vllm")
			if strings.Contains(reviewRouteReason, "basalt") {
				reviewRouteReason = strings.ReplaceAll(reviewRouteReason, "basalt", "vllm")
			}
			maxSeqs := capCfg.MaxNumSeqs
			if maxSeqs <= 0 {
				maxSeqs = config.VLLMMaxNumSeqs
			}
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[engine-mode] Performance (vLLM) preset is active; routing %s -> local-vllm (64k ctx, cap %d/%d seqs).", origLocal, capCfg.MaxConcurrent, maxSeqs))
		} else if capCfg.EngineModeExplicit && capCfg.EngineMode == config.EngineModeQuality && ModelPlatform(opts.Model) == "local-vllm" {
			origLocal := opts.Model
			opts.Model = "local-basalt"
			dec.Model = "local-basalt"
			dec.ResolvedModel = ResolveModel("local-basalt")
			if strings.Contains(reviewRouteReason, "vllm") {
				reviewRouteReason = strings.ReplaceAll(reviewRouteReason, "vllm", "basalt")
			}
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[engine-mode] Quality (Basalt) preset is active; routing %s -> local-basalt (256k ctx, cap %d).", origLocal, capCfg.MaxConcurrent))
		}
		reapplyBuilderEffort()
		opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
	}

	// 64k context safety net (wp-vvg.2): estimate prompt + referenced files
	// before claiming a local vLLM slot. Oversized runs route to Helium /
	// spillover (or warn + tighten scope under global Low-Spend Mode).
	var spilloverChain []string
	var spilloverSkipped []string
	spilloverSkipReason := ""
	spilledOver := false
	spilloverFrom := ""
	spilloverReason := SpilloverReasonCapReached
	activeAtLaunch := 0
	basaltCap := 0

	cgRes := EvaluateVLLMContextGuardrail(opts.Model, promptText, opts.Cwd, capCfg, lowSpendCfg, paths, opts.ForceModel)
	switch cgRes.Action {
	case "routed_to_spillover":
		spilledOver = true
		spilloverFrom = opts.Model
		spilloverReason = SpilloverReasonVLLMContextGuardrail
		spilloverChain = cgRes.SpilloverChain
		spilloverSkipped = cgRes.SpilloverSkipped
		spilloverSkipReason = cgRes.SpilloverSkipReason
		opts.Model = cgRes.TargetModel
		reapplyBuilderEffort()
		opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
		dec.Model = opts.Model
		if IsNativeAgyModel(opts.Model) {
			dec.ResolvedModel = ResolveAgyCLIModel(opts.Model, opts.Effort)
		} else {
			dec.ResolvedModel = ResolveModel(opts.Model)
		}
		dec.Warnings = append(dec.Warnings, cgRes.Warning)
	case "warned_low_spend":
		dec.Warnings = append(dec.Warnings, cgRes.Warning)
		if cgRes.PromptPrefix != "" && !strings.Contains(dec.PromptPrefix, cgRes.PromptPrefix) {
			if dec.PromptPrefix != "" {
				dec.PromptPrefix = cgRes.PromptPrefix + "\n\n" + dec.PromptPrefix
			} else {
				dec.PromptPrefix = cgRes.PromptPrefix
			}
		}
	}

	// wp-pi2.2 security review: the priority / workload-class hard blocks apply
	// to EVERY lan_compute spillover path below. An explicit Options value wins;
	// the WOLFEPACK_PRIORITY / WOLFEPACK_WORKLOAD_CLASS env vars fill in when
	// empty, mirroring Python /api/runs/launch.
	lanPriority := strings.TrimSpace(opts.Priority)
	if lanPriority == "" {
		lanPriority = strings.TrimSpace(os.Getenv("WOLFEPACK_PRIORITY"))
	}
	lanWorkloadClass := strings.TrimSpace(opts.WorkloadClass)
	if lanWorkloadClass == "" {
		lanWorkloadClass = strings.TrimSpace(os.Getenv("WOLFEPACK_WORKLOAD_CLASS"))
	}

	// Node-agnostic compute selectors (wp-pi2.2): "lan"/"lan-pool", "node:<id>",
	// "node:<id>/<model>", "local"/"local-primary" and the deprecated "lan-m4"
	// compat alias. A $0 lan_compute selector validates the node, its per-node
	// slot cap (1..16), the P0/security/workload-class exclusion and a fast
	// health probe; fall back to $0 helium if unavailable.
	computeSel := ParseComputeModelSelector(opts.Model)
	if computeSel.Kind == SelectorKindLocal {
		// "local" names the highest-priority local engine; the normal local->lan
		// spillover chain below still applies when that engine's slots are full.
		if localModel := LocalPrimaryModel(paths); !strings.EqualFold(strings.TrimSpace(opts.Model), localModel) {
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[local] Routing to the highest-priority local engine (%s).", localModel))
			opts.Model = localModel
			dec.Model = localModel
			dec.ResolvedModel = ResolveModel(localModel)
		}
	} else if IsLANComputeModel(opts.Model) {
		// A strict "node:<id>" pin refuses cleanly on an unknown/disabled/
		// spend-locked/rented node; the deprecated "lan-m4" alias only prefers
		// its historical node and still falls through to the least-loaded pool.
		var pinID, preferID string
		switch computeSel.Kind {
		case SelectorKindNode:
			pinID = computeSel.NodeID
		case SelectorKindLANM4:
			preferID = computeSel.NodeID
		}
		lanRes := SelectLANComputeSpillover(LANSpilloverRequest{
			RunsDir:       paths.RunsDir,
			RunID:         opts.RunID,
			Role:          opts.Role,
			Label:         opts.Label,
			Priority:      lanPriority,
			WorkloadClass: lanWorkloadClass,
			PinNodeID:     pinID,
			PreferNodeID:  preferID,
			ExplicitModel: computeSel.Model,
			ModelsFn:      DiscoverLANNodeModels,
		})
		selName := strings.TrimSpace(opts.Model)
		if selName == "" {
			selName = LANPoolAlias
		}
		if lanRes.Selected && lanRes.Target != nil {
			opts.lanTarget = lanRes.Target
			lanRes.Target.ResolvedModel = LANSpilloverResolvedModel(ComputeSelectorRoute(computeSel), lanRes.Target.ServedModel)
			dec.ResolvedModel = lanRes.Target.ResolvedModel
			for _, w := range lanRes.Warnings {
				dec.Warnings = append(dec.Warnings, "[lan-compute] "+w)
			}
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[lan-compute] Routing $0 Pup to LAN compute node %s (%s).", lanRes.Target.NodeID, lanRes.Target.BaseURL))
		} else if strings.TrimSpace(lanRes.Fallback) == "" {
			// wp-pi2.2 security review (must-fix #2): a strict "node:<id>" pin
			// refused cleanly (unknown/disabled/spend-locked/rented node) must
			// NEVER spill onto $0 helium or any other model — the caller asked
			// for that node, so stop with a clear error instead.
			res.ExitCode = 2
			return res, fmt.Errorf("%s refused (%s: %s); an explicit node:<id> pin never falls back to another model", selName, lanRes.Reason, RedactSecretToken(lanRes.Detail, ""))
		} else {
			gate := EvaluateHeliumSpilloverGate(paths, capCfg, lowSpendCfg)
			if !gate.Eligible {
				res.ExitCode = 2
				return res, fmt.Errorf("%s unavailable (%s: %s) and $0 helium fallback is unavailable (%s)", selName, lanRes.Reason, RedactSecretToken(lanRes.Detail, ""), gate.Reason)
			}
			spilledOver = true
			spilloverFrom = opts.Model
			spilloverReason = lanRes.Reason
			spilloverChain = []string{"helium"}
			opts.Model = "helium"
			dec.Model = "helium"
			dec.ResolvedModel = ResolveAgyCLIModel("helium", opts.Effort)
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[lan-compute] Unavailable (%s: %s); falling back to $0 helium (%s).", lanRes.Reason, RedactSecretToken(lanRes.Detail, ""), dec.ResolvedModel))
		}
	}

	// Role-aware local GPU concurrency cap (wp-4yc.5 / wp-vvg.2): Basalt
	// defaults to 2B+2R (cap 4); Performance/vLLM defaults to 5B+2R (cap 6/8
	// seqs) with optional burst spillover past the cap.
	var basaltLease *BasaltSlotLease
	if IsLocalGPUModel(opts.Model) {
		isVLLM := ModelPlatform(opts.Model) == "local-vllm"
		engineLabel := "local-basalt"
		if isVLLM {
			engineLabel = "local-vllm"
		}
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
				roleLabel := engineLabel
				cur, limit := o.ActiveTotal, o.TotalCap
				if o.DeniedReason == SpilloverReasonBuilderCapReached {
					roleLabel = engineLabel + " builder"
					cur, limit = o.ActiveRole, o.RoleCap
				} else if o.DeniedReason == SpilloverReasonReviewerCapReached {
					roleLabel = engineLabel + " reviewer"
					cur, limit = o.ActiveRole, o.RoleCap
				}
				fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(fmt.Sprintf("[%s-cap] %d/%d %s slots in use; queueing up to %s for a free $0 %s slot.", engineLabel, cur, limit, roleLabel, waitTimeout.Round(time.Second), engineLabel)))
			},
		})
		if serr != nil {
			return res, fmt.Errorf("failed to acquire %s slot: %w", engineLabel, serr)
		}
		if outcome.Acquired {
			basaltLease = outcome.Lease
			defer basaltLease.Release()
			activeAtLaunch = outcome.ActiveTotal
			basaltCap = outcome.TotalCap
		} else {
			rawDeniedReason := outcome.DeniedReason
			spilloverReason = rawDeniedReason
			if spilloverReason == "" {
				spilloverReason = SpilloverReasonCapReached
			}
			slotKind := engineLabel
			activeAtLaunch = outcome.ActiveTotal
			basaltCap = outcome.TotalCap
			if rawDeniedReason == SpilloverReasonBuilderCapReached {
				slotKind = engineLabel + " builder"
				activeAtLaunch = outcome.ActiveRole
				basaltCap = outcome.RoleCap
			} else if rawDeniedReason == SpilloverReasonReviewerCapReached {
				slotKind = engineLabel + " reviewer"
				activeAtLaunch = outcome.ActiveRole
				basaltCap = outcome.RoleCap
			}
			if isVLLM && (rawDeniedReason == "" || rawDeniedReason == SpilloverReasonCapReached || rawDeniedReason == SpilloverReasonBuilderCapReached) {
				spilloverReason = SpilloverReasonVLLMCapReached
			}
			if strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
				// First try $0 lan_compute (LAN node, <=2 slots, non-P0/security)
				// before falling back to $0 helium (native agy). Never spill routine
				// local-basalt reviews to paid glm-pro (wp-vvg.8).
				lanRes := SelectLANComputeSpillover(LANSpilloverRequest{
					RunsDir:       paths.RunsDir,
					RunID:         opts.RunID,
					Role:          opts.Role,
					Label:         opts.Label,
					Priority:      lanPriority,
					WorkloadClass: lanWorkloadClass,
				})
				if lanRes.Selected && lanRes.Target != nil {
					opts.lanTarget = lanRes.Target
					spilledOver = true
					spilloverFrom = opts.Model
					spilloverChain = []string{LANM4ModelAlias, "helium"}
					opts.Model = LANM4ModelAlias
					reviewTier = "routine"
					reviewRouteReason = "routine_diff_basalt_slots_full_lan_m4"
					dec.Warnings = append(dec.Warnings,
						fmt.Sprintf("[%s-cap] %d/%d %s slots in use; spilling over to $0 lan_compute node %s (%s).", engineLabel, activeAtLaunch, basaltCap, slotKind, lanRes.Target.NodeID, lanRes.Target.BaseURL))
				} else {
					gate := EvaluateHeliumSpilloverGate(paths, capCfg, lowSpendCfg)
					if !gate.Eligible {
						res.ExitCode = 2
						return res, fmt.Errorf("%s concurrent cap reached (%d/%d active, reason=%s) and $0 helium reviewer spillover is unavailable (%s); pass --basalt-wait <sec> to queue for a free $0 local-basalt reviewer slot, or --model glm-pro for a deep paid review", slotKind, activeAtLaunch, basaltCap, spilloverReason, gate.Reason)
					}
					spilledOver = true
					spilloverFrom = opts.Model
					spilloverChain = []string{"helium"}
					opts.Model = "helium"
					reviewTier = "routine"
					if spilloverReason == SpilloverReasonReviewerCapReached {
						reviewRouteReason = "routine_diff_basalt_reviewer_slots_full_helium"
					} else {
						reviewRouteReason = "routine_diff_basalt_slots_full_helium"
					}
					// Re-apply helium reviewer effort/max-turns defaults after spillover.
					if effortWasEmpty {
						opts.Effort = ""
					}
					resolvedEff, effWarns := ResolveReviewerDefaults(opts.Model, opts.Role, opts.Effort, opts.ForceModel)
					opts.Effort = resolvedEff
					dec.Warnings = append(dec.Warnings, effWarns...)
					if !opts.MaxTurnsExplicit && opts.MaxTurns == DefaultMaxTurnsEffortMax {
						opts.MaxTurns = DefaultMaxTurns
					}
					opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
				}
			} else {
				// Try $0 lan_compute (LAN Compute node, <=2 slots, non-P0/security)
				// automatically when local Basalt slots are full before touching helium/OpenRouter.
				lanRes := SelectLANComputeSpillover(LANSpilloverRequest{
					RunsDir:       paths.RunsDir,
					RunID:         opts.RunID,
					Role:          opts.Role,
					Label:         opts.Label,
					Priority:      lanPriority,
					WorkloadClass: lanWorkloadClass,
				})
				if lanRes.Selected && lanRes.Target != nil {
					opts.lanTarget = lanRes.Target
					spilledOver = true
					spilloverFrom = opts.Model
					rawChain := capCfg.EffectiveSpilloverChain()
					nextChain, nextSkipped, nextSkipReason, _ := SelectQuotaAwareSpilloverChain(rawChain, paths, capCfg, lowSpendCfg)
					spilloverSkipped = nextSkipped
					spilloverSkipReason = nextSkipReason
					spilloverChain = append([]string{LANM4ModelAlias}, nextChain...)
					opts.Model = LANM4ModelAlias
					reapplyBuilderEffort()
					opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
					dec.Warnings = append(dec.Warnings,
						fmt.Sprintf("[%s-cap] %d/%d %s slots in use; spilling over to $0 lan_compute node %s (%s).", engineLabel, activeAtLaunch, basaltCap, slotKind, lanRes.Target.NodeID, lanRes.Target.BaseURL))
				} else {
					if !capCfg.AllowOpenRouterSpillover {
						res.ExitCode = 2
						return res, fmt.Errorf("%s concurrent cap reached (%d/%d active, reason=%s), lan-m4 unavailable (%s), and OpenRouter spillover is disabled in fleet policy", slotKind, activeAtLaunch, basaltCap, spilloverReason, lanRes.Reason)
					}
					// Queue-first Builder policy (wp-4yc.5): in Quality/Basalt mode,
					// do not silently spill excess Builders to Flash models unless fleet
					// policy opts into builder_spillover_policy="spillover" or
					// --force-model is passed. Performance/vLLM uses optional_burst.
					if rawDeniedReason == SpilloverReasonBuilderCapReached &&
						!isVLLM &&
						capCfg.SpilloverStrategy != "optional_burst" &&
						capCfg.BuilderSpilloverPolicy == "queue" &&
						!opts.ForceModel {
						res.ExitCode = 2
						return res, fmt.Errorf("%s concurrent cap reached (%d/%d active, reason=%s): builder_spillover_policy=queue blocks Flash spillover — pass --basalt-wait <sec> to queue for a free $0 local-basalt slot, or pass --force-model / set builder_spillover_policy=spillover", slotKind, activeAtLaunch, basaltCap, spilloverReason)
					}
					spilledOver = true
					spilloverFrom = opts.Model
					rawChain := capCfg.EffectiveSpilloverChain()
					var gate HeliumSpilloverGateResult
					spilloverChain, spilloverSkipped, spilloverSkipReason, gate = SelectQuotaAwareSpilloverChain(rawChain, paths, capCfg, lowSpendCfg)
					if len(spilloverSkipped) > 0 {
						detail := spilloverSkipReason
						if spilloverSkipReason == SpilloverSkipReasonQuotaExhausted && gate.QuotaPct != nil {
							detail = fmt.Sprintf("Antigravity quota %.1f%% >= %.0f%% gate", *gate.QuotaPct, gate.ThresholdPct)
						} else if spilloverSkipReason == SpilloverSkipReasonAgyUnavailable {
							detail = "agy CLI unavailable"
						}
						dec.Warnings = append(dec.Warnings,
							fmt.Sprintf("[%s-cap] Skipped %s spillover (%s); falling through to %s.", engineLabel, strings.Join(spilloverSkipped, ","), detail, strings.Join(spilloverChain, " -> ")))
					}
					opts.Model = spilloverChain[0]
					reapplyBuilderEffort()
					opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
				}
			}
			dec.Model = opts.Model
			if IsNativeAgyModel(opts.Model) {
				dec.ResolvedModel = ResolveAgyCLIModel(opts.Model, opts.Effort)
			} else {
				dec.ResolvedModel = ResolveModel(opts.Model)
			}
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[%s-cap] %d/%d %s slots in use; spilling over %s -> %s (%s) (fallback chain: %s).", engineLabel, activeAtLaunch, basaltCap, slotKind, spilloverFrom, opts.Model, dec.ResolvedModel, strings.Join(spilloverChain, " -> ")))
		}
	}

	if dec.PromptPrefix != "" && !strings.Contains(promptText, "LOW-SPEND") && !strings.Contains(promptText, "INCIDENT-WATCH ONLY") {
		promptText = dec.PromptPrefix + "\n\n" + promptText
	}
	promptText = ApplyTurnBudgetPacingHint(promptText, opts.PermissionMode, opts.Role, opts.ResumeSessionID, opts.MaxTurns)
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
		ResolvedModel:     NormalizeBasaltResolvedModel(opts.Model, dec.ResolvedModel, BasaltEndpointFromEnv()),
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
		MaxTurns:          opts.MaxTurns,
		TaskHash:          ComputePupTaskHash(rawPromptText),
		EngineMode:        capCfg.EngineMode,
	}
	if cgRes.Triggered {
		meta.ContextGuardrailAction = cgRes.Action
		estTok := cgRes.EstimatedTokens
		thrTok := cgRes.ThresholdTokens
		meta.EstimatedContextTokens = &estTok
		meta.ContextGuardrailThreshold = &thrTok
	}
	if spilledOver {
		meta.SpilloverFrom = spilloverFrom
		meta.SpilloverTo = opts.Model
		meta.SpilloverReason = spilloverReason
		if basaltCap > 0 {
			act := activeAtLaunch
			meta.LocalBasaltActiveAtLaunch = &act
			capVal := basaltCap
			meta.LocalBasaltCap = &capVal
		}
		meta.SpilloverChainAttempted = []string{opts.Model}
		if len(spilloverSkipped) > 0 {
			meta.SpilloverSkipped = spilloverSkipped
			meta.SpilloverSkipReason = spilloverSkipReason
		}
	}
	if reviewTier != "" {
		meta.ReviewTier = reviewTier
		meta.ReviewRouteReason = reviewRouteReason
	}
	applyModelTransportMeta(&meta, opts.Model)
	if opts.lanTarget != nil {
		// wp-pi2.2: attribute the run to its node so per-node slot accounting and
		// least-loaded selection work across a multi-node fleet. The node id is
		// public registry data; the bearer token never reaches meta.json.
		meta.LANNodeID = opts.lanTarget.NodeID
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

	// Gate 0 (wp-h9q.1 / H2): every Pup launch carries the fail-closed
	// PreToolUse hook through an isolated generated settings file (never the
	// ambient ~/.claude/settings.json), and --setting-sources project keeps
	// ambient settings sources from re-widening the tool surface. For CCR
	// runs (wp-h9q.4), carry ONLY CCR's validated local apiKeyHelper so the
	// wrapper can authenticate to the loopback CCR proxy without loading user
	// settings. The temp files die with the run via cleanupGate0.
	ccrAPIKeyHelper := ""
	isPureNativeAgy := !spilledOver && (IsNativeAgyModel(opts.Model) || IsNativeAgyModel(dec.ResolvedModel))
	if !isPureNativeAgy && !IsNativeClaudeModel(opts.Model) && !IsNativeClaudeModel(dec.ResolvedModel) && !isDirectAnthropicMode(os.Environ()) {
		ccrAPIKeyHelper = ResolveCCRAPIKeyHelper(paths.CCRCmd)
	}
	gate0SettingsPath, cleanupGate0, err := writeGate0IsolatedSettingsWithCCRAuth(paths.RepoRoot, opts.Cwd, opts.ProjectID, ccrAPIKeyHelper)
	if err != nil {
		return res, fmt.Errorf("failed to create Gate 0 settings: %w", err)
	}
	defer cleanupGate0()

	buildClaudeArgs := func(maxTurns int, effort string) []string {
		args := []string{
			"-p",
			"--permission-mode", opts.PermissionMode,
			"--max-turns", fmt.Sprintf("%d", maxTurns),
			"--output-format", "stream-json",
			"--verbose",
		}
		if opts.ResumeSessionID != "" {
			args = append(args, "--resume", opts.ResumeSessionID)
		} else if os.Getenv("WOLFEPACK_BENCHMARK_MODE") == "1" && os.Getenv("HOWL_ALLOW_SESSION_PERSISTENCE") != "1" {
			// Host benchmark runs skip session persistence. An isolated container
			// sandbox (HOWL_ALLOW_SESSION_PERSISTENCE=1) keeps it: its
			// CLAUDE_CONFIG_DIR is a throwaway dir, and the MaxTurns wrap-up's
			// --resume only works if the session was persisted in that dir.
			args = append(args, "--no-session-persistence")
		}
		if effort != "" {
			args = append(args, "--effort", effort)
		}
		if opts.PermissionMode != "plan" && len(opts.AllowedTools) > 0 {
			args = append(args, "--allowedTools", strings.Join(opts.AllowedTools, ","))
		}
		// Gate 0 (H2): the hook travels with every launch; --setting-sources
		// project stops ambient settings from re-widening the tool surface.
		args = append(args, "--settings", gate0SettingsPath, "--setting-sources", "project")
		return args
	}
	claudeArgs := buildClaudeArgs(opts.MaxTurns, opts.Effort)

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
	// walk the rest of the fleet policy's fallback chain (helium -> qwen4 ->
	// deepseek -> glm by default), re-stamping the meta at every step so
	// WolfeDen follows the run live. A worker that already produced turns or a
	// result ran for real, so its output stands. An OpenRouter credential/config
	// failure stops OpenRouter retries, whereas a native `agy` (helium) failure
	// always falls through to the OpenRouter chain so runs never fail hard.
	if spilledOver && exitCode != 0 && state.turns == 0 && strings.TrimSpace(state.finalResultText) == "" {
		prevWasAgy := IsNativeAgyModel(opts.Model) || IsLANM4Model(opts.Model)
		if !prevWasAgy && (paths.CCRCmd == "" || isOpenRouterConfigOrAuthFailure(state.stderrSnapshot())) {
			msg := "[local-basalt-cap] OpenRouter spillover failed due to missing OpenRouter API key or CCR configuration; not retrying fallback chain."
			fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
			_ = appendStderrEvent(eventsPath, msg)
		} else {
			for idx := 1; idx < len(spilloverChain); idx++ {
				nextModel := spilloverChain[idx]
				nextIsAgy := IsNativeAgyModel(nextModel)
				if !nextIsAgy && !IsNativeClaudeModel(nextModel) && paths.CCRCmd == "" {
					msg := "[local-basalt-cap] OpenRouter spillover failed due to missing OpenRouter API key or CCR configuration; not retrying fallback chain."
					fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
					_ = appendStderrEvent(eventsPath, msg)
					break
				}
				nextResolved := ResolveModel(nextModel)
				if nextIsAgy {
					nextResolved = ResolveAgyCLIModel(nextModel, opts.Effort)
				}
				msg := fmt.Sprintf("[local-basalt-cap] Spillover candidate %s failed before first turn (exit=%d); falling back to %s (%s).", opts.Model, exitCode, nextModel, nextResolved)
				fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
				_ = appendStderrEvent(eventsPath, msg)

				opts.Model = nextModel
				reapplyBuilderEffort()
				opts.MaxTurns = ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, opts.Effort, opts.Role, opts.Model, opts.PermissionMode)
				if nextIsAgy {
					nextResolved = ResolveAgyCLIModel(nextModel, opts.Effort)
				}
				claudeArgs = buildClaudeArgs(opts.MaxTurns, opts.Effort)
				dec.Model = nextModel
				dec.ResolvedModel = nextResolved
				meta.Model = nextModel
				meta.ResolvedModel = NormalizeBasaltResolvedModel(nextModel, nextResolved, BasaltEndpointFromEnv())
				meta.MaxTurns = opts.MaxTurns
				if opts.Effort != "" {
					effCopy := opts.Effort
					meta.Effort = &effCopy
				} else {
					meta.Effort = nil
				}
				meta.ActualModel = ""
				meta.SpilloverTo = nextModel
				meta.SpilloverChainAttempted = append(meta.SpilloverChainAttempted, nextModel)
				applyModelTransportMeta(&meta, nextModel)
				meta.UpdatedAt = isoNow()
				_ = writeMeta(metaPath, &meta)

				state.resetStderrLines()
				state.resetAgyTurnState()
				exitCode = invokeWorkerCLI(paths, opts, dec.ResolvedModel, promptText, claudeArgs, metaPath, eventsPath, &meta, state)
				if exitCode == 0 || state.turns > 0 || strings.TrimSpace(state.finalResultText) != "" {
					break
				}
				if !nextIsAgy && isOpenRouterConfigOrAuthFailure(state.stderrSnapshot()) {
					msg := "[local-basalt-cap] OpenRouter spillover failed due to missing OpenRouter API key or CCR configuration; not retrying fallback chain."
					fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render(msg))
					_ = appendStderrEvent(eventsPath, msg)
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
			// Gate 0 (H2): the wrap-up call is a Pup launch too — it must carry
			// the fail-closed hook and stay off ambient settings sources.
			wrapArgs = append(wrapArgs, "--settings", gate0SettingsPath, "--setting-sources", "project")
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

	// redactToken is scrubbed from any stderr line before persisting/printing.
	redactToken string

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

	// Native Antigravity (`agy --output-format stream-json`) accumulator fields.
	agyTextBuf   strings.Builder
	agyLastUsage map[string]interface{}
	agyToolSeen  map[string]string
	agyToolDone  map[string]bool
	agyResultErr bool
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
		agyToolSeen:       map[string]string{},
		agyToolDone:       map[string]bool{},
		progressWriter:    os.Stderr,
		progressInterval:  15 * time.Second,
		heartbeatInterval: 30 * time.Second,
	}
}

func (s *streamState) resetAgyTurnState() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.agyTextBuf.Reset()
	s.agyLastUsage = nil
	s.agyToolSeen = map[string]string{}
	s.agyToolDone = map[string]bool{}
	s.agyResultErr = false
}

// applyModelTransportMeta stamps Transport / BillingSource / BillingLabel on
// meta for native Claude, native Antigravity (`agy_cli`), direct-Anthropic, or
// OpenRouter/CCR runs. Called both before launch and whenever a spillover
// fallback changes the active model.
func applyModelTransportMeta(meta *Meta, model string) {
	if IsNativeClaudeModel(model) {
		meta.Transport = "claude_cli"
		if strings.TrimSpace(os.Getenv("ANTHROPIC_API_KEY")) != "" {
			meta.BillingSource = "claude_api"
			meta.BillingLabel = "Claude API"
		} else {
			meta.BillingSource = "plan"
			meta.BillingLabel = "Claude Plan"
		}
		return
	}
	if IsNativeAgyModel(model) {
		meta.Transport = "agy_cli"
		meta.BillingSource = "plan"
		meta.BillingLabel = "Antigravity Plan"
		return
	}
	if IsLANComputeModel(model) {
		meta.Transport = "lan_compute"
		meta.BillingSource = "local"
		// wp-pi2.2: hardware-neutral label — a $0 lan_compute node is not always
		// one specific machine model. Billing stays "local" ($0) exactly as before.
		meta.BillingLabel = "LAN Compute ($0)"
		return
	}
	if isDirectAnthropicMode(os.Environ()) {
		meta.Transport = "direct_anthropic"
		meta.BillingSource = ""
		meta.BillingLabel = ""
		return
	}
	meta.Transport = ""
	meta.BillingSource = ""
	meta.BillingLabel = ""
}

// buildAgyEnv returns a copy of environ with CLAUDECODE removed so native `agy`
// CLI runs cleanly without inheriting Claude Code nested-session markers.
func buildAgyEnv(environ []string) []string {
	out := make([]string, 0, len(environ))
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 && strings.EqualFold(kv[:i], "CLAUDECODE") {
			continue
		}
		out = append(out, kv)
	}
	return out
}

// agyExecutionMode maps howl --permission-mode onto `agy --mode` values
// (accept-edits, auto, plan).
func agyExecutionMode(permMode string) string {
	switch strings.ToLower(strings.TrimSpace(permMode)) {
	case "plan":
		return "plan"
	case "auto", "dontask":
		return "auto"
	default:
		return "accept-edits"
	}
}

// buildAgyCLIArgs builds the non-interactive `agy` stream-json invocation args
// matching WolfeDen's server.py agy_cli transport. The prompt is deliberately
// NOT part of argv: `-p <prompt>` overflows Windows CreateProcess's 32,767-char
// limit on large prompts (`WinError 206`), and bare `-p` is rejected by `agy`
// because it requires a value. The args carry `--input-format text` instead and
// the caller pipes the prompt body on stdin (see invokeWorkerCLI).
func buildAgyCLIArgs(agyModel, permMode, resumeSessionID string) []string {
	mode := agyExecutionMode(permMode)
	args := []string{
		"--model", agyModel,
		"--mode", mode,
		"--output-format", "stream-json",
		"--input-format", "text",
	}
	if mode != "plan" &&
		!strings.EqualFold(strings.TrimSpace(permMode), "manual") &&
		!strings.EqualFold(strings.TrimSpace(permMode), "default") {
		args = append(args, "--dangerously-skip-permissions")
	}
	if sid := strings.TrimSpace(resumeSessionID); sid != "" {
		args = append(args, "--conversation", sid)
	}
	return args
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

// --- Credential-less Pup sandbox (wp-h9q.2) ---------------------------------

// HumanOnlyEnvKeys are the WolfeDen human and LAN operator tokens. They gate
// the human-facing WolfeDen API, so they must never reach ANY child
// subprocess — pup, worker, reviewer, or any other role — regardless of the
// transport or the allow flags below. Keys are stored uppercase and matched
// case-insensitively, as Windows environment keys are.
var HumanOnlyEnvKeys = map[string]struct{}{
	"WOLFEDEN_HUMAN_TOKEN":         {},
	"WOLFEDEN_HUMAN_SESSION_TOKEN": {},
	"WOLFEDEN_LAN_TOKEN":           {},
	"WOLFEPACK_LAN_TOKEN":          {},
}

// PupScrubEnvExact lists the credential-bearing environment variable names a
// Pup child must never see: VCS and package-registry tokens, cloud, hosting
// and container-platform keys, database and cache credentials, third-party
// API keys, the model-provider keys (kept only when PupSandboxOptions says
// so), and the SSH-agent / credential-helper pointers. The HumanOnlyEnvKeys
// tokens are listed here too, so even a future caller that scrubs only this
// set still strips them. Keys are stored uppercase and matched
// case-insensitively.
var PupScrubEnvExact = map[string]struct{}{
	// WolfeDen human/LAN tokens (always stripped; also in HumanOnlyEnvKeys).
	"WOLFEDEN_HUMAN_TOKEN":         {},
	"WOLFEDEN_HUMAN_SESSION_TOKEN": {},
	"WOLFEDEN_LAN_TOKEN":           {},
	"WOLFEPACK_LAN_TOKEN":          {},
	// Version control and package registries.
	"GITHUB_TOKEN":        {},
	"GH_TOKEN":            {},
	"GITHUB_PAT":          {},
	"GH_ENTERPRISE_TOKEN": {},
	"GITLAB_TOKEN":        {},
	"BITBUCKET_TOKEN":     {},
	"NPM_TOKEN":           {},
	"PYPI_TOKEN":          {},
	"TWINE_PASSWORD":      {},
	"DOCKER_PASSWORD":     {},
	"DOCKER_TOKEN":        {},
	// DigitalOcean.
	"DO_TOKEN":                  {},
	"DIGITALOCEAN_ACCESS_TOKEN": {},
	"DIGITALOCEAN_TOKEN":        {},
	"DOCTL_ACCESS_TOKEN":        {},
	// Hosting, edge and deploy platforms.
	"CLOUDFLARE_API_TOKEN": {},
	"CLOUDFLARE_API_KEY":   {},
	"FLY_API_TOKEN":        {},
	"VERCEL_TOKEN":         {},
	"NETLIFY_AUTH_TOKEN":   {},
	"HEROKU_API_KEY":       {},
	"RENDER_API_KEY":       {},
	"RAILWAY_TOKEN":        {},
	// Databases and caches.
	"SUPABASE_SERVICE_ROLE_KEY": {},
	"SUPABASE_KEY":              {},
	"DATABASE_URL":              {},
	"POSTGRES_PASSWORD":         {},
	"PGPASSWORD":                {},
	"REDIS_PASSWORD":            {},
	"REDIS_URL":                 {},
	"MONGO_URI":                 {},
	"MONGODB_URI":               {},
	// Model providers. ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN are kept only
	// for direct-Anthropic and native-Claude children (AllowAnthropicAuth);
	// OPENROUTER_API_KEY only when AllowOpenRouterKey is set.
	"OPENAI_API_KEY":       {},
	"ANTHROPIC_API_KEY":    {},
	"ANTHROPIC_AUTH_TOKEN": {},
	"OPENROUTER_API_KEY":   {},
	"GEMINI_API_KEY":       {},
	"GOOGLE_API_KEY":       {},
	"AZURE_OPENAI_API_KEY": {},
	"GROQ_API_KEY":         {},
	"XAI_API_KEY":          {},
	"DEEPSEEK_API_KEY":     {},
	// SaaS, messaging and observability.
	"SLACK_TOKEN":        {},
	"SLACK_BOT_TOKEN":    {},
	"DISCORD_TOKEN":      {},
	"TELEGRAM_BOT_TOKEN": {},
	"TWILIO_AUTH_TOKEN":  {},
	"SENDGRID_API_KEY":   {},
	"RESEND_API_KEY":     {},
	"SENTRY_AUTH_TOKEN":  {},
	"DATADOG_API_KEY":    {},
	"POSTHOG_API_KEY":    {},
	// SSH agent and credential-helper pointers.
	"SSH_AUTH_SOCK":                  {},
	"SSH_AGENT_PID":                  {},
	"GIT_ASKPASS":                    {},
	"SSH_ASKPASS":                    {},
	"GIT_CREDENTIALS":                {},
	"NETRC":                          {},
	"GOOGLE_APPLICATION_CREDENTIALS": {},
	// Tool-config and git-config override pointers.
	"KUBECONFIG":            {},
	"DOCKER_CONFIG":         {},
	"GIT_CONFIG_COUNT":      {},
	"GIT_CONFIG_PARAMETERS": {},
	"NPM_CONFIG_TOKEN":      {},
}

// PupScrubEnvPrefixes are the vendor key families ScrubPupEnv strips by
// prefix: any variable whose (uppercased) name starts with one of these is
// treated as a host credential. The prefixes are stored uppercase and
// matched case-insensitively.
var PupScrubEnvPrefixes = []string{
	"AWS_",
	"AZURE_",
	"GCP_",
	"DIGITALOCEAN_",
	"DOCTL_",
	"BUNNY_",
	"STRIPE_",
	"TRELLO_",
	"TWILIO_",
	"SENDGRID_",
	"GIT_CONFIG_KEY_",
	"GIT_CONFIG_VALUE_",
}

// pupSandboxHomeKeys are the environment variables that point a child
// process at home-directory state. When ScrubPupEnv is given a SandboxHome
// it replaces all of them with paths inside the sandbox, so a Pup can never
// resolve the host's ~/.ssh, ~/.aws, ~/.config/gh, ~/.config/doctl,
// %APPDATA% credential stores, or ~/.git-credentials.
var pupSandboxHomeKeys = map[string]struct{}{
	"HOME":                {},
	"USERPROFILE":         {},
	"APPDATA":             {},
	"LOCALAPPDATA":        {},
	"HOMEDRIVE":           {},
	"HOMEPATH":            {},
	"XDG_CONFIG_HOME":     {},
	"GIT_CONFIG_GLOBAL":   {},
	"GIT_TERMINAL_PROMPT": {},
}

// IsPupSandboxRole reports whether role gets the credential-less sandbox.
// The empty role means a headless howl launch, which invokeWorkerCLI stamps
// as "pup"; worker and reviewer children are sandboxed too. Any other role
// keeps the ambient environment (minus the human-only tokens, which are
// always stripped). Matching is case-insensitive and trimmed.
func IsPupSandboxRole(role string) bool {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "", "pup", "worker", "reviewer":
		return true
	}
	return false
}

// PupSandboxOptions tunes ScrubPupEnv for the transport the child CLI
// speaks. The zero value scrubs everything and leaves the home pointers
// untouched.
type PupSandboxOptions struct {
	// SandboxHome is the isolated per-run home directory the child sees as
	// HOME / USERPROFILE / APPDATA / XDG_CONFIG_HOME / GIT_CONFIG_GLOBAL.
	// When empty, ScrubPupEnv only scrubs credentials and never rewrites
	// home pointers.
	SandboxHome string

	// AllowAnthropicAuth keeps ANTHROPIC_API_KEY and ANTHROPIC_AUTH_TOKEN so
	// a direct-Anthropic or native-Claude child can still authenticate. It
	// is the only flag that keeps provider keys, and it never keeps a
	// HumanOnlyEnvKeys token.
	AllowAnthropicAuth bool

	// AllowLocalCCRAuthToken keeps ONLY ANTHROPIC_AUTH_TOKEN (never
	// ANTHROPIC_API_KEY or real sk-ant-* Anthropic keys) when the environment
	// also sets ANTHROPIC_BASE_URL to a loopback host (127.0.0.1, localhost,
	// or ::1). Used for CCR children talking to the local CCR proxy.
	AllowLocalCCRAuthToken bool

	// AllowOpenRouterKey keeps OPENROUTER_API_KEY for a child that must call
	// OpenRouter directly. The CCR wrapper reads its key from CCR's own
	// config (absolute paths baked into the wrapper), so ordinary runs leave
	// this false.
	AllowOpenRouterKey bool
}

// PreparePupSandboxHome creates the isolated per-run home directory a Pup
// child process sees: a fresh temp dir (0700, best effort on Windows) with
// clean appdata/, xdg-config/ and .claude/ subdirs plus an empty .gitconfig,
// so the child can never read the host's ~/.ssh, ~/.aws, ~/.config/gh,
// ~/.config/doctl, %APPDATA% credential stores, or ~/.git-credentials. It
// never copies host state in. The caller owns cleanup: defer os.RemoveAll
// once the worker exits. runID only decorates the directory name (sanitized
// to temp-name-safe characters); an empty or hostile runID still yields a
// unique directory under os.TempDir().
func PreparePupSandboxHome(runID string) (string, error) {
	prefix := "wolfepack-pup-home-"
	if token := sanitizeSandboxRunIDToken(runID); token != "" {
		prefix += token + "-"
	}
	home, err := os.MkdirTemp("", prefix+"*")
	if err != nil {
		return "", fmt.Errorf("failed to create Pup sandbox home: %w", err)
	}
	fail := func(stage string, err error) error {
		_ = os.RemoveAll(home)
		return fmt.Errorf("failed to prepare Pup sandbox home (%s): %w", stage, err)
	}
	// 0700 is best effort: Windows cannot express POSIX permission bits, and
	// the directory is per-run and removed after the worker exits either way.
	_ = os.Chmod(home, 0o700)
	for _, sub := range []string{"appdata", "localappdata", "xdg-config", ".claude"} {
		if err := os.MkdirAll(filepath.Join(home, sub), 0o700); err != nil {
			return "", fail(sub, err)
		}
	}
	// An empty global gitconfig: the child's git sees no host user,
	// credential helper or URL rewriting, and the GIT_TERMINAL_PROMPT=0 that
	// ScrubPupEnv appends stops any credential prompt hanging the run.
	if err := os.WriteFile(filepath.Join(home, ".gitconfig"), nil, 0o600); err != nil {
		return "", fail(".gitconfig", err)
	}
	// Minimal credential-less onboarding state so Claude CLI running inside
	// the isolated sandbox home skips interactive /login prompts when using a
	// local CCR proxy token or apiKeyHelper. Contains zero credentials.
	if err := os.WriteFile(filepath.Join(home, ".claude.json"), []byte("{\"hasCompletedOnboarding\":true}\n"), 0o600); err != nil {
		return "", fail(".claude.json", err)
	}
	return home, nil
}

// sanitizeSandboxRunIDToken reduces a run ID to characters that are safe
// inside a temp directory name: everything outside [A-Za-z0-9._-] becomes a
// dash, and leading/trailing dashes and dots are trimmed, so a run ID like
// "../../x" can never escape the temp root. The result is capped at 48 bytes
// (ASCII-only, so the byte cut cannot split a rune). The token is decoration
// only — the directory name always keeps the wolfepack-pup-home- prefix and
// the random suffix os.MkdirTemp appends.
func sanitizeSandboxRunIDToken(runID string) string {
	var b strings.Builder
	b.Grow(len(runID))
	for _, r := range strings.TrimSpace(runID) {
		switch {
		case r >= 'a' && r <= 'z', r >= 'A' && r <= 'Z', r >= '0' && r <= '9', r == '-', r == '_', r == '.':
			b.WriteRune(r)
		default:
			b.WriteByte('-')
		}
	}
	token := strings.Trim(b.String(), "-.")
	if len(token) > 48 {
		token = token[:48]
	}
	return token
}

// StripHumanOnlyEnv returns a copy of environ with every HumanOnlyEnvKeys
// entry removed (case-insensitively). It never mutates environ. Every child
// subprocess gets this strip before any other env shaping, so a human or LAN
// token can never leak into a pup, worker or reviewer process — or into any
// role added later on top.
func StripHumanOnlyEnv(environ []string) []string {
	out := make([]string, 0, len(environ))
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			if _, ok := HumanOnlyEnvKeys[strings.ToUpper(kv[:i])]; ok {
				continue
			}
		}
		out = append(out, kv)
	}
	return out
}

// isLoopbackAnthropicBaseURL reports whether environ sets ANTHROPIC_BASE_URL
// to a plain loopback HTTP(S) URL (127.0.0.1, localhost, or ::1) with no
// embedded userinfo. If duplicate ANTHROPIC_BASE_URL entries exist, EVERY one
// must be loopback (eliminating first-wins vs last-wins ambiguity).
func isLoopbackAnthropicBaseURL(environ []string) bool {
	found := false
	for _, kv := range environ {
		i := strings.Index(kv, "=")
		if i <= 0 || !strings.EqualFold(kv[:i], "ANTHROPIC_BASE_URL") {
			continue
		}
		found = true
		baseURL := strings.TrimSpace(kv[i+1:])
		if baseURL == "" {
			return false
		}
		u, err := url.Parse(baseURL)
		if err != nil || u.User != nil {
			return false
		}
		scheme := strings.ToLower(u.Scheme)
		if scheme != "http" && scheme != "https" {
			return false
		}
		switch strings.ToLower(u.Hostname()) {
		case "127.0.0.1", "localhost", "::1":
		default:
			return false
		}
	}
	return found
}

// isLikelyRealAnthropicKey reports whether val carries Anthropic's real API
// or OAuth token prefix (sk-ant-), which must never slip through local CCR
// proxy token preservation.
func isLikelyRealAnthropicKey(val string) bool {
	return strings.HasPrefix(strings.ToLower(strings.TrimSpace(val)), "sk-ant-")
}

// ensureGate0HostPathsBeforeSandbox stamps WOLFEPACK_PROJECTS_DIR,
// WOLFEDEN_GATE0_AUDIT_LOG, and WOLFEPACK_READ_BLOAT_LOG from the real host
// home (when not already set by the caller) BEFORE ScrubPupEnv redirects
// HOME/USERPROFILE into the per-run SandboxHome. Without this,
// hooks/pretooluse-gate0.py inside a sandboxed Pup looks for
// <sandboxHome>/.wolfepack/projects/<id>/project.json (denying every tool call)
// and drops H8 audit + read-bloat telemetry into the ephemeral sandbox dir.
func ensureGate0HostPathsBeforeSandbox(environ []string) []string {
	hasProjectsDir := false
	hasAuditLog := false
	hasReadBloatLog := false
	for _, kv := range environ {
		i := strings.Index(kv, "=")
		if i <= 0 {
			continue
		}
		key := kv[:i]
		val := strings.TrimSpace(kv[i+1:])
		if val == "" {
			continue
		}
		if strings.EqualFold(key, "WOLFEPACK_PROJECTS_DIR") {
			hasProjectsDir = true
		} else if strings.EqualFold(key, "WOLFEDEN_GATE0_AUDIT_LOG") || strings.EqualFold(key, "WOLFEPACK_GATE0_AUDIT_LOG") {
			hasAuditLog = true
		} else if strings.EqualFold(key, "WOLFEPACK_READ_BLOAT_LOG") {
			hasReadBloatLog = true
		}
	}
	if hasProjectsDir && hasAuditLog && hasReadBloatLog {
		return environ
	}
	hostHome, err := os.UserHomeDir()
	if err != nil || strings.TrimSpace(hostHome) == "" {
		return environ
	}
	out := make([]string, 0, len(environ)+3)
	for _, kv := range environ {
		if i := strings.Index(kv, "="); i > 0 {
			key := kv[:i]
			val := strings.TrimSpace(kv[i+1:])
			if val == "" && ((!hasProjectsDir && strings.EqualFold(key, "WOLFEPACK_PROJECTS_DIR")) ||
				(!hasAuditLog && (strings.EqualFold(key, "WOLFEDEN_GATE0_AUDIT_LOG") || strings.EqualFold(key, "WOLFEPACK_GATE0_AUDIT_LOG"))) ||
				(!hasReadBloatLog && strings.EqualFold(key, "WOLFEPACK_READ_BLOAT_LOG"))) {
				continue
			}
		}
		out = append(out, kv)
	}
	if !hasProjectsDir {
		out = append(out, "WOLFEPACK_PROJECTS_DIR="+filepath.Join(hostHome, ".wolfepack", "projects"))
	}
	if !hasAuditLog {
		out = append(out, "WOLFEDEN_GATE0_AUDIT_LOG="+filepath.Join(hostHome, ".wolfepack", "gate0-tool-audit.jsonl"))
	}
	if !hasReadBloatLog {
		out = append(out, "WOLFEPACK_READ_BLOAT_LOG="+filepath.Join(hostHome, ".wolfepack", "read-bloat-telemetry.jsonl"))
	}
	return out
}

// ScrubPupEnv returns a copy of environ hardened for a credential-less Pup
// child: every PupScrubEnvExact / PupScrubEnvPrefixes credential is removed
// (case-insensitively), the HumanOnlyEnvKeys tokens are removed whatever the
// options say, and — when opts.SandboxHome is set — the home pointers
// (HOME, USERPROFILE, APPDATA, XDG_CONFIG_HOME, GIT_CONFIG_GLOBAL,
// GIT_TERMINAL_PROMPT) are replaced with paths inside the sandbox. It never
// mutates environ.
func ScrubPupEnv(environ []string, opts PupSandboxOptions) []string {
	out := make([]string, 0, len(environ))
	home := strings.TrimSpace(opts.SandboxHome)
	keepLocalCCRToken := opts.AllowLocalCCRAuthToken && isLoopbackAnthropicBaseURL(environ)
	for _, kv := range environ {
		i := strings.Index(kv, "=")
		if i <= 0 {
			out = append(out, kv)
			continue
		}
		upper := strings.ToUpper(kv[:i])
		if _, ok := HumanOnlyEnvKeys[upper]; ok {
			// No allow flag, role or transport ever keeps a human/LAN token.
			continue
		}
		if _, ok := PupScrubEnvExact[upper]; ok {
			if opts.AllowAnthropicAuth && (upper == "ANTHROPIC_API_KEY" || upper == "ANTHROPIC_AUTH_TOKEN") {
				out = append(out, kv)
			} else if keepLocalCCRToken && upper == "ANTHROPIC_AUTH_TOKEN" {
				val := strings.TrimSpace(kv[i+1:])
				if val != "" && !isLikelyRealAnthropicKey(val) {
					out = append(out, kv)
				}
			}
			if opts.AllowOpenRouterKey && upper == "OPENROUTER_API_KEY" {
				out = append(out, kv)
			}
			continue
		}
		if hasPupScrubEnvPrefix(upper) {
			continue
		}
		if home != "" {
			if _, ok := pupSandboxHomeKeys[upper]; ok {
				continue
			}
		}
		out = append(out, kv)
	}
	if home == "" {
		return out
	}
	out = append(out,
		"HOME="+home,
		"USERPROFILE="+home,
		"APPDATA="+filepath.Join(home, "appdata"),
		"LOCALAPPDATA="+filepath.Join(home, "localappdata"),
		"XDG_CONFIG_HOME="+filepath.Join(home, "xdg-config"),
		"GIT_CONFIG_GLOBAL="+filepath.Join(home, ".gitconfig"),
		"GIT_TERMINAL_PROMPT=0",
	)
	if vol := filepath.VolumeName(home); vol != "" {
		hp := strings.TrimPrefix(home, vol)
		if hp == "" {
			hp = string(os.PathSeparator)
		}
		out = append(out, "HOMEDRIVE="+vol, "HOMEPATH="+hp)
	}
	return out
}

// hasPupScrubEnvPrefix reports whether an already-uppercased key starts with
// one of the PupScrubEnvPrefixes vendor families.
func hasPupScrubEnvPrefix(upperKey string) bool {
	for _, prefix := range PupScrubEnvPrefixes {
		if strings.HasPrefix(upperKey, prefix) {
			return true
		}
	}
	return false
}

func invokeWorkerCLI(paths config.Paths, opts Options, resolvedModel, promptBody string, cliArgs []string, metaPath, eventsPath string, meta *Meta, state *streamState) int {
	// Native Antigravity (Gemini 4 Helium & Gemini 4 Neon) runs the native
	// `agy` CLI directly with zero CCR or OpenRouter dependency.
	nativeAgy := IsNativeAgyModel(opts.Model) || IsNativeAgyModel(resolvedModel)
	// Native Claude aliases run the real `claude` CLI directly: never the CCR
	// wrapper, and never with CCR's proxy environment inherited.
	nativeClaude := !nativeAgy && (IsNativeClaudeModel(opts.Model) || IsNativeClaudeModel(resolvedModel))
	// Direct-Anthropic mode runs the same `claude` CLI against the endpoint in
	// ANTHROPIC_BASE_URL with no local CCR in the path; a native Claude alias
	// always wins so plan billing keeps its own transport and env.
	// wp-pi2.2: any node-agnostic $0 lan_compute selector ("lan", "node:<id>",
	// the deprecated "lan-m4") runs the claude CLI straight at the node's
	// OpenAI-compatible endpoint, never through CCR.
	lanCompute := !nativeAgy && !nativeClaude && IsLANComputeModel(opts.Model) && opts.lanTarget != nil
	if lanCompute {
		state.redactToken = opts.lanTarget.BearerToken
	}
	directAnthropic := !nativeAgy && !nativeClaude && (lanCompute || isDirectAnthropicMode(os.Environ()))
	var binPath, cliModel string
	var fullArgs []string
	if nativeAgy {
		binPath = paths.AgyCmd
		if binPath == "" {
			errMsg := "agy CLI not found on PATH. Install Antigravity CLI (`agy`) before using --model helium|gemini-helium|antigravity-helium|antigravity-pro|gemini-4-neon."
			_ = appendStderrEvent(eventsPath, errMsg)
			state.recordStderrLine(errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		if isQualifiedAgySlug(resolvedModel) {
			cliModel = strings.ToLower(strings.TrimSpace(resolvedModel))
		} else {
			cliModel = ResolveAgyCLIModel(opts.Model, opts.Effort)
		}
		fullArgs = buildAgyCLIArgs(cliModel, opts.PermissionMode, opts.ResumeSessionID)
	} else if nativeClaude {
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
		fullArgs = append([]string{"--model", cliModel}, cliArgs...)
	} else if directAnthropic {
		binPath = paths.ClaudeCmd
		if binPath == "" {
			errMsg := "claude CLI not found on PATH or in ~/.local/bin (required when HOWL_DIRECT_ANTHROPIC=1)."
			_ = appendStderrEvent(eventsPath, errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		cliModel = resolvedModel
		if lanCompute {
			// wp-pi2.2: the node's served model (explicit "<selector>/<model>", its
			// configured model_id, or /v1/models discovery) is what the
			// OpenAI-compatible endpoint expects — not the selector route. Falls
			// back to the route alias when nothing is known.
			if served := strings.TrimSpace(opts.lanTarget.ServedModel); served != "" {
				cliModel = served
			}
		}
		fullArgs = append([]string{"--model", cliModel}, cliArgs...)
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
		fullArgs = append([]string{"--model", cliModel}, cliArgs...)
	}
	cmd := buildWorkerCmd(binPath, fullArgs, nativeAgy, nativeClaude, directAnthropic)
	if nativeAgy {
		cmd.Env = buildAgyEnv(os.Environ())
	} else if nativeClaude {
		cmd.Env = buildNativeClaudeEnv(os.Environ())
	} else if directAnthropic {
		cmd.Env = buildDirectAnthropicEnv(os.Environ())
	}
	// Gate 0 (wp-h9q.1 / H2 & H3): stamp WOLFEDEN_PROJECT_ID (when known) and
	// WOLFEDEN_ROLE (defaulting to "pup" for headless howl launches) into child
	// env, replacing any stale/empty inherited values case-insensitively so the
	// PreToolUse hook enforces Pup-scoped presets even on projects with git-local.
	{
		pid := strings.TrimSpace(opts.ProjectID)
		roleVal := strings.ToLower(strings.TrimSpace(opts.Role))
		if roleVal == "" {
			roleVal = "pup"
		}
		env := cmd.Env
		if env == nil {
			env = os.Environ()
		}
		filtered := make([]string, 0, len(env)+2)
		for _, kv := range env {
			if i := strings.Index(kv, "="); i > 0 {
				key := kv[:i]
				if (pid != "" && strings.EqualFold(key, "WOLFEDEN_PROJECT_ID")) ||
					strings.EqualFold(key, "WOLFEDEN_ROLE") {
					continue
				}
			}
			filtered = append(filtered, kv)
		}
		if pid != "" {
			filtered = append(filtered, "WOLFEDEN_PROJECT_ID="+pid)
		}
		filtered = append(filtered, "WOLFEDEN_ROLE="+roleVal)
		cmd.Env = filtered

		// Credential-less Pup sandbox (wp-h9q.2): the human/LAN tokens are
		// stripped for EVERY child regardless of role, and a pup/worker/
		// reviewer child additionally gets the credential scrub plus an
		// isolated sandbox home, so it can never read the host's ~/.ssh,
		// ~/.aws, gh/doctl credential stores, or ~/.git-credentials.
		cmd.Env = StripHumanOnlyEnv(cmd.Env)
		if IsPupSandboxRole(roleVal) {
			sandboxHome, sbErr := PreparePupSandboxHome(meta.RunID)
			if sbErr != nil {
				// Fail closed: a Pup that cannot get an isolated home runs
				// nowhere, and never with the host home as a fallback.
				errMsg := fmt.Sprintf("failed to prepare the credential-less Pup sandbox home: %v", sbErr)
				_ = appendStderrEvent(eventsPath, errMsg)
				state.recordStderrLine(errMsg)
				fmt.Fprintln(os.Stderr, errMsg)
				return 2
			}
			defer os.RemoveAll(sandboxHome)
			cmd.Env = ensureGate0HostPathsBeforeSandbox(cmd.Env)
			isCCR := !nativeAgy && !nativeClaude && !directAnthropic
			cmd.Env = ScrubPupEnv(cmd.Env, PupSandboxOptions{
				SandboxHome:            sandboxHome,
				AllowAnthropicAuth:     directAnthropic || nativeClaude,
				AllowLocalCCRAuthToken: isCCR,
			})
		}
		// Inject the lan_compute endpoint & Bearer token STRICTLY post-scrub so host
		// secrets stay isolated while the validated LAN node token reaches the claude
		// CLI. The token lives only in this child process env: never in meta.json.
		if lanCompute && opts.lanTarget != nil {
			cmd.Env = ApplyLANM4EnvPostScrub(cmd.Env, opts.lanTarget.BaseURL, opts.lanTarget.BearerToken)
		}
	}

	cmd.Dir = opts.Cwd
	// Every transport — including native `agy` — receives the prompt on stdin,
	// never on argv: argv must stay tiny so Windows CreateProcess never hits its
	// 32,767-char limit (`WinError 206`) on large prompts. `agy` is invoked with
	// `--input-format text` (see buildAgyCLIArgs) so it reads the prompt from here.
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
	state.mu.Lock()
	agyErr := nativeAgy && state.agyResultErr
	state.mu.Unlock()
	if agyErr {
		return 1
	}
	return 0
}

func translateAgyUsage(raw map[string]interface{}) map[string]interface{} {
	if raw == nil {
		return map[string]interface{}{
			usageTokens:        int64(0),
			usageCacheCreation: int64(0),
			usageCacheRead:     int64(0),
			usageOutput:        int64(0),
		}
	}
	cacheRead := intFromJSON(raw["cache_read_tokens"])
	if cacheRead == 0 {
		cacheRead = intFromJSON(raw["cache_read_input_tokens"])
	}
	out := map[string]interface{}{
		usageTokens:        intFromJSON(raw["input_tokens"]),
		usageCacheCreation: int64(0),
		usageCacheRead:     cacheRead,
		usageOutput:        intFromJSON(raw["output_tokens"]),
	}
	if th := intFromJSON(raw["thinking_tokens"]); th > 0 {
		out["output_tokens_details"] = map[string]interface{}{"thinking_tokens": th}
	}
	return out
}

// handleAgyStreamEvent translates one native `agy --output-format stream-json`
// event (`init`, `step_update`, `result`, `error`) into WolfeDen's standard
// events.jsonl + meta.json telemetry. Caller holds state.mu and state.metaMu.
func handleAgyStreamEvent(ev map[string]interface{}, metaPath, eventsPath string, meta *Meta, state *streamState) {
	ts := isoNow()
	kind, _ := ev["event"].(string)
	convID, _ := ev["conversation_id"].(string)
	updateConvID := func(cand string) {
		cand = strings.TrimSpace(cand)
		if cand == "" {
			return
		}
		convID = cand
		if meta.SessionID == nil || *meta.SessionID != cand {
			cp := cand
			meta.SessionID = &cp
			meta.UpdatedAt = ts
			_ = writeMeta(metaPath, meta)
		}
	}
	updateConvID(convID)
	if convID == "" && meta.SessionID != nil {
		convID = *meta.SessionID
	}

	appendObj := func(obj map[string]interface{}) {
		if b, err := json.Marshal(obj); err == nil {
			_ = appendLine(eventsPath, string(b))
		}
	}

	switch kind {
	case "init":
		initObj, _ := ev["init"].(map[string]interface{})
		effModel := meta.ResolvedModel
		if initObj != nil {
			if m, ok := initObj["model"].(string); ok && strings.TrimSpace(m) != "" {
				effModel = strings.TrimSpace(m)
				meta.ResolvedModel = effModel
			}
			if cid, ok := initObj["conversation_id"].(string); ok {
				updateConvID(cid)
			}
		}
		meta.Transport = "agy_cli"
		meta.BillingSource = "plan"
		meta.BillingLabel = "Antigravity Plan"
		meta.UpdatedAt = ts
		_ = writeMeta(metaPath, meta)
		appendObj(map[string]interface{}{
			"type":       "system",
			"subtype":    "init",
			"timestamp":  ts,
			"session_id": convID,
			"model":      effModel,
			"cwd":        meta.Cwd,
		})

	case "step_update":
		su, _ := ev["step_update"].(map[string]interface{})
		if su == nil {
			return
		}
		if cid, ok := su["conversation_id"].(string); ok {
			updateConvID(cid)
		}
		stType, _ := su["step_type"].(string)
		stState, _ := su["state"].(string)
		if delta, ok := su["text_delta"].(string); ok && delta != "" {
			state.agyTextBuf.WriteString(delta)
			state.estTextToolChars += int64(len(delta))
		}
		if u, ok := su["usage"].(map[string]interface{}); ok {
			state.agyLastUsage = translateAgyUsage(u)
			if th := intFromJSON(u["thinking_tokens"]); th > state.thinkingTokens {
				state.thinkingTokens = th
			}
		}
		if stType == "tool" && (stState == "ACTIVE" || stState == "DONE" || stState == "ERROR") {
			info, _ := su["tool_info"].(map[string]interface{})
			stepKey := fmt.Sprintf("%s:%v", convID, su["step_index"])
			if su["step_index"] == nil {
				stepKey = fmt.Sprintf("%s:unindexed:%d", convID, len(state.agyToolSeen))
			}
			toolID, seen := state.agyToolSeen[stepKey]
			if !seen {
				toolID = fmt.Sprintf("agy_tool_%d", len(state.agyToolSeen)+1)
				state.agyToolSeen[stepKey] = toolID
				toolName, _ := su["tool_name"].(string)
				if toolName == "" && info != nil {
					toolName, _ = info["name"].(string)
				}
				if toolName == "" {
					toolName, _ = su["name"].(string)
				}
				if toolName == "" {
					toolName = "tool"
				}
				params, _ := su["args"].(map[string]interface{})
				if info != nil {
					if p, ok := info["parameters"].(map[string]interface{}); ok {
						params = p
					}
				}
				if params == nil {
					params = map[string]interface{}{}
				}
				state.lastTool = toolName
				state.turns++
				state.emitProgress()
				appendObj(map[string]interface{}{
					"type":       "assistant",
					"timestamp":  ts,
					"session_id": convID,
					"message": map[string]interface{}{
						"id":    toolID,
						"model": meta.ResolvedModel,
						"content": []map[string]interface{}{{
							"type":  "tool_use",
							"id":    toolID,
							"name":  toolName,
							"input": params,
						}},
						"usage": map[string]interface{}{usageTokens: 0, usageOutput: 0},
					},
				})
			}
			if (stState == "DONE" || stState == "ERROR") && !state.agyToolDone[stepKey] {
				state.agyToolDone[stepKey] = true
				outText := ""
				if stState == "ERROR" {
					if info != nil {
						if errObj, ok := info["error"].(map[string]interface{}); ok {
							if m, ok := errObj["message"].(string); ok && m != "" {
								outText = m
							}
						}
					}
					if outText == "" {
						outText = "Tool failed"
					}
				} else if info != nil && info["output"] != nil {
					if s, ok := info["output"].(string); ok {
						outText = s
					} else if b, err := json.Marshal(info["output"]); err == nil {
						outText = string(b)
					}
				}
				if outText == "" {
					outText = "(no output)"
				}
				appendObj(map[string]interface{}{
					"type":       "user",
					"timestamp":  ts,
					"session_id": convID,
					"message": map[string]interface{}{
						"role": "user",
						"content": []map[string]interface{}{{
							"type":        "tool_result",
							"tool_use_id": toolID,
							"content":     outText,
							"is_error":    stState == "ERROR",
						}},
					},
				})
			}
		} else if stType == "agent_response" && stState == "DONE" {
			msgTxt := strings.TrimSpace(state.agyTextBuf.String())
			state.agyTextBuf.Reset()
			if msgTxt != "" {
				state.lastAssistantText = msgTxt
				state.turns++
				msgID := fmt.Sprintf("agy_msg_%d", state.turns)
				state.seenMessageIDs[msgID] = true
				stepUsage := state.agyLastUsage
				if stepUsage == nil {
					stepUsage = map[string]interface{}{usageTokens: 0, usageOutput: 0}
				}
				appendObj(map[string]interface{}{
					"type":       "assistant",
					"timestamp":  ts,
					"session_id": convID,
					"message": map[string]interface{}{
						"id":      msgID,
						"model":   meta.ResolvedModel,
						"content": []map[string]interface{}{{"type": "text", "text": msgTxt}},
						"usage":   stepUsage,
					},
				})
				state.emitProgress()
				state.flushIncrementalMeta(metaPath, meta, false)
			}
		}

	case "result":
		resObj, _ := ev["result"].(map[string]interface{})
		if resObj == nil {
			resObj = map[string]interface{}{}
		}
		if cid, ok := resObj["conversation_id"].(string); ok {
			updateConvID(cid)
		}
		rStatus := strings.ToUpper(strings.TrimSpace(fmt.Sprintf("%v", resObj["status"])))
		if resObj["status"] == nil {
			rStatus = ""
		}
		rText, _ := resObj["response"].(string)
		rText = strings.TrimSpace(rText)
		rErr, _ := resObj["error"].(string)
		rErr = strings.TrimSpace(rErr)
		if rErr == "" {
			if topErr, ok := ev["error"].(string); ok {
				rErr = strings.TrimSpace(topErr)
			}
		}
		isErr := false
		if rStatus != "" {
			isErr = rStatus != "SUCCESS"
		} else if rErr != "" {
			isErr = true
		}

		var rUsage map[string]interface{}
		if rawU, ok := resObj["usage"].(map[string]interface{}); ok {
			rUsage = translateAgyUsage(rawU)
		} else if state.agyLastUsage != nil {
			rUsage = state.agyLastUsage
		} else {
			rUsage = translateAgyUsage(nil)
		}

		if bufTxt := strings.TrimSpace(state.agyTextBuf.String()); bufTxt != "" {
			state.agyTextBuf.Reset()
			state.lastAssistantText = bufTxt
			appendObj(map[string]interface{}{
				"type":       "assistant",
				"timestamp":  ts,
				"session_id": convID,
				"message": map[string]interface{}{
					"id":      fmt.Sprintf("agy_msg_final_%d", state.turns+1),
					"model":   meta.ResolvedModel,
					"content": []map[string]interface{}{{"type": "text", "text": bufTxt}},
					"usage":   map[string]interface{}{usageTokens: 0, usageOutput: 0},
				},
			})
		}

		if rText != "" {
			state.finalResultText = rText
		}
		if isErr {
			state.agyResultErr = true
			if rErr != "" {
				_ = appendStderrEvent(eventsPath, rErr)
				state.lastStderrLines = append(state.lastStderrLines, rErr)
				if len(state.lastStderrLines) > stderrLineLimit {
					state.lastStderrLines = state.lastStderrLines[len(state.lastStderrLines)-stderrLineLimit:]
				}
			}
		}

		numTurns := numVal(resObj["num_turns"])
		if numTurns <= 0 {
			if state.turns > 0 {
				numTurns = float64(state.turns)
			} else if !isErr {
				numTurns = 1
			}
		}
		if !isErr && state.turns == 0 && rText != "" {
			state.turns = int(numTurns)
		}
		durMs := numVal(resObj["duration_seconds"]) * 1000.0
		if durMs <= 0 && !state.startTime.IsZero() {
			durMs = float64(time.Since(state.startTime).Milliseconds())
		}
		subtype := "success"
		if isErr {
			subtype = "error"
		}
		resEv := map[string]interface{}{
			"type":             "result",
			"timestamp":        ts,
			"subtype":          subtype,
			"is_error":         isErr,
			"session_id":       convID,
			"duration_ms":      durMs,
			"num_turns":        numTurns,
			"total_cost_usd":   0.0,
			"usage":            rUsage,
			"usage_cumulative": true,
			"result":           rText,
		}
		if isErr && rErr != "" {
			resEv["result"] = rErr
		}
		appendObj(resEv)

		state.accumulatedUsage = mergeResultUsage(state.accumulatedUsage, resEv, state.hitMaxTurns)
		state.accumulatedUsage["output_tokens_estimated"] = false
		if state.thinkingTokens > 0 && state.accumulatedUsage["estimated_thinking_tokens"] == nil {
			state.accumulatedUsage["estimated_thinking_tokens"] = state.thinkingTokens
		}
		state.usage = state.accumulatedUsage
		meta.Usage = state.usage
		meta.UpdatedAt = ts
		_ = writeMeta(metaPath, meta)

	case "error":
		errMsg, _ := ev["error"].(string)
		if errMsg == "" {
			errMsg, _ = ev["message"].(string)
		}
		errMsg = strings.TrimSpace(errMsg)
		if errMsg == "" {
			errMsg = "agy error"
		}
		state.agyResultErr = true
		_ = appendStderrEvent(eventsPath, errMsg)
		state.lastStderrLines = append(state.lastStderrLines, errMsg)
		if len(state.lastStderrLines) > stderrLineLimit {
			state.lastStderrLines = state.lastStderrLines[len(state.lastStderrLines)-stderrLineLimit:]
		}
	}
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

			if agyEv, ok := ev["event"].(string); ok && agyEv != "" {
				handleAgyStreamEvent(ev, metaPath, eventsPath, meta, state)
				return
			}

			_ = appendLine(eventsPath, line)
			if sid, ok := ev["session_id"].(string); ok && sid != "" {
				if meta.SessionID == nil || *meta.SessionID != sid {
					meta.SessionID = &sid
					meta.UpdatedAt = isoNow()
					_ = writeMeta(metaPath, meta)
				}
			}
			if rawModel, authoritative := extractStreamEventModel(ev); rawModel != "" {
				normModel := NormalizeBasaltModelID(rawModel, meta.Model, meta.ResolvedModel, BasaltEndpointFromEnv())
				if normModel != "" && (authoritative || meta.ActualModel == "") && meta.ActualModel != normModel {
					meta.ActualModel = normModel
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

	safeLine := RedactSecretToken(line, state.redactToken)
	_ = appendStderrEvent(eventsPath, safeLine)
	state.recordStderrLine(safeLine)
	state.writeStderr(safeLine)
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
	cmd.Env = StripHumanOnlyEnv(os.Environ())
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
