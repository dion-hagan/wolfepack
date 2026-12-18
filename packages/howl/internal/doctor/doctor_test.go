package doctor

import (
	"testing"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func TestDoctorRunAndRenderNoColor(t *testing.T) {
	paths, err := config.ResolvePaths("", t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	rep := Run(paths)
	if len(rep.Tools) == 0 || len(rep.Services) == 0 {
		t.Fatalf("expected populated tools and services")
	}
	out := Render(theme.New(true), rep)
	if out == "" {
		t.Fatalf("expected non-empty doctor output")
	}
}
