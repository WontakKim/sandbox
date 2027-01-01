package config

import (
	"bytes"
	"crypto/ed25519"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"math/big"
	"testing"
	"time"
)

func TestPublicTLSRoots(t *testing.T) {
	key := ed25519.NewKeyFromSeed(make([]byte, ed25519.SeedSize))
	root := x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test root"}, BasicConstraintsValid: true, IsCA: true, NotAfter: time.Unix(2000000000, 0), KeyUsage: x509.KeyUsageCertSign}
	cert := func(c, parent x509.Certificate) []byte {
		der, err := x509.CreateCertificate(nil, &c, &parent, key.Public(), key)
		must(t, err)
		return der
	}
	der := cert(root, root)
	server := root
	server.ExtKeyUsage = []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}
	server.KeyUsage = 0
	tls := cert(server, server)
	client := root
	client.ExtKeyUsage = []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}
	leaf := root
	leaf.IsCA = false
	leaf.KeyUsage = x509.KeyUsageDigitalSignature
	nonSigner := root
	nonSigner.KeyUsage = leaf.KeyUsage
	issuer := root
	issuer.Subject.CommonName = "other"
	for _, invalid := range [][]byte{cert(client, client), cert(leaf, leaf), cert(nonSigner, nonSigner), cert(root, issuer)} {
		out, err := bundle([]authority{{der: invalid}})
		must(t, err)
		if len(out) > 0 {
			t.Fatal("exported ineligible CA")
		}
	}
	for _, veto := range []trustRule{{result: 3}, {result: 2}, {result: 4}, {restricted: true}, {result: 1, restricted: true}} {
		out, err := bundle([]authority{{der: der}, {der: der, rules: []trustRule{{}, veto}}})
		must(t, err)
		if len(out) > 0 {
			t.Fatal("restriction ignored")
		}
	}
	a, b := authority{der: der}, authority{der: tls, rules: []trustRule{{}, {result: 1}}}
	first, err := bundle([]authority{a, b, a})
	must(t, err)
	second, err := bundle([]authority{b, a})
	must(t, err)
	if !bytes.Equal(first, second) {
		t.Fatal("unstable trust output")
	}
	expected := map[string]bool{string(der): true, string(tls): true}
	for len(first) > 0 {
		block, rest := pem.Decode(first)
		if block == nil || block.Type != "CERTIFICATE" || !expected[string(block.Bytes)] {
			t.Fatal("unexpected PEM")
		}
		delete(expected, string(block.Bytes))
		first = rest
	}
	if len(expected) > 0 {
		t.Fatal("missing root")
	}
	if partial, err := bundle([]authority{a, {der: []byte("invalid")}}); err == nil || len(partial) > 0 {
		t.Fatal("partial PEM")
	}
}

func TestHostCAReadFailureOrBypass(t *testing.T) {
	p := fixture(t)
	plan := resolved(t, p)
	calls := 0
	read := func(admin bool) ([]authority, error) {
		calls++
		if admin {
			return nil, errors.New("trust unavailable")
		}
		return nil, nil
	}
	if data, err := plan.hostCAs(read); err == nil || len(data) != 0 || calls != 2 {
		t.Fatal("partial export", calls)
	}
	put(t, p.Path+"/.sbx/config.yaml", "trust_host_cas: false")
	off := resolved(t, p)
	out, err := off.hostCAs(read)
	must(t, err)
	if len(out) > 0 || calls != 2 {
		t.Fatal("queried disabled trust")
	}
}
