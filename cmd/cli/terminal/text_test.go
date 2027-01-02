package terminal

import (
	"io"
	"os"
	"testing"

	"github.com/creack/pty"
)

func TestFit(t *testing.T) {
	for _, tc := range []struct {
		text    string
		columns int
		want    string
	}{
		{"run", 8, "run"},
		{"界e\u0301", 3, "界e\u0301"},
		{"界e\u0301ab", 4, "界e\u0301…"},
		{"a界b", 3, "a…"},
		{"界", 1, "…"},
		{"run", 0, ""},
		{"run", -1, ""},
		{Text("a\x1b\n"), 6, `a\x1b…`},
	} {
		if got := Fit(tc.text, tc.columns); got != tc.want {
			t.Errorf("Fit(%q, %d) = %q, want %q", tc.text, tc.columns, got, tc.want)
		}
	}
}

func TestWidth(t *testing.T) {
	for text, want := range map[string]int{
		"run": 3, "界": 2, "Ａ": 2, "e\u0301": 1, "a\u20dd": 1, "か\u3099": 2,
	} {
		if got := Width(text); got != want {
			t.Errorf("Width(%q) = %d, want %d", text, got, want)
		}
	}
}

func TestColumns(t *testing.T) {
	t.Setenv("NO_COLOR", "1")
	reader, writer, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	defer writer.Close()
	if Columns(writer) != 0 || Columns(io.Discard) != 0 {
		t.Fatal("redirected output should not have a terminal width")
	}
	master, slave, err := pty.Open()
	if err != nil {
		t.Fatal(err)
	}
	defer master.Close()
	defer slave.Close()
	for _, tc := range []struct{ cols, want int }{{0, 80}, {37, 37}, {123, 123}} {
		if err := pty.Setsize(master, &pty.Winsize{Rows: 24, Cols: uint16(tc.cols)}); err != nil {
			t.Fatal(err)
		}
		if got := Columns(slave); got != tc.want {
			t.Errorf("terminal reports %d columns: got %d, want %d", tc.cols, got, tc.want)
		}
	}
}
