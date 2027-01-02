package command

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"strconv"
	"strings"
	"text/tabwriter"
	"time"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

func (r Request) Print(out io.Writer, reply *host.InspectReply) error {
	columns := 0
	if r.Format != "quiet" && r.Format != "json" {
		columns = terminal.Columns(out)
	}
	var ids workspacePrefixes
	// A longer selector may have disambiguated Workspaces absent from the reply.
	if columns > 0 && len(r.Inspect.Id) <= workspacePrefixLength {
		ids = indexWorkspaceIDs(reply)
	}
	var header []string
	var rows [][]string
	jsonRows := []any{}
	add := func(row any, fields ...string) {
		switch r.Format {
		case "json":
			jsonRows = append(jsonRows, row)
			return
		case "quiet":
			fields = fields[:1]
		}
		for i, s := range fields {
			fields[i] = terminal.Text(s)
		}
		rows = append(rows, fields)
	}
	switch r.Inspect.View {
	case host.InspectRequest_WORKSPACES:
		header = []string{"ID", "STATUS", "PROCESSES", "FORWARD", "REVERSE", "PROJECT"}
		home := strings.TrimRight(os.Getenv("HOME"), "/")
		for _, w := range reply.Workspaces {
			if r.Running && w.Status != "running" {
				continue
			}
			path := w.Path
			if columns > 0 && home != "" && (path == home || strings.HasPrefix(path, home+"/")) {
				path = "~" + path[len(home):]
			}
			add(w, ids.display(w.Id), w.Status, fmt.Sprint(w.ProcessCount), ports(w.Forward), ports(w.Reverse), path)
		}
	case host.InspectRequest_PROCESSES:
		header = []string{"ID", "WORKSPACE", "IMAGE", "ISOLATED", "STATUS", "STARTED", "COMMAND"}
		for _, p := range reply.Processes {
			isolation := "no"
			if p.Isolated {
				isolation = "yes"
			}
			add(p, p.Id, ids.display(p.WorkspaceId), p.Image, isolation, p.Status, timestamp(p.StartedUnix), p.Command)
		}
	case host.InspectRequest_IMAGES:
		header = []string{"SOURCE", "NAME", "PACKED", "UNPACKED", "STATUS"}
		for _, i := range reply.Images {
			add(i, i.Source, i.Name, size(i.PackedBytes, "-"), size(i.UnpackedBytes, "-"), i.Status)
		}
	case host.InspectRequest_CACHE:
		header = []string{"SOURCE", "NAME", "ALLOCATED", "EXCLUSIVE", "LAST USED"}
		for _, c := range reply.Cache {
			name := c.Name
			if c.Source == "workspace" {
				name = ids.display(name)
			}
			add(c, c.Source, name, size(&c.AllocatedBytes, "?"), size(c.ExclusiveBytes, "?"), timestamp(c.LastUsedUnix))
		}
	}
	if r.Format == "json" {
		return json.NewEncoder(out).Encode(jsonRows)
	}
	if columns > 0 {
		return printTable(out, columns, header, rows)
	}
	table := tabwriter.NewWriter(out, 0, 0, 2, ' ', 0)
	if r.Format != "quiet" {
		if _, err := fmt.Fprintln(table, strings.Join(header, "\t")); err != nil {
			return err
		}
	}
	for _, row := range rows {
		if _, err := fmt.Fprintln(table, strings.Join(row, "\t")); err != nil {
			return err
		}
	}
	return table.Flush()
}

const workspacePrefixLength = 12

// An empty entry marks an ambiguous selector, including rows hidden by --running.
type workspacePrefixes map[string]string

func indexWorkspaceIDs(reply *host.InspectReply) workspacePrefixes {
	ids := make(workspacePrefixes)
	add := func(id string) {
		if len(id) < workspacePrefixLength || !workspaceID.MatchString(id) {
			return
		}
		prefix := id[:workspacePrefixLength]
		if other, ok := ids[prefix]; ok && id != other {
			ids[prefix] = ""
			return
		}
		ids[prefix] = id
	}
	for _, w := range reply.Workspaces {
		add(w.Id)
	}
	for _, p := range reply.Processes {
		add(p.WorkspaceId)
	}
	for _, c := range reply.Cache {
		if c.Source == "workspace" {
			add(c.Name)
		}
	}
	return ids
}

