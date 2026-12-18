package cli

import (
	"fmt"

	"github.com/spf13/cobra"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/setupcmd"
	"github.com/dion-hagan/wolfepack/packages/howl/internal/theme"
)

func newGlossaryCmd() *cobra.Command {
	return &cobra.Command{
		Use:   "glossary",
		Short: "Print cozy plain-English Jargon Decoder cards for WolfePack concepts",
		Run: func(cmd *cobra.Command, args []string) {
			t := theme.Default()
			fmt.Println(t.MiniHeader("howl glossary", "Plain-English Jargon Decoder"))
			fmt.Println()
			fmt.Print(setupcmd.RenderGlossary(t))
		},
	}
}
