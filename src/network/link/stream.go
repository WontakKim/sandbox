package link

import (
	"encoding/binary"
	"errors"
	"io"
	"net"
)

const (
	MTU        = 1500
	GuestMAC   = "\x02\x00\x00\x00\x00\x02"
	GatewayMAC = "\x02\x00\x00\x00\x00\x01"
	HostsReady = "host.sbx ready!\n"
)

var (
	Subnet    = net.IPNet{IP: net.IPv4(192, 168, 127, 0), Mask: net.CIDRMask(24, 32)}
	GuestIP   = net.IPv4(192, 168, 127, 2)
	GatewayIP = net.IPv4(192, 168, 127, 1)
)

type Challenge [16]byte

// AcceptStdio uses a little-endian uint16 length followed by an Ethernet frame.
type Frame [2 + 14 + MTU]byte

func (f *Frame) ReadFromStream(r io.Reader) ([]byte, error) {
	if _, err := io.ReadFull(r, f[:2]); err != nil {
		return nil, err
	}
	size := int(binary.LittleEndian.Uint16(f[:2]))
	if size < 14 || size > len(f)-2 {
		return nil, errors.New("invalid Ethernet frame length")
	}
	if _, err := io.ReadFull(r, f[2:2+size]); err != nil {
		return nil, io.ErrUnexpectedEOF
	}
	return f[:2+size], nil
}

func FromTap(tap io.Reader, stream io.Writer) error {
	var frame Frame
	for {
		n, err := tap.Read(frame[2:])
		if err != nil {
			return err
		}
		binary.LittleEndian.PutUint16(frame[:2], uint16(n))
		if _, err := stream.Write(frame[:2+n]); err != nil {
			return err
		}
	}
}

func ToTap(stream io.Reader, tap io.Writer) error {
	var buffer Frame
	for {
		frame, err := buffer.ReadFromStream(stream)
		if err != nil {
			return err
		}
		if _, err := tap.Write(frame[2:]); err != nil {
			return err
		}
	}
}
