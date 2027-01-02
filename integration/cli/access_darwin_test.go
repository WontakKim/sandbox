//go:build vm_live

package cli_test

import (
	"crypto/ed25519"
	"crypto/rand"
	"errors"
	"net"
	"os"
	"strings"
	"time"

	"golang.org/x/crypto/ssh"
	"golang.org/x/crypto/ssh/agent"
)

func (s sandbox) grants() {
	t := s.t
	config := s.project + "/.sbx/config.yaml"
	data, note := s.home+"/data", s.home+"/note"
	check(t, os.Mkdir(data, 0700))
	check(t, os.Mkdir(s.home+"/.ssh", 0700))
	check(t, os.Mkdir(s.home+"/keys", 0700))
	write(t, data+"/item", "original")
	write(t, note, "single")
	write(t, s.home+"/unshared", "sibling")
	write(t, s.home+"/keys/hosts", "inert")
	check(t, os.Symlink("../keys/hosts", s.home+"/.ssh/known_hosts"))
	check(t, os.Symlink("item", data+"/guide"))
	check(t, os.Symlink("../unshared", data+"/external"))
	check(t, os.Symlink("/workspace", data+"/project"))
	const shares = `share:
  - {source: ~/data, target: /mnt/data, writable: false}
  - {source: ~/note, target: /mnt/note, writable: false}
`
	write(t, config, shares)
	s.reject("approval requires", "exec", "--", "touch", "unapproved")
	s.stopped()
	absent(t, s.project+"/unapproved")
	first := s.start("exec", "--", "bash", "-ec", `
[[ $(cat /mnt/note) == single && $(cat ~/.ssh/known_hosts) == inert && ! -e /mnt/unshared ]]
cd /mnt/data
[[ $(readlink guide) == item && $(readlink external) == ../unshared && ! -e external ]]
cp guide project/copied
/workspace/probe readonly guide /mnt/note ~/.ssh/known_hosts
touch ~/saved
echo shared
read -r`)
	first.approve(s.project, "read-only", data, note, "/mnt/note", "known_hosts")
	first.expect("shared")
	expectFile(t, s.project+"/copied", "original")
	expectFile(t, s.home+"/keys/hosts", "inert")
	expectFile(t, note, "single")
	write(t, note, "edited")
	s.run("exec", "--", "bash", "-ec", `[[ -e ~/saved && $(cat /mnt/note) == edited && $(cat /mnt/data/item) == original ]]`)
	first.send("done")
	first.finish(0)
	s.stopped()
	for _, path := range []string{note, data, s.home + "/keys/hosts"} {
		check(t, os.Rename(path, path+".old"))
	}
	write(t, note, "replacement")
	write(t, s.home+"/keys/hosts", "updated")
	check(t, os.Mkdir(data, 0700))
	write(t, data+"/item", "new")
	s.reject("approval requires", "exec", "--", "touch", "unapproved")
	s.stopped()
	updated := s.start("exec", "--", "bash", "-ec", `[[ ! -e ~/saved && $(cat /mnt/note) == replacement && $(cat /mnt/data/item) == new && $(cat ~/.ssh/known_hosts) == updated ]]`)
	updated.approve(data, note, "known_hosts")
	updated.finish(0)
	s.stopped()
	write(t, config, strings.ReplaceAll(shares, "false", "true"))
	upgrade := s.start("exec", "--", "bash", "-ec", `printf persisted > /mnt/note; printf output > /mnt/data/result`)
	upgrade.approve("read-write", note, data, "persist")
	upgrade.finish(0)
	s.stopped()
	expectFile(t, note, "persisted")
	expectFile(t, data+"/result", "output")
	expectFile(t, note+".old", "edited")
	expectFile(t, data+".old/item", "original")
	write(t, config, shares)
	s.run("exec", "--", "bash", "-ec", `[[ $(cat /mnt/note) == persisted && $(cat /mnt/data/result) == output ]]; if touch /mnt/data/extra || (echo bad >/mnt/note); then exit 12; fi`)
	s.stopped()
	write(t, config, "share: []\nssh: {known_hosts: false}\n")
	s.run("exec", "--", "bash", "-ec", `[[ ! -e /mnt/note && ! -e /mnt/data/item && ! -e ~/.ssh/known_hosts ]]`)
}