func (ids workspacePrefixes) display(id string) string {
	if len(id) > workspacePrefixLength && ids[id[:workspacePrefixLength]] == id {
		return id[:workspacePrefixLength]
	}
	return id
}

func printTable(out io.Writer, columns int, header []string, rows [][]string) error {
	const gap = "  "
	table := append([][]string{header}, rows...)
	widths := make([]int, len(header))
	width := len(gap) * (len(header) - 1)
	for i := range header {
		for _, row := range table {
			widths[i] = max(widths[i], terminal.Width(row[i]))
		}
		width += widths[i]
	}
	if width > columns {
		return printRecords(out, columns, header, rows)
	}
	cells := make([]string, len(header))
	for n, row := range table {
		for i, value := range row {
			pad := strings.Repeat(" ", widths[i]-terminal.Width(value))
			switch header[i] {
			case "PROCESSES", "PACKED", "UNPACKED", "ALLOCATED", "EXCLUSIVE":
				value, pad = pad+value, ""
			case "STATUS":
				value = styleStatus(out, value)
			}
			if i < len(row)-1 {
				value += pad
			}
			cells[i] = value
		}
		line := strings.Join(cells, gap)
		if n == 0 {
			line = terminal.Style(out, "1", line)
		}
		if _, err := fmt.Fprintln(out, line); err != nil {
			return err
		}
	}
	return nil
}

func printRecords(out io.Writer, columns int, header []string, rows [][]string) error {
	if len(rows) == 0 {
		_, err := fmt.Fprintln(out, terminal.Style(out, "1", strings.Join(header, "\n")))
		return err
	}
	labels := make([]string, len(header))
	valueColumn := 0
	for i, label := range header {
		labels[i] = terminal.Style(out, "1", label)
		valueColumn = max(valueColumn, terminal.Width(label)+2)
	}
	for n, row := range rows {
		var record strings.Builder
		if n > 0 {
			record.WriteByte('\n')
		}
		for i, value := range row {
			gap := strings.Repeat(" ", valueColumn-terminal.Width(header[i]))
			if valueColumn+terminal.Width(value) > columns {
				gap = "\n"
			}
			if header[i] == "STATUS" {
				value = styleStatus(out, value)
			}
			fmt.Fprintln(&record, labels[i]+gap+value)
		}
		if _, err := io.WriteString(out, record.String()); err != nil {
			return err
		}
	}
	return nil
}

func styleStatus(out io.Writer, status string) string {
	name, _, _ := strings.Cut(status, ";")
	switch name {
	case "ready", "running":
		return terminal.Style(out, "32", status)
	case "built", "starting":
		return terminal.Style(out, "36", status)
	case "outdated", "stopping":
		return terminal.Style(out, "33", status)
	case "available":
		return terminal.Style(out, "2", status)
	case "unavailable":
		return terminal.Style(out, "31", status)
	case "recovery required":
		return terminal.Style(out, "1;31", status)
	}
	return status
}

func timestamp(seconds int64) string {
	if seconds == 0 {
		return "?"
	}
	return time.Unix(seconds, 0).Format(time.RFC3339)
}

func ports(numbers []uint32) string {
	if len(numbers) == 0 {
		return "-"
	}
	var names []string
	for _, port := range numbers {
		names = append(names, fmt.Sprint(port))
	}
	return strings.Join(names, ",")
}

func size(bytes *uint64, missing string) string {
	if bytes == nil {
		return missing
	}
	value := float64(*bytes)
	for _, unit := range []string{"B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"} {
		if value < 1024 {
			return strings.TrimSuffix(strconv.FormatFloat(value, 'f', 1, 64), ".0") + " " + unit
		}
		value /= 1024
	}
	return missing
}
