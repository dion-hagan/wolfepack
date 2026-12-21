package runner

import (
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

	t.Run("3rd reviewer spills to glm-pro with medium effort and local_basalt_reviewer_cap_reached", func(t *testing.T) {
		tmp, runsDir, cfgPath := newBasaltRunEnv(t)
		fakeCCR, recordPath := writeRecordingCCR(t, tmp)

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
		})
		if err != nil {
			t.Fatalf("Run failed: %v", err)
		}
		models := recordedModels(t, recordPath)
		if len(models) != 1 || models[0] != "OpenRouter/z-ai/glm-5.4" {
			t.Fatalf("models = %v, want [OpenRouter/z-ai/glm-5.4]", models)
		}
		loaded := readMeta(t, res.MetaPath)
		if loaded.SpilloverReason != SpilloverReasonReviewerCapReached {
			t.Errorf("spillover_reason = %q, want %q", loaded.SpilloverReason, SpilloverReasonReviewerCapReached)
		}
		if loaded.Effort == nil || *loaded.Effort != "medium" {
			t.Errorf("effort = %v, want medium", loaded.Effort)
		}
		if loaded.ReviewTier != "deep" || !strings.Contains(loaded.ReviewRouteReason, "basalt_reviewer_slots_full") {
			t.Errorf("review telemetry = tier:%q reason:%q, want deep / *basalt_reviewer_slots_full*", loaded.ReviewTier, loaded.ReviewRouteReason)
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
