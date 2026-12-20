package runner

import (
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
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

// LocalBasaltSlotsDir is where cross-process local-basalt slot locks live,
// beside the run metas in the shared runs directory.
func LocalBasaltSlotsDir(runsDir string) string {
	return filepath.Join(runsDir, ".local-basalt-slots")
}

// BasaltSlotEntry is the on-disk payload of one slot lock file: who holds the
// slot, for which run, on which model, and since when.
type BasaltSlotEntry struct {
	Slot       int    `json:"slot"`
	PID        int    `json:"pid"`
	RunID      string `json:"run_id"`
	Model      string `json:"model"`
	AcquiredAt string `json:"acquired_at"`
}

// BasaltSlotLease is a held local-basalt slot. Releasing it removes the lock
// file so the next run can take the slot; Release is nil-safe and idempotent.
type BasaltSlotLease struct {
	Path  string
	Slot  int
	PID   int
	RunID string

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

// slotScan is the outcome of one pass over the runs directory: how many slots
// are effectively occupied, and which run ids hold a parsed lock.
type slotScan struct {
	liveCount      int
	externalActive int
	liveRunIDs     map[string]bool
	liveSlots      []BasaltSlotEntry
}

// scanActiveSlots counts the live local-basalt contenders, reaping stale locks
// as it goes. belongTo is the run id of the caller, so its own legacy meta is
// never counted as an external run.
func scanActiveSlots(slotsDir, runsDir, belongTo string) slotScan {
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
					reapStaleLock(path)
					continue
				}
				scan.liveCount++
				scan.liveSlots = append(scan.liveSlots, entry)
				if entry.RunID != "" {
					scan.liveRunIDs[entry.RunID] = true
				}
				continue
			}
			// Unparseable lock: a contender mid-write while fresh, otherwise
			// stale or corrupt garbage to reap.
			if serr == nil && info != nil && time.Since(info.ModTime()) < slotWriteGrace {
				scan.liveCount++
				continue
			}
			reapStaleLock(path)
		}
	}

	scan.externalActive = countLegacyActiveRuns(runsDir, belongTo, scan.liveRunIDs)
	return scan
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

// legacyRunMeta is the subset of a run meta needed to spot a local-basalt run
// that never held a slot lock (an older howl, or a run started outside the cap).
type legacyRunMeta struct {
	RunID         string `json:"run_id"`
	Model         string `json:"model"`
	ResolvedModel string `json:"resolved_model"`
	Status        string `json:"status"`
	PID           int    `json:"pid"`
}

// countLegacyActiveRuns counts already-running local-basalt runs recorded in
// run metas but holding no slot lock, so a mixed fleet still respects the cap.
// A run whose id is already known from a slot lock is never double-counted.
func countLegacyActiveRuns(runsDir, belongTo string, liveRunIDs map[string]bool) int {
	entries, err := os.ReadDir(runsDir)
	if err != nil {
		return 0
	}
	count := 0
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
		if ModelPlatform(m.Model) != "local-basalt" && ModelPlatform(m.ResolvedModel) != "local-basalt" {
			continue
		}
		if m.RunID == "" || m.RunID == belongTo || liveRunIDs[m.RunID] {
			continue
		}
		if m.PID > 0 && isPIDAlive(m.PID) {
			count++
		}
	}
	return count
}

// AcquireLocalBasaltSlot claims one of the cap local-basalt slots for runID by
// creating slot-<n>.lock with O_EXCL, so the claim is atomic across processes.
// It returns the lease, how many local-basalt runs were active at launch, and
// whether a slot was won; a nil lease with acquired false means the cap is
// reached and the caller should spill over. stale dead-PID locks are reaped on
// the way, so a crashed Pup never permanently consumes a slot.
func AcquireLocalBasaltSlot(runsDir, runID, model string, cap int) (lease *BasaltSlotLease, activeAtLaunch int, acquired bool, err error) {
	if cap <= 0 {
		cap = config.DefaultLocalBasaltMaxConcurrent
	}
	slotsDir := LocalBasaltSlotsDir(runsDir)
	if err := os.MkdirAll(slotsDir, 0o755); err != nil {
		return nil, 0, false, err
	}

	var lastActive int
	for attempt := 0; attempt < acquireAttempts; attempt++ {
		scan := scanActiveSlots(slotsDir, runsDir, runID)
		totalActive := scan.liveCount + scan.externalActive
		lastActive = totalActive

		if totalActive >= cap {
			return nil, totalActive, false, nil
		}

		// Slots run 1..(cap - externalActive), so external runs never push a
		// lucky new claimant past the cap.
		maxSlotIdx := cap - scan.externalActive
		for i := 1; i <= maxSlotIdx; i++ {
			slotPath := filepath.Join(slotsDir, fmt.Sprintf("slot-%d.lock", i))
			f, ferr := os.OpenFile(slotPath, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
			if errors.Is(ferr, os.ErrExist) {
				continue
			}
			if ferr != nil {
				return nil, totalActive, false, ferr
			}
			entry := BasaltSlotEntry{
				Slot:       i,
				PID:        os.Getpid(),
				RunID:      runID,
				Model:      model,
				AcquiredAt: isoNow(),
			}
			b, merr := json.Marshal(entry)
			if merr != nil {
				_ = f.Close()
				_ = os.Remove(slotPath)
				return nil, totalActive, false, merr
			}
			if _, werr := f.Write(append(b, '\n')); werr != nil {
				_ = f.Close()
				_ = os.Remove(slotPath)
				return nil, totalActive, false, werr
			}
			if cerr := f.Close(); cerr != nil {
				_ = os.Remove(slotPath)
				return nil, totalActive, false, cerr
			}
			return &BasaltSlotLease{Path: slotPath, Slot: i, PID: os.Getpid(), RunID: runID}, totalActive, true, nil
		}

		// Every in-range slot existed: pause briefly so the next scan sees a
		// released/reaped slot (or a risen count) instead of spinning.
		time.Sleep(slotRetryDelay)
	}

	// Retries exhausted: report the freshest count so the caller's spillover
	// telemetry is accurate.
	final := scanActiveSlots(slotsDir, runsDir, runID)
	finalActive := final.liveCount + final.externalActive
	if finalActive > lastActive {
		lastActive = finalActive
	}
	return nil, lastActive, false, nil
}
