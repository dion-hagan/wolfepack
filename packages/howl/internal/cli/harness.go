package cli

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"time"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

func wolfedenBaseURL() string {
	if raw := strings.TrimSpace(os.Getenv("WOLFEDEN_URL")); raw != "" {
		return strings.TrimRight(raw, "/")
	}
	return fmt.Sprintf("http://127.0.0.1:%d", config.DefaultPort)
}

func findPythonBin() string {
	for _, cand := range []string{"python3", "python"} {
		if p, err := exec.LookPath(cand); err == nil {
			return p
		}
	}
	return "python"
}

func runRepoPythonScript(scriptRel string, args []string) error {
	paths, err := config.ResolvePaths(flagRepo, "")
	if err != nil {
		return err
	}
	if paths.RepoRoot == "" {
		return errors.New("could not locate wolfepack repo (pass --repo <path>)")
	}
	scriptPath := filepath.Join(paths.RepoRoot, filepath.FromSlash(scriptRel))
	if _, err := os.Stat(scriptPath); err != nil {
		return fmt.Errorf("script not found: %s", scriptPath)
	}
	cmdArgs := append([]string{scriptPath}, args...)
	cmd := exec.Command(findPythonBin(), cmdArgs...)
	procutil.HideWindow(cmd) // python child must not flash a console window
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	cmd.Stdin = os.Stdin
	if err := cmd.Run(); err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			return &ExitError{Code: ee.ExitCode()}
		}
		return err
	}
	return nil
}

