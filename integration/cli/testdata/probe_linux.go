// The CLI runs this fixture as the ordinary workspace user, never on the Mac.
package main

import (
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"path/filepath"
	"slices"
	"time"

	"github.com/miekg/dns"
	"golang.org/x/sys/unix"
)

func check(err error) {
	if err != nil {
		log.Fatal(err)
	}
}

func main() {
	switch os.Args[1] {
	case "readonly":
		for _, name := range os.Args[2:] {
			var fs unix.Statfs_t
			err := unix.Statfs(name, &fs)
			if errors.Is(err, unix.ENOENT) {
				err = unix.Statfs(filepath.Dir(name), &fs)
			}
			check(err)
			if fs.Flags&unix.ST_RDONLY == 0 {
				log.Fatalf("%s: writable mount", name)
			}
			f, err := os.OpenFile(name, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0600)
			if f != nil {
				f.Close()
			}
			// A file grant's mode can deny writes before the mount does.
			if !errors.Is(err, unix.EROFS) && !errors.Is(err, unix.EACCES) {
				log.Fatalf("%s: expected read-only filesystem, got %v", name, err)
			}
		}
	case "protect":
		if os.Rename("source", ".sbx/config.yaml") == nil || os.Rename(".sbx", "moved") == nil {
			log.Fatal("renamed protected project settings")
		}
	case "security":
		fd, err := unix.Socket(unix.AF_VSOCK, unix.SOCK_STREAM, 0)
		if err == nil {
			unix.Close(fd)
			log.Fatal("workload can open a vsock")
		}
		if !errors.Is(err, unix.EPERM) && !errors.Is(err, unix.EACCES) && !errors.Is(err, unix.EAFNOSUPPORT) {
			log.Fatal(err)
		}
	case "dns":
		for _, network := range []string{"udp4", "tcp4"} {
			client := dns.Client{Net: network, Timeout: 3 * time.Second}
			query := new(dns.Msg).SetQuestion("localhost.", dns.TypeA)
			answer, _, err := client.Exchange(query, "192.168.127.1:53")
			if os.Args[2] == "deny" {
				var timeout net.Error
				if !errors.As(err, &timeout) || !timeout.Timeout() {
					log.Fatalf("%s DNS: expected timeout, got %v", network, err)
				}
				continue
			}
			check(err)
			if !slices.ContainsFunc(answer.Answer, func(rr dns.RR) bool { a, ok := rr.(*dns.A); return ok && a.A.IsLoopback() }) {
				log.Fatalf("no localhost answer over %s", network)
			}
		}
	case "serve":
		addr, err := net.ResolveTCPAddr("tcp4", net.JoinHostPort(os.Args[2], os.Args[3]))
		check(err)
		listener, err := net.ListenTCP("tcp4", addr)
		check(err)
		defer listener.Close()
		check(listener.SetDeadline(time.Now().Add(30 * time.Second)))
		fmt.Println("listening")
		conn, err := listener.Accept()
		check(err)
		defer conn.Close()
		check(conn.SetDeadline(time.Now().Add(15 * time.Second)))
		_, err = io.WriteString(conn, os.Args[4])
		check(err)
		data, err := io.ReadAll(io.LimitReader(conn, 1<<20))
		check(err)
		slices.Reverse(data)
		_, err = conn.Write(data)
		check(err)
	default:
		log.Fatal("unknown probe")
	}
}
