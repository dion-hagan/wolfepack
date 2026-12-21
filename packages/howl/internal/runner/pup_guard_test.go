package runner

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func writePupTestMeta(t *testing.T, runsDir, runID string, meta map[string]interface{}) {
	t.Helper()
	if err := os.MkdirAll(runsDir, 0o755); err != nil {
		t.Fatalf("mkdir runsDir: %v", err)
	}
	meta["run_id"] = runID
	b, err := json.MarshalIndent(meta, "", "  ")
	if err != nil {
		t.Fatalf("marshal meta: %v", err)
	}
	if err := os.WriteFile(filepath.Join(runsDir, runID+".meta.json"), append(b, '\n'), 0o644); err != nil {
		t.Fatalf("write meta: %v", err)
	}
}

func TestPupGuardAllowsTwoAndBlocksThirdUnderSameParent(t *testing.T) {
	runsDir := t.TempDir()
	parent := "harness:beta-go-1"

	lease1, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-1",
		ParentID:       parent,
		Role:           "pup",
		Label:          "Build component 1",
		Prompt:         "Implement component 1",
		MaxPupsPerBeta: 2,
	})
	if err != nil {
		t.Fatalf("1st Pup should be allowed, got: %v", err)
	}
	defer lease1.Release()

	lease2, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-2",
		ParentID:       parent,
		Role:           "pup",
		Label:          "Build component 2",
		Prompt:         "Implement component 2",
		MaxPupsPerBeta: 2,
	})
	if err != nil {
		t.Fatalf("2nd Pup should be allowed, got: %v", err)
	}
	defer lease2.Release()

	// 3rd concurrent Builder Pup under the same parent must be blocked.
	lease3, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-3",
		ParentID:       parent,
		Role:           "pup",
		Label:          "Build component 3",
		Prompt:         "Implement component 3",
		MaxPupsPerBeta: 2,
	})
	if lease3 != nil {
		lease3.Release()
		t.Fatalf("expected nil lease on 3rd Pup")
	}
	var guardErr *PupGuardError
	if !errors.As(err, &guardErr) {
		t.Fatalf("expected *PupGuardError, got %T: %v", err, err)
	}
	if guardErr.Code != PupGuardCodeMaxPupsPerBeta {
		t.Fatalf("Code = %q, want %q", guardErr.Code, PupGuardCodeMaxPupsPerBeta)
	}
	if guardErr.ActiveCount != 2 || guardErr.Limit != 2 {
		t.Fatalf("ActiveCount=%d Limit=%d, want 2/2", guardErr.ActiveCount, guardErr.Limit)
	}
	if !strings.Contains(guardErr.Error(), "run-1") || !strings.Contains(guardErr.Error(), "run-2") {
		t.Fatalf("expected running Pup IDs in error message, got: %s", guardErr.Error())
	}

	// Distinct reviewer role is excluded from the Builder cap.
	revLease, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "rev-1",
		ParentID:       parent,
		Role:           "reviewer",
		Label:          "Review PR",
		Prompt:         "Read-only review of diff",
		MaxPupsPerBeta: 2,
	})
	if err != nil {
		t.Fatalf("distinct reviewer should not be blocked by builder cap, got: %v", err)
	}
	defer revLease.Release()

	// --force overrides the Builder cap.
	forceLease, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-forced",
		ParentID:       parent,
		Role:           "pup",
		Label:          "Emergency fix",
		Prompt:         "Force override",
		MaxPupsPerBeta: 2,
		Force:          true,
	})
	if err != nil {
		t.Fatalf("--force should bypass max_pups_per_beta, got: %v", err)
	}
	defer forceLease.Release()
}

