package runner

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestAcquireLocalBasaltSlotRoleAware2B2R(t *testing.T) {
	_, runsDir, _ := newBasaltRunEnv(t)

	// 2 Builders acquire cleanly.
	b1, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "builder-1", Model: "local-basalt", Role: "pup",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !b1.Acquired || b1.Lease == nil {
		t.Fatalf("builder-1 failed: outcome=%+v err=%v", b1, err)
	}
	defer b1.Lease.Release()

	b2, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "builder-2", Model: "local-basalt", Role: "worker",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !b2.Acquired || b2.Lease == nil {
		t.Fatalf("builder-2 failed: outcome=%+v err=%v", b2, err)
	}
	defer b2.Lease.Release()

	// 3rd Builder is denied with local_basalt_builder_cap_reached even though total is only 2/4.
	b3, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "builder-3", Model: "local-basalt", Role: "pup",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil {
		t.Fatalf("builder-3 unexpected error: %v", err)
	}
	if b3.Acquired {
		b3.Lease.Release()
		t.Fatal("builder-3 must be denied when 2/2 builders are active")
	}
	if b3.DeniedReason != SpilloverReasonBuilderCapReached {
		t.Errorf("DeniedReason = %q, want %q", b3.DeniedReason, SpilloverReasonBuilderCapReached)
	}
	if b3.ActiveRole != 2 || b3.RoleCap != 2 || b3.ActiveTotal != 2 {
		t.Errorf("counts = role %d/%d total %d, want role 2/2 total 2", b3.ActiveRole, b3.RoleCap, b3.ActiveTotal)
	}

	// Meanwhile, 2 Reviewers still acquire cleanly in the remaining 2 slots (zero contention).
	if !HasFreeBasaltReviewerSlot(runsDir, "rev-1", 4, 2) {
		t.Fatal("expected free Basalt reviewer slot while only 2 builders are running")
	}
	r1, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "rev-1", Model: "local-basalt", Role: "reviewer",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !r1.Acquired || r1.Lease == nil {
		t.Fatalf("rev-1 failed: outcome=%+v err=%v", r1, err)
	}
	defer r1.Lease.Release()

	r2, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "rev-2", Model: "local-basalt", Role: "reviewer",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !r2.Acquired || r2.Lease == nil {
		t.Fatalf("rev-2 failed: outcome=%+v err=%v", r2, err)
	}
	defer r2.Lease.Release()

	if HasFreeBasaltReviewerSlot(runsDir, "rev-3", 4, 2) {
		t.Fatal("expected no free Basalt reviewer slot when 2/2 reviewers are active")
	}

	// 3rd Reviewer is denied with local_basalt_reviewer_cap_reached.
	r3, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "rev-3", Model: "local-basalt", Role: "reviewer",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil {
		t.Fatalf("rev-3 unexpected error: %v", err)
	}
	if r3.Acquired {
		r3.Lease.Release()
		t.Fatal("rev-3 must be denied when 2/2 reviewers are active")
	}
	if r3.DeniedReason != SpilloverReasonReviewerCapReached {
		t.Errorf("DeniedReason = %q, want %q", r3.DeniedReason, SpilloverReasonReviewerCapReached)
	}

	snap := InspectLocalBasaltSlots(runsDir, "")
	if snap.ActiveTotal != 4 || snap.ActiveBuilders != 2 || snap.ActiveReviewers != 2 {
		t.Errorf("snapshot = %+v, want total=4 builders=2 reviewers=2", snap)
	}

	// No stray .acquire.lock file remains on disk.
	if _, statErr := os.Stat(filepath.Join(LocalBasaltSlotsDir(runsDir), ".acquire.lock")); !os.IsNotExist(statErr) {
		t.Errorf("transient .acquire.lock must not remain on disk, stat err=%v", statErr)
	}
}