func (s sandbox) agent() {
	t := s.t
	public, key, err := ed25519.GenerateKey(rand.Reader)
	check(t, err)
	identity, err := ssh.NewPublicKey(public)
	check(t, err)
	write(t, s.project+"/identity.pub", string(ssh.MarshalAuthorizedKey(identity)))
	keys := agent.NewKeyring()
	check(t, keys.Add(agent.AddedKey{PrivateKey: key, Comment: "fixture"}))
	addr := &net.UnixAddr{Name: s.home + "/agent.sock", Net: "unix"}
	l, err := net.ListenUnix("unix", addr)
	check(t, err)
	defer l.Close()
	done := make(chan struct{})
	go func() {
		defer close(done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			c.SetDeadline(time.Now().Add(20 * time.Second))
			agent.ServeAgent(keys, c)
			c.Close()
		}
	}()
	config := s.project + "/.sbx/config.yaml"
	write(t, config, "ssh: {known_hosts: false}\n")
	s.run("exec", "--", "bash", "-ec", `[[ -z $SSH_AUTH_SOCK && ! -S /var/host-services/ssh-auth.sock ]]`)
	s.stopped()
	write(t, config, "ssh: {known_hosts: false, forward_agent: true}\n")
	approved := s.start("exec", "--", "bash", "-ec", `
[[ $SSH_AUTH_SOCK == /var/host-services/ssh-auth.sock ]]
ssh-add -L | grep -F "$(cat identity.pub)"
ssh-add -T identity.pub
if ssh-add -D; then exit 13; fi
ssh-add -T identity.pub`)
	approved.approve("SSH_AUTH_SOCK")
	approved.approve("signatures", addr.Name)
	approved.finish(0)
	s.stopped()
	check(t, l.Close())
	<-done
	replacement, err := net.ListenUnix("unix", addr)
	check(t, err)
	defer replacement.Close()
	s.reject("approval requires", "exec", "--", "ssh-add", "-L")
	s.stopped()
	check(t, replacement.SetDeadline(time.Now().Add(300*time.Millisecond)))
	if c, err := replacement.Accept(); !errors.Is(err, os.ErrDeadlineExceeded) {
		if c != nil {
			c.Close()
		}
		t.Fatalf("unexpected connection to unapproved agent: %v", err)
	}
}

func (s sandbox) trust() {
	t := s.t
	config := s.project + "/.sbx/config.yaml"
	write(t, config, "ssh: {known_hosts: false}\n")
	peer := s.start("exec", "--", "bash", "-ec", `touch ~/peer; echo active; read -r; test -e ~/peer; echo healthy`)
	peer.expect("active")
	revoke := s.start("trust", "revoke")
	revoke.approve("Revoke trust", s.project)
	revoke.finish(0)
	s.reject("approval requires", "exec", "--", "touch", "unapproved")
	s.reject("approval requires", "exec", "--no-config", "--", "touch", "unapproved")
	restricted := s.start("exec", "--", "touch", "unapproved")
	restricted.expect("(Enter):", "[R]estricted")
	restricted.send("r")
	restricted.expect("differ")
	restricted.finish(1)
	absent(t, s.project+"/unapproved")
	s.workspace(1)
	peer.send("exit")
	peer.expect("healthy")
	peer.finish(0)
	s.stopped()
	write(t, config, "ssh: {forward_agent: true}\nenv: [MODE=configured]\n")
	const bare = `[[ -z $MODE && -z $KEEP && -z $SSH_AUTH_SOCK && ! -e ~/.ssh/known_hosts && ! -e /opt/image-label && ! -e ~/peer ]]`
	one := s.start("exec", "--", "bash", "-ec", bare)
	one.expect("(Enter):", "[R]estricted")
	one.send("r")
	one.finish(0)
	s.stopped()
	s.reject("approval requires", "exec", "--", "touch", "unapproved")
	s.stopped()
	noConfig := s.start("exec", "--no-config", "--", "bash", "-ec", bare)
	noConfig.expect("(Enter):", "--no-config", "global and project settings", "future configured")
	noConfig.send("t")
	noConfig.finish(0)
	s.stopped()
	check(t, os.Rename(s.project+"/.sbx", s.project+"/saved-settings"))
	write(t, s.project+"/source", "user")
	absent(t, s.project+"/.sbx")
	s.run("exec", "--no-config", "--", "bash", "-ec", protected)
	expectFile(t, s.project+"/nested/.sbx/source", "nested")
	expectFile(t, s.project+"/source", "user")
	absent(t, s.project+"/.sbx/config.yaml", s.project+"/.sbx/new", s.project+"/moved")
}
