package runner

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// PupGuardCode identifies which storm-guard rule blocked a Pup launch.
const (
	PupGuardCodeDuplicateSpawn = "duplicate_pup_spawn_blocked"
	PupGuardCodeMaxPupsPerBeta = "max_pups_per_beta_exceeded"
	PupGuardCodeMaxTotalAgents = "max_total_active_agents_exceeded"
)

// pupGuardDirName is the shared cross-process guard directory inside runs/.
const pupGuardDirName = ".pup-guard"

// DefaultPidlessStaleTimeout is the staleness horizon for running metas with
// pid == 0 / null (warm-pool or agy_cli runs) that have stopped updating.
const DefaultPidlessStaleTimeout = 30 * time.Minute

var inProcessPupGuardMu sync.Mutex

// PupGuardError is returned when AcquirePupGuard rejects a Pup spawn.
type PupGuardError struct {
	Code          string
	ParentID      string
	ExistingRunID string
	ActiveCount   int
	Limit         int
	ActiveRunIDs  []string
	Message       string
}

func (e *PupGuardError) Error() string {
	return e.Message
}

// PupGuardLease represents an active cross-process Pup guard marker in
// <runsDir>/.pup-guard/<run_id>.json. Release is nil-safe and idempotent.
type PupGuardLease struct {
	Path  string
	RunID string
	PID   int

	once sync.Once
}

// Release removes the marker file owned by this Pup run.
func (l *PupGuardLease) Release() {
	if l == nil || l.Path == "" {
		return
	}
	l.once.Do(func() {
		b, err := os.ReadFile(l.Path)
		if err != nil {
			return
		}
		var m pupGuardMarker
		if json.Unmarshal(b, &m) != nil {
			return
		}
		if m.RunID != l.RunID || m.PID != l.PID {
			return
		}
		_ = os.Remove(l.Path)
	})
}

// PupGuardRequest configures one storm-guard check prior to launching a Pup.
type PupGuardRequest struct {
	RunsDir              string
	RunID                string
	ParentID             string
	Role                 string
	Label                string
	Prompt               string
	MaxPupsPerBeta       int
	MaxTotalActiveAgents int
	DedupeWindow         time.Duration
	PidlessStaleTimeout  time.Duration
	AllowDuplicate       bool
	Force                bool
}

type pupGuardMarker struct {
	RunID           string `json:"run_id"`
	ParentID        string `json:"parent_id"`
	ParentKey       string `json:"parent_key"`
	Role            string `json:"role"`
	Label           string `json:"label"`
	NormalizedLabel string `json:"normalized_label"`
	LabelExplicit   bool   `json:"label_explicit"`
	TaskHash        string `json:"task_hash"`
	PID             int    `json:"pid"`
	Source          string `json:"source,omitempty"`
	CreatedAt       string `json:"created_at"`
}

type pupGuardMeta struct {
	RunID           string                 `json:"run_id"`
	Label           string                 `json:"label"`
	ParentID        *string                `json:"parent_id"`
	ParentSessionID *string                `json:"parent_session_id"`
	Role            *string                `json:"role"`
	Tier            string                 `json:"tier"`
	Status          string                 `json:"status"`
	PID             int                    `json:"pid"`
	FinishedAt      *string                `json:"finished_at"`
	Archived        bool                   `json:"archived"`
	ArchivedAt      *string                `json:"archived_at"`
	ExitCode        *int                   `json:"exit_code"`
	Usage           map[string]interface{} `json:"usage"`
	TaskHash        string                 `json:"task_hash"`
	LabelExplicit   *bool                  `json:"label_explicit"`
	StartedAt       string                 `json:"started_at"`
	UpdatedAt       string                 `json:"updated_at"`
}

type activePupEntry struct {
	RunID           string
	ParentID        string
	ParentKey       string
	Role            string
	NormalizedLabel string
	LabelExplicit   bool
	TaskHash        string
	IsPup           bool
}

// NormalizeParentID strips whitespace and an optional "harness:" prefix, then
// lowercases, so "harness:<run_id>" and bare "<run_id>" compare equal across
// WolfeDen server.py and howl.
func NormalizeParentID(parentID string) string {
	s := strings.TrimSpace(parentID)
	if s == "" {
		return ""
	}
	if len(s) >= len("harness:") && strings.EqualFold(s[:len("harness:")], "harness:") {
		s = strings.TrimSpace(s[len("harness:"):])
	}
	return strings.ToLower(s)
}