func TestAcquireLocalBasaltSlotRoleConcurrentRace2B2R(t *testing.T) {
	_, runsDir, _ := newBasaltRunEnv(t)

	const builders, reviewers = 4, 4
	var builderWins, reviewerWins int32
	var wg sync.WaitGroup
	var leases []*BasaltSlotLease
	var mu sync.Mutex

	for i := 0; i < builders; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("race-b-%d", idx), Model: "local-basalt", Role: "pup",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil {
				t.Errorf("builder %d err: %v", idx, err)
				return
			}
			if o.Acquired {
				atomic.AddInt32(&builderWins, 1)
				mu.Lock()
				leases = append(leases, o.Lease)
				mu.Unlock()
			} else if o.DeniedReason != SpilloverReasonBuilderCapReached && o.DeniedReason != SpilloverReasonCapReached {
				t.Errorf("builder %d unexpected denied reason %q", idx, o.DeniedReason)
			}
		}(i)
	}
	for i := 0; i < reviewers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("race-r-%d", idx), Model: "local-basalt", Role: "reviewer",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil {
				t.Errorf("reviewer %d err: %v", idx, err)
				return
			}
			if o.Acquired {
				atomic.AddInt32(&reviewerWins, 1)
				mu.Lock()
				leases = append(leases, o.Lease)
				mu.Unlock()
			} else if o.DeniedReason != SpilloverReasonReviewerCapReached && o.DeniedReason != SpilloverReasonCapReached {
				t.Errorf("reviewer %d unexpected denied reason %q", idx, o.DeniedReason)
			}
		}(i)
	}
	wg.Wait()
	defer func() {
		for _, l := range leases {
			l.Release()
		}
	}()

	if builderWins != 2 {
		t.Errorf("builder wins = %d, want exactly 2", builderWins)
	}
	if reviewerWins != 2 {
		t.Errorf("reviewer wins = %d, want exactly 2", reviewerWins)
	}
}

func TestAcquireLocalBasaltSlotCleanQueueing(t *testing.T) {
	_, runsDir, _ := newBasaltRunEnv(t)

	b1, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "q-b1", Model: "local-basalt", Role: "pup",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !b1.Acquired {
		t.Fatalf("b1 failed: %+v %v", b1, err)
	}
	b2, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir: runsDir, RunID: "q-b2", Model: "local-basalt", Role: "pup",
		TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
	})
	if err != nil || !b2.Acquired {
		t.Fatalf("b2 failed: %+v %v", b2, err)
	}
	defer b2.Lease.Release()

	// Release b1 after 60ms so queued b3 wins the freed builder slot.
	go func() {
		time.Sleep(60 * time.Millisecond)
		b1.Lease.Release()
	}()

	waitedCallback := 0
	b3, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir:      runsDir,
		RunID:        "q-b3",
		Model:        "local-basalt",
		Role:         "pup",
		TotalCap:     4,
		BuilderCap:   2,
		ReviewerCap:  2,
		WaitTimeout:  800 * time.Millisecond,
		PollInterval: 20 * time.Millisecond,
		OnWait: func(o BasaltSlotOutcome) {
			waitedCallback++
		},
	})
	if err != nil {
		t.Fatalf("b3 error: %v", err)
	}
	if !b3.Acquired || b3.Lease == nil {
		t.Fatalf("queued b3 must acquire once b1 releases, got %+v", b3)
	}
	defer b3.Lease.Release()
	if waitedCallback != 1 {
		t.Errorf("OnWait fired %d times, want 1", waitedCallback)
	}
	if b3.Waited < 40*time.Millisecond {
		t.Errorf("expected b3 to wait for release, Waited=%v", b3.Waited)
	}
}

