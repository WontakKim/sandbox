package main

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"debug/buildinfo"
	"fmt"
	"io"
	"net/http"
	"os"
	"path"
	"path/filepath"
	"strings"
	"time"
)

type resource struct {
	name, url string
	size      int64
	digest    string
}

func (r resource) load(base string) ([]byte, error) {
	if base != "" {
		f, err := os.Open(filepath.Join(base, r.name, path.Base(r.url)))
		if err != nil {
			return nil, err
		}
		defer f.Close()
		return readVerified(f, r.size, r.digest)
	}
	client := http.Client{
		Timeout: 5 * time.Minute,
		CheckRedirect: func(req *http.Request, via []*http.Request) error {
			if req.URL.Scheme != "https" || len(via) >= 10 {
				return fmt.Errorf("refused insecure or excessive redirects")
			}
			return nil
		},
	}
	if !strings.HasPrefix(r.url, "https://") {
		return nil, fmt.Errorf("resource URL must use HTTPS")
	}
	resp, err := client.Get(r.url)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("download failed: HTTP %d", resp.StatusCode)
	}
	return readVerified(resp.Body, r.size, r.digest)
}

func readMember(r io.Reader, name string, size int64, digest string) ([]byte, error) {
	archive := tar.NewReader(r)
	for {
		h, err := archive.Next()
		if err == io.EOF {
			return nil, fmt.Errorf("missing archive member %s", name)
		}
		if err != nil {
			return nil, err
		}
		if h.Typeflag == tar.TypeReg && strings.TrimPrefix(h.Name, "./") == name {
			return readVerified(archive, size, digest)
		}
	}
}

func readGuest(name string) ([]byte, error) {
	data, err := os.ReadFile(name)
	if err != nil {
		return nil, err
	}
	info, err := buildinfo.Read(bytes.NewReader(data))
	if err != nil {
		return nil, fmt.Errorf("read guest build information: %w", err)
	}
	settings := make(map[string]string)
	for _, setting := range info.Settings {
		settings[setting.Key] = setting.Value
	}
	if settings["GOOS"] != "linux" || settings["GOARCH"] != "arm64" || settings["CGO_ENABLED"] != "0" {
		return nil, fmt.Errorf("build sbx-guest with GOOS=linux GOARCH=arm64 CGO_ENABLED=0")
	}
	return data, nil
}

func readVerified(r io.Reader, size int64, digest string) ([]byte, error) {
	data, err := io.ReadAll(io.LimitReader(r, size+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) != size || fmt.Sprintf("%x", sha256.Sum256(data)) != digest {
		return nil, fmt.Errorf("resource does not match its pinned size and SHA-256")
	}
	return data, nil
}
