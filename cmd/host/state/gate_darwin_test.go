package state_test

import (
	"testing"

	"sbx/cmd/host/state"
)

func TestStopFencesPendingLaunch(t *testing.T) {
	var gate state.Gate
	first, err := gate.Begin()
	check(t, err)
	pending, err := gate.Begin()
	check(t, err)
	if first() || first() || gate.Stop() {
		t.Fatal("stopped under a pending launch")
	}
	if _, err := gate.Begin(); err == nil {
		t.Fatal("launch accepted after stop")
	}
	if !pending() || pending() || gate.Stop() {
		t.Fatal("expected exactly one shutdown decision")
	}
}

func TestFinalExitAndLaunch(t *testing.T) {
	for range 100 {
		var gate state.Gate
		exit, err := gate.Begin()
		check(t, err)
		stopped := make(chan bool, 1)
		go func() { stopped <- exit() }()
		finish, err := gate.Begin()
		if <-stopped {
			if err == nil {
				t.Fatal("stopped and admitted a launch")
			}
		} else if err != nil || !finish() {
			t.Fatal("pending launch lost or shutdown deferred", err)
		}
	}
}
