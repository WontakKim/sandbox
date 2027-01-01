package system

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"time"

	"github.com/mdlayher/vsock"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"sbx/proto/guest"
)

const (
	controlPort = 7100
	builderPort = 7101
)

func isHost(addr net.Addr) bool {
	peer, ok := addr.(*vsock.Addr)
	return ok && peer.ContextID == vsock.Host
}

func agentAllowed(port uint32) bool {
	return port >= 1024 && port != controlPort && port != builderPort && port != ^uint32(0)
}

type hostListener struct{ net.Listener }

func (l hostListener) Accept() (net.Conn, error) {
	for {
		conn, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		if isHost(conn.RemoteAddr()) {
			return conn, nil
		}
		conn.Close()
	}
}

func tcpListeners(table string) ([]uint32, error) {
	var ports []uint32
	for line := range strings.Lines(table) {
		fields := strings.Fields(line)
		if len(fields) < 4 || fields[3] != "0A" {
			continue
		}
		address, s, ok := strings.Cut(fields[1], ":")
		if !ok {
			return nil, errors.New("malformed kernel TCP listener")
		}
		switch address {
		case "0100007F", "00000000", "00000000000000000000000000000000", "0000000000000000FFFF00000100007F":
		default:
			continue
		}
		p, err := strconv.ParseUint(s, 16, 16)
		if err != nil {
			return nil, err
		}
		ports = append(ports, uint32(p))
	}
	return ports, nil
}

func (s *service) Forward(stream guest.Guest_ForwardServer) error {
	s.mu.Lock()
	network, closed := s.network, s.closed
	s.mu.Unlock()
	if closed {
		return status.Error(codes.FailedPrecondition, "guest stopped")
	}
	port, err := guest.ReadForwardPort(stream, network)
	if err != nil {
		return err
	}
	dialer := net.Dialer{Timeout: 5 * time.Second}
	c, err := dialer.DialContext(stream.Context(), "tcp4", fmt.Sprintf("127.0.0.1:%d", port))
	if err != nil {
		return err
	}
	defer c.Close()
	stop := context.AfterFunc(stream.Context(), func() { c.Close() })
	defer stop()
	failed := make(chan error, 1)
	go func() {
		for {
			frame, err := stream.Recv()
			if err == io.EOF {
				if err = c.(*net.TCPConn).CloseWrite(); err == nil {
					return
				}
			}
			if err == nil {
				if _, ok := frame.GetFrame().(*guest.ForwardRequest_Data); !ok {
					err = status.Error(codes.InvalidArgument, "expected forward data")
				} else {
					_, err = c.Write(frame.GetData())
				}
			}
			if err != nil {
				failed <- err
				c.Close()
				return
			}
		}
	}()
	for {
		buf := make([]byte, 32<<10)
		n, err := c.Read(buf)
		if n > 0 {
			if sendErr := stream.Send(&guest.ForwardReply{Data: buf[:n]}); sendErr != nil {
				return sendErr
			}
		}
		if err == io.EOF {
			return nil
		}
		if err != nil {
			select {
			case e := <-failed:
				return e
			default:
				return err
			}
		}
	}
}

type duplex interface {
	net.Conn
	CloseWrite() error
}

func bridge(ctx context.Context, a, b duplex) error {
	done := make(chan error, 2)
	copyHalf := func(dst, src duplex) {
		_, err := io.Copy(dst, src)
		if err == nil {
			err = dst.CloseWrite()
		}
		done <- err
	}
	go copyHalf(a, b)
	go copyHalf(b, a)
	for range 2 {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case err := <-done:
			if err != nil {
				return err
			}
		}
	}
	return nil
}
