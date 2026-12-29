package runner

import (
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// Spillover/denial reason constants recorded in <run_id>.meta.json when a
// local-basalt slot cannot be acquired or a spillover candidate is skipped.
const (
	SpilloverReasonCapReached           = "local_basalt_cap_reached"
	SpilloverReasonBuilderCapReached    = "local_basalt_builder_cap_reached"
	SpilloverReasonReviewerCapReached   = "local_basalt_reviewer_cap_reached"
	SpilloverReasonEngineSwapDraining   = "local_engine_swap_draining"
	SpilloverReasonVLLMCapReached       = "local_vllm_cap_reached"
	SpilloverReasonVLLMContextGuardrail = "vllm_context_guardrail_64k"

	swapHoldFilename = ".engine-swap-hold.json"
	swapHoldMaxAge   = 15 * time.Minute

	SpilloverSkipReasonQuotaExhausted = "antigravity_quota_exhausted"
	SpilloverSkipReasonAgyUnavailable = "agy_cli_unavailable"
	SpilloverSkipReasonAuthExpired    = "antigravity_auth_expired"
)

// isPIDAlive is the process-liveness probe the slot manager reaps stale locks
// with. It is a package variable so tests can inject a deterministic answer
// instead of racing a real process.
var isPIDAlive = checkPIDAlive

// slotWriteGrace is how long a slot lock file that does not parse yet is treated
// as a contender mid-write rather than a stale corrupt lock. A writer creates
// the file with O_EXCL and fills it immediately after, so a reader that catches
// it empty must count it — otherwise two runs could both claim the last slot.
var slotWriteGrace = 2 * time.Second

// acquireAttempts bounds the O_EXCL retry loop: each miss re-scans for an
// accurate active count and a slot freed by a finishing run.
const acquireAttempts = 6

// slotRetryDelay is the pause between O_EXCL attempts when every in-range slot
// was taken, so the re-scan can observe a slot freed or a stale lock reaped.
const slotRetryDelay = 10 * time.Millisecond

// defaultQueuePollInterval is how often a queued local-basalt caller checks for
// a freed slot while waiting up to WaitTimeout.
const defaultQueuePollInterval = 200 * time.Millisecond

// inProcessSlotMu serializes slot scan+claim inside one process so concurrent
// goroutines never contend on Windows file locks; cross-process mutual
// exclusion uses the transient .acquire.lock file + O_EXCL slot files.
var inProcessSlotMu sync.Mutex

// IsLocalGPUModel reports whether model targets either local single-GPU engine
// (local-basalt or local-vllm), sharing the same slot pool on disk.
func IsLocalGPUModel(model string) bool {
	plat := ModelPlatform(model)
	return plat == "local-basalt" || plat == "local-vllm"
}

// LocalBasaltSlotsDir is where cross-process local GPU slot locks live,
// beside the run metas in the shared runs directory.
func LocalBasaltSlotsDir(runsDir string) string {
	return filepath.Join(runsDir, ".local-basalt-slots")
}

// NormalizeBasaltSlotRole maps a Pup/CLI role onto its Basalt slot bucket:
// "builder" (pup/worker/builder), "reviewer" (reviewer), or "" (untyped).
func NormalizeBasaltSlotRole(role string) string {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "reviewer":
		return "reviewer"
	case "pup", "worker", "builder":
		return "builder"
	default:
		return ""
	}
}

// BasaltSlotEntry is the on-disk payload of one slot lock file: who holds the
// slot, for which run, on which model and role bucket, and since when.
type BasaltSlotEntry struct {
	Slot       int    `json:"slot"`
	PID        int    `json:"pid"`
	RunID      string `json:"run_id"`
	Model      string `json:"model"`
	Role       string `json:"role,omitempty"`
	AcquiredAt string `json:"acquired_at"`
}

// BasaltSlotLease is a held local-basalt slot. Releasing it removes the lock
// file so the next run can take the slot; Release is nil-safe and idempotent.
type BasaltSlotLease struct {
	Path  string
	Slot  int
	PID   int
	RunID string
	Role  string

	once sync.Once
}