func callWolfedenJSON(method, endpoint string, body interface{}) (map[string]interface{}, int, error) {
	client := &http.Client{Timeout: 20 * time.Second}
	var reader io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return nil, 0, err
		}
		reader = bytes.NewReader(b)
	}
	req, err := http.NewRequest(method, wolfedenBaseURL()+endpoint, reader)
	if err != nil {
		return nil, 0, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if tok := strings.TrimSpace(os.Getenv("WOLFEDEN_THREAD_TOKEN")); tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	} else if htok := strings.TrimSpace(os.Getenv("WOLFEDEN_HUMAN_TOKEN")); htok != "" {
		req.Header.Set("X-WolfeDen-Human-Token", htok)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, fmt.Errorf("could not reach WolfeDen at %s (run `howl den open`): %w", wolfedenBaseURL(), err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var parsed map[string]interface{}
	_ = json.Unmarshal(raw, &parsed)
	if parsed == nil {
		parsed = map[string]interface{}{"raw": string(raw)}
	}
	return parsed, resp.StatusCode, nil
}

func newRecallCmd() *cobra.Command {
	var provider, project, role string
	var limit int
	var reindex, force, jsonOut, status bool

	cmd := &cobra.Command{
		Use:   "recall [query...]",
		Short: "Search past conversations across Claude, Antigravity, Codex, and Pups (SQLite FTS5)",
		RunE: func(cmd *cobra.Command, args []string) error {
			pyArgs := []string{}
			if provider != "" {
				pyArgs = append(pyArgs, "--provider", provider)
			}
			if project != "" {
				pyArgs = append(pyArgs, "--project", project)
			}
			if role != "" {
				pyArgs = append(pyArgs, "--role", role)
			}
			if limit > 0 {
				pyArgs = append(pyArgs, "--limit", fmt.Sprintf("%d", limit))
			}
			if reindex {
				pyArgs = append(pyArgs, "--reindex")
			}
			if force {
				pyArgs = append(pyArgs, "--force")
			}
			if status {
				pyArgs = append(pyArgs, "--status")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			pyArgs = append(pyArgs, args...)
			return runRepoPythonScript("scripts/recall.py", pyArgs)
		},
	}
	cmd.Flags().StringVar(&provider, "provider", "", "Filter by provider (claude, antigravity, codex, openrouter)")
	cmd.Flags().StringVar(&project, "project", "", "Filter by project name substring")
	cmd.Flags().StringVar(&role, "role", "", "Filter by role (user, assistant, tool)")
	cmd.Flags().IntVar(&limit, "limit", 15, "Maximum matches to return")
	cmd.Flags().BoolVar(&reindex, "reindex", false, "Refresh the FTS5 index before searching")
	cmd.Flags().BoolVar(&force, "force", false, "Force full reindex (with --reindex)")
	cmd.Flags().BoolVar(&status, "status", false, "Show recall index stats")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newMemoryCmd() *cobra.Command {
	var checkOnly, syncNow, dryRun, jsonOut bool

	cmd := &cobra.Command{
		Use:   "memory [status|sync|check]",
		Short: "Inspect token budgets and sync bounded USER.md + MEMORY.md across all providers",
		RunE: func(cmd *cobra.Command, args []string) error {
			sub := "status"
			if len(args) > 0 {
				sub = strings.ToLower(strings.TrimSpace(args[0]))
			}
			pyArgs := []string{}
			switch {
			case syncNow || sub == "sync":
				if dryRun {
					pyArgs = append(pyArgs, "--dry-run")
				}
			case checkOnly || sub == "check":
				pyArgs = append(pyArgs, "--check")
			default:
				pyArgs = append(pyArgs, "--status")
			}
			if jsonOut {
				pyArgs = append(pyArgs, "--json")
			}
			return runRepoPythonScript("scripts/sync-memory.py", pyArgs)
		},
	}
	cmd.Flags().BoolVar(&syncNow, "sync", false, "Sync USER.md + MEMORY.md to Claude, Antigravity, and Codex")
	cmd.Flags().BoolVar(&checkOnly, "check", false, "Exit non-zero if over budget or out of sync")
	cmd.Flags().BoolVar(&dryRun, "dry-run", false, "Preview sync without writing files")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newScheduleCmd() *cobra.Command {
	var jsonOut bool

	cmd := &cobra.Command{
		Use:   "schedule [list|run <id>|pause <id>|enable <id>]",
		Short: "Manage WolfeDen's built-in cron schedules and zero-token watchers",
		RunE: func(cmd *cobra.Command, args []string) error {
			sub := "list"
			if len(args) > 0 {
				sub = strings.ToLower(strings.TrimSpace(args[0]))
			}
			var data map[string]interface{}
			var code int
			var err error

			switch sub {
			case "list":
				data, code, err = callWolfedenJSON("GET", "/api/schedules", nil)
			case "run":
				if len(args) < 2 {
					return errors.New("usage: howl schedule run <schedule-id>")
				}
				data, code, err = callWolfedenJSON("POST", "/api/schedules/"+url.PathEscape(args[1])+"/run", map[string]interface{}{})
			case "pause", "disable":
				if len(args) < 2 {
					return errors.New("usage: howl schedule pause <schedule-id>")
				}
				data, code, err = callWolfedenJSON("PATCH", "/api/schedules/"+url.PathEscape(args[1]), map[string]interface{}{"enabled": false})
			case "enable":
				if len(args) < 2 {
					return errors.New("usage: howl schedule enable <schedule-id>")
				}
				data, code, err = callWolfedenJSON("PATCH", "/api/schedules/"+url.PathEscape(args[1]), map[string]interface{}{"enabled": true})
			default:
				return fmt.Errorf("unknown schedule subcommand %q (expected list, run, pause, enable)", sub)
			}
			if err != nil {
				return err
			}
			if code >= 400 {
				return fmt.Errorf("HTTP %d: %v", code, data["error"])
			}
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(data)
			}
			if sub == "list" {
				items, _ := data["schedules"].([]interface{})
				if len(items) == 0 {
					fmt.Println("No schedules configured yet. Open WolfeDen -> Cron tab to add one.")
					return nil
				}
				for _, raw := range items {
					m, ok := raw.(map[string]interface{})
					if !ok {
						continue
					}
					state := "paused"
					if en, _ := m["enabled"].(bool); en {
						state = "enabled"
					}
					fmt.Printf("%-18s %-14s %-8s  %s  (next: %v)\n", m["id"], m["cron"], state, m["name"], m["next_run_at"])
				}
				return nil
			}
			enc := json.NewEncoder(os.Stdout)
			enc.SetIndent("", "  ")
			return enc.Encode(data)
		},
	}
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}

func newUndoCmd() *cobra.Command {
	var sessionID, checkpointID string
	var jsonOut bool

	cmd := &cobra.Command{
		Use:   "undo [list|diff|restore]",
		Short: "Inspect or roll back turn-level Git checkpoints for a WolfeDen thread",
		RunE: func(cmd *cobra.Command, args []string) error {
			if strings.TrimSpace(sessionID) == "" {
				sessionID = strings.TrimSpace(os.Getenv("WOLFEDEN_THREAD_ID"))
			}
			if sessionID == "" {
				return errors.New("pass --session <session-id> (or run inside a WolfeDen thread with WOLFEDEN_THREAD_ID)")
			}
			sub := "list"
			if len(args) > 0 {
				sub = strings.ToLower(strings.TrimSpace(args[0]))
			}
			cp := strings.TrimSpace(checkpointID)
			if cp == "" {
				cp = "latest"
			}
			encSid := url.PathEscape(sessionID)
			var data map[string]interface{}
			var code int
			var err error

			switch sub {
			case "list":
				data, code, err = callWolfedenJSON("GET", "/api/sessions/"+encSid+"/checkpoints", nil)
			case "diff":
				data, code, err = callWolfedenJSON("GET", "/api/sessions/"+encSid+"/checkpoints/"+url.PathEscape(cp)+"/diff", nil)
			case "restore":
				data, code, err = callWolfedenJSON("POST", "/api/sessions/"+encSid+"/checkpoints/"+url.PathEscape(cp)+"/restore", map[string]interface{}{})
			default:
				return fmt.Errorf("unknown undo subcommand %q (expected list, diff, restore)", sub)
			}
			if err != nil {
				return err
			}
			if code >= 400 {
				return fmt.Errorf("HTTP %d: %v", code, data["error"])
			}
			if jsonOut {
				enc := json.NewEncoder(os.Stdout)
				enc.SetIndent("", "  ")
				return enc.Encode(data)
			}
			if sub == "list" {
				cps, _ := data["checkpoints"].([]interface{})
				if len(cps) == 0 {
					fmt.Println("No checkpoints recorded for this session yet.")
					return nil
				}
				for _, raw := range cps {
					m, ok := raw.(map[string]interface{})
					if !ok {
						continue
					}
					fmt.Printf("%-14s turn=#%-3v %-22v %v\n", m["id"], m["turn_index"], m["created_at"], m["prompt_preview"])
				}
				return nil
			}
			if sub == "diff" {
				fmt.Println(data["stat"])
				if d, ok := data["diff"].(string); ok && d != "" {
					fmt.Println(d)
				}
				return nil
			}
			fmt.Println(data["message"])
			return nil
		},
	}
	cmd.Flags().StringVar(&sessionID, "session", "", "WolfeDen session ID (defaults to $WOLFEDEN_THREAD_ID)")
	cmd.Flags().StringVar(&checkpointID, "checkpoint", "latest", "Checkpoint ID (default: latest)")
	cmd.Flags().BoolVar(&jsonOut, "json", false, "Output JSON")
	return cmd
}
