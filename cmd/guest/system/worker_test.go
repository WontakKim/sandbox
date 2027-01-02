package system

import (
	"os/exec"
	"testing"
)

func TestWorkerShutdown(t *testing.T) {
	const requested = "stopping server\nbuildkitd: got SIGTERM/SIGINT, forcing shutdown\n"
	failed := exec.Command("/bin/sh", "-c", "exit 1").Run()
	if _, ok := failed.(*exec.ExitError); !ok {
		t.Fatal(failed)
	}
	for _, tc := range []struct {
		log            string
		early, success bool
	}{
		{requested, false, true}, {requested, true, false}, {"", false, false}, {"stopping server", false, false}, {requested + "skipping shutdown", false, false},
	} {
		var result workerExit
		result.Write([]byte(tc.log[:len(tc.log)/2]))
		result.Write([]byte(tc.log[len(tc.log)/2:]))
		done := make(chan error, 1)
		if tc.early {
			done <- failed
		}
		called := false
		err := result.stop(done, func() error { called = true; done <- failed; return nil })
		if called == tc.early || (err == nil) != tc.success {
			t.Errorf("case %+v signaled=%t: %v", tc, called, err)
		}
	}
}