// Release removes the slot lock this lease owns. It only deletes a lock whose
// recorded run id and pid still match this lease, so a slot reaped and re-taken
// by another run is never removed by the previous holder. A nil lease, a missing
// file, or a lock that no longer matches is a no-op.
func (l *BasaltSlotLease) Release() {
	if l == nil {
		return
	}
	l.once.Do(func() {
		b, err := os.ReadFile(l.Path)
		if err != nil {
			return
		}
		var entry BasaltSlotEntry
		if err := json.Unmarshal(b, &entry); err != nil {
			// An unreadable lock cannot be confirmed as ours: leave it for
			// stale-PID reaping rather than risk deleting another run's slot.
			return
		}
		if entry.RunID != l.RunID || entry.PID != l.PID {
			return
		}
		_ = os.Remove(l.Path)
	})
}

// BasaltSlotSnapshot is a read-only view of live local-basalt slot occupancy,
// broken down by role bucket.
type BasaltSlotSnapshot struct {
	ActiveTotal     int
	ActiveBuilders  int
	ActiveReviewers int
	ExternalActive  int
	LiveSlots       []BasaltSlotEntry
}

// BasaltSlotRequest configures one role-aware local-basalt slot acquisition.
type BasaltSlotRequest struct {
	RunsDir      string
	RunID        string
	Model        string
	Role         string        // "pup"/"worker"/"builder", "reviewer", or ""
	TotalCap     int           // combined hard cap (default 4)
	BuilderCap   int           // builder cap (default 2)
	ReviewerCap  int           // reviewer cap (default 2)
	WaitTimeout  time.Duration // <=0 returns immediately when full; >0 queues until freed or timeout
	PollInterval time.Duration // poll interval during WaitTimeout (default 200ms)
	OnWait       func(outcome BasaltSlotOutcome)
}

// BasaltSlotOutcome describes the result of AcquireLocalBasaltSlotWithRole.
type BasaltSlotOutcome struct {
	Lease        *BasaltSlotLease
	Acquired     bool
	RoleBucket   string // "builder", "reviewer", or ""
	ActiveTotal  int
	ActiveRole   int
	TotalCap     int
	RoleCap      int
	DeniedReason string // "", local_basalt_cap_reached, local_basalt_builder_cap_reached, local_basalt_reviewer_cap_reached
	Waited       time.Duration
}

// slotScan is the outcome of one pass over the runs directory: how many slots
// are effectively occupied (total and per role), and which run ids hold a lock.
type slotScan struct {
	liveCount         int
	liveBuilders      int
	liveReviewers     int
	externalActive    int
	externalBuilders  int
	externalReviewers int
	liveRunIDs        map[string]bool
	liveSlots         []BasaltSlotEntry
}

func (s slotScan) totalActive() int {
	return s.liveCount + s.externalActive
}

func (s slotScan) roleActive(bucket string) int {
	switch bucket {
	case "builder":
		return s.liveBuilders + s.externalBuilders
	case "reviewer":
		return s.liveReviewers + s.externalReviewers
	default:
		return s.totalActive()
	}
}

