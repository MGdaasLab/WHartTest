//go:build !windows

package execops

import (
	"os/exec"
	"syscall"
)

func configureCommand(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{
		Setpgid: true,
	}
}

func attachProcess(cmd *exec.Cmd) (killFn func(), cleanupFn func()) {
	pid := 0
	if cmd.Process != nil {
		pid = cmd.Process.Pid
	}
	killFn = func() {
		if pid > 0 {
			_ = syscall.Kill(-pid, syscall.SIGKILL)
		}
		if cmd.Process != nil {
			_ = cmd.Process.Kill()
		}
	}
	cleanupFn = func() {}
	return killFn, cleanupFn
}