// NormalizePupLabel collapses whitespace and lowercases a Pup label.
func NormalizePupLabel(label string) string {
	return strings.ToLower(strings.Join(strings.Fields(label), " "))
}

// DeriveEffectivePupLabel returns (normalizedLabel, labelExplicit). When label
// is non-empty, labelExplicit is true; otherwise it derives the first 60
// characters of the whitespace-collapsed prompt to match runner.Run and server.py.
func DeriveEffectivePupLabel(label, prompt string) (string, bool) {
	trimmed := strings.TrimSpace(label)
	if trimmed != "" {
		return NormalizePupLabel(trimmed), true
	}
	oneLine := strings.Join(strings.Fields(prompt), " ")
	if len(oneLine) > 60 {
		oneLine = oneLine[:60]
	}
	return NormalizePupLabel(oneLine), false
}

// ComputePupTaskHash returns a stable 16-hex-char SHA-256 prefix of the
// whitespace-normalized, lowercased task prompt (matching pup_guard.py).
func ComputePupTaskHash(prompt string) string {
	norm := strings.ToLower(strings.Join(strings.Fields(prompt), " "))
	if norm == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(norm))
	return hex.EncodeToString(sum[:])[:16]
}

// IsPupRole reports whether a role represents a Pup (builder or reviewer), as
// opposed to a top-level Alpha/Beta/Manager/Den-Lead seat.
func IsPupRole(role string) bool {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "alpha", "beta", "den_lead", "wolfe", "manager":
		return false
	default:
		return true
	}
}

// IsBuilderPupRole reports whether a role counts toward max_pups_per_beta
// (excludes distinct "reviewer" Pups and non-Pup seats).
func IsBuilderPupRole(role string) bool {
	switch strings.ToLower(strings.TrimSpace(role)) {
	case "", "pup", "worker", "builder":
		return true
	default:
		return false
	}
}

func pupGuardDir(runsDir string) string {
	return filepath.Join(runsDir, pupGuardDirName)
}

func metaHasTerminalUsage(usage map[string]interface{}) bool {
	if len(usage) == 0 {
		return false
	}
	if sub, ok := usage["subtype"].(string); ok {
		switch strings.ToLower(strings.TrimSpace(sub)) {
		case "success", "error_max_turns", "error_during_execution", "error_max_budget_usd":
			return true
		}
	}
	if _, ok := usage["is_error"]; ok {
		return true
	}
	return false
}

func parseMetaTimestamp(raw string) (time.Time, bool) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return time.Time{}, false
	}
	if ts, err := time.Parse(time.RFC3339Nano, s); err == nil {
		return ts, true
	}
	if ts, err := time.Parse(time.RFC3339, s); err == nil {
		return ts, true
	}
	return time.Time{}, false
}

func isPupMetaActivelyRunning(m pupGuardMeta, now time.Time, pidlessStaleTimeout time.Duration) bool {
	if !strings.EqualFold(strings.TrimSpace(m.Status), "running") {
		return false
	}
	if m.FinishedAt != nil && strings.TrimSpace(*m.FinishedAt) != "" {
		return false
	}
	if m.Archived || (m.ArchivedAt != nil && strings.TrimSpace(*m.ArchivedAt) != "") {
		return false
	}
	if m.ExitCode != nil && metaHasTerminalUsage(m.Usage) {
		return false
	}
	if m.PID > 0 {
		return isPIDAlive(m.PID)
	}
	// No live OS PID to probe (e.g. warm-pool or agy_cli meta with pid: null):
	// treat stale metas as orphaned so they cannot wedge slots indefinitely.
	if pidlessStaleTimeout > 0 {
		ts, ok := parseMetaTimestamp(m.UpdatedAt)
		if !ok {
			ts, ok = parseMetaTimestamp(m.StartedAt)
		}
		if ok && now.Sub(ts) > pidlessStaleTimeout {
			return false
		}
	}
	return true
}

