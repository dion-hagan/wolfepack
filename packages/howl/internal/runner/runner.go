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
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

// DefaultAllowedTools mirrors packrun.ps1's pre-approved read/edit/test/git tools.
var DefaultAllowedTools = []string{
	"Read", "Edit", "Write", "Glob", "Grep",
	"Bash(python -m unittest *)",
	"Bash(python -m pytest *)",
	"Bash(pytest *)",
	"Bash(python scripts/check.py *)",
	"Bash(ruff *)",
	"Bash(deno task *)",
	"Bash(curl *)",
	"Bash(git status*)",
	"Bash(git diff*)",
	"PowerShell(python -m unittest *)",
	"PowerShell(python -m pytest *)",
	"PowerShell(pytest *)",
	"PowerShell(python scripts/check.py *)",
	"PowerShell(ruff *)",
	"PowerShell(deno task *)",
	"PowerShell(Invoke-RestMethod *)",
	"PowerShell(git status*)",
	"PowerShell(git diff*)",
}

var (
	validCustomModelRe = regexp.MustCompile(`^(OpenRouter/[A-Za-z0-9._-]+/[A-Za-z0-9._:-]+(\[1m\])?|ollama/[A-Za-z0-9._:-]+|vLLM/[A-Za-z0-9._:-]+)$`)
	validPerms         = map[string]bool{"acceptEdits": true, "plan": true, "default": true}
	validRoles         = map[string]bool{"": true, "alpha": true, "beta": true, "pup": true, "reviewer": true, "wolfe": true, "manager": true, "worker": true}
	validEfforts       = map[string]bool{"": true, "low": true, "medium": true, "high": true, "xhigh": true, "max": true}
)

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
	Role            string
	Effort          string
	ForceModel      bool
	MaxTurns        int
	AllowedTools    []string

	// Paths overrides (auto-resolved if empty).
	RepoRoot     string
	ClaudeHome   string
	RunsDir      string
	WolfedenCfg  string
	LocalQwenDir string
	CCRBinary    string
}

// Meta mirrors <RunId>.meta.json expected by WolfeDen server.py.
type Meta struct {
	RunID             string                 `json:"run_id"`
	Label             string                 `json:"label"`
	Model             string                 `json:"model"`
	ResolvedModel     string                 `json:"resolved_model"`
	Cwd               string                 `json:"cwd"`
	PermissionMode    string                 `json:"permission_mode"`
	Sender            string                 `json:"sender"`
	ParentSessionID   *string                `json:"parent_session_id"`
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

// IsValidModel checks whether model is a built-in alias or valid OpenRouter/ollama/vLLM route.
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
	return model
}

// RouteDecision holds the post-guardrail model, permission mode, and prompt contracts.
type RouteDecision struct {
	Model          string
	ResolvedModel  string
	PermissionMode string
	LowSpendActive bool
	Maintenance    bool
	Warnings       []string
	PromptPrefix   string
}

