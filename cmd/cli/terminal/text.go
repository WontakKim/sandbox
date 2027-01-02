package terminal

import (
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"unicode"

	"golang.org/x/term"
	"golang.org/x/text/width"
)

func CanStyle(out io.Writer) bool {
	file, ok := out.(*os.File)
	kind := os.Getenv("TERM")
	_, noColor := os.LookupEnv("NO_COLOR")
	return ok && kind != "" && kind != "dumb" && !noColor && term.IsTerminal(int(file.Fd()))
}

// Columns returns zero for redirected output and uses Window's 80-column
// fallback when a terminal has no size yet. Color preferences do not affect it.
func Columns(out io.Writer) int {
	file, ok := out.(*os.File)
	if !ok || !term.IsTerminal(int(file.Fd())) {
		return 0
	}
	columns, _, err := term.GetSize(int(file.Fd()))
	if err != nil || columns == 0 {
		return 80
	}
	return columns
}

// Width measures escaped, unstyled text in terminal cells.
func Width(text string) int {
	cells := 0
	for _, r := range text {
		cells += runeWidth(r)
	}
	return cells
}

// Fit truncates escaped, unstyled text, reserving one cell for an ellipsis
// only if the full line would overflow.
func Fit(text string, columns int) string {
	if columns <= 0 {
		return ""
	}
	cut := 0
	for i, r := range text {
		if columns > 0 {
			cut = i
		}
		columns -= runeWidth(r)
		if columns < 0 {
			return text[:cut] + "…"
		}
	}
	return text
}

func runeWidth(r rune) int {
	if unicode.In(r, unicode.Mn, unicode.Me) {
		return 0
	}
	switch width.LookupRune(r).Kind() {
	case width.EastAsianWide, width.EastAsianFullwidth:
		return 2
	}
	return 1
}

// Style takes trusted SGR parameters and text already safe to display.
func Style(out io.Writer, sgr, text string) string {
	if !CanStyle(out) {
		return text
	}
	return "\x1b[" + sgr + "m" + text + "\x1b[0m"
}

// The Host identifies warnings by prefix in progress frames.
func Notice(out io.Writer, message string) {
	if detail, ok := strings.CutPrefix(message, "Warning: "); ok {
		fmt.Fprintln(out, Style(out, "33", "Warning:"), Text(detail))
		return
	}
	fmt.Fprintln(out, Text(message))
}

// Text escapes control characters in host diagnostics and table cells, never guest output.
func Text(s string) string {
	quoted := strconv.Quote(s)
	return quoted[1 : len(quoted)-1]
}
