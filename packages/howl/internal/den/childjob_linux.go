//go:build linux

package den

import (
	"os/exec"
	"syscall"
)

// childLifetimeJob ties spawned proxy children (Python backends and ngrok) to
// the supervisor's lifetime on Linux via PR_SET_PDEATHSIG (SIGKILL).
type childLifetimeJob struct{}

func newChildLifetimeJob() (*childLifetimeJob, error) {
	return &childLifetimeJob{}, nil
}

func (j *childLifetimeJob) PrepareCmd(cmd *exec.Cmd) {
	if cmd == nil {
		return
	}
	if cmd.SysProcAttr == nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{}
	}
	cmd.SysProcAttr.Setsid = true
	cmd.SysProcAttr.Pdeathsig = syscall.SIGKILL
}

func (j *childLifetimeJob) Assign(_ *exec.Cmd) error { return nil }
func (j *childLifetimeJob) AssignPID(_ int) error    { return nil }
func (j *childLifetimeJob) Close() error             { return nil }
