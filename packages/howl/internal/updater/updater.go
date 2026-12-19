package updater

import (
	"bytes"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/installer"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/procutil"
)

// SemVer captures X.Y.Z[-beta.N].
type SemVer struct {
	Major int
	Minor int
	Patch int
	Beta  *int
}

var semverRe = regexp.MustCompile(`^[vV]?(\d+)\.(\d+)\.(\d+)(?:-beta\.(\d+))?$`)

// ParseSemVer parses vX.Y.Z or X.Y.Z-beta.N.
func ParseSemVer(raw string) (SemVer, bool) {
	m := semverRe.FindStringSubmatch(strings.TrimSpace(raw))
	if len(m) == 0 {
		return SemVer{}, false
	}
	maj, _ := strconv.Atoi(m[1])
	min, _ := strconv.Atoi(m[2])
	pat, _ := strconv.Atoi(m[3])
	sv := SemVer{Major: maj, Minor: min, Patch: pat}
	if m[4] != "" {
		b, _ := strconv.Atoi(m[4])
		sv.Beta = &b
	}
	return sv, true
}

func (s SemVer) String() string {
	base := fmt.Sprintf("%d.%d.%d", s.Major, s.Minor, s.Patch)
	if s.Beta != nil {
		return fmt.Sprintf("%s-beta.%d", base, *s.Beta)
	}
	return base
}

// Compare returns 1 if a > b, -1 if a < b, 0 if equal.
func Compare(a, b SemVer) int {
	if a.Major != b.Major {
		if a.Major > b.Major {
			return 1
		}
		return -1
	}
	if a.Minor != b.Minor {
		if a.Minor > b.Minor {
			return 1
		}
		return -1
	}
	if a.Patch != b.Patch {
		if a.Patch > b.Patch {
			return 1
		}
		return -1
	}
	aRel, bRel := a.Beta == nil, b.Beta == nil
	if aRel != bRel {
		if aRel {
			return 1
		}
		return -1
	}
	if a.Beta != nil && b.Beta != nil && *a.Beta != *b.Beta {
		if *a.Beta > *b.Beta {
			return 1
		}
		return -1
	}
	return 0
}

// Status reports current & available WolfePack versions for a channel.
type Status struct {
	OK               bool   `json:"ok"`
	Channel          string `json:"channel"`
	CurrentVersion   string `json:"current_version"`
	TargetVersion    string `json:"target_version,omitempty"`
	TargetTag        string `json:"target_tag,omitempty"`
	UpdateAvailable  bool   `json:"update_available"`
	Applied          bool   `json:"applied"`
	DirtyTree        bool   `json:"dirty_tree"`
	Branch           string `json:"branch,omitempty"`
	Detail           string `json:"detail"`
	SkillSynced      bool   `json:"skill_synced,omitempty"`
}

// ResolveChannel picks CLI override or wolfeden.json update_channel, defaulting to "stable".
func ResolveChannel(paths config.Paths, override string) (string, error) {
	if strings.TrimSpace(override) != "" {
		ch := strings.ToLower(strings.TrimSpace(override))
		for _, okCh := range config.UpdateChannels {
			if ch == okCh {
				return ch, nil
			}
		}
		return "", fmt.Errorf("invalid channel %q: expected stable, beta, or latest", override)
	}
	raw, _ := config.LoadWolfedenRaw(paths.WolfedenCfg)
	if s, ok := raw["update_channel"].(string); ok {
		ch := strings.ToLower(strings.TrimSpace(s))
		for _, okCh := range config.UpdateChannels {
			if ch == okCh {
				return ch, nil
			}
		}
	}
	return "stable", nil
}

