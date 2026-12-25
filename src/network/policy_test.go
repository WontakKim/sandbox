package main

import (
	"errors"
	"io"
	"strings"
	"testing"
	"testing/iotest"
)

func TestReversePorts(t *testing.T) {
	for _, input := range []string{
		`{"default":"deny","rules":[],"reverse":[1024,65535]}`,
		`{"reverse":[],"default":"allow","rules":[]}`,
	} {
		if _, err := readStartupPolicy([]string{"/container", "vm", "--policy"}, strings.NewReader(input)); err != nil {
			t.Errorf("rejected valid policy %s: %v", input, err)
		}
	}
	for _, ports := range []string{
		`null`, `true`, `"2345"`, `2345.0`, `2e3`, `-1`, `0`, `53`, `1023`, `65536`, `2345,1024,2345`,
	} {
		input := `{"default":"deny","rules":[],"reverse":[` + ports + `]}`
		if _, err := readPolicy(strings.NewReader(input)); err == nil {
			t.Errorf("accepted invalid reverse ports [%s]", ports)
		}
	}
}

func TestInvalidPolicy(t *testing.T) {
	for _, input := range []string{
		``, `null`, `[]`, `{}`, `{"default":"deny"}`, `{"rules":[]}`,
		`{"default":"allow","rules":[]`, `{"default":"allow","rules":[]} {}`,
		`{"default":"allow","rules":[]}junk`, `{"default":"allow","rules":null}`,
		`{"default":"allow","rules":{}}`, `{"default":"allow","rules":[] ,"extra":1}`,
		`{"Default":"allow","rules":[]}`, `{"default":"ALLOW","rules":[]}`,
		`{"default":null,"rules":[]}`, `{"default":true,"rules":[]}`,
		`{"default":"deny","default":"allow","rules":[]}`,
		`{"default":"allow","rules":[],"ru\u006ces":[]}`,
		`{"default":"deny","reverse":[]}`, `{"rules":[],"reverse":[]}`,
		`{"default":"deny","rules":[],"reverse":[],"rev\u0065rse":[2345]}`,
		`{"default":"deny","rules":[],"reverse":null}`,
		`{"default":"deny","rules":[],"reverse":2345}`,
		`{"default":"deny","rules":[null]}`, `{"default":"deny","rules":[{}]}`,
		`{"default":"allow","rules":[{"block":"198.51.100.23"}]}`,
		`{"default":"deny","rules":[{"allow":123}]}`,
		`{"default":"deny","rules":[{"allow":"198.51.100.23","allow":"198.51.100.24"}]}`,
		`{"default":"deny","rules":[{"allow":"198.51.100.23","deny":"198.51.100.24"}]}`,
		`{"default":"deny","rules":[{"allow":"198.51.100.23","methods":["GET"]}]}`,
		`{"default":"deny","rules":[{"allow":"198.51.100.23","paths":["/api"]}]}`,
	} {
		if _, err := readPolicy(strings.NewReader(input)); err == nil {
			t.Errorf("accepted invalid policy %q", input)
		}
	}
}

func TestUnsupportedPolicyTargets(t *testing.T) {
	for _, target := range []string{
		"api.example.com", "*.example.com", "*", "", "https://api.example.com/",
		"198.51.100.23:443", "198.51.100.0/24", "198.51.100.023", " 198.51.100.23",
		"198.51.100.256", "::ffff:198.51.100.23", "2001:db8::1",
	} {
		input := `{"default":"allow","rules":[{"deny":"` + target + `"}]}`
		if _, err := readPolicy(strings.NewReader(input)); err == nil || !strings.Contains(err.Error(), "IPv4") {
			t.Errorf("expected IPv4 requirement for %q, got %v", target, err)
		}
	}
}

func TestUnreachablePolicyRules(t *testing.T) {
	for _, rules := range []string{
		`{"allow":"198.51.100.23"},{"deny":"198.51.100.23"}`,
		`{"deny":"198.51.100.23"},{"allow":"198.51.100.23"}`,
		`{"allow":"198.51.100.23"},{"allow":"198.51.100.23"}`,
		`{"allow":"0.1.2.3"}`, `{"allow":"127.0.0.1"}`, `{"allow":"169.254.1.2"}`,
		`{"deny":"224.0.0.1"}`, `{"allow":"255.255.255.255"}`, `{"allow":"192.168.127.2"}`,
	} {
		if _, err := readPolicy(strings.NewReader(`{"default":"deny","rules":[` + rules + `]}`)); err == nil {
			t.Errorf("accepted unreachable rule in %s", rules)
		}
	}
}

func TestPolicySize(t *testing.T) {
	const valid = `{"default":"deny","rules":[]}`
	limit := valid + strings.Repeat(" ", 65536-len(valid))
	mustReadPolicy(t, limit)
	if _, err := readPolicy(strings.NewReader(limit + " ")); err == nil {
		t.Error("accepted over 64 KiB")
	}
	broken := io.MultiReader(strings.NewReader(valid), iotest.ErrReader(io.ErrUnexpectedEOF))
	if _, err := readPolicy(broken); !errors.Is(err, io.ErrUnexpectedEOF) {
		t.Errorf("expected read error after valid prefix, got %v", err)
	}
}
