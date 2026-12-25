//go:build windows

package execops

import (
	"os/exec"
	"sync"
	"unsafe"

	"golang.org/x/sys/windows"
)

func configureCommand(cmd *exec.Cmd) {
	cmd.SysProcAttr = &windows.SysProcAttr{
		CreationFlags: windows.CREATE_NEW_PROCESS_GROUP | windows.CREATE_NO_WINDOW,
	}
}

func attachProcess(cmd *exec.Cmd) (killFn func(), cleanupFn func()) {
	var (
		mu     sync.Mutex
		job    windows.Handle
		closed bool
	)

	if cmd.Process != nil {
		if h, err := windows.CreateJobObject(nil, nil); err == nil {
			var info windows.JOBOBJECT_EXTENDED_LIMIT_INFORMATION
			info.BasicLimitInformation.LimitFlags = windows.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
			_, _ = windows.SetInformationJobObject(
				h,
				windows.JobObjectExtendedLimitInformation,
				uintptr(unsafe.Pointer(&info)),
				uint32(unsafe.Sizeof(info)),
			)
			if procHandle, err := windows.OpenProcess(
				windows.PROCESS_SET_QUOTA|windows.PROCESS_TERMINATE,
				false,
				uint32(cmd.Process.Pid),
			); err == nil {
				_ = windows.AssignProcessToJobObject(h, procHandle)
				_ = windows.CloseHandle(procHandle)
				job = h
			} else {
				_ = windows.CloseHandle(h)
			}
		}
	}

	killFn = func() {
		mu.Lock()
		if job != 0 && !closed {
			_ = windows.TerminateJobObject(job, 1)
		}
		mu.Unlock()
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
	}

	cleanupFn = func() {
		mu.Lock()
		if job != 0 && !closed {
			_ = windows.CloseHandle(job)
			closed = true
		}
		mu.Unlock()
	}

	return killFn, cleanupFn
}
