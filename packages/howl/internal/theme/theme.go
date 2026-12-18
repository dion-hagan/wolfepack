package theme

import (
	"fmt"
	"os"
	"strings"

	"github.com/charmbracelet/lipgloss"
	"github.com/muesli/termenv"
)

// Color palette matching the warm fireside WolfeDen & setup.py feel.
const (
	ColorAmber   = "#E5A446"
	ColorGold    = "#F6C873"
	ColorCopper  = "#D67A3C"
	ColorCream   = "#F3ECE4"
	ColorMuted   = "#A4998D"
	ColorEmerald = "#4FD1A1"
	ColorCyan    = "#67C3E6"
	ColorRose    = "#E56B6F"
	ColorHearth  = "#221C18"
)

// Theme renders styled headings, rounded boxes, badges, and cozy ASCII wolf art.
type Theme struct {
	NoColor  bool
	Renderer *lipgloss.Renderer

	Amber   lipgloss.Style
	Gold    lipgloss.Style
	Copper  lipgloss.Style
	Cream   lipgloss.Style
	Muted   lipgloss.Style
	Emerald lipgloss.Style
	Cyan    lipgloss.Style
	Rose    lipgloss.Style
	Bold    lipgloss.Style
}

var defaultTheme = New(false)

// New builds a Theme. Pass noColor=true (or set NO_COLOR) to emit clean plain text.
func New(noColor bool) *Theme {
	if os.Getenv("NO_COLOR") != "" || os.Getenv("TERM") == "dumb" {
		noColor = true
	}
	r := lipgloss.NewRenderer(os.Stdout)
	if noColor {
		r.SetColorProfile(termenv.Ascii)
	}
	makeStyle := func(hex string, bold bool) lipgloss.Style {
		if noColor {
			if bold {
				return r.NewStyle().Bold(false)
			}
			return r.NewStyle()
		}
		st := r.NewStyle().Foreground(lipgloss.Color(hex))
		if bold {
			st = st.Bold(true)
		}
		return st
	}
	boldStyle := r.NewStyle()
	if !noColor {
		boldStyle = boldStyle.Bold(true)
	}
	return &Theme{
		NoColor:  noColor,
		Renderer: r,
		Amber:    makeStyle(ColorAmber, true),
		Gold:     makeStyle(ColorGold, false),
		Copper:   makeStyle(ColorCopper, false),
		Cream:    makeStyle(ColorCream, false),
		Muted:    makeStyle(ColorMuted, false),
		Emerald:  makeStyle(ColorEmerald, true),
		Cyan:     makeStyle(ColorCyan, true),
		Rose:     makeStyle(ColorRose, true),
		Bold:     boldStyle,
	}
}

// Default returns the package-level active theme.
func Default() *Theme { return defaultTheme }

// SetNoColor updates the active default theme for --no-color or --json commands.
func SetNoColor(noColor bool) {
	defaultTheme = New(noColor)
}

// DisableColor disables ANSI output cleanly for machine-readable JSON commands.
func DisableColor() {
	SetNoColor(true)
}

// Banner renders the cozy fireside ASCII wolf greeting matching setup.py and README.
func (t *Theme) Banner(tagline string) string {
	if tagline == "" {
		tagline = "Your Cozy AI Coding Pack"
	}
	artLines := []string{
		t.Amber.Render(`          / \      / \`),
		t.Amber.Render(`         /   \____/   \      `) + t.Bold.Render("HOWL // WolfePack CLI"),
		t.Gold.Render(`        /  _        _  \     `) + t.Cream.Render(tagline),
		t.Gold.Render(`       |  (o)  /\  (o)  |    `) + t.Muted.Render("One binary for Windows, macOS & Linux"),
		t.Copper.Render(`        \     /  \     /`),
		t.Copper.Render(`         \___(____)___/      `) + t.Cyan.Render("Alpha Lead + Beta Leads + Cheap/Local Pups"),
	}
	return "\n" + strings.Join(artLines, "\n") + "\n"
}

// MiniHeader prints a compact cozy wolf crest for subcommands like `howl doctor`.
func (t *Theme) MiniHeader(title, subtitle string) string {
	return fmt.Sprintf("%s  %s %s",
		t.Amber.Render("/\\_/\\"),
		t.Bold.Render(title),
		t.Muted.Render("— "+subtitle),
	)
}

// Box renders a rounded Unicode box around body lines with a styled title header.
func (t *Theme) Box(title string, lines []string, borderColor string) string {
	if borderColor == "" {
		borderColor = ColorAmber
	}
	body := strings.Join(lines, "\n")
	if t.NoColor {
		var out []string
		out = append(out, fmt.Sprintf("+-- %s --+", title))
		for _, ln := range lines {
			out = append(out, "| "+ln)
		}
		out = append(out, "+"+strings.Repeat("-", len(title)+6)+"+")
		return strings.Join(out, "\n")
	}
	titleRendered := t.Renderer.NewStyle().
		Bold(true).
		Foreground(lipgloss.Color(borderColor)).
		Render(title)

	boxStyle := t.Renderer.NewStyle().
		Border(lipgloss.RoundedBorder()).
		BorderForeground(lipgloss.Color(borderColor)).
		Padding(0, 2).
		Width(76)

	content := titleRendered + "\n" + body
	return boxStyle.Render(content)
}

// Badge formats a padded fixed-width status pill.
func (t *Theme) Badge(kind, label string) string {
	padded := fmt.Sprintf("[%-8s]", strings.ToUpper(kind))
	switch strings.ToLower(kind) {
	case "ok", "on", "ready":
		return t.Emerald.Render(padded) + " " + label
	case "warn", "setup", "pending", "optional":
		return t.Gold.Render(padded) + " " + label
	case "missing", "err", "fail":
		return t.Rose.Render(padded) + " " + label
	default:
		return t.Cyan.Render(padded) + " " + label
	}
}