// CheckOrApply checks (or safely fast-forwards) the local WolfePack repo on the chosen channel.
func CheckOrApply(paths config.Paths, channelOverride string, apply bool, fetchRemote bool) (Status, error) {
	ch, err := ResolveChannel(paths, channelOverride)
	if err != nil {
		return Status{}, err
	}
	if paths.RepoRoot == "" {
		return Status{OK: false, Channel: ch, Detail: "wolfepack repo root not found"}, fmt.Errorf("wolfepack repo root not found")
	}

	curVer := readVersion(paths.RepoRoot)
	curSV, hasCurSV := ParseSemVer(curVer)

	_, branch, _ := git(paths.RepoRoot, "rev-parse", "--abbrev-ref", "HEAD")
	rcSt, porcelain, _ := git(paths.RepoRoot, "status", "--porcelain")
	dirty := rcSt == 0 && strings.TrimSpace(porcelain) != ""

	st := Status{
		OK:             true,
		Channel:        ch,
		CurrentVersion: curVer,
		Branch:         branch,
		DirtyTree:      dirty,
	}

	if fetchRemote {
		if rc, _, errStr := git(paths.RepoRoot, "fetch", "--tags", "origin"); rc != 0 {
			st.Detail = fmt.Sprintf("could not fetch origin (%s); checking local state", errStr)
		}
	}

	if ch == "latest" {
		_, localSHA, _ := git(paths.RepoRoot, "rev-parse", "--short", "HEAD")
		rcOrig, origSHA, _ := git(paths.RepoRoot, "rev-parse", "--short", "origin/main")
		if rcOrig != 0 {
			st.Detail = "origin/main not available locally"
			return st, nil
		}
		_, aheadBehind, _ := git(paths.RepoRoot, "rev-list", "--count", "HEAD..origin/main")
		behind := strings.TrimSpace(aheadBehind)
		st.UpdateAvailable = behind != "" && behind != "0"
		st.TargetTag = origSHA
		if !apply {
			if st.UpdateAvailable {
				st.Detail = fmt.Sprintf("origin/main is %s commit(s) ahead (%s -> %s)", behind, localSHA, origSHA)
			} else {
				st.Detail = fmt.Sprintf("up to date on main (%s)", localSHA)
			}
			return st, nil
		}
		if dirty {
			st.OK = false
			st.Detail = "working tree has local changes; commit or set aside changes before updating"
			return st, nil
		}
		if !st.UpdateAvailable {
			st.Detail = fmt.Sprintf("already at latest origin/main (%s)", localSHA)
			return st, nil
		}
		if branch != "main" {
			st.OK = false
			st.Detail = fmt.Sprintf("on branch %q; switch to main or use stable/beta channel", branch)
			return st, nil
		}
		if rc, _, errStr := git(paths.RepoRoot, "merge", "--ff-only", "origin/main"); rc != 0 {
			st.OK = false
			st.Detail = "fast-forward failed: " + errStr
			return st, nil
		}
		st.Applied = true
		st.CurrentVersion = readVersion(paths.RepoRoot)
		st.Detail = fmt.Sprintf("fast-forwarded main to %s", origSHA)
		rep, err := installer.Run(installer.Options{SrcRepo: paths.RepoRoot, ClaudeHome: paths.ClaudeHome, Only: "skills"})
		if err == nil {
			for _, a := range rep.Actions {
				if a.Status == "updated" || a.Status == "installed" {
					st.SkillSynced = true
				}
			}
		}
		return st, nil
	}

	includePre := ch == "beta"
	tag, sv, found := highestTag(paths.RepoRoot, includePre)
	if !found {
		st.Detail = fmt.Sprintf("no %s release tags found yet (running v%s)", ch, curVer)
		return st, nil
	}
	st.TargetTag = tag
	st.TargetVersion = sv.String()
	if hasCurSV && Compare(sv, curSV) > 0 {
		st.UpdateAvailable = true
	}

	if !apply || !st.UpdateAvailable {
		if st.UpdateAvailable {
			st.Detail = fmt.Sprintf("update available: v%s -> %s (%s)", curVer, tag, ch)
		} else {
			st.Detail = fmt.Sprintf("up to date on %s channel (v%s)", ch, curVer)
		}
		return st, nil
	}

	if dirty {
		st.OK = false
		st.Detail = "working tree has uncommitted changes; skipping update"
		return st, nil
	}
	if rc, _, errStr := git(paths.RepoRoot, "checkout", tag); rc != 0 {
		st.OK = false
		st.Detail = "checkout failed: " + errStr
		return st, nil
	}
	st.Applied = true
	st.CurrentVersion = readVersion(paths.RepoRoot)
	st.Detail = fmt.Sprintf("updated cleanly to %s", tag)
	_, _ = installer.Run(installer.Options{SrcRepo: paths.RepoRoot, ClaudeHome: paths.ClaudeHome, Only: "skills"})
	st.SkillSynced = true
	return st, nil
}

func readVersion(repoRoot string) string {
	b, err := os.ReadFile(filepath.Join(repoRoot, "VERSION"))
	if err != nil {
		return "0.0.0"
	}
	if sv, ok := ParseSemVer(string(b)); ok {
		return sv.String()
	}
	v := strings.TrimPrefix(strings.TrimSpace(string(b)), "v")
	if v == "" {
		return "0.0.0"
	}
	return v
}

func highestTag(repoRoot string, includePre bool) (string, SemVer, bool) {
	rc, out, _ := git(repoRoot, "tag", "-l")
	if rc != 0 || out == "" {
		return "", SemVer{}, false
	}
	var bestTag string
	var bestSV SemVer
	found := false
	for _, raw := range strings.Split(out, "\n") {
		tag := strings.TrimSpace(raw)
		sv, ok := ParseSemVer(tag)
		if !ok {
			continue
		}
		if !includePre && sv.Beta != nil {
			continue
		}
		if !found || Compare(sv, bestSV) > 0 {
			bestTag = tag
			bestSV = sv
			found = true
		}
	}
	return bestTag, bestSV, found
}

func git(repoRoot string, args ...string) (int, string, string) {
	full := append([]string{"-C", repoRoot}, args...)
	cmd := exec.Command("git", full...)
	procutil.HideWindow(cmd) // git is a console program: no window flash
	var out, errB bytes.Buffer
	cmd.Stdout = &out
	cmd.Stderr = &errB
	err := cmd.Run()
	rc := 0
	if err != nil {
		rc = 1
	}
	return rc, strings.TrimSpace(out.String()), strings.TrimSpace(errB.String())
}