func TestPupGuardBlocksDuplicateActivePupAndAllowsAfterDone(t *testing.T) {
	runsDir := t.TempDir()
	pid := os.Getpid()

	// Seed an active sibling meta written in server.py format (parent_id + label).
	writePupTestMeta(t, runsDir, "run-existing-42", map[string]interface{}{
		"parent_id": "harness:beta-dup-go",
		"role":      "pup",
		"label":     "Fix login race",
		"task_hash": ComputePupTaskHash("Fix the login race condition"),
		"status":    "running",
		"pid":       pid,
	})

	// Same parent (without "harness:" prefix) + same task -> blocked!
	_, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-new-1",
		ParentID:       "beta-dup-go",
		Role:           "pup",
		Label:          "Different label",
		Prompt:         "Fix  the   login race condition",
		MaxPupsPerBeta: 2,
	})
	var guardErr *PupGuardError
	if !errors.As(err, &guardErr) {
		t.Fatalf("expected *PupGuardError on duplicate task hash, got %T: %v", err, err)
	}
	if guardErr.Code != PupGuardCodeDuplicateSpawn {
		t.Fatalf("Code = %q, want %q", guardErr.Code, PupGuardCodeDuplicateSpawn)
	}
	if guardErr.ExistingRunID != "run-existing-42" {
		t.Fatalf("ExistingRunID = %q, want %q", guardErr.ExistingRunID, "run-existing-42")
	}
	if !strings.Contains(guardErr.Error(), "run-existing-42") {
		t.Fatalf("error message should name existing run id: %s", guardErr.Error())
	}

	// Same explicit label (different prompt) -> also blocked!
	_, err = AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-new-2",
		ParentID:       "harness:beta-dup-go",
		Role:           "pup",
		Label:          "  fix  login  race ",
		Prompt:         "Slightly tweaked prompt body",
		MaxPupsPerBeta: 2,
	})
	if !errors.As(err, &guardErr) || guardErr.Code != PupGuardCodeDuplicateSpawn {
		t.Fatalf("expected duplicate_pup_spawn_blocked on same label, got %v", err)
	}

	// --allow-duplicate bypasses duplicate check while max_pups_per_beta still has room (1 < 2).
	dupOverrideLease, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-override",
		ParentID:       "harness:beta-dup-go",
		Role:           "pup",
		Label:          "Fix login race",
		Prompt:         "Fix the login race condition",
		MaxPupsPerBeta: 2,
		AllowDuplicate: true,
	})
	if err != nil {
		t.Fatalf("--allow-duplicate should allow when cap permits, got: %v", err)
	}
	dupOverrideLease.Release()

	// Once the prior Pup finishes (status="done"), re-launch succeeds without flags.
	writePupTestMeta(t, runsDir, "run-existing-42", map[string]interface{}{
		"parent_id":   "harness:beta-dup-go",
		"role":        "pup",
		"label":       "Fix login race",
		"task_hash":   ComputePupTaskHash("Fix the login race condition"),
		"status":      "done",
		"finished_at": "2026-12-21T08:10:00Z",
		"pid":         pid,
	})
	retryLease, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:        runsDir,
		RunID:          "run-retry",
		ParentID:       "harness:beta-dup-go",
		Role:           "pup",
		Label:          "Fix login race",
		Prompt:         "Fix the login race condition",
		MaxPupsPerBeta: 2,
	})
	if err != nil {
		t.Fatalf("re-launch after prior Pup finished should succeed, got: %v", err)
	}
	retryLease.Release()
}

func TestPupGuardIgnoresDeadPIDAndEnforcesTotalCap(t *testing.T) {
	runsDir := t.TempDir()
	origAlive := isPIDAlive
	t.Cleanup(func() { isPIDAlive = origAlive })

	alivePIDs := map[int]bool{1001: true, 1002: true, 1003: true}
	isPIDAlive = func(pid int) bool { return alivePIDs[pid] }

	// Dead PID meta should not block.
	writePupTestMeta(t, runsDir, "stale-dead", map[string]interface{}{
		"parent_session_id": "harness:beta-dead",
		"role":              "pup",
		"label":             "Stale task",
		"status":            "running",
		"pid":               9999,
	})
	l1, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:              runsDir,
		RunID:                "fresh-1",
		ParentID:             "harness:beta-dead",
		Role:                 "pup",
		Label:                "Stale task",
		Prompt:               "Fresh work",
		MaxPupsPerBeta:       1,
		MaxTotalActiveAgents: 3,
	})
	if err != nil {
		t.Fatalf("dead-PID meta should not block, got: %v", err)
	}
	l1.Release()

	// Saturate max_total_active_agents=3 across different parents.
	for i, pid := range []int{1001, 1002, 1003} {
		writePupTestMeta(t, runsDir, "live-"+string(rune('a'+i)), map[string]interface{}{
			"parent_session_id": "harness:beta-other-" + string(rune('a'+i)),
			"role":              "pup",
			"label":             "Work " + string(rune('a'+i)),
			"status":            "running",
			"pid":               pid,
		})
	}
	_, err = AcquirePupGuard(PupGuardRequest{
		RunsDir:              runsDir,
		RunID:                "over-total",
		ParentID:             "harness:beta-new",
		Role:                 "pup",
		Label:                "Over total cap",
		Prompt:               "Should hit fleet cap",
		MaxPupsPerBeta:       2,
		MaxTotalActiveAgents: 3,
		DedupeWindow:         60 * time.Second,
	})
	var guardErr *PupGuardError
	if !errors.As(err, &guardErr) || guardErr.Code != PupGuardCodeMaxTotalAgents {
		t.Fatalf("expected %s, got %v", PupGuardCodeMaxTotalAgents, err)
	}
}