// scanActiveSlots counts the live local GPU contenders, reaping stale locks
// when reapStale is true. belongTo is the run id of the caller, so its own
// legacy meta is never counted as an external run. includeVLLM controls whether
// legacy local-vllm metas count against the pool (true in Performance Mode or
// when acquiring a local-vllm slot; false in Quality Mode to match basalt_slots.py).
func scanActiveSlots(slotsDir, runsDir, belongTo string, reapStale, includeVLLM bool) slotScan {
	scan := slotScan{liveRunIDs: map[string]bool{}}

	if entries, err := os.ReadDir(slotsDir); err == nil {
		for _, de := range entries {
			name := de.Name()
			if !strings.HasPrefix(name, "slot-") || !strings.HasSuffix(name, ".lock") {
				continue
			}
			path := filepath.Join(slotsDir, name)
			b, rerr := os.ReadFile(path)
			info, serr := os.Stat(path)
			var entry BasaltSlotEntry
			if rerr == nil && json.Unmarshal(b, &entry) == nil && entry.Slot > 0 {
				if entry.PID <= 0 || !isPIDAlive(entry.PID) {
					if reapStale {
						reapStaleLock(path)
					}
					continue
				}
				scan.liveCount++
				switch NormalizeBasaltSlotRole(entry.Role) {
				case "builder":
					scan.liveBuilders++
				case "reviewer":
					scan.liveReviewers++
				}
				scan.liveSlots = append(scan.liveSlots, entry)
				if entry.RunID != "" {
					scan.liveRunIDs[entry.RunID] = true
				}
				continue
			}
			// Unparseable lock: a contender mid-write while fresh, otherwise
			// stale or corrupt garbage to reap. While mid-write we don't yet
			// know its role, so count it conservatively against both role
			// buckets as well as total.
			if serr == nil && info != nil && time.Since(info.ModTime()) < slotWriteGrace {
				scan.liveCount++
				scan.liveBuilders++
				scan.liveReviewers++
				continue
			}
			if reapStale {
				reapStaleLock(path)
			}
		}
	}

	extTotal, extBuilders, extReviewers := countLegacyActiveRuns(runsDir, belongTo, scan.liveRunIDs, includeVLLM)
	scan.externalActive = extTotal
	scan.externalBuilders = extBuilders
	scan.externalReviewers = extReviewers
	return scan
}

func activeEngineIncludesVLLM() bool {
	mode, _ := config.ReadEngineMode(config.Paths{})
	return mode == config.EngineModePerformance
}

// InspectLocalBasaltSlots returns the live total/builder/reviewer occupancy
// without modifying or reaping any lock files.
func InspectLocalBasaltSlots(runsDir, belongTo string) BasaltSlotSnapshot {
	scan := scanActiveSlots(LocalBasaltSlotsDir(runsDir), runsDir, belongTo, false, activeEngineIncludesVLLM())
	return BasaltSlotSnapshot{
		ActiveTotal:     scan.totalActive(),
		ActiveBuilders:  scan.liveBuilders + scan.externalBuilders,
		ActiveReviewers: scan.liveReviewers + scan.externalReviewers,
		ExternalActive:  scan.externalActive,
		LiveSlots:       scan.liveSlots,
	}
}

type swapHoldPayload struct {
	Active       bool   `json:"active"`
	TargetMode   string `json:"target_mode,omitempty"`
	State        string `json:"state,omitempty"`
	TransitionID string `json:"transition_id,omitempty"`
	PID          int    `json:"pid,omitempty"`
	StartedAt    string `json:"started_at,omitempty"`
	Reason       string `json:"reason,omitempty"`
}

// isSwapHoldActive reports whether WolfeDen's Basalt <-> vLLM swap orchestrator
// currently holds new local Pup leases in slotsDir. Reaps stale holds owned by
// a dead PID or older than swapHoldMaxAge when reapStale is true.
func isSwapHoldActive(slotsDir string, reapStale bool) bool {
	holdPath := filepath.Join(slotsDir, swapHoldFilename)
	data, err := os.ReadFile(holdPath)
	if err != nil {
		return false
	}
	var payload swapHoldPayload
	if err := json.Unmarshal(data, &payload); err != nil {
		return false
	}
	if !payload.Active {
		return false
	}
	if payload.PID > 0 && !isPIDAlive(payload.PID) {
		if reapStale {
			_ = os.Remove(holdPath)
		}
		return false
	}
	var started time.Time
	if payload.StartedAt != "" {
		if parsed, perr := time.Parse(time.RFC3339Nano, payload.StartedAt); perr == nil {
			started = parsed
		} else if parsed, perr := time.Parse(time.RFC3339, payload.StartedAt); perr == nil {
			started = parsed
		}
	}
	if started.IsZero() {
		if fi, serr := os.Stat(holdPath); serr == nil {
			started = fi.ModTime().UTC()
		}
	}
	if !started.IsZero() && time.Since(started) >= swapHoldMaxAge {
		if reapStale {
			_ = os.Remove(holdPath)
		}
		return false
	}
	return true
}

