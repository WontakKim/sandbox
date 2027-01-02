package share

import (
	"context"
	"io"
	"syscall"
	"testing"

	"github.com/hanwen/go-fuse/v2/fuse"

	"sbx/proto/guest"
)

type host struct {
	guest.Guest_ShareFilesServer
	ctx     context.Context
	offer   *guest.FileOffer
	request *guest.FileRequest
	reply   *guest.FileReply
}

func (h *host) Context() context.Context        { return h.ctx }
func (h *host) Send(r *guest.FileRequest) error { h.request = r; return nil }
func (h *host) Recv() (*guest.FileReply, error) {
	if h.offer != nil {
		offer := h.offer
		h.offer = nil
		return &guest.FileReply{Offer: offer}, nil
	}
	if h.reply == nil {
		return nil, io.EOF
	}
	return h.reply, nil
}

func TestFileNodes(t *testing.T) {
	ctx := t.Context()
	for _, rw := range []bool{false, true} {
		m := &guest.Mount{Kind: guest.Mount_FILE, FileId: "cap", Target: "/mnt/one", Writable: rw}
		h := &host{ctx: ctx, offer: &guest.FileOffer{ContainerId: "ct", Files: []*guest.Mount{m}}}
		files, err := Receive(h)
		if err != nil {
			t.Fatal(err)
		}
		defer files.Close()
		raw := files.filesystem(2234, 2345)
		root := &fuse.InHeader{NodeId: 1}
		var e fuse.EntryOut
		if raw.Lookup(nil, root, "sibling", &e) != fuse.ENOENT || h.request != nil {
			t.Fatal("unapproved name reached the Host")
		}
		h.reply = &guest.FileReply{Status: guest.FileReply_DENIED}
		if code := raw.Lookup(nil, root, "cap", &e); code == fuse.OK {
			t.Fatal("kernel lookup succeeded after Host denied the descriptor")
		}
		h.reply = &guest.FileReply{Status: guest.FileReply_OK, Size: 7, Executable: true}
		if code := raw.Lookup(nil, root, "cap", &e); code != fuse.OK || e.Uid != 2234 || e.Gid != 2345 || e.Size != 7 || e.Mode&0500 != 0500 || (e.Mode&0200 != 0) != rw || e.Mode&0077 != 0 {
			t.Fatal("incorrect sandbox attributes", code, e)
		}
		in := fuse.InHeader{NodeId: e.NodeId}
		var open fuse.OpenOut
		if raw.Open(nil, &fuse.OpenIn{InHeader: in}, &open) != fuse.OK || open.OpenFlags&fuse.FOPEN_DIRECT_IO == 0 {
			t.Fatal("file reads could be served from stale kernel pages")
		}
		h.reply = &guest.FileReply{Status: guest.FileReply_OK, Data: []byte("ok")}
		result, code := raw.Read(nil, &fuse.ReadIn{InHeader: in, Offset: 2, Size: 3}, make([]byte, 3))
		if code != fuse.OK || h.request.FileId != "cap" || h.request.Kind != guest.FileRequest_READ || h.request.Length != 3 || h.request.Offset != 2 {
			t.Fatal("wrong read request", code)
		}
		data, code := result.Bytes(nil)
		result.Done()
		if code != fuse.OK || string(data) != "ok" {
			t.Fatal("read response", code)
		}
		var out fuse.AttrOut
		set := &fuse.SetAttrIn{}
		set.InHeader = in
		set.Valid = fuse.FATTR_MODE
		set.Mode = 0777
		h.request = nil
		if raw.SetAttr(nil, set, &out) == fuse.OK || h.request != nil {
			t.Fatal("chmod exposed")
		}
		if code := raw.Open(nil, &fuse.OpenIn{InHeader: in, Flags: syscall.O_RDWR}, &open); (code == fuse.OK) != rw {
			t.Fatal("wrong write access", code)
		}
		h.reply = &guest.FileReply{Status: guest.FileReply_OK}
		n, code := raw.Write(nil, &fuse.WriteIn{InHeader: in, Offset: 1, Size: 3}, []byte("new"))
		if (code == fuse.OK) != rw || rw && (n != 3 || h.request.Kind != guest.FileRequest_WRITE || string(h.request.Data) != "new" || h.request.Offset != 1) {
			t.Fatal("wrong write", code)
		}
		if code := raw.Fsync(nil, &fuse.FsyncIn{InHeader: in}); rw && (code != fuse.OK || h.request.Kind != guest.FileRequest_SYNC) {
			t.Fatal("sync", code)
		}
		set.Valid = fuse.FATTR_SIZE
		set.Size = 2
		h.reply.Size = 2
		if code := raw.SetAttr(nil, set, &out); (code == fuse.OK) != rw || !rw && h.request != nil {
			t.Fatal("truncate access", code)
		}
		if rw && (out.Uid != 2234 || out.Gid != 2345 || out.Size != 2) {
			t.Fatal("incorrect metadata after truncate", out)
		}
		h.reply = &guest.FileReply{Status: guest.FileReply_DENIED}
		if raw.GetAttr(nil, &fuse.GetAttrIn{InHeader: in}, &out) == fuse.OK {
			t.Fatal("Host denial ignored")
		}
		h.reply = nil
		if raw.GetAttr(nil, &fuse.GetAttrIn{InHeader: in}, &out) == fuse.OK || files.Active() {
			t.Fatal("stream loss ignored")
		}
	}
}
