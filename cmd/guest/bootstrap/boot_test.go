package bootstrap

import (
	"testing"

	"sbx/proto/guest"
)

func TestIdentity(t *testing.T) {
	for mode, want := range map[string]guest.Mode{"runtime": guest.Mode_RUNTIME, "preparation": guest.Mode_PREPARATION, "builder": guest.Mode_BUILDER} {
		got, id, err := Identity("ro console=hvc0 sbx.run=run-2 sbx.mode=" + mode + " quiet")
		if err != nil || id != "run-2" || got != want {
			t.Fatalf("%s: %v %q %v", mode, got, id, err)
		}
	}
	for _, bad := range []string{
		"sbx.run=id",
		"sbx.mode=runtime",
		"sbx.mode=oops sbx.run=id",
		"sbx.mode=runtime sbx.run=../x",
		"sbx.mode=runtime sbx.mode=builder sbx.run=id",
		"sbx.mode=runtime sbx.run= sbx.run=id",
	} {
		if _, _, err := Identity(bad); err == nil {
			t.Errorf("accepted %q", bad)
		}
	}
}
