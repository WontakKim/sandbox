package command

import (
	"encoding/json"
	"fmt"
	"io"
	"strconv"
	"strings"
	"text/tabwriter"
	"time"

	"sbx/cmd/cli/terminal"
	"sbx/proto/host"
)

func (r Request) Print(out io.Writer, reply *host.InspectReply) error {
	var header string
	var lines []string
	rows := []any{}
	add := func(row any, fields ...string) {
		switch r.Format {
		case "json":
			rows = append(rows, row)
		case "quiet":
			lines = append(lines, terminal.Text(fields[0]))
		default:
			for i, s := range fields {
				fields[i] = terminal.Text(s)
			}
			lines = append(lines, strings.Join(fields, "\t"))
		}
	}
	switch r.Inspect.View {
	case host.InspectRequest_WORKSPACES:
		header = "ID\tSTATUS\tPROCESSES\tFORWARD\tREVERSE\tPROJECT"
		for _, w := range reply.Workspaces {
			if !r.Running || w.Status == "running" {
				add(w, w.Id, w.Status, fmt.Sprint(w.ProcessCount), ports(w.Forward), ports(w.Reverse), w.Path)
			}
		}
	case host.InspectRequest_PROCESSES:
		header = "ID\tWORKSPACE\tIMAGE\tISOLATED\tSTATUS\tSTARTED\tCOMMAND"
		for _, p := range reply.Processes {
			isolation := "no"
			if p.Isolated {
				isolation = "yes"
			}
			add(p, p.Id, p.WorkspaceId, p.Image, isolation, p.Status, timestamp(p.StartedUnix), p.Command)
		}
	case host.InspectRequest_IMAGES:
		header = "SOURCE\tNAME\tPACKED\tUNPACKED\tSTATUS"
		for _, i := range reply.Images {
			add(i, i.Source, i.Name, size(i.PackedBytes, "-"), size(i.UnpackedBytes, "-"), i.Status)
		}
	case host.InspectRequest_CACHE:
		header = "SOURCE\tNAME\tALLOCATED\tEXCLUSIVE\tLAST USED"
		for _, c := range reply.Cache {
			add(c, c.Source, c.Name, size(&c.AllocatedBytes, "?"), size(c.ExclusiveBytes, "?"), timestamp(c.LastUsedUnix))
		}
	}
	if r.Format == "json" {
		return json.NewEncoder(out).Encode(rows)
	}
	table := tabwriter.NewWriter(out, 0, 0, 2, ' ', 0)
	if r.Format != "quiet" {
		if _, err := fmt.Fprintln(table, header); err != nil {
			return err
		}
	}
	for _, line := range lines {
		if _, err := fmt.Fprintln(table, line); err != nil {
			return err
		}
	}
	return table.Flush()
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
