package container

import (
	"bytes"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"io"
	"os"
	"path/filepath"
	"unicode/utf8"

	specs "github.com/opencontainers/runtime-spec/specs-go"

	"sbx/proto/guest"
)

const GitDir = "/.sbx-git"

func InstallGit(dir string, p *specs.Process, r *guest.Process) (func() error, error) {
	if len(r.GitConfig) == 0 {
		return func() error { return nil }, nil
	}
	if _, ok := r.Environment["GIT_CONFIG_SYSTEM"]; ok || !utf8.Valid(r.GitConfig) || bytes.IndexByte(r.GitConfig, 0) >= 0 {
		return nil, errors.New("invalid or conflicting Git configuration")
	}
	f, err := os.CreateTemp(dir, "system-")
	if err != nil {
		return nil, err
	}
	remove := func() error { return os.Remove(f.Name()) }
	_, err = f.Write(r.GitConfig)
	if err == nil {
		err = f.Chmod(0444)
	}
	if err = errors.Join(err, f.Close()); err != nil {
		return nil, errors.Join(err, remove())
	}
	p.Env = append(p.Env, "GIT_CONFIG_SYSTEM="+GitDir+"/"+filepath.Base(f.Name()))
	return remove, nil
}

func Trust(root, dir string, r *guest.CreateContainer) (*specs.Mount, error) {
	if len(r.HostCaPem) == 0 {
		return nil, nil
	}
	const target = "/etc/ssl/certs/ca-certificates.crt"
	if err := checkTarget(root, target, false); err != nil {
		return nil, err
	}
	var data bytes.Buffer
	if st, err := os.Lstat(root + target); err == nil {
		if !st.Mode().IsRegular() || st.Size() > 16<<20 {
			return nil, unsafeMount
		}
		f, err := os.Open(root + target)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		if _, err = io.Copy(&data, f); err != nil {
			return nil, err
		}
		data.WriteByte('\n')
	} else if !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	rest := bytes.TrimSpace(r.HostCaPem)
	if len(rest) == 0 {
		return nil, errors.New("empty host CA data")
	}
	for len(rest) > 0 {
		block, next := pem.Decode(rest)
		if block == nil || block.Type != "CERTIFICATE" || len(block.Headers) > 0 {
			return nil, errors.New("expected public CA certificates")
		}
		ca, err := x509.ParseCertificate(block.Bytes)
		if err != nil || !ca.IsCA {
			return nil, errors.New("invalid CA certificate")
		}
		if err := pem.Encode(&data, block); err != nil {
			return nil, err
		}
		rest = bytes.TrimSpace(next)
	}
	source := dir + "/certificates.pem"
	if err := os.WriteFile(source, data.Bytes(), 0444); err != nil {
		return nil, err
	}
	return &specs.Mount{Source: source, Destination: target, Type: "bind", Options: []string{"bind", "nosuid", "nodev", "ro"}}, nil
}
