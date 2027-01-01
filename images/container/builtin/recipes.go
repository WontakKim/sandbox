package builtin

import "embed"

//go:embed ubuntu/Containerfile claude/Containerfile codex/Containerfile pi/Containerfile
var recipes embed.FS

func Read(name string) ([]byte, error) {
	return recipes.ReadFile(name + "/Containerfile")
}