// HasFreeBasaltReviewerSlot reports whether a local-basalt reviewer slot is
// currently available under totalCap and reviewerCap (without claiming one).
func HasFreeBasaltReviewerSlot(runsDir, belongTo string, totalCap, reviewerCap int) bool {
	if isSwapHoldActive(LocalBasaltSlotsDir(runsDir), false) {
		return false
	}
	if totalCap <= 0 {
		totalCap = config.DefaultLocalBasaltMaxConcurrent
	}
	if reviewerCap <= 0 {
		reviewerCap = config.DefaultLocalBasaltMaxReviewers
	}
	if reviewerCap > totalCap {
		reviewerCap = totalCap
	}
	snap := InspectLocalBasaltSlots(runsDir, belongTo)
	return snap.ActiveTotal < totalCap && snap.ActiveReviewers < reviewerCap
}

// reapStaleLock removes a lock file, ignoring a concurrent removal by another
// run's scanner.
func reapStaleLock(path string) {
	if err := os.Remove(path); err != nil && !errors.Is(err, os.ErrNotExist) {
		// A lock we cannot remove (permissions, share violation) is retried on
		// the next scan; the counts it feeds stay conservative either way.
		_ = err
	}
}

type claimLockPayload struct {
	PID        int    `json:"pid"`
	AcquiredAt string `json:"acquired_at"`
}