func TestRunRoleAwareBuilderAndReviewerCaps(t *testing.T) {
	t.Run("3rd builder blocks Flash spillover under default queue-first policy", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)

		for i := 1; i <= 2; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("held-bq-%d", i), Model: "local-basalt", Role: "pup",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold builder %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		res, err := Run(Options{
			Model:       "local-basalt",
			Role:        "pup",
			Task:        "third builder queue-first",
			Cwd:         tmp,
			RunID:       "run-third-builder-queue",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			CCRBinary:   poisonCCR,
		})
		if err == nil {
			t.Fatal("expected 3rd builder to refuse Flash spillover under default queue-first policy")
		}
		if res.ExitCode != 2 {
			t.Errorf("exit code = %d, want 2", res.ExitCode)
		}
		if !strings.Contains(err.Error(), SpilloverReasonBuilderCapReached) || !strings.Contains(err.Error(), "builder_spillover_policy=queue") {
			t.Errorf("unexpected error: %v", err)
		}
		if _, statErr := os.Stat(ccrMarker); statErr == nil {
			t.Error("CCR must not be invoked when queue-first policy blocks Flash spillover")
		}
	})

	t.Run("3rd builder spills with local_basalt_builder_cap_reached when policy opts into spillover", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		fleetPath := filepath.Join(tmp, "fleet-policy.json")
		if err := os.WriteFile(fleetPath, []byte(`{"builder_spillover_policy": "spillover"}`), 0o644); err != nil {
			t.Fatal(err)
		}

		for i := 1; i <= 2; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("held-b-%d", i), Model: "local-basalt", Role: "pup",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold builder %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		res, err := Run(Options{
			Model:          "local-basalt",
			Role:           "pup",
			Task:           "third builder smoke",
			Cwd:            tmp,
			RunID:          "run-third-builder",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			FleetPolicyCfg: fleetPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "OpenRouter/qwen/qwen4-35b-a3b" {
			t.Fatalf("models = %v, want [OpenRouter/qwen/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.SpilloverReason != SpilloverReasonBuilderCapReached {
			t.Errorf("spillover_reason = %q, want %q", loaded.SpilloverReason, SpilloverReasonBuilderCapReached)
		}
		if loaded.LocalBasaltActiveAtLaunch == nil || *loaded.LocalBasaltActiveAtLaunch != 2 {
			t.Errorf("local_basalt_active_at_launch = %v, want 2", loaded.LocalBasaltActiveAtLaunch)
		}
		if loaded.LocalBasaltCap == nil || *loaded.LocalBasaltCap != 2 {
			t.Errorf("local_basalt_cap = %v, want 2", loaded.LocalBasaltCap)
		}
	})

	t.Run("3rd reviewer spills to $0 helium (never glm-pro) with medium effort and local_basalt_reviewer_cap_reached", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		t.Setenv("WOLFE_ANTIGRAVITY_QUOTA_PCT", "40")
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)

		for i := 1; i <= 2; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("held-r-%d", i), Model: "local-basalt", Role: "reviewer",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold reviewer %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		res, err := Run(Options{
			Model:          "local-basalt",
			Role:           "reviewer",
			PermissionMode: "plan",
			Task:           "third reviewer smoke",
			Cwd:            tmp,
			RunID:          "run-third-reviewer",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			CCRBinary:      fakeCCR,
			AgyBinary:      fakeAgy,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if _, statErr := os.Stat(recordPath); statErr == nil {
			t.Fatalf("CCR/OpenRouter must not be called when reviewer spills to $0 helium")
		}
		if _, statErr := os.Stat(agyRecord); statErr != nil {
			t.Fatalf("fake agy was not invoked for helium reviewer spillover: %v", statErr)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "helium" || loaded.SpilloverTo != "helium" {
			t.Errorf("model=%q spillover_to=%q, want helium / helium", loaded.Model, loaded.SpilloverTo)
		}
		if loaded.SpilloverReason != SpilloverReasonReviewerCapReached {
			t.Errorf("spillover_reason = %q, want %q", loaded.SpilloverReason, SpilloverReasonReviewerCapReached)
		}
		if loaded.Effort == nil || *loaded.Effort != "medium" {
			t.Errorf("effort = %v, want medium", loaded.Effort)
		}
		if loaded.MaxTurns != DefaultMaxTurns {
			t.Errorf("max_turns = %d, want %d for helium medium spillover", loaded.MaxTurns, DefaultMaxTurns)
		}
		if loaded.ReviewTier != "routine" || !strings.Contains(loaded.ReviewRouteReason, "basalt_reviewer_slots_full_helium") {
			t.Errorf("review telemetry = tier:%q reason:%q, want routine / *basalt_reviewer_slots_full_helium*", loaded.ReviewTier, loaded.ReviewRouteReason)
		}
	})

	t.Run("3rd reviewer fails closed (exit 2, never paid glm-pro) when agy helium is unavailable", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "1")
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)

		for i := 1; i <= 2; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("held-r-noagy-%d", i), Model: "local-basalt", Role: "reviewer",
				TotalCap: 4, BuilderCap: 2, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold reviewer %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		res, err := Run(Options{
			Model:          "local-basalt",
			Role:           "reviewer",
			PermissionMode: "plan",
			Task:           "third reviewer no agy",
			Cwd:            tmp,
			RunID:          "run-third-reviewer-no-agy",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			CCRBinary:      fakeCCR,
		})
		if err == nil || res.ExitCode != 2 {
			t.Fatalf("expected exit code 2 fail-closed error, got res=%+v err=%v", res, err)
		}
		if !strings.Contains(err.Error(), "helium reviewer spillover is unavailable") {
			t.Errorf("unexpected error: %v", err)
		}
		if _, statErr := os.Stat(recordPath); statErr == nil {
			t.Fatalf("CCR/OpenRouter must not be called when helium spillover is unavailable")
		}
	})
}

