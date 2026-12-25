package main

import (
	"io"
	"net"
	"os"
	"syscall"

	"network/guest/hosts"
	"network/link"

	"github.com/vishvananda/netlink"
	"golang.org/x/sys/unix"
)

func check(err error) {
	if err != nil {
		os.Exit(1)
	}
}

func openTap() *os.File {
	tap := &netlink.Tuntap{
		LinkAttrs:  netlink.LinkAttrs{Name: "sbx0"},
		Mode:       netlink.TUNTAP_MODE_TAP,
		Flags:      netlink.TUNTAP_TUN_EXCL | netlink.TUNTAP_NO_PI,
		NonPersist: true,
		Queues:     1,
	}
	check(netlink.LinkAdd(tap))
	check(netlink.LinkSetHardwareAddr(tap, net.HardwareAddr(link.GuestMAC)))
	check(netlink.LinkSetMTU(tap, link.MTU))
	ip := &net.IPNet{IP: link.GuestIP, Mask: link.Subnet.Mask}
	check(netlink.AddrAdd(tap, &netlink.Addr{IPNet: ip}))
	check(netlink.LinkSetUp(tap))
	check(netlink.RouteAdd(&netlink.Route{LinkIndex: tap.Index, Gw: link.GatewayIP}))
	return tap.Fds[0]
}

func main() {
	var challenge link.Challenge
	_, err := io.ReadFull(os.Stdin, challenge[:])
	check(err)
	check(hosts.Setup(os.Args[1:], "/etc", os.Stdout))
	tap := openTap()
	defer tap.Close()
	// Linux credentials and no_new_privs are per-thread; use Go's all-thread wrappers.
	_, _, errno := syscall.AllThreadsSyscall6(unix.SYS_PRCTL, unix.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0, 0)
	if errno != 0 {
		os.Exit(1)
	}
	check(syscall.Setgroups(nil))
	check(syscall.Setresgid(65534, 65534, 65534))
	check(syscall.Setresuid(65534, 65534, 65534))
	_, err = os.Stdout.Write(challenge[:])
	check(err)
	done := make(chan error, 2)
	go func() { done <- link.FromTap(tap, os.Stdout) }()
	go func() { done <- link.ToTap(os.Stdin, tap) }()
	if err := <-done; err != io.EOF {
		check(err)
	}
}
