package link

import (
	"bytes"
	"errors"
	"io"
	"testing"
	"testing/iotest"
)

func TestToTap(t *testing.T) {
	first, second := bytes.Repeat([]byte{1}, 42), bytes.Repeat([]byte{2}, 1514)
	stream := bytes.Join([][]byte{{42, 0}, first, {0xea, 5}, second}, nil)
	var frames [][]byte
	if err := ToTap(iotest.OneByteReader(bytes.NewReader(stream)), recordPacket{&frames}); !errors.Is(err, io.EOF) {
		t.Fatalf("expected EOF after complete frames: %v", err)
	}
	if len(frames) != 2 || !bytes.Equal(frames[0], first) || !bytes.Equal(frames[1], second) {
		t.Fatal("each complete Ethernet frame must reach TAP in a single write")
	}
}

func TestFromTap(t *testing.T) {
	frame := bytes.Repeat([]byte{7}, 1500)
	var stream bytes.Buffer
	if err := FromTap(bytes.NewReader(frame), &stream); !errors.Is(err, io.EOF) {
		t.Fatalf("expected end of TAP: %v", err)
	}
	if !bytes.Equal(stream.Bytes(), append([]byte{0xdc, 5}, frame...)) {
		t.Fatal("expected little-endian length and unmodified frame")
	}
}

func TestInvalidFraming(t *testing.T) {
	oversized := append([]byte{0xeb, 5}, make([]byte, 1515)...)
	for _, stream := range [][]byte{{0}, {0, 0}, {1, 0, 42}, {14, 0}, {14, 0, 1}, {0xeb, 5}, oversized} {
		var frames [][]byte
		err := ToTap(bytes.NewReader(stream), recordPacket{&frames})
		if err == nil || errors.Is(err, io.EOF) || len(frames) != 0 {
			t.Errorf("did not reject invalid stream %x", stream)
		}
	}
}

type recordPacket struct{ frames *[][]byte }

func (sink recordPacket) Write(p []byte) (int, error) {
	*sink.frames = append(*sink.frames, bytes.Clone(p))
	return len(p), nil
}
