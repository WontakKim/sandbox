package main

import (
	"context"
	"os"
	"os/signal"
	"syscall"
	"time"

	client "github.com/containerd/containerd/v2/client"
	"github.com/containerd/containerd/v2/pkg/cio"
	"golang.org/x/sys/unix"
	"golang.org/x/term"
)

func startGate(ctx context.Context, c *client.Client, id string, input terminalInput) (client.Process, error) {
	ctx, cancel := context.WithTimeout(ctx, 12*time.Second)
	defer cancel()
	base := anchorTools + "/" + id
	start, err := lock(ctx, base+".start", unix.LOCK_EX)
	if err != nil {
		return nil, err
	}
	defer start.Close()
	var rec receipt
	if readJSON(base+".exec", &rec) != nil || rec.Closing || rec.State != "prepared" || !token.MatchString(rec.Container) {
		return nil, conflict
	}
	obj, err := c.LoadContainer(ctx, rec.Container)
	if err != nil {
		return nil, err
	}
	info, err := obj.Info(ctx)
	if err != nil || info.Labels[generationLabel] != rec.Generation {
		return nil, conflict
	}
	task, err := obj.Task(ctx, nil)
	if err != nil {
		return nil, err
	}
	// The anchor and VM root resolve the same FIFO path into the private
	// anchor filesystem, never through the persistent user snapshot.
	if err := os.Symlink(anchorTools+"/pipes", fifoDir); err != nil && !os.IsExist(err) {
		return nil, err
	}
	if !sameFile(fifoDir, anchorTools+"/pipes") {
		return nil, conflict
	}
	streams := cio.NewCreator(cio.WithStreams(input, os.Stdout, nil), cio.WithTerminal, cio.WithFIFODir(fifoDir))
	p, err := task.Exec(ctx, id, gateSpec(id), func(name string) (cio.IO, error) {
		stream, err := streams(name)
		if err != nil {
			return nil, err
		}
		claim, err := os.OpenFile(base+".claimed", os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
		if err != nil {
			stream.Cancel()
			stream.Close()
			return nil, err
		}
		claim.Close()
		return stream, nil
	})
	if err != nil {
		return nil, err
	}
	if err := p.Start(ctx); err != nil {
		return nil, err
	}
	// Release can open the gate as soon as we publish the PID and drop the start lock.
	if err := resizeTerminal(ctx, p); err != nil {
		return nil, err
	}
	if err := writeJSON(base+".claimed", p.Pid()); err != nil {
		return nil, err
	}
	return p, nil
}

func resizeTerminal(ctx context.Context, p client.Process) error {
	w, h, err := term.GetSize(0)
	if err != nil || w <= 0 || h <= 0 {
		return nil
	}
	ctx, cancel := context.WithTimeout(ctx, time.Second)
	defer cancel()
	return p.Resize(ctx, uint32(w), uint32(h))
}

func attach(ctx context.Context, id string) int {
	if exe, err := os.Executable(); err != nil || exe != anchorTools+"/sbx-guest" {
		return 125
	}
	c, err := connect(anchorTools)
	if err != nil {
		return 125
	}
	defer c.Close()
	changes := make(chan os.Signal, 1)
	signal.Notify(changes, syscall.SIGWINCH, syscall.SIGHUP, syscall.SIGTERM)
	defer signal.Stop(changes)
	original, err := term.MakeRaw(0)
	if err != nil {
		return 125
	}
	defer term.Restore(0, original)
	input := terminalInput{os.Stdin, make(chan struct{})}
	timer := time.AfterFunc(18*time.Second, func() { os.Exit(125) })
	p, err := startGate(ctx, c, id, input)
	timer.Stop()
	if err != nil {
		return 125
	}
	defer p.IO().Close()
	wait, err := p.Wait(ctx)
	if err != nil {
		return 125
	}
	for {
		select {
		case status := <-wait:
			if status.Error() != nil {
				return 125
			}
			drainOutput(p.IO().Wait)
			return int(status.ExitCode())
		case <-input.hangup:
			return 129
		case sig := <-changes:
			if sig != syscall.SIGWINCH {
				return 129
			}
			_ = resizeTerminal(ctx, p)
		}
	}
}
