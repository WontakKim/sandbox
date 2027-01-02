package bootstrap

import (
	"errors"
	"regexp"
	"strings"

	"sbx/proto/guest"
)

var idPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$`)

func ValidID(id string) bool { return idPattern.MatchString(id) }

func Identity(commandLine string) (guest.Mode, string, error) {
	var role, run []string
	for field := range strings.FieldsSeq(commandLine) {
		key, value, _ := strings.Cut(field, "=")
		switch key {
		case "sbx.mode":
			role = append(role, value)
		case "sbx.run":
			run = append(run, value)
		}
	}
	modes := map[string]guest.Mode{"runtime": guest.Mode_RUNTIME, "preparation": guest.Mode_PREPARATION, "builder": guest.Mode_BUILDER}
	if len(role) != 1 || modes[role[0]] == 0 || len(run) != 1 || !ValidID(run[0]) {
		return 0, "", errors.New("provide one valid sbx.mode and sbx.run")
	}
	return modes[role[0]], run[0], nil
}
