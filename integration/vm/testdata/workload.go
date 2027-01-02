package main

import (
	"fmt"
	"io"
	"net"
	"os"
	"time"
)

func check(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	if os.Getuid() == 0 {
		panic("root workload")
	}
	marker, err := os.ReadFile("/workspace/marker")
	check(err)
	check(os.WriteFile("/workspace/received", marker, 0600))
	if os.WriteFile("/workspace/.sbx/settings", nil, 0600) == nil {
		panic("settings were writable")
	}
	if os.Args[1] == "late" {
		input, err := os.ReadFile("/references/data")
		check(err)
		if os.WriteFile("/references/data", nil, 0600) == nil {
			panic("reference was writable")
		}
		check(os.WriteFile("/datasets/received", input, 0600))
	} else if _, err := os.Stat("/references"); !os.IsNotExist(err) {
		panic("unexpected grant")
	}
	if os.Args[1] == "late" {
		exchange("tcp4", "host.sbx:"+os.Args[2], "reverse")
		if c, err := net.DialTimeout("tcp4", "host.sbx:"+os.Args[3], 500*time.Millisecond); err == nil {
			c.Close()
			panic("unapproved reverse connection")
		}
		exchange("unix", "/var/host-services/ssh-auth.sock", "agent")
	}
	fmt.Print("ok")
}

func exchange(network, address, want string) {
	c, err := net.DialTimeout(network, address, 2*time.Second)
	check(err)
	defer c.Close()
	check(c.SetDeadline(time.Now().Add(2 * time.Second)))
	reply := make([]byte, len(want))
	_, err = io.ReadFull(c, reply)
	check(err)
	if string(reply) != want {
		panic("unexpected reply")
	}
}
