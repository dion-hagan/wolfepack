package cli

import (
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/runner"
)

func newRunCmd() *cobra.Command {
	opts := runner.Options{
		Model:          "deepseek",
		PermissionMode: "acceptEdits",
		Sender:         "orchestrator",
		MaxTurns:       30,
	}
	var allowedTools []string
	var readStdin bool

	cmd := &cobra.Command{
		Use:   "run",
		Short: "Dispatch a bounded Pup task (DeepSeek, GLM-5.4, Qwen4, Codex, Gemini)",
		Long:  "Cross-platform replacement for packrun.ps1. Streams live events into packages/packrun/runs/ for WolfeDen and prints clean assistant output to stdout.",
		RunE: func(cmd *cobra.Command, args []string) error {
			opts.RepoRoot = flagRepo
			opts.ModelExplicit = cmd.Flags().Changed("model")
			if len(allowedTools) > 0 {
				opts.AllowedTools = allowedTools
			}
			if readStdin && opts.Task == "" && opts.TaskFile == "" {
				b, err := io.ReadAll(os.Stdin)
				if err != nil {
					return err
				}
				opts.Task = strings.TrimSpace(string(b))
			}

			res, err := runner.Run(opts)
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

	cmd.Flags().StringVarP(&opts.Model, "model", "m", "deepseek", "Pup model (deepseek, glm, glm-pro, local-vllm, local-qwen, antigravity-pro/flash/flash-lite, codex-gpt/mini, or OpenRouter/...)")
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
	cmd.Flags().StringVar(&opts.Role, "role", "", "Pack role: alpha, beta, pup, reviewer, wolfe, manager, worker")
	cmd.Flags().StringVar(&opts.Effort, "effort", "", "Reasoning effort: low, medium, high, xhigh, max")
	cmd.Flags().BoolVar(&opts.ForceModel, "force-model", false, "Bypass Low-Spend / Maintenance routing guardrails")
	cmd.Flags().IntVar(&opts.MaxTurns, "max-turns", 30, "Maximum tool-use turns before wrap-up summary")
	cmd.Flags().StringSliceVar(&allowedTools, "allowed-tools", nil, "Override default allowed tools list")
	cmd.Flags().Bool("help-models", false, "List built-in Pup model aliases")
	cmd.PreRunE = func(cmd *cobra.Command, args []string) error {
		if hm, _ := cmd.Flags().GetBool("help-models"); hm {
			fmt.Println("Built-in model aliases -> resolved route:")
			fmt.Println("  deepseek               OpenRouter/deepseek/deepseek-v4.1-flash[1m]")
			fmt.Println("  glm                    OpenRouter/z-ai/glm-5.3-flash[1m]")
			fmt.Println("  glm-pro                OpenRouter/z-ai/glm-5.4")
			fmt.Println("  antigravity-pro        OpenRouter/google/gemini-4-neon")
			fmt.Println("  antigravity-flash      OpenRouter/google/gemini-4-argon")
			fmt.Println("  antigravity-flash-lite OpenRouter/google/gemini-4-hydrogen")
			fmt.Println("  codex-gpt              OpenRouter/openai/gpt-6.2-sol")
			fmt.Println("  codex-mini             OpenRouter/openai/gpt-6-luna")
			fmt.Println("  local-vllm             vLLM/qwen4-35b-a3b")
			fmt.Println("  local-qwen             ollama/qwen4:35b-a3b")
			return &ExitError{Code: 0}
		}
		return nil
	}

	return cmd
}