func TestPupGuardOrphanedPidlessMetaExpires(t *testing.T) {
	runsDir := t.TempDir()
	parent := "harness:beta-pidless-go"

	// Fresh pidless (pid: null / 0) meta -> counts as active and blocks cap=1.
	freshStamp := time.Now().UTC().Add(-2 * time.Minute).Format(time.RFC3339)
	writePupTestMeta(t, runsDir, "pidless-fresh", map[string]interface{}{
		"parent_id":  parent,
		"role":       "pup",
		"label":      "Warm Pup",
		"status":     "running",
		"pid":        nil,
		"started_at": freshStamp,
		"updated_at": freshStamp,
	})
	_, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:             runsDir,
		RunID:               "new-1",
		ParentID:            parent,
		Role:                "pup",
		Label:               "Distinct Pup",
		Prompt:              "Distinct work",
		MaxPupsPerBeta:      1,
		PidlessStaleTimeout: 30 * time.Minute,
	})
	var guardErr *PupGuardError
	if !errors.As(err, &guardErr) || guardErr.Code != PupGuardCodeMaxPupsPerBeta {
		t.Fatalf("fresh pidless meta should block cap=1, got %v", err)
	}

	// Orphaned pidless meta (2h old, > 30m horizon) -> does NOT wedge slots.
	staleStamp := time.Now().UTC().Add(-2 * time.Hour).Format(time.RFC3339)
	writePupTestMeta(t, runsDir, "pidless-fresh", map[string]interface{}{
		"parent_id":  parent,
		"role":       "pup",
		"label":      "Warm Pup",
		"status":     "running",
		"pid":        nil,
		"started_at": staleStamp,
		"updated_at": staleStamp,
	})
	lease, err := AcquirePupGuard(PupGuardRequest{
		RunsDir:             runsDir,
		RunID:               "new-2",
		ParentID:            parent,
		Role:                "pup",
		Label:               "Warm Pup",
		Prompt:              "Retry after crash",
		MaxPupsPerBeta:      1,
		PidlessStaleTimeout: 30 * time.Minute,
	})
	if err != nil {
		t.Fatalf("orphaned pidless meta should not block new launch, got: %v", err)
	}
	lease.Release()
}

func TestReadPupGuardConfigAndRunIntegration(t *testing.T) {
	tmp := t.TempDir()
	runsDir := filepath.Join(tmp, "runs")
	claudeHome := filepath.Join(tmp, "claude")
	policyPath := filepath.Join(tmp, "fleet-policy.json")
	if err := os.MkdirAll(claudeHome, 0o755); err != nil {
		t.Fatalf("mkdir claudeHome: %v", err)
	}
	if err := os.WriteFile(policyPath, []byte(`{"max_pups_per_beta": 1, "max_total_active_agents": 8}`+"\n"), 0o644); err != nil {
		t.Fatalf("write fleet policy: %v", err)
	}

	// Ensure env vars are clean first so fleet policy file drives limits.
	t.Setenv("WOLFE_MAX_PUPS_PER_BETA", "")
	t.Setenv("WOLFE_MAX_TOTAL_ACTIVE_AGENTS", "")
	t.Setenv("WOLFE_PUP_DEDUPE_WINDOW_S", "")
	t.Setenv("WOLFEPACK_FLEET_POLICY_FILE", policyPath)

	paths := config.Paths{
		ClaudeHome:     claudeHome,
		RunsDir:        runsDir,
		WolfedenCfg:    filepath.Join(claudeHome, "wolfeden.json"),
		FleetPolicyCfg: policyPath,
	}
	cfg := config.ReadPupGuardConfig(paths)
	if cfg.MaxPupsPerBeta != 1 || cfg.MaxTotalActiveAgents != 8 || cfg.Source != "fleet_policy" {
		t.Fatalf("unexpected fleet policy config: %+v", cfg)
	}

	// Env var overrides fleet policy.
	t.Setenv("WOLFE_MAX_PUPS_PER_BETA", "2")
	cfgEnv := config.ReadPupGuardConfig(paths)
	if cfgEnv.MaxPupsPerBeta != 2 || cfgEnv.Source != "env" {
		t.Fatalf("unexpected env config: %+v", cfgEnv)
	}

	// Seed 2 active sibling Pups in temp runsDir and invoke runner.Run:
	// Run must fail fast (exit code 2) BEFORE spawning any external binary.
	pid := os.Getpid()
	writePupTestMeta(t, runsDir, "active-1", map[string]interface{}{
		"parent_session_id": "harness:beta-run-int",
		"role":              "pup",
		"label":             "Pup 1",
		"status":            "running",
		"pid":               pid,
	})
	writePupTestMeta(t, runsDir, "active-2", map[string]interface{}{
		"parent_session_id": "harness:beta-run-int",
		"role":              "pup",
		"label":             "Pup 2",
		"status":            "running",
		"pid":               pid,
	})

	res, err := Run(Options{
		Model:          "qwen4",
		Task:           "Third concurrent Pup should be blocked",
		Label:          "Pup 3",
		Cwd:            tmp,
		PermissionMode: "acceptEdits",
		ParentSessionID: "harness:beta-run-int",
		Role:           "pup",
		ClaudeHome:     claudeHome,
		RunsDir:        runsDir,
		WolfedenCfg:    filepath.Join(claudeHome, "wolfeden.json"),
		FleetPolicyCfg: policyPath,
	})
	if err == nil {
		t.Fatalf("expected runner.Run to reject 3rd concurrent Pup")
	}
	if res.ExitCode != 2 {
		t.Fatalf("ExitCode = %d, want 2", res.ExitCode)
	}
	if !strings.Contains(err.Error(), PupGuardCodeMaxPupsPerBeta) {
		t.Fatalf("expected %s in error, got: %v", PupGuardCodeMaxPupsPerBeta, err)
	}
}
