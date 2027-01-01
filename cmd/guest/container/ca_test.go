package container

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/x509"
	"encoding/pem"
	"math/big"
	"os"
	"slices"
	"testing"

	"sbx/proto/guest"
)

func TestContainerTrust(t *testing.T) {
	root, dir := t.TempDir(), t.TempDir()
	if err := os.MkdirAll(root+"/etc/ssl/certs", 0755); err != nil {
		t.Fatal(err)
	}
	const path = "/etc/ssl/certs/ca-certificates.crt"
	if err := os.WriteFile(root+path, []byte("image default"), 0644); err != nil {
		t.Fatal(err)
	}
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	tmpl := &x509.Certificate{IsCA: true, BasicConstraintsValid: true, SerialNumber: big.NewInt(1)}
	der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, public, private)
	if err != nil {
		t.Fatal(err)
	}
	request := &guest.CreateContainer{HostCaPem: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})}
	if m, err := Trust(root, dir, &guest.CreateContainer{}); err != nil || m != nil {
		t.Fatal("unexpected default CA change")
	}
	m, err := Trust(root, dir, request)
	if err != nil {
		t.Fatal(err)
	}
	got, err := os.ReadFile(m.Source)
	if err != nil || m.Destination != path || !slices.Contains(m.Options, "ro") ||
		!bytes.Equal(got, append([]byte("image default\n"), request.HostCaPem...)) {
		t.Fatal("missing read-only merged CA file", err)
	}
	if data, err := os.ReadFile(root + path); err != nil || string(data) != "image default" {
		t.Fatal("changed image")
	}
	request.HostCaPem = []byte("not public certificates")
	if _, err := Trust(root, t.TempDir(), request); err == nil {
		t.Fatal("accepted invalid PEM")
	}
}