func TestSwapHoldBlocksHowlSlotAcquisitionAndReapsStale(t *testing.T) {
	runsDir := t.TempDir()
	slotsDir := LocalBasaltSlotsDir(runsDir)
	if err := os.MkdirAll(slotsDir, 0o755); err != nil {
		t.Fatalf("mkdir slots: %v", err)
	}
	holdPath := filepath.Join(slotsDir, swapHoldFilename)
	payload := fmt.Sprintf(
		`{"active":true,"target_mode":"performance","state":"draining_to_performance","transition_id":"swap_go_test","pid":%d,"started_at":%q}`,
		os.Getpid(),
		time.Now().UTC().Format(time.RFC3339Nano),
	)
	if err := os.WriteFile(holdPath, []byte(payload+"\n"), 0o644); err != nil {
		t.Fatalf("write hold: %v", err)
	}

	if HasFreeBasaltReviewerSlot(runsDir, "", 4, 2) {
		t.Fatalf("HasFreeBasaltReviewerSlot = true while swap hold active, want false")
	}

	out, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir:  runsDir,
		RunID:    "run-go-blocked",
		Model:    "local-basalt",
		Role:     "pup",
		TotalCap: 4,
	})
	if err != nil {
		t.Fatalf("AcquireLocalBasaltSlotWithRole error: %v", err)
	}
	if out.Acquired {
		t.Fatalf("acquired = true under active swap hold, want false")
	}
	if out.DeniedReason != SpilloverReasonEngineSwapDraining {
		t.Fatalf("denied_reason = %q, want %q", out.DeniedReason, SpilloverReasonEngineSwapDraining)
	}

	// Expired hold (>15m old) with live PID is automatically reaped so slots never wedge.
	expired := fmt.Sprintf(
		`{"active":true,"target_mode":"performance","state":"draining_to_performance","transition_id":"swap_old","pid":%d,"started_at":%q}`,
		os.Getpid(),
		time.Now().UTC().Add(-20*time.Minute).Format(time.RFC3339Nano),
	)
	if err := os.WriteFile(holdPath, []byte(expired+"\n"), 0o644); err != nil {
		t.Fatalf("write expired hold: %v", err)
	}
	out2, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir:  runsDir,
		RunID:    "run-go-after-expiry",
		Model:    "local-basalt",
		Role:     "pup",
		TotalCap: 4,
	})
	if err != nil || !out2.Acquired {
		t.Fatalf("acquire after expired hold = (%+v, %v), want acquired", out2, err)
	}
	out2.Lease.Release()
}

func decodeEventTexts(raw string) string {
	var b strings.Builder
	for _, line := range strings.Split(raw, "\n") {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		var ev struct {
			Text string `json:"text"`
		}
		if json.Unmarshal([]byte(line), &ev) == nil && ev.Text != "" {
			b.WriteString(ev.Text)
			b.WriteByte('\n')
		}
	}
	return b.String()
}

