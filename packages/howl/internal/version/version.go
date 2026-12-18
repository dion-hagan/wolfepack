package version

import (
	"fmt"
	"runtime"
	"strings"
)

// Populated at build time via -ldflags; defaults to repo VERSION / dev metadata.
var (
	Version   = "1.0.0"
	Commit    = "dev"
	BuildDate = "unknown"
)

// Info describes the compiled howl binary.
type Info struct {
	Version   string `json:"version"`
	Commit    string `json:"commit"`
	BuildDate string `json:"build_date"`
	GoVersion string `json:"go_version"`
	OS        string `json:"os"`
	Arch      string `json:"arch"`
}

// Get returns structured build metadata for human or JSON output.
func Get() Info {
	return Info{
		Version:   strings.TrimPrefix(strings.TrimSpace(Version), "v"),
		Commit:    Commit,
		BuildDate: BuildDate,
		GoVersion: runtime.Version(),
		OS:        runtime.GOOS,
		Arch:      runtime.GOARCH,
	}
}

// String formats a friendly one-line version summary.
func String() string {
	info := Get()
	return fmt.Sprintf("howl v%s (%s, %s/%s, built %s, %s)", info.Version, info.Commit, info.OS, info.Arch, info.BuildDate, info.GoVersion)
}
