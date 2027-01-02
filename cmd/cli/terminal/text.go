package terminal

import "strconv"

// Text escapes control characters in host diagnostics and table cells, never guest output.
func Text(s string) string {
	quoted := strconv.Quote(s)
	return quoted[1 : len(quoted)-1]
}