func TestSharedLocalGPUSlotPoolAndLegacyMeta(t *testing.T) {
	for _, tc := range []struct {
		model string
		want  bool
	}{
		{"local-basalt", true},
		{"basalt/qwen4-35b-a3b", true},
		{"local-vllm", true},
		{"vLLM/qwen4-35b-a3b", true},
		{"qwen4", false},
		{"helium", false},
		{"glm-pro", false},
	} {
		if got := IsLocalGPUModel(tc.model); got != tc.want {
			t.Errorf("IsLocalGPUModel(%q) = %v, want %v", tc.model, got, tc.want)
		}
	}

	runsDir := t.TempDir()
	myPID := os.Getpid()
	// One legacy running local-basalt builder and one legacy running local-vllm reviewer.
	bMeta := fmt.Sprintf(`{"run_id":"leg-b","model":"local-basalt","role":"pup","status":"running","pid":%d}`, myPID)
	rMeta := fmt.Sprintf(`{"run_id":"leg-r","model":"local-vllm","role":"reviewer","status":"running","pid":%d}`, myPID)
	if err := os.WriteFile(filepath.Join(runsDir, "leg-b.meta.json"), []byte(bMeta), 0o644); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(runsDir, "leg-r.meta.json"), []byte(rMeta), 0o644); err != nil {
		t.Fatal(err)
	}

	// Performance mode (includeVLLM=true) counts both local-basalt and local-vllm.
	total, builders, reviewers := countLegacyActiveRuns(runsDir, "", map[string]bool{}, true)
	if total != 2 || builders != 1 || reviewers != 1 {
		t.Errorf("countLegacyActiveRuns(includeVLLM=true) = (%d, %d, %d), want (2, 1, 1)", total, builders, reviewers)
	}
	// Quality mode (includeVLLM=false) counts local-basalt only (matching Python basalt_slots.py).
	qTotal, qBuilders, qReviewers := countLegacyActiveRuns(runsDir, "", map[string]bool{}, false)
	if qTotal != 1 || qBuilders != 1 || qReviewers != 0 {
		t.Errorf("countLegacyActiveRuns(includeVLLM=false) = (%d, %d, %d), want (1, 1, 0)", qTotal, qBuilders, qReviewers)
	}
}

