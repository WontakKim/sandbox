package share

import (
	"bytes"
	"math"
	"os"
	"testing"

	"sbx/proto/guest"
)

func TestDescriptorIO(t *testing.T) {
	for _, writable := range []bool{false, true} {
		g := grant(t, writable)
		path := g.Source.Path
		f, err := pin(g)
		check(t, err)
		defer f.Close()
		files := descriptors{"approved": f}
		request := func(r *guest.FileRequest, ok bool) *guest.FileReply {
			t.Helper()
			r.FileId = "approved"
			reply := files.handle(r)
			if (reply.Status == guest.FileReply_OK) != ok {
				t.Fatalf("%v writable=%v: %v", r.Kind, writable, reply.Status)
			}
			return reply
		}
		stat := request(&guest.FileRequest{Kind: guest.FileRequest_STAT}, true)
		if stat.Size != 5 || stat.Executable {
			t.Fatal("incorrect initial attributes")
		}
		check(t, os.WriteFile(path, []byte{'a', 0, 255}, 0600))
		check(t, os.Chmod(path, 0700))
		stat = request(&guest.FileRequest{Kind: guest.FileRequest_STAT}, true)
		if stat.Size != 3 || !stat.Executable {
			t.Fatal("stale attributes")
		}
		got := request(&guest.FileRequest{Kind: guest.FileRequest_READ, Offset: 1, Length: 10}, true)
		if !bytes.Equal(got.Data, []byte{0, 255}) {
			t.Fatal("partial read near EOF")
		}
		if len(request(&guest.FileRequest{Kind: guest.FileRequest_READ, Offset: 3, Length: 1}, true).Data) != 0 {
			t.Fatal("past EOF")
		}
		request(&guest.FileRequest{Kind: guest.FileRequest_WRITE, Offset: 1, Data: []byte("new")}, writable)
		request(&guest.FileRequest{Kind: guest.FileRequest_TRUNCATE, Offset: 3}, writable)
		request(&guest.FileRequest{Kind: guest.FileRequest_SYNC}, writable)
		want := []byte{'a', 0, 255}
		if writable {
			want = []byte("ane")
		}
		data, err := os.ReadFile(path)
		check(t, err)
		if !bytes.Equal(data, want) {
			t.Fatal("unexpected Host bytes after write and truncate")
		}
	}
}

func TestFileFrameLimitDoesNotLimitSparseOffsets(t *testing.T) {
	g := grant(t, true)
	f, err := pin(g)
	check(t, err)
	defer f.Close()
	files := descriptors{"ok": f}
	const offset = 4 << 20
	for _, request := range []*guest.FileRequest{
		{Kind: guest.FileRequest_TRUNCATE, FileId: "ok", Offset: offset},
		{Kind: guest.FileRequest_WRITE, FileId: "ok", Offset: 2 * offset, Data: []byte("x")},
	} {
		if files.handle(request).Status != guest.FileReply_OK {
			t.Fatal("rejected sparse operation", request.Kind)
		}
		info, err := os.Stat(g.Source.Path)
		check(t, err)
		if info.Size() != request.Offset+int64(len(request.Data)) {
			t.Fatal("unexpected file size", info.Size())
		}
	}
}

func TestMovedGrantCannotExposeEitherFile(t *testing.T) {
	g := grant(t, true)
	f, err := pin(g)
	check(t, err)
	defer f.Close()
	files := descriptors{"ok": f}
	path, moved := g.Source.Path, g.Source.Path+"-moved"
	check(t, os.Rename(path, moved))
	check(t, os.WriteFile(path, []byte("sibling"), 0600))
	if got := files.handle(&guest.FileRequest{Kind: guest.FileRequest_READ, FileId: "ok", Length: 8}); len(got.Data) != 0 || got.Status != guest.FileReply_DENIED {
		t.Error("read after identity replacement")
	}
	if got := files.handle(&guest.FileRequest{Kind: guest.FileRequest_TRUNCATE, FileId: "ok"}); got.Status != guest.FileReply_DENIED {
		t.Error("truncate after identity replacement")
	}
	for name, want := range map[string]string{path: "sibling", moved: "first"} {
		got, err := os.ReadFile(name)
		check(t, err)
		if string(got) != want {
			t.Error("changed bytes after identity replacement")
		}
	}
}

func TestRejectInvalidFileRequests(t *testing.T) {
	g := grant(t, true)
	f, err := pin(g)
	check(t, err)
	defer f.Close()
	files := descriptors{"ok": f}
	for _, r := range []*guest.FileRequest{
		{FileId: "../sibling", Kind: guest.FileRequest_READ, Length: 1},
		{FileId: "unapproved", Kind: guest.FileRequest_WRITE, Data: []byte("x")},
		{FileId: "ok", Kind: guest.FileRequest_READY},
		{FileId: "ok", Kind: 99},
		{FileId: "ok", Kind: guest.FileRequest_READ, Length: math.MaxUint32},
		{FileId: "ok", Kind: guest.FileRequest_READ, Length: 2, Offset: math.MaxInt64},
		{FileId: "ok", Kind: guest.FileRequest_WRITE, Data: make([]byte, guest.MaxFileIO+1)},
		{FileId: "ok", Kind: guest.FileRequest_WRITE, Data: []byte("x"), Offset: -1},
		{FileId: "ok", Kind: guest.FileRequest_TRUNCATE, Offset: -1},
		{FileId: "ok", Kind: guest.FileRequest_TRUNCATE, Length: 1},
	} {
		if got := files.handle(r); got.Status != guest.FileReply_DENIED || len(got.Data) != 0 {
			t.Errorf("accepted invalid request %v", r.Kind)
		}
	}
	data, err := os.ReadFile(g.Source.Path)
	check(t, err)
	if string(data) != "first" {
		t.Fatal("changed file on invalid request")
	}
	check(t, os.Link(g.Source.Path, g.Source.Path+"-other"))
	if files.handle(&guest.FileRequest{FileId: "ok", Kind: guest.FileRequest_WRITE, Data: []byte("x")}).Status == guest.FileReply_OK {
		t.Fatal("wrote after link count changed")
	}
}
