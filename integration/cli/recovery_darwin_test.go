//go:build vm_live

package cli_test

import (
	"encoding/json"
	"errors"
	"os"
	"syscall"
	"time"

	"sbx/cmd/host/state"
	"sbx/cmd/host/vm"
	"sbx/proto/host"
)

func (s sandbox) loss() {
	t := s.t
	peer := s.start("exec", "--", "bash", "-ec", `
cp /proc/sys/kernel/random/boot_id loss-boot
echo alive
read -r
read -r child < ~/foreground-child
sleeper=$(command -v sleep)
until [[ /proc/$child/exe -ef $sleeper ]]; do kill -0 "$child"; sleep 0.01; done
echo child-running
read -r
[[ ! -e /proc/$child ]]
cmp loss-boot /proc/sys/kernel/random/boot_id
echo child-gone
read -r reply
[[ $reply == done ]]
echo survived`)
	peer.expect("alive")
	id := s.workspace(1).Id

	// The child must survive a shell hangup and closed terminal streams on its own.
	foreground := s.start("exec", "--", "bash", "-ec", `
nohup sleep 180 </dev/null >/dev/null 2>&1 &
child=$!
echo "$child" > ~/foreground-child
echo child-ready
read -r
kill -0 "$child"`)
	foreground.expect("child-ready")
	s.workspace(2)
	peer.send("check")
	peer.expect("child-running")
	foreground.send("finish")
	foreground.finish(0)
	peer.send("check")
	peer.expect("child-gone")

	for _, hangup := range []bool{false, true} {
		client := s.start("exec", "--", "bash", "-ec", `nohup sleep 180 </dev/null >/dev/null 2>&1 & echo $! > ~/child; echo child-ready; wait`)
		client.expect("child-ready")
		s.workspace(2)
		s.run("exec", "--", "bash", "-ec", `kill -0 "$(cat ~/child)"`)
		if hangup {
			check(t, client.master.Close())
			if err := client.cmd.Wait(); err == nil || client.cmd.ProcessState.Sys().(syscall.WaitStatus).Signal() == syscall.SIGKILL {
				t.Fatalf("PTY loss not handled: %v", err)
			}
		} else {
			check(t, client.cmd.Process.Kill())
			client.finish(-1)
		}
		await(t, "single surviving peer", func() bool { return len(s.processes(id)) == 1 })
		s.run("exec", "--", "bash", "-ec", `[[ ! -e /proc/$(cat ~/child) ]]; cmp loss-boot /proc/sys/kernel/random/boot_id`)
	}
	s.pipe("", 143, "exec", "--", "sh", "-c", "kill -TERM $$")
	// The second CLI is admitted but cannot start until its grant is reviewed.
	write(t, s.project+"/.sbx/config.yaml", "env: [TERM]\n")
	pending := s.start("exec", "--", "bash", "-ec", `cmp loss-boot /proc/sys/kernel/random/boot_id; test ! -e ~/child; echo launched`)
	pending.expect("[y/N]", "TERM")
	peer.send("done")
	peer.expect("survived")
	peer.finish(0)
	s.workspace(0)
	pending.send("y")
	pending.expect("launched")
	pending.finish(0)
}

func (s sandbox) stop() {
	first := s.start("exec", "--", "bash", "-ec", `touch ~/stop-marker; echo ready; read -r`)
	first.expect("ready")
	id := s.workspace(1).Id
	s.reject("--force", "stop", id)
	confirm := func() *terminal {
		p := s.start("stop", "--force", id)
		p.expect("[y/N]", id, s.project, "discard", "shared files")
		return p
	}
	decline := confirm()
	decline.send("n")
	decline.finish(1)
	stale := confirm()
	second := s.start("exec", "--", "bash", "-ec", `test -e ~/stop-marker; echo joined; read -r`)
	second.expect("joined")
	stale.send("y")
	stale.finish(1)
	s.workspace(2)
	stop := confirm()
	stop.send("y")
	stop.finish(0)
	first.finish(1)
	second.finish(1)
	s.stopped()
	s.run("exec", "--", "bash", "-ec", `test ! -e ~/stop-marker`)
}

func (s sandbox) recovery() {
	t := s.t
	// Start the real sibling with its normal readiness pipe. Only signal our
	// own unreaped child, never a PID discovered via inventory or a file.
	r, w, err := os.Pipe()
	check(t, err)
	defer r.Close()
	defer w.Close()
	owner := s.command("sbx-host", "--workspace", s.project)
	owner.ExtraFiles = []*os.File{w}
	check(t, owner.Start())
	defer func() {
		if owner.ProcessState == nil {
			owner.Process.Kill()
			owner.Wait()
		}
	}()
	check(t, w.Close())
	check(t, r.SetReadDeadline(time.Now().Add(30*time.Second)))
	var ready struct{ Identity *host.Identity }
	check(t, json.NewDecoder(r).Decode(&ready))
	if ready.Identity.GetPid() != int64(owner.Process.Pid) {
		t.Fatal("private Host not elected")
	}
	client := s.start("exec", "--", "bash", "-ec", `echo once >> launches; touch ~/crash; echo running; read -r`)
	client.expect("running")
	store, err := state.Open(s.home)
	check(t, err)
	rows, err := store.Records(t.Context())
	check(t, err)
	if len(rows) != 1 || rows[0].Host.PID != owner.Process.Pid || rows[0].RunID != ready.Identity.RunId || rows[0].Workspace.Path != s.project || rows[0].BootID == "" {
		t.Fatal("unexpected workspace owner")
	}
	run := rows[0]
	check(t, store.Verify(run))
	if !errors.Is(vm.Detached(run), vm.ErrDiskInUse) {
		t.Fatal("no active disk holder")
	}
	check(t, owner.Process.Kill())
	if err := owner.Wait(); err == nil || owner.ProcessState.Sys().(syscall.WaitStatus).Signal() != syscall.SIGKILL {
		t.Fatalf("Host not killed: %v", err)
	}
	client.expect("not confirmed")
	client.finish(1)
	await(t, "verified disk detachment", func() bool { return vm.Detached(run) == nil })
	if s.run("ls", "--quiet") != "" {
		t.Fatal("management did not recover the dead Host")
	}
	absent(t, run.Disk.Path)
	s.stopped()
	s.run("exec", "--", "bash", "-ec", `test ! -e ~/crash`)
	expectFile(t, s.project+"/launches", "once\n")
}