// ApplyGuardrails enforces Low-Spend and Maintenance Mode rules cleanly without executing anything.
func ApplyGuardrails(model, perm, role, label string, explicitModel, forceModel, lowSpend, maintenance bool) (RouteDecision, error) {
	dec := RouteDecision{
		Model:          model,
		PermissionMode: perm,
		LowSpendActive: lowSpend,
		Maintenance:    maintenance,
	}

	roleLow := strings.ToLower(strings.TrimSpace(role))
	labelLow := strings.ToLower(strings.TrimSpace(label))

	if maintenance && !forceModel {
		isIncident := strings.Contains(roleLow, "incident") || strings.Contains(labelLow, "incident")
		if !isIncident {
			return dec, errors.New("maintenance mode is active in ~/.claude/wolfeden.json: non-incident task runs are paused (pass --force-model or label as incident-watch to override)")
		}
		dec.PromptPrefix = "[MAINTENANCE MODE — INCIDENT-WATCH ONLY: Pause all normal feature/task work and only run incident-watch.]"
	}

	if lowSpend && !forceModel {
		origModel := dec.Model
		origPerm := dec.PermissionMode

		switch {
		case roleLow == "reviewer":
			dec.Model = "glm-pro"
			dec.PermissionMode = "plan"
		case roleLow == "beta" || roleLow == "manager":
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[low-spend] Betas should remain idle in Alpha-gated Low-Spend Mode (only <=10-line handoffs for WIP). Routing %s -> glm-pro (plan).", origModel))
			if dec.Model != "local-vllm" && dec.Model != "local-qwen" {
				dec.Model = "glm-pro"
			}
			dec.PermissionMode = "plan"
		case dec.PermissionMode == "plan":
			if dec.Model != "local-vllm" && dec.Model != "local-qwen" && dec.Model != "glm-pro" {
				dec.Model = "local-vllm"
			}
		default:
			if dec.Model == "local-vllm" || dec.Model == "local-qwen" {
				dec.Warnings = append(dec.Warnings,
					fmt.Sprintf("[low-spend] Qwen4 (%s) is read-only/tests only in Low-Spend Mode; routing build -> deepseek (pass --force-model to bypass).", dec.Model))
				dec.Model = "deepseek"
			} else if dec.Model != "deepseek" && dec.Model != "glm" {
				dec.Model = "deepseek"
			}
		}

		if explicitModel && (origModel != dec.Model || origPerm != dec.PermissionMode) {
			dec.Warnings = append(dec.Warnings,
				fmt.Sprintf("[low-spend] Routed %s (%s) -> %s (%s) (pass --force-model to bypass).", origModel, origPerm, dec.Model, dec.PermissionMode))
		}
		dec.Warnings = append(dec.Warnings,
			fmt.Sprintf("[low-spend] Alpha-gated Low-Spend Mode active (Builders->deepseek/glm max 2 retries, Reviewers->glm-pro plan git-status gate, Qwen4->read-only/tests; running %s/%s).", dec.Model, dec.PermissionMode))

		var contracts []string
		if roleLow == "reviewer" {
			contracts = append(contracts, "[LOW-SPEND REVIEWER CONTRACT: Read-only first pass. Run 'git status' to flag any stray scratch files or out-of-scope edits, then end with ONLY: Must-fix / Scope-check / Verified.]")
		} else if roleLow != "beta" && roleLow != "manager" && dec.PermissionMode != "plan" {
			contracts = append(contracts, "[LOW-SPEND BUILDER GUARDRAIL: Never run git fetch/commit/merge/push. Cap retries at 2 failed attempts on the same error, then stop and report the blocker cleanly for escalation (deepseek -> glm -> Alpha).]")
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

	if opts.Model == "" {
		opts.Model = "deepseek"
	}
	if !IsValidModel(opts.Model) {
		return res, fmt.Errorf("invalid --model %q: expected deepseek|glm|glm-pro|local-vllm|local-qwen|antigravity-*|codex-* or OpenRouter/<org>/<model>", opts.Model)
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
	if opts.MaxTurns <= 0 {
		opts.MaxTurns = 30
	}
	if len(opts.AllowedTools) == 0 {
		opts.AllowedTools = DefaultAllowedTools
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
	if opts.LocalQwenDir != "" {
		paths.LocalQwenDir = opts.LocalQwenDir
	}
	if opts.CCRBinary != "" {
		paths.CCRCmd = opts.CCRBinary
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
				if opts.Role == "" && prev.Role != nil {
					opts.Role = *prev.Role
				}
				if opts.Effort == "" && prev.Effort != nil {
					opts.Effort = *prev.Effort
				}
			}
		}
	}

	lowSpend, maintenance := config.ReadLowSpendFlags(paths.WolfedenCfg)
	dec, err := ApplyGuardrails(opts.Model, opts.PermissionMode, opts.Role, opts.Label, opts.ModelExplicit, opts.ForceModel, lowSpend, maintenance)
	if err != nil {
		return res, err
	}
	opts.Model = dec.Model
	opts.PermissionMode = dec.PermissionMode
	if dec.PromptPrefix != "" && !strings.Contains(promptText, "LOW-SPEND") && !strings.Contains(promptText, "INCIDENT-WATCH ONLY") {
		promptText = dec.PromptPrefix + "\n\n" + promptText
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
	if dec.LowSpendActive {
		two := 2
		meta.BuilderMaxRetries = &two
	}

	if err := writeMeta(metaPath, &meta); err != nil {
		return res, err
	}

	for _, w := range dec.Warnings {
		fmt.Fprintln(os.Stderr, t.Gold.Render(w))
		_ = appendStderrEvent(eventsPath, w)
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

	claudeArgs := []string{
		"-p",
		"--permission-mode", opts.PermissionMode,
		"--max-turns", fmt.Sprintf("%d", opts.MaxTurns),
		"--output-format", "stream-json",
		"--verbose",
	}
	if opts.ResumeSessionID != "" {
		claudeArgs = append(claudeArgs, "--resume", opts.ResumeSessionID)
	}
	if opts.Effort != "" {
		claudeArgs = append(claudeArgs, "--effort", opts.Effort)
	}
	if opts.PermissionMode != "plan" && len(opts.AllowedTools) > 0 {
		claudeArgs = append(claudeArgs, "--allowedTools", strings.Join(opts.AllowedTools, ","))
	}

	tag := dec.ResolvedModel
	if opts.Model == "local-qwen" {
		tag = dec.ResolvedModel + " (local-qwen)"
	}
	fmt.Fprintf(os.Stderr, "%s\n", t.Cyan.Render(fmt.Sprintf("[howl] model=%s mode=%s cwd=%s", tag, opts.PermissionMode, opts.Cwd)))

	startTime := time.Now()
	state := &streamState{}
	exitCode := invokeWorkerCLI(paths, opts, dec.ResolvedModel, promptText, claudeArgs, metaPath, eventsPath, &meta, state)

	if state.hitMaxTurns && strings.TrimSpace(state.finalResultText) == "" {
		msg := fmt.Sprintf("Worker reached MaxTurns (%d) without a final report — requesting a read-only wrap-up summary.", opts.MaxTurns)
		_ = appendStderrEvent(eventsPath, msg)
		fmt.Fprintf(os.Stderr, "%s\n", t.Gold.Render("[howl] "+msg))
		if meta.SessionID != nil && *meta.SessionID != "" {
			wrapArgs := []string{
				"-p", "--resume", *meta.SessionID,
				"--permission-mode", "plan",
				"--max-turns", "2",
				"--output-format", "stream-json",
				"--verbose",
			}
			if opts.Effort != "" {
				wrapArgs = append(wrapArgs, "--effort", opts.Effort)
			}
			wrapPrompt := fmt.Sprintf("You reached your turn limit (%d turns). Without calling any more tools, write a concise final report: (1) what you completed, (2) files modified, (3) test/check results so far, and (4) anything still unfinished.", opts.MaxTurns)
			_ = invokeWorkerCLI(paths, opts, dec.ResolvedModel, wrapPrompt, wrapArgs, metaPath, eventsPath, &meta, state)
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
	if exitCode == 0 {
		meta.Status = "done"
	} else {
		meta.Status = "failed"
	}
	meta.FinishedAt = &endStamp
	meta.UpdatedAt = endStamp
	meta.ExitCode = &exitCode
	durSec := float64(int(elapsed.Seconds()*10+0.5)) / 10.0
	meta.DurationS = &durSec
	meta.Usage = state.usage
	_ = writeMeta(metaPath, &meta)

	fmt.Fprintf(os.Stderr, "%s\n", t.Muted.Render(fmt.Sprintf("[howl] finished in %.1fs (exit=%d)", durSec, exitCode)))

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
}

func invokeWorkerCLI(paths config.Paths, opts Options, resolvedModel, promptBody string, cliArgs []string, metaPath, eventsPath string, meta *Meta, state *streamState) int {
	var cmd *exec.Cmd
	isOllama := opts.Model == "local-qwen" || strings.HasPrefix(opts.Model, "ollama/")

	if isOllama {
		_ = os.MkdirAll(paths.LocalQwenDir, 0o755)
		claudeBin := config.LookPathSimple("claude")
		if claudeBin == "" {
			errMsg := "claude CLI not found on PATH; install @anthropic-ai/claude-code first"
			_ = appendStderrEvent(eventsPath, errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		ollamaTag := strings.TrimPrefix(resolvedModel, "ollama/")
		if ollamaTag == "" {
			ollamaTag = "qwen4:35b-a3b"
		}
		fullArgs := append([]string{"--model", ollamaTag}, cliArgs...)
		cmd = exec.Command(claudeBin, fullArgs...)
		env := filterEnv(os.Environ(), "ANTHROPIC_API_KEY")
		env = append(env,
			"ANTHROPIC_BASE_URL=http://127.0.0.1:11434",
			"ANTHROPIC_AUTH_TOKEN=ollama",
			"ANTHROPIC_API_KEY=",
			"CLAUDE_CONFIG_DIR="+paths.LocalQwenDir,
			"CLAUDE_CODE_MAX_CONTEXT_TOKENS=60000",
		)
		cmd.Env = env
	} else {
		if paths.CCRCmd == "" {
			errMsg := "CCR wrapper not found. Install Claude Code Router (`npm install -g @musistudio/claude-code-router`) and configure your OpenRouter profile first."
			_ = appendStderrEvent(eventsPath, errMsg)
			fmt.Fprintln(os.Stderr, errMsg)
			return 2
		}
		fullArgs := append([]string{"--model", resolvedModel}, cliArgs...)
		if runtime.GOOS == "windows" && strings.HasSuffix(strings.ToLower(paths.CCRCmd), ".cmd") {
			cmd = exec.Command("cmd.exe", append([]string{"/c", paths.CCRCmd}, fullArgs...)...)
		} else {
			cmd = exec.Command(paths.CCRCmd, fullArgs...)
		}
	}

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

			_ = appendLine(eventsPath, line)
			if sid, ok := ev["session_id"].(string); ok && sid != "" {
				if meta.SessionID == nil || *meta.SessionID != sid {
					meta.SessionID = &sid
					meta.UpdatedAt = isoNow()
					_ = writeMeta(metaPath, meta)
				}
			}
			if evType, _ := ev["type"].(string); evType == "assistant" {
				if msg, ok := ev["message"].(map[string]interface{}); ok {
					if content, ok := msg["content"].([]interface{}); ok {
						var sb strings.Builder
						for _, raw := range content {
							if blk, ok := raw.(map[string]interface{}); ok {
								if blk["type"] == "text" {
									if txt, ok := blk["text"].(string); ok {
										sb.WriteString(txt)
									}
								}
							}
						}
						if sb.Len() > 0 {
							state.lastAssistantText = sb.String()
						}
					}
				}
			}
			if evType, _ := ev["type"].(string); evType == "result" {
				subtype, _ := ev["subtype"].(string)
				if subtype == "error_max_turns" {
					state.hitMaxTurns = true
				}
				if resStr, ok := ev["result"].(string); ok && resStr != "" {
					state.finalResultText = resStr
				}
				state.usage = map[string]interface{}{
					"usage":          ev["usage"],
					"total_cost_usd": ev["total_cost_usd"],
					"num_turns":      ev["num_turns"],
					"duration_ms":    ev["duration_ms"],
					"is_error":       ev["is_error"],
					"subtype":        subtype,
				}
				meta.Usage = state.usage
				meta.UpdatedAt = isoNow()
				_ = writeMeta(metaPath, meta)
			}
			return
		}
	}

	_ = appendStderrEvent(eventsPath, line)
	fmt.Fprintln(os.Stderr, line)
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
	var out bytes.Buffer
	cmd.Stdout = &out
	if err := cmd.Run(); err != nil {
		return ""
	}
	return strings.TrimSpace(out.String())
}

func filterEnv(env []string, dropKey string) []string {
	prefix := dropKey + "="
	out := make([]string, 0, len(env))
	for _, kv := range env {
		if !strings.HasPrefix(strings.ToUpper(kv), strings.ToUpper(prefix)) {
			out = append(out, kv)
		}
	}
	return out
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
