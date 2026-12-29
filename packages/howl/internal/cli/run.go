package cli

import (
	"fmt"
	"io"
	"os"
	"sort"
	"strings"
	"time"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/runner"
)

// runPup is the runner entry point. It is a variable so tests can assert the
// flags that reach runner.Options without spawning a real Claude CLI.
var runPup = runner.Run

func newRunCmd() *cobra.Command {
	opts := runner.Options{
		Model:          "qwen4",
		PermissionMode: "acceptEdits",
		Sender:         "orchestrator",
		MaxTurns:       runner.DefaultMaxTurns,
	}
	var allowedTools []string
	var extraAllowedTools []string
	var readStdin bool
	var basaltWaitSeconds int

	cmd := &cobra.Command{
		Use:   "run",
		Short: "Dispatch a bounded Pup task (Qwen4, DeepSeek, GLM-5.4, Claude, Codex, Gemini)",
		Long:  "Cross-platform replacement for packrun.ps1. Streams live events into packages/packrun/runs/ for WolfeDen and prints clean assistant output to stdout.",
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.RepoRoot = flagRepo
			opts.ModelExplicit = cmd.Flags().Changed("model")
			opts.MaxTurnsExplicit = cmd.Flags().Changed("max-turns")
			if strings.TrimSpace(opts.ReviewTier) != "" && strings.TrimSpace(opts.Role) == "" {
				opts.Role = "reviewer"
			}
			if basaltWaitSeconds > 0 {
				opts.BasaltWaitTimeout = time.Duration(basaltWaitSeconds) * time.Second
			}
			// Keep auto/tiered reviewer turn budgets deferred to runner.Run so
			// smart routing resolves the final model before selecting max-turns.
			isAutoReview := strings.EqualFold(strings.TrimSpace(opts.Model), "auto") || strings.TrimSpace(opts.ReviewTier) != ""
			if !isAutoReview {
				effForTurns := opts.Effort
				if strings.EqualFold(strings.TrimSpace(opts.Role), "reviewer") {
					effForTurns, _ = runner.ResolveReviewerDefaults(opts.Model, opts.Role, opts.Effort, opts.ForceModel)
				}
				opts.MaxTurns = runner.ResolveRunMaxTurnsWithMode(opts.MaxTurns, opts.MaxTurnsExplicit, effForTurns, opts.Role, opts.Model, opts.PermissionMode)
			}
			if len(allowedTools) > 0 {
				opts.AllowedTools = allowedTools
			}
			opts.ExtraAllowedTools = extraAllowedTools
			if readStdin && opts.Task == "" && opts.TaskFile == "" {
				b, err := io.ReadAll(os.Stdin)
				if err != nil {
					return err
				}
				opts.Task = strings.TrimSpace(string(b))
			}

			res, err := runPup(opts)
			if err != nil {
				code := res.ExitCode
				if code == 0 {
					code = 1
				}
				if opts.Task == "" && opts.TaskFile == "" {
					code = 2
				}
				return &ExitError{Code: code, Err: err}
			}
			return nil
		},
	}

	cmd.Flags().StringVarP(&opts.Model, "model", "m", "qwen4", "Pup model (helium, gemini-helium, antigravity-helium, qwen4, deepseek, glm, glm-pro, claude-opus, claude-sonnet, claude-haiku, local-basalt, local-vllm, auto [reviewer], antigravity-pro/carbon/flash/flash-lite, codex-astra/gpt/mini, or OpenRouter/...)")
	cmd.Flags().StringVarP(&opts.Task, "task", "t", "", "Task brief text")
	cmd.Flags().StringVarP(&opts.TaskFile, "task-file", "f", "", "Path to markdown/text file containing the Pup brief")
	cmd.Flags().BoolVar(&readStdin, "stdin", false, "Read task brief from standard input")
	cmd.Flags().StringVar(&opts.Cwd, "cwd", "", "Working directory (git worktree or repo) for the Pup")
	cmd.Flags().StringVarP(&opts.PermissionMode, "permission-mode", "p", "acceptEdits", "Permission mode: acceptEdits, plan, or default")
	cmd.Flags().StringVarP(&opts.Label, "label", "l", "", "Human-readable title shown in WolfeDen sidebar")
	cmd.Flags().StringVar(&opts.RunID, "run-id", "", "Run log id (defaults to timestamp + random suffix)")
	cmd.Flags().StringVar(&opts.ResumeSessionID, "resume", "", "Resume an existing Pup Claude session ID")
	cmd.Flags().StringVar(&opts.Sender, "sender", "orchestrator", "Recorded sender on first turn (orchestrator or user)")
	cmd.Flags().StringVar(&opts.ParentSessionID, "parent", "", "Parent Alpha/Beta session ID for WolfeDen tree nesting")
	cmd.Flags().StringVar(&opts.ProjectID, "project-id", "", "WolfeDen project ID (defaults to $WOLFEDEN_PROJECT_ID)")
	cmd.Flags().StringVar(&opts.Role, "role", "", "Pack role: alpha, beta, pup, reviewer, wolfe, manager, worker")
	cmd.Flags().StringVar(&opts.Priority, "priority", "", "Task priority (p0/p1/p2); p0 is hard-blocked from $0 lan_compute spillover")
	cmd.Flags().StringVar(&opts.WorkloadClass, "workload-class", "", "Workload class (security/auth/billing/migration/...); hard-blocked classes never run on $0 lan_compute")
	cmd.Flags().StringVar(&opts.Effort, "effort", "", "Reasoning effort: low, medium, high, xhigh, max (glm-pro reviewers default to medium; builders default to max on local-basalt and high on qwen4/deepseek/glm)")
	cmd.Flags().StringVar(&opts.ReviewTier, "review-tier", "", "Reviewer tiering: auto (routine/P1/P2/P3 -> $0 local-basalt/helium, deep -> glm-pro strictly for P0/security/auth/billing/migrations), routine, or deep")
	cmd.Flags().IntVar(&basaltWaitSeconds, "basalt-wait", 0, "Seconds to queue waiting for a free $0 local-basalt slot before spilling or failing")
	cmd.Flags().BoolVar(&opts.ForceModel, "force-model", false, "Bypass Low-Spend / Maintenance / reviewer-effort routing guardrails")
	cmd.Flags().BoolVar(&opts.AllowDuplicate, "allow-duplicate", false, "Bypass the duplicate-Pup storm guard (human override)")
	cmd.Flags().BoolVar(&opts.Force, "force", false, "Bypass max_pups_per_beta, duplicate-Pup, and local runs/-scoped max_total_active_agents storm guards (human override)")
	cmd.Flags().IntVar(&opts.MaxTurns, "max-turns", runner.DefaultMaxTurns, "Maximum tool-use turns before wrap-up summary (80 for local-basalt builders, 70 for OpenRouter Cloud Flash qwen4/deepseek/glm builders, 12 for glm-pro reviewers, 50 when --effort max elsewhere; hard ceiling 120)")
	cmd.Flags().StringSliceVar(&allowedTools, "allowed-tools", nil, "Override default allowed tools list")
	cmd.Flags().StringSliceVar(&extraAllowedTools, "extra-allowed-tools", nil, "Additional allowed tools appended to defaults (unlike --allowed-tools which replaces defaults)")
	cmd.Flags().Bool("help-models", false, "List built-in Pup model aliases")
	cmd.PreRunE = func(cmd *cobra.Command, args []string) error {
		if hm, _ := cmd.Flags().GetBool("help-models"); hm {
			out := cmd.OutOrStdout()
			fmt.Fprintln(out, "Built-in model aliases -> resolved route:")
			keys := make([]string, 0, len(config.BuiltinRouteKeys))
			for key := range config.BuiltinRouteKeys {
				keys = append(keys, key)
			}
			sort.Strings(keys)
			for _, key := range keys {
				fmt.Fprintf(out, "  %-22s %s\n", key, config.BuiltinRouteKeys[key])
			}
			fmt.Fprintf(out, "\nDefault local-basalt spillover chain: %s\n", strings.Join(config.DefaultSpilloverChain, " -> "))
			fmt.Fprintf(out, "Default OpenRouter cloud fallback chain: %s\n", strings.Join(config.DefaultCloudFallbackChain, " -> "))
			return &ExitError{Code: 0}
		}
		return nil
	}

	return cmd
}