func TestDynamicLocalRouteFlipAndVLLMCapBurstSpillover(t *testing.T) {
	t.Run("performance mode flips local-basalt to local-vllm and emits engine_mode", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"performance"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		res, err := Run(Options{
			Model:       "local-basalt",
			Role:        "pup",
			Task:        "small perf task",
			Cwd:         tmp,
			RunID:       "run-perf-flip",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "vLLM/qwen4-35b-a3b" {
			t.Fatalf("models = %v, want [vLLM/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "local-vllm" || loaded.EngineMode != "performance" {
			t.Errorf("meta model=%q engine_mode=%q, want local-vllm / performance", loaded.Model, loaded.EngineMode)
		}
		evBytes, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		evText := decodeEventTexts(string(evBytes))
		if !strings.Contains(evText, "[engine-mode] Performance (vLLM) preset is active; routing local-basalt -> local-vllm (64k ctx, cap 6/8 seqs).") {
			t.Errorf("missing route-flip warning in events: %s", evText)
		}
	})

	t.Run("explicit quality mode flips local-vllm to local-basalt", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"quality"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		res, err := Run(Options{
			Model:       "local-vllm",
			Role:        "pup",
			Task:        "small quality task",
			Cwd:         tmp,
			RunID:       "run-qual-flip",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "basalt/qwen4-35b-a3b" {
			t.Fatalf("models = %v, want [basalt/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "local-basalt" || loaded.EngineMode != "quality" {
			t.Errorf("meta model=%q engine_mode=%q, want local-basalt / quality", loaded.Model, loaded.EngineMode)
		}
		evBytes, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		evText := decodeEventTexts(string(evBytes))
		if !strings.Contains(evText, "[engine-mode] Quality (Basalt) preset is active; routing local-vllm -> local-basalt (256k ctx, cap 4).") {
			t.Errorf("missing route-flip warning in events: %s", evText)
		}
	})

	t.Run("performance mode allows 5th builder past basalt cap 4 and bursts 6th builder with local_vllm_cap_reached", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"performance"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		// basalt_pup_cap=4 and builder_spillover_policy=queue must NOT block vLLM's 5th builder or 6th burst spillover.
		fleetPath := filepath.Join(tmp, "fleet-policy.json")
		if err := os.WriteFile(fleetPath, []byte(`{"basalt_pup_cap": 4, "max_basalt_builders": 2, "builder_spillover_policy": "queue", "allow_openrouter_spillover": true}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		// Pre-hold 4 builders (exceeds Basalt's 2B/4T cap, fits vLLM's 5B/6T cap).
		for i := 1; i <= 4; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("vllm-held-%d", i), Model: "local-vllm", Role: "pup",
				TotalCap: 6, BuilderCap: 5, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold vllm builder %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		// 5th builder runs locally on vLLM!
		res5, err := Run(Options{
			Model:          "local-basalt",
			Role:           "pup",
			Task:           "fifth vllm builder",
			Cwd:            tmp,
			RunID:          "run-vllm-5th",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			FleetPolicyCfg: fleetPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("5th vLLM builder failed: %v", err)
		}
		loaded5 := readMeta(t, res5.MetaPath)
		if loaded5.Model != "local-vllm" || loaded5.SpilloverTo != "" {
			t.Errorf("5th builder should run on local-vllm without spillover, got model=%q spillover=%q", loaded5.Model, loaded5.SpilloverTo)
		}

		// Hold a 5th builder slot, then verify the 6th builder bursts to spillover with local_vllm_cap_reached!
		o5, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
			RunsDir: runsDir, RunID: "vllm-held-5", Model: "local-vllm", Role: "pup",
			TotalCap: 6, BuilderCap: 5, ReviewerCap: 2,
		})
		if err != nil || !o5.Acquired {
			t.Fatalf("pre-hold vllm builder 5 failed: %+v %v", o5, err)
		}
		t.Cleanup(o5.Lease.Release)

		res6, err := Run(Options{
			Model:          "local-vllm",
			Role:           "pup",
			Task:           "sixth vllm builder burst",
			Cwd:            tmp,
			RunID:          "run-vllm-6th",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			FleetPolicyCfg: fleetPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("6th vLLM builder burst spillover failed: %v", err)
		}
		loaded6 := readMeta(t, res6.MetaPath)
		if loaded6.SpilloverReason != SpilloverReasonVLLMCapReached {
			t.Errorf("6th builder spillover_reason = %q, want %q", loaded6.SpilloverReason, SpilloverReasonVLLMCapReached)
		}
		if loaded6.SpilloverTo != "qwen4" {
			t.Errorf("6th builder spillover_to = %q, want qwen4", loaded6.SpilloverTo)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 2 || models[0] != "vLLM/qwen4-35b-a3b" || models[1] != "OpenRouter/qwen/qwen4-35b-a3b" {
			t.Errorf("recorded models = %v, want [vLLM/qwen4-35b-a3b OpenRouter/qwen/qwen4-35b-a3b]", models)
		}
	})

	t.Run("oversized prompt in performance mode triggers 64k context guardrail spillover before slot acquisition", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		t.Setenv("WOLFE_AGY_DISABLE", "")
		fakeAgy, agyRecord := writeFakeAgy(t, tmp, false)
		poisonCCR, ccrMarker := writePoisonCCR(t, tmp)
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"performance"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		// Create a ~220KB file (>48k tokens estimate).
		monolith := filepath.Join(tmp, "monolith.go")
		if err := os.WriteFile(monolith, []byte(strings.Repeat("z", 220000)), 0o644); err != nil {
			t.Fatal(err)
		}
		// Fill all 6 vLLM slots to prove guardrail routes BEFORE slot acquisition.
		for i := 1; i <= 6; i++ {
			o, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
				RunsDir: runsDir, RunID: fmt.Sprintf("cg-held-%d", i), Model: "local-vllm", Role: "pup",
				TotalCap: 6, BuilderCap: 6, ReviewerCap: 2,
			})
			if err != nil || !o.Acquired {
				t.Fatalf("pre-hold %d failed: %+v %v", i, o, err)
			}
			t.Cleanup(o.Lease.Release)
		}

		res, err := Run(Options{
			Model:       "local-basalt",
			Role:        "pup",
			Task:        "Refactor monolith.go across all packages",
			Cwd:         tmp,
			RunID:       "run-vllm-ctx-spill",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			AgyBinary:   fakeAgy,
			CCRBinary:   poisonCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		if _, err := os.Stat(ccrMarker); err == nil {
			t.Fatal("CCR must not be called when helium absorbs 64k guardrail spillover")
		}
		if _, err := os.Stat(agyRecord); err != nil {
			t.Fatalf("fake agy was not invoked: %v", err)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.EngineMode != "performance" ||
			loaded.SpilloverReason != SpilloverReasonVLLMContextGuardrail ||
			loaded.SpilloverTo != "helium" ||
			loaded.ContextGuardrailAction != "routed_to_spillover" {
			t.Errorf("unexpected meta: mode=%q reason=%q to=%q action=%q",
				loaded.EngineMode, loaded.SpilloverReason, loaded.SpilloverTo, loaded.ContextGuardrailAction)
		}
		if loaded.EstimatedContextTokens == nil || *loaded.EstimatedContextTokens <= 48000 {
			t.Errorf("EstimatedContextTokens = %v, want > 48000", loaded.EstimatedContextTokens)
		}
		if loaded.ContextGuardrailThreshold == nil || *loaded.ContextGuardrailThreshold != 48000 {
			t.Errorf("ContextGuardrailThreshold = %v, want 48000", loaded.ContextGuardrailThreshold)
		}
	})

	t.Run("oversized plan prompt in low-spend performance mode warns and prepends guardrail prefix", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		if err := os.WriteFile(cfgPath, []byte(`{"low_spend_mode":true,"low_spend_scope":"global"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"performance"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		monolith := filepath.Join(tmp, "monolith.go")
		if err := os.WriteFile(monolith, []byte(strings.Repeat("w", 220000)), 0o644); err != nil {
			t.Fatal(err)
		}

		res, err := Run(Options{
			Model:          "local-vllm",
			PermissionMode: "plan",
			Role:           "pup",
			Task:           "Inspect monolith.go",
			Cwd:            tmp,
			RunID:          "run-vllm-ctx-lowspend",
			RunsDir:        runsDir,
			ClaudeHome:     filepath.Dir(cfgPath),
			WolfedenCfg:    cfgPath,
			CCRBinary:      fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "vLLM/qwen4-35b-a3b" {
			t.Fatalf("models = %v, want [vLLM/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.ContextGuardrailAction != "warned_low_spend" || loaded.SpilloverTo != "" {
			t.Errorf("unexpected meta: action=%q spillover_to=%q", loaded.ContextGuardrailAction, loaded.SpilloverTo)
		}
		evBytes, err := os.ReadFile(res.EventsPath)
		if err != nil {
			t.Fatal(err)
		}
		evStr := string(evBytes)
		if !strings.Contains(evStr, "WARNING (Low-Spend)") || !strings.Contains(evStr, "VLLM 64K CONTEXT GUARDRAIL") {
			t.Errorf("missing low-spend guardrail warning/prefix in events: %s", evStr)
		}
	})

	t.Run("force-model bypasses route flip", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)
		stateFile := filepath.Join(tmp, "engine-mode-state.json")
		if err := os.WriteFile(stateFile, []byte(`{"mode":"performance"}`), 0o644); err != nil {
			t.Fatal(err)
		}
		t.Setenv("WOLFEPACK_ENGINE_MODE_STATE_FILE", stateFile)

		res, err := Run(Options{
			Model:       "local-basalt",
			ForceModel:  true,
			Role:        "pup",
			Task:        "forced basalt task",
			Cwd:         tmp,
			RunID:       "run-force-bypass",
			RunsDir:     runsDir,
			ClaudeHome:  filepath.Dir(cfgPath),
			WolfedenCfg: cfgPath,
			CCRBinary:   fakeCCR,
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "basalt/qwen4-35b-a3b" {
			t.Fatalf("models = %v, want [basalt/qwen4-35b-a3b]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.Model != "local-basalt" || loaded.EngineMode != "performance" {
			t.Errorf("meta model=%q engine_mode=%q, want local-basalt / performance", loaded.Model, loaded.EngineMode)
		}
	})
}
