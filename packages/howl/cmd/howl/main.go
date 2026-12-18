package main

import (
	"os"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/cli"
)

func main() {
	os.Exit(cli.Execute())
}
