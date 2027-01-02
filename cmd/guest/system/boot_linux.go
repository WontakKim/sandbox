package system

import (
	"errors"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/mdlayher/vsock"

	"sbx/cmd/guest/bootstrap"
	"sbx/proto/guest"
)

func Run() {
	if len(os.Args) == 2 && os.Args[1] == "init" && os.Getpid() == 1 {
		reap()
		return
	}
	if len(os.Args) != 1 || os.Geteuid() != 0 {
		log.Fatal("guest requires system startup")
	}
	console, err := os.OpenFile("/dev/console", os.O_WRONLY, 0)
	if err != nil {
		log.Fatal(err)
	}
	os.Stderr = console
	log.SetOutput(console)
	if err := serve(); err != nil {
		log.Fatal(err)
	}
}

func serve() error {
	mode, run, boot, err := bootstrap.System()
	if err != nil {
		return err
	}
	machine := &linuxMachine{mode: mode, shares: map[string]bool{}, containers: map[string]*instance{}}
	server, err := guest.NewServer(mode, run, boot, newService(mode, machine))
	if err != nil {
		return err
	}
	l, err := vsock.Listen(controlPort, nil)
	if err != nil {
		return err
	}
	return server.Serve(hostListener{l})
}

func reap() {
	signals := make(chan os.Signal, 8)
	signal.Notify(signals, syscall.SIGCHLD, syscall.SIGTERM)
	for {
		for {
			pid, err := syscall.Wait4(-1, nil, syscall.WNOHANG, nil)
			if errors.Is(err, syscall.EINTR) {
				continue
			}
			if pid <= 0 {
				break
			}
		}
		if <-signals == syscall.SIGTERM {
			return
		}
	}
}