// acquireCrossProcessClaimLock takes a brief transient .acquire.lock so two
// separate processes scanning role counts simultaneously cannot both exceed
// max_basalt_builders or max_basalt_reviewers. The returned release func always
// deletes .acquire.lock so no extra file remains in .local-basalt-slots/.
func acquireCrossProcessClaimLock(slotsDir string) func() {
	lockPath := filepath.Join(slotsDir, ".acquire.lock")
	deadline := time.Now().Add(500 * time.Millisecond)
	for {
		f, err := os.OpenFile(lockPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err == nil {
			b, _ := json.Marshal(claimLockPayload{PID: os.Getpid(), AcquiredAt: isoNow()})
			_, _ = f.Write(append(b, '\n'))
			_ = f.Close()
			return func() {
				_ = os.Remove(lockPath)
			}
		}
		if !errors.Is(err, os.ErrExist) {
			return func() {}
		}
		// Reap stale claim lock if its owner died or it outlived slotWriteGrace.
		stale := false
		if b, rerr := os.ReadFile(lockPath); rerr == nil {
			var p claimLockPayload
			if json.Unmarshal(b, &p) == nil && p.PID > 0 {
				if !isPIDAlive(p.PID) {
					stale = true
				}
			}
		}
		if !stale {
			if info, serr := os.Stat(lockPath); serr == nil && time.Since(info.ModTime()) >= slotWriteGrace {
				stale = true
			}
		}
		if stale {
			reapStaleLock(lockPath)
			continue
		}
		if time.Now().After(deadline) {
			// Best-effort fallback: slot-<n>.lock still uses O_EXCL.
			return func() {}
		}
		time.Sleep(5 * time.Millisecond)
	}
}

// legacyRunMeta is the subset of a run meta needed to spot a local-basalt run
// that never held a slot lock (an older howl, or a run started outside the cap).
type legacyRunMeta struct {
	RunID         string  `json:"run_id"`
	Model         string  `json:"model"`
	ResolvedModel string  `json:"resolved_model"`
	Role          *string `json:"role"`
	Status        string  `json:"status"`
	PID           int     `json:"pid"`
	// LANNodeID attributes a $0 lan_compute run to its node so multi-node
	// least-loaded selection can count load per node (wp-pi2.2).
	LANNodeID string `json:"lan_node_id"`
}

// countLegacyActiveRuns counts already-running local-basalt runs recorded in
// run metas but holding no slot lock, so a mixed fleet still respects both the
// combined cap and per-role caps. A run whose id is already known from a slot
// lock is never double-counted.
func countLegacyActiveRuns(runsDir, belongTo string, liveRunIDs map[string]bool, includeVLLM bool) (total, builders, reviewers int) {
	entries, err := os.ReadDir(runsDir)
	if err != nil {
		return 0, 0, 0
	}
	matchesLocal := func(m string) bool {
		if includeVLLM {
			return IsLocalGPUModel(m)
		}
		return ModelPlatform(m) == "local-basalt"
	}
	for _, de := range entries {
		name := de.Name()
		if de.IsDir() || !strings.HasSuffix(name, ".meta.json") {
			continue
		}
		b, err := os.ReadFile(filepath.Join(runsDir, name))
		if err != nil {
			continue
		}
		var m legacyRunMeta
		if json.Unmarshal(b, &m) != nil {
			continue
		}
		if !strings.EqualFold(strings.TrimSpace(m.Status), "running") {
			continue
		}
		if !matchesLocal(m.Model) && !matchesLocal(m.ResolvedModel) {
			continue
		}
		if m.RunID == "" || m.RunID == belongTo || liveRunIDs[m.RunID] {
			continue
		}
		if m.PID > 0 && isPIDAlive(m.PID) {
			total++
			if m.Role != nil {
				switch NormalizeBasaltSlotRole(*m.Role) {
				case "builder":
					builders++
				case "reviewer":
					reviewers++
				}
			}
		}
	}
	return total, builders, reviewers
}

func resolveRoleCap(roleBucket string, totalCap, builderCap, reviewerCap int) int {
	switch roleBucket {
	case "builder":
		if builderCap <= 0 {
			builderCap = config.DefaultLocalBasaltMaxBuilders
		}
		if builderCap > totalCap {
			return totalCap
		}
		return builderCap
	case "reviewer":
		if reviewerCap <= 0 {
			reviewerCap = config.DefaultLocalBasaltMaxReviewers
		}
		if reviewerCap > totalCap {
			return totalCap
		}
		return reviewerCap
	default:
		return totalCap
	}
}

func tryAcquireSlotOnce(slotsDir string, req BasaltSlotRequest, roleBucket string, totalCap, roleCap int) (BasaltSlotOutcome, error) {
	inProcessSlotMu.Lock()
	defer inProcessSlotMu.Unlock()

	releaseClaim := acquireCrossProcessClaimLock(slotsDir)
	defer releaseClaim()

	outcome := BasaltSlotOutcome{
		RoleBucket: roleBucket,
		TotalCap:   totalCap,
		RoleCap:    roleCap,
	}

	includeVLLM := ModelPlatform(req.Model) == "local-vllm" || activeEngineIncludesVLLM()
	for attempt := 0; attempt < acquireAttempts; attempt++ {
		scan := scanActiveSlots(slotsDir, req.RunsDir, req.RunID, true, includeVLLM)
		totalActive := scan.totalActive()
		roleActive := scan.roleActive(roleBucket)
		outcome.ActiveTotal = totalActive
		outcome.ActiveRole = roleActive

		if isSwapHoldActive(slotsDir, true) {
			outcome.DeniedReason = SpilloverReasonEngineSwapDraining
			return outcome, nil
		}

		if roleBucket == "builder" && roleActive >= roleCap {
			outcome.DeniedReason = SpilloverReasonBuilderCapReached
			return outcome, nil
		}
		if roleBucket == "reviewer" && roleActive >= roleCap {
			outcome.DeniedReason = SpilloverReasonReviewerCapReached
			return outcome, nil
		}
		if totalActive >= totalCap {
			outcome.DeniedReason = SpilloverReasonCapReached
			return outcome, nil
		}

		// Slots run 1..(totalCap - externalActive), so external runs never push
		// a lucky new claimant past the combined cap.
		maxSlotIdx := totalCap - scan.externalActive
		for i := 1; i <= maxSlotIdx; i++ {
			slotPath := filepath.Join(slotsDir, fmt.Sprintf("slot-%d.lock", i))
			f, ferr := os.OpenFile(slotPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
			if errors.Is(ferr, os.ErrExist) {
				continue
			}
			if ferr != nil {
				return outcome, ferr
			}
			entry := BasaltSlotEntry{
				Slot:       i,
				PID:        os.Getpid(),
				RunID:      req.RunID,
				Model:      req.Model,
				Role:       roleBucket,
				AcquiredAt: isoNow(),
			}
			b, merr := json.Marshal(entry)
			if merr != nil {
				_ = f.Close()
				_ = os.Remove(slotPath)
				return outcome, merr
			}
			if _, werr := f.Write(append(b, '\n')); werr != nil {
				_ = f.Close()
				_ = os.Remove(slotPath)
				return outcome, werr
			}
			if cerr := f.Close(); cerr != nil {
				_ = os.Remove(slotPath)
				return outcome, cerr
			}
			outcome.Lease = &BasaltSlotLease{
				Path:  slotPath,
				Slot:  i,
				PID:   os.Getpid(),
				RunID: req.RunID,
				Role:  roleBucket,
			}
			outcome.Acquired = true
			outcome.DeniedReason = ""
			return outcome, nil
		}

		time.Sleep(slotRetryDelay)
	}

	final := scanActiveSlots(slotsDir, req.RunsDir, req.RunID, false, includeVLLM)
	if ta := final.totalActive(); ta > outcome.ActiveTotal {
		outcome.ActiveTotal = ta
	}
	if ra := final.roleActive(roleBucket); ra > outcome.ActiveRole {
		outcome.ActiveRole = ra
	}
	if roleBucket == "builder" && outcome.ActiveRole >= roleCap {
		outcome.DeniedReason = SpilloverReasonBuilderCapReached
	} else if roleBucket == "reviewer" && outcome.ActiveRole >= roleCap {
		outcome.DeniedReason = SpilloverReasonReviewerCapReached
	} else {
		outcome.DeniedReason = SpilloverReasonCapReached
	}
	return outcome, nil
}

// AcquireLocalBasaltSlotWithRole enforces role-aware local-basalt slot
// acquisition (builder cap 2, reviewer cap 2, combined hard cap 4 by default)
// with optional queueing up to req.WaitTimeout when a slot is temporarily full.
func AcquireLocalBasaltSlotWithRole(req BasaltSlotRequest) (BasaltSlotOutcome, error) {
	totalCap := req.TotalCap
	if totalCap <= 0 {
		totalCap = config.DefaultLocalBasaltMaxConcurrent
	}
	roleBucket := NormalizeBasaltSlotRole(req.Role)
	roleCap := resolveRoleCap(roleBucket, totalCap, req.BuilderCap, req.ReviewerCap)

	slotsDir := LocalBasaltSlotsDir(req.RunsDir)
	if err := os.MkdirAll(slotsDir, 0o755); err != nil {
		return BasaltSlotOutcome{RoleBucket: roleBucket, TotalCap: totalCap, RoleCap: roleCap}, err
	}

	start := time.Now()
	outcome, err := tryAcquireSlotOnce(slotsDir, req, roleBucket, totalCap, roleCap)
	if err != nil || outcome.Acquired || req.WaitTimeout <= 0 {
		outcome.Waited = time.Since(start)
		return outcome, err
	}

	if req.OnWait != nil {
		req.OnWait(outcome)
	}
	poll := req.PollInterval
	if poll <= 0 {
		poll = defaultQueuePollInterval
	}
	deadline := start.Add(req.WaitTimeout)
	for {
		remaining := time.Until(deadline)
		if remaining <= 0 {
			outcome.Waited = time.Since(start)
			return outcome, nil
		}
		sleepFor := poll
		if remaining < sleepFor {
			sleepFor = remaining
		}
		time.Sleep(sleepFor)
		outcome, err = tryAcquireSlotOnce(slotsDir, req, roleBucket, totalCap, roleCap)
		if err != nil || outcome.Acquired {
			outcome.Waited = time.Since(start)
			return outcome, err
		}
	}
}

// AcquireLocalBasaltSlot claims one of the cap local-basalt slots for runID by
// creating slot-<n>.lock with O_EXCL, so the claim is atomic across processes.
// It is the backward-compatible untyped entry point (combined cap only).
func AcquireLocalBasaltSlot(runsDir, runID, model string, cap int) (lease *BasaltSlotLease, activeAtLaunch int, acquired bool, err error) {
	outcome, err := AcquireLocalBasaltSlotWithRole(BasaltSlotRequest{
		RunsDir:  runsDir,
		RunID:    runID,
		Model:    model,
		TotalCap: cap,
	})
	if err != nil {
		return nil, outcome.ActiveTotal, false, err
	}
	return outcome.Lease, outcome.ActiveTotal, outcome.Acquired, nil
}

// IsHeliumModel reports whether model names Gemini 4 Helium (any alias or
// effort-qualified agy model slug).
func IsHeliumModel(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	return m == "helium" || m == "gemini-helium" || m == "antigravity-helium" || strings.HasPrefix(m, "gemini-helium-")
}

// IsNeonModel reports whether model names Gemini 4 Neon (antigravity-pro or any
// gemini-4-neon alias / effort-qualified agy model slug). Explicit OpenRouter
// routes (e.g. OpenRouter/google/gemini-4-neon) return false.
func IsNeonModel(model string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	switch m {
	case "antigravity-pro", "gemini-4-neon",
		"gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh":
		return true
	}
	return false
}

// AntigravityQuotaSnapshot is the subset of ~/.claude/wolfeden-antigravity-quota.json
// inspected by the quota-aware Helium spillover gate.
type AntigravityQuotaSnapshot struct {
	FiveHourPct          *float64 `json:"five_hour_pct"`
	FiveHourRemainingPct *float64 `json:"five_hour_remaining_pct"`
	SevenDayPct          *float64 `json:"seven_day_pct"`
	SevenDayRemainingPct *float64 `json:"seven_day_remaining_pct"`
	AuthExpired          bool     `json:"auth_expired"`
	Source               string   `json:"source"`
}

// MaxUsedPct returns the highest valid utilization percentage from the 5h/7d
// fields (falling back to 100 - remaining when *_pct is absent).
func (s AntigravityQuotaSnapshot) MaxUsedPct() (float64, bool) {
	var vals []float64
	addPct := func(v float64) {
		if !math.IsNaN(v) && !math.IsInf(v, 0) {
			if v < 0 {
				v = 0
			} else if v > 100 {
				v = 100
			}
			vals = append(vals, v)
		}
	}
	if s.FiveHourPct != nil {
		addPct(*s.FiveHourPct)
	} else if s.FiveHourRemainingPct != nil {
		addPct(100.0 - *s.FiveHourRemainingPct)
	}
	if s.SevenDayPct != nil {
		addPct(*s.SevenDayPct)
	} else if s.SevenDayRemainingPct != nil {
		addPct(100.0 - *s.SevenDayRemainingPct)
	}
	if len(vals) == 0 {
		return 0, false
	}
	best := vals[0]
	for _, v := range vals[1:] {
		if v > best {
			best = v
		}
	}
	return best, true
}

// ReadAntigravityQuotaSnapshot reads WolfeDen's cached Antigravity quota file.
func ReadAntigravityQuotaSnapshot(path string) (AntigravityQuotaSnapshot, bool) {
	if strings.TrimSpace(path) == "" {
		return AntigravityQuotaSnapshot{}, false
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return AntigravityQuotaSnapshot{}, false
	}
	var snap AntigravityQuotaSnapshot
	if err := json.Unmarshal(b, &snap); err != nil {
		return AntigravityQuotaSnapshot{}, false
	}
	_, hasPct := snap.MaxUsedPct()
	return snap, hasPct || snap.AuthExpired
}

// HeliumSpilloverGateResult captures the quota-aware Helium spillover check.
type HeliumSpilloverGateResult struct {
	Eligible     bool
	Reason       string
	QuotaPct     *float64
	ThresholdPct float64
	AgyAvailable bool
}

// EvaluateHeliumSpilloverGate decides whether Gemini 4 Helium is eligible to
// absorb local-basalt spillover ahead of OpenRouter:
//  1. `agy` CLI must be available (`paths.AgyCmd != ""`).
//  2. Antigravity must not be marked exhausted in Low-Spend config.
//  3. Cached Antigravity quota (or WOLFE_ANTIGRAVITY_QUOTA_PCT) must be
//     strictly below capCfg.AntigravitySpilloverMaxPct (default 95%) and not
//     marked auth_expired.
func EvaluateHeliumSpilloverGate(paths config.Paths, capCfg config.LocalBasaltCapConfig, lowSpend config.LowSpendConfig) HeliumSpilloverGateResult {
	threshold := capCfg.AntigravitySpilloverMaxPct
	if threshold <= 0 || threshold > 100 || math.IsNaN(threshold) {
		threshold = config.DefaultAntigravitySpilloverMaxPct
	}
	if strings.TrimSpace(paths.AgyCmd) == "" {
		return HeliumSpilloverGateResult{
			Eligible:     false,
			Reason:       SpilloverSkipReasonAgyUnavailable,
			ThresholdPct: threshold,
			AgyAvailable: false,
		}
	}
	for _, plat := range lowSpend.ExhaustedPlatforms {
		if strings.EqualFold(strings.TrimSpace(plat), "antigravity") {
			full := 100.0
			return HeliumSpilloverGateResult{
				Eligible:     false,
				Reason:       SpilloverSkipReasonQuotaExhausted,
				QuotaPct:     &full,
				ThresholdPct: threshold,
				AgyAvailable: true,
			}
		}
	}
	if rawEnv := strings.TrimSpace(os.Getenv("WOLFE_ANTIGRAVITY_QUOTA_PCT")); rawEnv != "" {
		if v, err := strconv.ParseFloat(rawEnv, 64); err == nil && !math.IsNaN(v) && !math.IsInf(v, 0) {
			if v < 0 {
				v = 0
			} else if v > 100 {
				v = 100
			}
			pct := v
			if pct >= threshold {
				return HeliumSpilloverGateResult{
					Eligible:     false,
					Reason:       SpilloverSkipReasonQuotaExhausted,
					QuotaPct:     &pct,
					ThresholdPct: threshold,
					AgyAvailable: true,
				}
			}
			return HeliumSpilloverGateResult{
				Eligible:     true,
				QuotaPct:     &pct,
				ThresholdPct: threshold,
				AgyAvailable: true,
			}
		}
	}
	if snap, ok := ReadAntigravityQuotaSnapshot(paths.AntigravityQuotaCfg); ok {
		var pctPtr *float64
		if v, has := snap.MaxUsedPct(); has {
			cp := v
			pctPtr = &cp
		}
		if snap.AuthExpired {
			return HeliumSpilloverGateResult{
				Eligible:     false,
				Reason:       SpilloverSkipReasonAuthExpired,
				QuotaPct:     pctPtr,
				ThresholdPct: threshold,
				AgyAvailable: true,
			}
		}
		if pctPtr != nil && *pctPtr >= threshold {
			return HeliumSpilloverGateResult{
				Eligible:     false,
				Reason:       SpilloverSkipReasonQuotaExhausted,
				QuotaPct:     pctPtr,
				ThresholdPct: threshold,
				AgyAvailable: true,
			}
		}
		return HeliumSpilloverGateResult{
			Eligible:     true,
			QuotaPct:     pctPtr,
			ThresholdPct: threshold,
			AgyAvailable: true,
		}
	}
	return HeliumSpilloverGateResult{
		Eligible:     true,
		ThresholdPct: threshold,
		AgyAvailable: true,
	}
}

// SelectQuotaAwareSpilloverChain filters a spillover chain with the Antigravity
// quota & CLI gate so exhausted/unavailable native Antigravity models (Helium
// or Neon) fall through cleanly to OpenRouter (qwen4 -> deepseek -> glm)
// without failing hard.
func SelectQuotaAwareSpilloverChain(chain []string, paths config.Paths, capCfg config.LocalBasaltCapConfig, lowSpend config.LowSpendConfig) (selectedChain []string, skipped []string, skipReason string, gate HeliumSpilloverGateResult) {
	hasNativeAgy := false
	for _, m := range chain {
		if IsNativeAgyModel(m) {
			hasNativeAgy = true
			break
		}
	}
	if !hasNativeAgy {
		return chain, nil, "", HeliumSpilloverGateResult{Eligible: true}
	}
	gate = EvaluateHeliumSpilloverGate(paths, capCfg, lowSpend)
	if gate.Eligible {
		return chain, nil, "", gate
	}
	for _, m := range chain {
		if IsNativeAgyModel(m) {
			skipped = append(skipped, m)
		} else {
			selectedChain = append(selectedChain, m)
		}
	}
	if len(selectedChain) == 0 {
		selectedChain = append([]string{}, config.DefaultCloudFallbackChain...)
	}
	return selectedChain, skipped, gate.Reason, gate
}
