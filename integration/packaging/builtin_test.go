package packaging

import (
	"bytes"
	"os"
	"testing"

	"sbx/images/container/builtin"
)

func TestEmbeddedBuiltinRecipes(t *testing.T) {
	for _, name := range []string{"ubuntu", "claude", "codex", "pi"} {
		t.Run(name, func(t *testing.T) {
			source, err := os.ReadFile("../../images/container/builtin/" + name + "/Containerfile")
			if err != nil {
				t.Fatal(err)
			}
			t.Chdir(t.TempDir())
			recipe, err := builtin.Read(name)
			if err != nil {
				t.Fatal(err)
			}
			if len(bytes.TrimSpace(recipe)) == 0 || !bytes.Equal(recipe, source) {
				t.Fatal("embedded recipe is empty or differs from its source Containerfile")
			}
		})
	}
}
