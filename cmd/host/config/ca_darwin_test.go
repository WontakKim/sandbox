package config

import (
	"encoding/pem"
	"testing"

	"sbx/cmd/host/config/testdata/trust"
)

// Public test root generated offline with a disposable key.
const publicRoot = `-----BEGIN CERTIFICATE-----
MIIBMjCB2KADAgECAgEqMAoGCCqGSM49BAMCMA8xDTALBgNVBAMMBHJvb3QwIBcN
MjYxMjI0MTc1MzE5WhgPMjEwOTAyMTIxNzUzMTlaMA8xDTALBgNVBAMMBHJvb3Qw
WTATBgcqhkjOPQIBBggqhkjOPQMBBwNCAARhGg0dcUrznZ/eruzqq8irAbFLrCKq
SwxbVSJJFMy3CYGGc5SfNpe3PXSzREtc8vllZBj+S5iWBqF09Nv2H+GPoyMwITAP
BgNVHRMBAf8EBTADAQH/MA4GA1UdDwEB/wQEAwIBBjAKBggqhkjOPQQDAgNJADBG
AiEAwvtdi7SBZ3WCmjbtENMikuKnev6jTxSPHFNXJbXJemICIQDLixBF8LDRbQVB
twH6Vw/SZlNn0kgYNNN9xaf2p7v0RA==
-----END CERTIFICATE-----
`

type domainFixture struct {
	// A nil slice lists no certificates. An empty slice lists the root with no rules.
	rules []trust.Rule
	// A missing array can accompany even a success status.
	missingList, missingSettings *trustStatus
}

func nativeBundle(t *testing.T, plan *Plan, user, admin domainFixture) ([]byte, error) {
	t.Helper()
	root, _ := pem.Decode([]byte(publicRoot))
	if root == nil {
		t.Fatal("invalid public root fixture")
	}
	domains := map[trustDomain]domainFixture{trust.User: user, trust.Admin: admin}
	store := trustStore{
		copyCertificates: func(domain trustDomain, out *trustArray) trustStatus {
			input, ok := domains[domain]
			if !ok {
				t.Fatalf("unexpected trust domain %d", domain)
			}
			if input.missingList != nil {
				return *input.missingList
			}
			var der []byte
			if input.rules != nil {
				der = root.Bytes
			}
			*out = trustArray(trust.CopyCertificates(der))
			if *out == 0 {
				t.Fatal("could not create certificate fixture")
			}
			return 0
		},
		copySettings: func(cert trustCertificate, domain trustDomain, out *trustArray) trustStatus {
			input := domains[domain]
			if cert == 0 || input.rules == nil {
				t.Fatal("queried settings for an unlisted certificate")
			}
			if input.missingSettings != nil {
				return *input.missingSettings
			}
			*out = trustArray(trust.CopySettings(input.rules...))
			return 0
		},
	}
	return plan.hostCAs(store.readAuthorities)
}

func TestNativeTrustRules(t *testing.T) {
	plan := resolved(t, fixture(t))
	check := func(t *testing.T, user, admin []trust.Rule, want string) {
		t.Helper()
		out, err := nativeBundle(t, plan, domainFixture{rules: user}, domainFixture{rules: admin})
		must(t, err)
		if string(out) != want {
			t.Fatalf("got %d bytes, want %d bytes of public PEM", len(out), len(want))
		}
	}
	check(t, []trust.Rule{}, nil, publicRoot)
	check(t, nil, []trust.Rule{trust.Empty}, publicRoot)
	check(t, nil, []trust.Rule{trust.TrustRoot}, publicRoot)
	check(t, []trust.Rule{trust.Server}, nil, publicRoot)
	check(t, []trust.Rule{}, []trust.Rule{}, publicRoot)
	check(t, []trust.Rule{trust.Deny}, []trust.Rule{}, "")
	check(t, []trust.Rule{}, []trust.Rule{trust.Deny}, "")

	for name, rule := range map[string]trust.Rule{
		"deny": trust.Deny, "unspecified": trust.Unspecified, "trust as root": trust.TrustAsRoot,
		"boolean result": trust.BooleanResult, "TLS client": trust.Client, "named server": trust.NamedServer,
		"basic X509": trust.BasicX509, "policy string": trust.PolicyString, "application": trust.Application,
		"key usage": trust.KeyUsage, "allowed error": trust.AllowedError, "unknown": trust.Unknown,
	} {
		t.Run(name, func(t *testing.T) {
			check(t, nil, []trust.Rule{rule}, "")
			check(t, []trust.Rule{trust.Empty, rule}, nil, "")
		})
	}
}

func TestNativeTrustReads(t *testing.T) {
	plan := resolved(t, fixture(t))
	noSettings := trustStatus(trust.NoTrustSettings)
	absent := domainFixture{missingList: &noSettings}
	out, err := nativeBundle(t, plan, absent, domainFixture{})
	must(t, err)
	if len(out) != 0 {
		t.Fatal("exported from empty domains")
	}

	root := domainFixture{rules: []trust.Rule{}}
	denied, notFound, success := trustStatus(trust.InteractionNotAllowed), trustStatus(trust.ItemNotFound), trustStatus(0)
	for _, tc := range []struct {
		name        string
		user, admin domainFixture
	}{
		{"failed list", absent, domainFixture{missingList: &denied}},
		{"missing list", absent, domainFixture{missingList: &success}},
		{"failed list after grant", root, domainFixture{missingList: &denied}},
		{"missing list after grant", root, domainFixture{missingList: &success}},
		{"missing entry", root, domainFixture{rules: []trust.Rule{}, missingSettings: &notFound}},
		{"failed settings", root, domainFixture{rules: []trust.Rule{}, missingSettings: &denied}},
		{"missing settings", root, domainFixture{rules: []trust.Rule{}, missingSettings: &success}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if out, err := nativeBundle(t, plan, tc.user, tc.admin); err == nil || len(out) != 0 {
				t.Fatalf("failed trust read returned %d bytes, error %v", len(out), err)
			}
		})
	}
}