func metaParentRaw(m pupGuardMeta) string {
	if m.ParentID != nil && strings.TrimSpace(*m.ParentID) != "" {
		return strings.TrimSpace(*m.ParentID)
	}
	if m.ParentSessionID != nil && strings.TrimSpace(*m.ParentSessionID) != "" {
		return strings.TrimSpace(*m.ParentSessionID)
	}
	return ""
}

func metaRoleRaw(m pupGuardMeta) string {
	if m.Role != nil && strings.TrimSpace(*m.Role) != "" {
		return strings.ToLower(strings.TrimSpace(*m.Role))
	}
	if strings.TrimSpace(m.Tier) != "" {
		return strings.ToLower(strings.TrimSpace(m.Tier))
	}
	return "pup"
}

func acquirePupGuardLock(guardDir string) func() {
	lockPath := filepath.Join(guardDir, ".guard.lock")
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
		stale := false
		if b, rerr := os.ReadFile(lockPath); rerr == nil {
			var p claimLockPayload
			if json.Unmarshal(b, &p) == nil && p.PID > 0 && !isPIDAlive(p.PID) {
				stale = true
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
			return func() {}
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func scanActivePups(runsDir, selfRunID string, dedupeWindow, pidlessStaleTimeout time.Duration) map[string]*activePupEntry {
	allMetas := map[string]bool{}
	active := map[string]*activePupEntry{}
	now := time.Now().UTC()

	if entries, err := os.ReadDir(runsDir); err == nil {
		for _, de := range entries {
			name := de.Name()
			if de.IsDir() || !strings.HasSuffix(name, ".meta.json") {
				continue
			}
			b, rerr := os.ReadFile(filepath.Join(runsDir, name))
			if rerr != nil {
				continue
			}
			var m pupGuardMeta
			if json.Unmarshal(b, &m) != nil {
				continue
			}
			runID := strings.TrimSpace(m.RunID)
			if runID == "" {
				runID = strings.TrimSuffix(name, ".meta.json")
			}
			if runID == "" || runID == selfRunID {
				continue
			}
			key := strings.ToLower(runID)
			allMetas[key] = true
			if !isPupMetaActivelyRunning(m, now, pidlessStaleTimeout) {
				continue
			}
			parentRaw := metaParentRaw(m)
			role := metaRoleRaw(m)
			labelExp := true
			if m.LabelExplicit != nil {
				labelExp = *m.LabelExplicit
			}
			active[key] = &activePupEntry{
				RunID:           runID,
				ParentID:        parentRaw,
				ParentKey:       NormalizeParentID(parentRaw),
				Role:            role,
				NormalizedLabel: NormalizePupLabel(m.Label),
				LabelExplicit:   labelExp,
				TaskHash:        strings.ToLower(strings.TrimSpace(m.TaskHash)),
				IsPup:           IsPupRole(role),
			}
		}
	}

	gdir := pupGuardDir(runsDir)
	grace := dedupeWindow
	if grace < 10*time.Second {
		grace = 10 * time.Second
	}
	if entries, err := os.ReadDir(gdir); err == nil {
		for _, de := range entries {
			name := de.Name()
			if de.IsDir() || strings.HasPrefix(name, ".") || !strings.HasSuffix(name, ".json") {
				continue
			}
			path := filepath.Join(gdir, name)
			b, rerr := os.ReadFile(path)
			if rerr != nil {
				continue
			}
			var m pupGuardMarker
			if json.Unmarshal(b, &m) != nil {
				continue
			}
			runID := strings.TrimSpace(m.RunID)
			if runID == "" || runID == selfRunID {
				continue
			}
			key := strings.ToLower(runID)
			if allMetas[key] {
				if cur, ok := active[key]; ok {
					if cur.TaskHash == "" && strings.TrimSpace(m.TaskHash) != "" {
						cur.TaskHash = strings.ToLower(strings.TrimSpace(m.TaskHash))
					}
					cur.LabelExplicit = m.LabelExplicit
					if cur.NormalizedLabel == "" && strings.TrimSpace(m.NormalizedLabel) != "" {
						cur.NormalizedLabel = NormalizePupLabel(m.NormalizedLabel)
					}
				} else {
					// Run meta exists and is terminal: reap stale marker.
					_ = os.Remove(path)
				}
				continue
			}
			// No meta file yet: verify PID liveness & marker age.
			if m.PID > 0 && !isPIDAlive(m.PID) {
				_ = os.Remove(path)
				continue
			}
			if m.CreatedAt != "" {
				if ts, perr := time.Parse(time.RFC3339Nano, m.CreatedAt); perr == nil {
					if time.Since(ts) > grace {
						_ = os.Remove(path)
						continue
					}
				}
			}
			parentKey := NormalizeParentID(m.ParentID)
			if parentKey == "" {
				parentKey = strings.ToLower(strings.TrimSpace(m.ParentKey))
			}
			role := strings.ToLower(strings.TrimSpace(m.Role))
			if role == "" {
				role = "pup"
			}
			normLabel := NormalizePupLabel(m.NormalizedLabel)
			if normLabel == "" {
				normLabel = NormalizePupLabel(m.Label)
			}
			active[key] = &activePupEntry{
				RunID:           runID,
				ParentID:        strings.TrimSpace(m.ParentID),
				ParentKey:       parentKey,
				Role:            role,
				NormalizedLabel: normLabel,
				LabelExplicit:   m.LabelExplicit,
				TaskHash:        strings.ToLower(strings.TrimSpace(m.TaskHash)),
				IsPup:           IsPupRole(role),
			}
		}
	}

	return active
}

func isDuplicatePupEntry(incomingNormLabel string, incomingLabelExplicit bool, incomingTaskHash string, ex *activePupEntry) bool {
	if incomingTaskHash != "" && ex.TaskHash != "" {
		if incomingTaskHash == ex.TaskHash {
			return true
		}
		if incomingLabelExplicit && incomingNormLabel != "" && ex.NormalizedLabel != "" && incomingNormLabel == ex.NormalizedLabel {
			return true
		}
		return false
	}
	if incomingNormLabel != "" && ex.NormalizedLabel != "" && incomingNormLabel == ex.NormalizedLabel {
		return true
	}
	return false
}

func writePupGuardMarkerAtomic(gdir string, marker pupGuardMarker) (string, error) {
	if err := os.MkdirAll(gdir, 0o755); err != nil {
		return "", err
	}
	target := filepath.Join(gdir, marker.RunID+".json")
	tmp := filepath.Join(gdir, fmt.Sprintf(".%s.%d.tmp", marker.RunID, time.Now().UnixNano()))
	b, err := json.MarshalIndent(marker, "", "  ")
	if err != nil {
		return "", err
	}
	if err := os.WriteFile(tmp, append(b, '\n'), 0o644); err != nil {
		return "", err
	}
	if err := os.Rename(tmp, target); err != nil {
		_ = os.Remove(tmp)
		return "", err
	}
	return target, nil
}

// AcquirePupGuard enforces duplicate-Pup storm blocking, max_pups_per_beta,
// and max_total_active_agents before `howl run` spawns a child Pup when
// ParentID is set. On success it writes a cross-process marker and returns a
// lease whose Release method cleans it up on exit.
func AcquirePupGuard(req PupGuardRequest) (*PupGuardLease, error) {
	parentRaw := strings.TrimSpace(req.ParentID)
	parentKey := NormalizeParentID(parentRaw)
	if parentKey == "" || !IsPupRole(req.Role) {
		return nil, nil
	}

	maxPups := req.MaxPupsPerBeta
	if maxPups <= 0 {
		maxPups = config.DefaultMaxPupsPerBeta
	}
	maxTotal := req.MaxTotalActiveAgents
	if maxTotal <= 0 {
		maxTotal = config.DefaultMaxTotalActiveAgents
	}
	dedupeWindow := req.DedupeWindow
	if dedupeWindow <= 0 {
		dedupeWindow = time.Duration(config.DefaultPupDedupeWindowSeconds) * time.Second
	}
	pidlessStale := req.PidlessStaleTimeout
	if pidlessStale <= 0 {
		pidlessStale = DefaultPidlessStaleTimeout
	}

	normLabel, labelExplicit := DeriveEffectivePupLabel(req.Label, req.Prompt)
	taskHash := ComputePupTaskHash(req.Prompt)
	role := strings.ToLower(strings.TrimSpace(req.Role))
	if role == "" {
		role = "pup"
	}

	gdir := pupGuardDir(req.RunsDir)
	if err := os.MkdirAll(gdir, 0o755); err != nil {
		return nil, fmt.Errorf("create pup-guard dir: %w", err)
	}

	inProcessPupGuardMu.Lock()
	defer inProcessPupGuardMu.Unlock()

	releaseLock := acquirePupGuardLock(gdir)
	defer releaseLock()

	active := scanActivePups(req.RunsDir, req.RunID, dedupeWindow, pidlessStale)

	// Collect active entries in deterministic order for reproducible errors.
	keys := make([]string, 0, len(active))
	for k := range active {
		keys = append(keys, k)
	}
	sort.Strings(keys)

	// 1. Duplicate active sibling Pup check.
	if !req.Force && !req.AllowDuplicate {
		for _, k := range keys {
			ex := active[k]
			if !ex.IsPup || ex.ParentKey != parentKey {
				continue
			}
			if isDuplicatePupEntry(normLabel, labelExplicit, taskHash, ex) {
				return nil, &PupGuardError{
					Code:          PupGuardCodeDuplicateSpawn,
					ParentID:      parentRaw,
					ExistingRunID: ex.RunID,
					Message: fmt.Sprintf(
						"[pup-storm-guard] %s: sibling Pup %s under parent %s with the same label/task is already running. Wait for %s to finish, or pass --allow-duplicate / --force to override.",
						PupGuardCodeDuplicateSpawn, ex.RunID, parentRaw, ex.RunID,
					),
				}
			}
		}
	}

	// 2. Per-Beta concurrent Builder Pup cap (excludes distinct role == "reviewer").
	if !req.Force && IsBuilderPupRole(role) {
		var siblingBuilderIDs []string
		for _, k := range keys {
			ex := active[k]
			if ex.IsPup && ex.ParentKey == parentKey && IsBuilderPupRole(ex.Role) {
				siblingBuilderIDs = append(siblingBuilderIDs, ex.RunID)
			}
		}
		if len(siblingBuilderIDs) >= maxPups {
			return nil, &PupGuardError{
				Code:         PupGuardCodeMaxPupsPerBeta,
				ParentID:     parentRaw,
				ActiveCount:  len(siblingBuilderIDs),
				Limit:        maxPups,
				ActiveRunIDs: siblingBuilderIDs,
				Message: fmt.Sprintf(
					"[pup-storm-guard] %s: parent %s already has %d/%d active sibling Builder Pups running (%s). Wait for a running Pup to finish before spawning another, or pass --force to override.",
					PupGuardCodeMaxPupsPerBeta, parentRaw, len(siblingBuilderIDs), maxPups, strings.Join(siblingBuilderIDs, ", "),
				),
			}
		}
	}

	// 3. Local runs/-scoped max_total_active_agents ceiling across live runs.
	// Note: howl scans runs/*.meta.json and runs/.pup-guard/ (it does not see
	// external Claude/Antigravity desktop seats, which WolfeDen server.py counts
	// via _list_sessions on POST /api/runs/launch).
	if !req.Force && len(active) >= maxTotal {
		return nil, &PupGuardError{
			Code:        PupGuardCodeMaxTotalAgents,
			ParentID:    parentRaw,
			ActiveCount: len(active),
			Limit:       maxTotal,
			Message: fmt.Sprintf(
				"[pup-storm-guard] %s: %d/%d active runs already running in runs/. Wait for running Pups to finish before spawning another, or pass --force to override.",
				PupGuardCodeMaxTotalAgents, len(active), maxTotal,
			),
		}
	}

	marker := pupGuardMarker{
		RunID:           req.RunID,
		ParentID:        parentRaw,
		ParentKey:       parentKey,
		Role:            role,
		Label:           req.Label,
		NormalizedLabel: normLabel,
		LabelExplicit:   labelExplicit,
		TaskHash:        taskHash,
		PID:             os.Getpid(),
		Source:          "howl",
		CreatedAt:       isoNow(),
	}
	markerPath, err := writePupGuardMarkerAtomic(gdir, marker)
	if err != nil {
		return nil, fmt.Errorf("write pup-guard marker: %w", err)
	}
	return &PupGuardLease{
		Path:  markerPath,
		RunID: req.RunID,
		PID:   marker.PID,
	}, nil
}
