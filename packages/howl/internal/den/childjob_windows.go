//go:build windows

package den

import (
	"fmt"
	"os/exec"
	"sync"
	"syscall"
	"unsafe"
)

var (
	modKernel32              = syscall.NewLazyDLL("kernel32.dll")
	procCreateJobObjectW     = modKernel32.NewProc("CreateJobObjectW")
	procSetInfoJobObject     = modKernel32.NewProc("SetInformationJobObject")
	procAssignProcToJobObj   = modKernel32.NewProc("AssignProcessToJobObject")
)

const (
	jobObjectExtendedLimitInformation = 9
	jobObjectLimitKillOnJobClose      = 0x00002000
	processSetQuota                   = 0x0100
	processTerminate                  = 0x0001
)

type jobObjectBasicLimitInfo struct {
	PerProcessUserTimeLimit int64
	PerJobUserTimeLimit     int64
	LimitFlags              uint32
	MinimumWorkingSetSize   uintptr
	MaximumWorkingSetSize   uintptr
	ActiveProcessLimit      uint32
	Affinity                uintptr
	PriorityClass           uint32
	SchedulingClass         uint32
}

type ioCounters struct {
	ReadOperationCount  uint64
	WriteOperationCount uint64
	OtherOperationCount uint64
	ReadTransferCount   uint64
	WriteTransferCount  uint64
	OtherTransferCount  uint64
}

type jobObjectExtendedLimitInfo struct {
	BasicLimitInformation jobObjectBasicLimitInfo
	IoInfo                ioCounters
	ProcessMemoryLimit    uintptr
	JobMemoryLimit        uintptr
	PeakProcessMemoryUsed uintptr
	PeakJobMemoryUsed     uintptr
}

// childLifetimeJob ties spawned proxy children (Python backends and ngrok) to
// the supervisor's lifetime via a Windows Job Object with
// JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE so a hard kill of the proxy never orphans
// backends or tunnels.
type childLifetimeJob struct {
	mu     sync.Mutex
	handle syscall.Handle
}

func newChildLifetimeJob() (*childLifetimeJob, error) {
	h, _, err := procCreateJobObjectW.Call(0, 0)
	if h == 0 {
		return nil, fmt.Errorf("CreateJobObjectW failed: %w", err)
	}
	info := jobObjectExtendedLimitInfo{
		BasicLimitInformation: jobObjectBasicLimitInfo{
			LimitFlags: jobObjectLimitKillOnJobClose,
		},
	}
	r1, _, setErr := procSetInfoJobObject.Call(
		h,
		uintptr(jobObjectExtendedLimitInformation),
		uintptr(unsafe.Pointer(&info)),
		unsafe.Sizeof(info),
	)
	if r1 == 0 {
		_ = syscall.CloseHandle(syscall.Handle(h))
		return nil, fmt.Errorf("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed: %w", setErr)
	}
	return &childLifetimeJob{handle: syscall.Handle(h)}, nil
}

func (j *childLifetimeJob) PrepareCmd(cmd *exec.Cmd) {
	detachCmd(cmd)
}

func (j *childLifetimeJob) Assign(cmd *exec.Cmd) error {
	if j == nil || cmd == nil || cmd.Process == nil {
		return nil
	}
	return j.AssignPID(cmd.Process.Pid)
}

func (j *childLifetimeJob) AssignPID(pid int) error {
	if j == nil || pid <= 0 {
		return nil
	}
	j.mu.Lock()
	hJob := j.handle
	j.mu.Unlock()
	if hJob == 0 {
		return nil
	}
	hProc, err := syscall.OpenProcess(processSetQuota|processTerminate, false, uint32(pid))
	if err != nil {
		return fmt.Errorf("OpenProcess(pid=%d) for job assignment: %w", pid, err)
	}
	defer syscall.CloseHandle(hProc)
	r1, _, assignErr := procAssignProcToJobObj.Call(uintptr(hJob), uintptr(hProc))
	if r1 == 0 {
		return fmt.Errorf("AssignProcessToJobObject(pid=%d): %w", pid, assignErr)
	}
	return nil
}

func (j *childLifetimeJob) Close() error {
	if j == nil {
		return nil
	}
	j.mu.Lock()
	h := j.handle
	j.handle = 0
	j.mu.Unlock()
	if h == 0 {
		return nil
	}
	return syscall.CloseHandle(h)
}
