//go:build !windows && !linux

package den

import "os/exec"

// childLifetimeJob provides a no-op lifetime wrapper on non-Linux Unix targets
// where neither Windows Job Objects nor Linux Pdeathsig exist.
type childLifetimeJob struct{}

func newChildLifetimeJob() (*childLifetimeJob, error) {
	return &childLifetimeJob{}, nil
}

func (j *childLifetimeJob) PrepareCmd(cmd *exec.Cmd) {
	if cmd != nil {
		detachCmd(cmd)
	}
}

func (j *childLifetimeJob) Assign(_ *exec.Cmd) error { return nil }
func (j *childLifetimeJob) AssignPID(_ int) error    { return nil }
func (j *childLifetimeJob) Close() error             { return nil }
