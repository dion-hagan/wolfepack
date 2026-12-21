package den

import (
	"bytes"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

func followOutput(t *testing.T, sources []LogSource, opts LogOptions, mutate func()) string {
	t.Helper()
	opts.Follow = true
	opts.Raw = true
	if opts.PollInterval <= 0 {
		opts.PollInterval = 10 * time.Millisecond
	}
	ctx, cancel := context.WithCancel(context.Background())
	var buf bytes.Buffer
	done := make(chan error, 1)
	go func() { done <- StreamLogs(ctx, sources, opts, &buf, nil) }()
	time.Sleep(60 * time.Millisecond) // initial pass + a few ticks
	if mutate != nil {
		mutate()
	}
	time.Sleep(150 * time.Millisecond) // let ticks observe the change
	cancel()
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("StreamLogs: %v", err)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("StreamLogs did not exit after context cancel")
	}
	return buf.String()
}

func writeTestFile(t *testing.T, path, content string) {
	t.Helper()
	if err := os.WriteFile(path, []byte(content), 0o644); err != nil {
		t.Fatalf("WriteFile(%s): %v", path, err)
	}
}

func TestTailLines(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	cases := []struct {
		name       string
		content    string
		n          int
		want       []string
		wantOffset int64
	}{
		{"exact n", "l1\nl2\nl3\nl4\nl5\n", 2, []string{"l4", "l5"}, 15},
		{"n larger than file", "l1\nl2\n", 10, []string{"l1", "l2"}, 6},
		{"n equals lines", "a\nb\nc\n", 3, []string{"a", "b", "c"}, 6},
		{"no trailing newline", "a\nb\nc", 2, []string{"b", "c"}, 5},
		{"single line no newline", "solo", 1, []string{"solo"}, 4},
		{"crlf stripped", "a\r\nb\r\nc\r\n", 2, []string{"b", "c"}, 9},
		{"empty lines kept", "a\n\n\nb\n", 2, []string{"", "b"}, 6},
		{"empty file", "", 5, nil, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			writeTestFile(t, p, tc.content)
			lines, off, err := TailLines(p, tc.n)
			if err != nil {
				t.Fatalf("TailLines: %v", err)
			}
			if !reflect.DeepEqual(lines, tc.want) {
				t.Errorf("TailLines(%q, %d) = %q, want %q", tc.content, tc.n, lines, tc.want)
			}
			if off != tc.wantOffset {
				t.Errorf("offset = %d, want %d", off, tc.wantOffset)
			}
		})
	}

	t.Run("n zero and negative return the size only", func(t *testing.T) {
		writeTestFile(t, p, "a\nb\n") // 4 bytes
		for _, n := range []int{0, -5} {
			lines, off, err := TailLines(p, n)
			if err != nil || lines != nil || off != 4 {
				t.Errorf("TailLines(n=%d) = (%q, %d, %v), want (nil, 4, nil)", n, lines, off, err)
			}
		}
	})

	t.Run("missing file is not an error", func(t *testing.T) {
		lines, off, err := TailLines(filepath.Join(dir, "nope.log"), 5)
		if err != nil || lines != nil || off != 0 {
			t.Errorf("TailLines(missing) = (%q, %d, %v), want (nil, 0, nil)", lines, off, err)
		}
	})
}

func TestTailLinesLargeFile(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "big.log")
	const total = 20000
	var b strings.Builder
	for i := 0; i < total; i++ {
		fmt.Fprintf(&b, "line-%06d padding\n", i)
	}
	content := b.String() // 20 bytes per line, chunks cut mid-line on purpose
	writeTestFile(t, p, content)

	cases := []struct {
		n    int
		want string // first expected line
		len  int
	}{
		{10, "line-019990 padding", 10},
		{1, fmt.Sprintf("line-%06d padding", total-1), 1},
		{5000, "line-015000 padding", 5000},
		{total + 100, "line-000000 padding", total},
	}
	for _, tc := range cases {
		lines, off, err := TailLines(p, tc.n)
		if err != nil {
			t.Fatalf("TailLines(n=%d): %v", tc.n, err)
		}
		if len(lines) != tc.len {
			t.Fatalf("TailLines(n=%d) returned %d lines, want %d", tc.n, len(lines), tc.len)
		}
		if lines[0] != tc.want {
			t.Errorf("TailLines(n=%d) first line = %q, want %q", tc.n, lines[0], tc.want)
		}
		last := fmt.Sprintf("line-%06d padding", total-1)
		if lines[len(lines)-1] != last {
			t.Errorf("TailLines(n=%d) last line = %q, want %q", tc.n, lines[len(lines)-1], last)
		}
		if off != int64(len(content)) {
			t.Errorf("TailLines(n=%d) offset = %d, want %d", tc.n, off, len(content))
		}
	}
}

func TestIsErrorLine(t *testing.T) {
	cases := []struct {
		line string
		want bool
	}{
		{"Traceback (most recent call last):", true},
		{"ValueError: bad thing", true},
		{"Exception in thread \"main\"", true},
		{"2026-12-18 12:00:01 lvl=eror msg=\"boom\"", true},
		{"2026-12-18 12:00:01 lvl=crit msg=\"dead\"", true},
		{"ERR_NGROK_99: tunnel failed", true},
		{"GET /api/sessions 502 12ms", true},
		{"POST /x 500", true},
		{"upstream 500- retrying", true},
		{"code 503 service unavailable", true},
		{"timeout after 504 gateway", true},
		{"GET /api/health 200 3ms", false},
		{"error: lowercase only", false},
		{"2026-12-18 12:00:01 lvl=info msg=\"fine\"", false},
		{"elapsed 5001ms", false},
		{"port 5000 closed", false},
		{"value 1500 total", false},
		{"status=500 inline", false},
		{"", false},
		{"all good", false},
	}
	for _, tc := range cases {
		if got := IsErrorLine(tc.line); got != tc.want {
			t.Errorf("IsErrorLine(%q) = %v, want %v", tc.line, got, tc.want)
		}
	}
}

func TestBuildLineFilter(t *testing.T) {
	t.Run("no filters pass everything", func(t *testing.T) {
		f, err := BuildLineFilter(false, "")
		if err != nil {
			t.Fatal(err)
		}
		if !f("anything") || !f("") {
			t.Error("empty filters should pass every line")
		}
	})

	t.Run("errors only", func(t *testing.T) {
		f, err := BuildLineFilter(true, "")
		if err != nil {
			t.Fatal(err)
		}
		if !f("Error: x") || !f("GET /x 502") {
			t.Error("expected error lines to pass")
		}
		if f("info line") {
			t.Error("expected plain lines to be filtered")
		}
	})

	t.Run("grep is case-insensitive substring", func(t *testing.T) {
		f, err := BuildLineFilter(false, "trace")
		if err != nil {
			t.Fatal(err)
		}
		if !f("Traceback here") || f("nope") {
			t.Error("grep substring matching failed")
		}
	})

	t.Run("grep is a regex when valid", func(t *testing.T) {
		f, err := BuildLineFilter(false, `5\d{2}`)
		if err != nil {
			t.Fatal(err)
		}
		if !f("code 502") || f("code 50") {
			t.Error("regex grep matching failed")
		}
	})

	t.Run("invalid grep falls back to literal", func(t *testing.T) {
		for _, pattern := range []string{"(", "[bad", "*star"} {
			f, err := BuildLineFilter(false, pattern)
			if err != nil {
				t.Fatalf("BuildLineFilter(%q) errored: %v", pattern, err)
			}
			if !f("line with " + pattern + " inside") {
				t.Errorf("literal fallback failed for %q", pattern)
			}
			if f("clean line") {
				t.Errorf("literal fallback leaked for %q", pattern)
			}
		}
	})

	t.Run("errors and grep compose with AND", func(t *testing.T) {
		f, err := BuildLineFilter(true, "error")
		if err != nil {
			t.Fatal(err)
		}
		if !f("Error: boom") {
			t.Error("error line matching grep should pass")
		}
		if f("info 500") {
			t.Error("grep match without an error marker should fail")
		}
		if f("GET /x 500 retry") {
			t.Error("error line without a grep match should fail")
		}
	})
}

func TestResolveLogSources(t *testing.T) {
	home := t.TempDir()
	claude := t.TempDir()
	t.Setenv("WOLFEPACK_BRIDGE_LOG_PATH", "")
	paths := config.Paths{HomeDir: home, ClaudeHome: claude}

	errP := filepath.Join(claude, "wolfeden-server.err.log")
	outP := filepath.Join(claude, "wolfeden-server.log")
	proxyP := filepath.Join(claude, "wolfeden-proxy.log")
	ngP := filepath.Join(claude, "wolfeden-ngrok.log")
	bridgeDefault := filepath.Join(home, ".wolfepack", "bridge-log.jsonl")

	t.Run("all and empty default to err+out+proxy+ngrok", func(t *testing.T) {
		for _, src := range []string{"all", "", "  ALL  "} {
			sources, err := ResolveLogSources(paths, src)
			if err != nil {
				t.Fatalf("ResolveLogSources(%q): %v", src, err)
			}
			if len(sources) != 4 {
				t.Fatalf("ResolveLogSources(%q) = %d sources, want 4", src, len(sources))
			}
			want := []LogSource{
				{Key: "err", Label: "server", Path: errP},
				{Key: "out", Label: "server", Path: outP},
				{Key: "proxy", Label: "proxy", Path: proxyP},
				{Key: "ngrok", Label: "ngrok", Path: ngP},
			}
			if !reflect.DeepEqual(sources, want) {
				t.Errorf("ResolveLogSources(%q) = %+v, want %+v", src, sources, want)
			}
		}
	})

	t.Run("single sources", func(t *testing.T) {
		cases := map[string][]LogSource{
			"server": {{Key: "err", Label: "server", Path: errP}, {Key: "out", Label: "server", Path: outP}},
			"err":    {{Key: "err", Label: "server", Path: errP}},
			"out":    {{Key: "out", Label: "server", Path: outP}},
			"proxy":  {{Key: "proxy", Label: "proxy", Path: proxyP}},
			"ngrok":  {{Key: "ngrok", Label: "ngrok", Path: ngP}},
		}
		for src, want := range cases {
			sources, err := ResolveLogSources(paths, strings.ToUpper(src))
			if err != nil {
				t.Fatalf("ResolveLogSources(%q): %v", src, err)
			}
			if !reflect.DeepEqual(sources, want) {
				t.Errorf("ResolveLogSources(%q) = %+v, want %+v", src, sources, want)
			}
		}
	})

	t.Run("bridge honours env override then home default", func(t *testing.T) {
		sources, err := ResolveLogSources(paths, "bridge")
		if err != nil {
			t.Fatal(err)
		}
		if len(sources) != 1 || sources[0].Path != bridgeDefault || sources[0].Label != "bridge" {
			t.Fatalf("default bridge = %+v, want %s", sources, bridgeDefault)
		}
		custom := filepath.Join(home, "custom.jsonl")
		t.Setenv("WOLFEPACK_BRIDGE_LOG_PATH", custom)
		sources, err = ResolveLogSources(paths, "bridge")
		if err != nil {
			t.Fatal(err)
		}
		if len(sources) != 1 || sources[0].Path != custom {
			t.Fatalf("override bridge = %+v, want %s", sources, custom)
		}
	})

	t.Run("invalid source lists the choices", func(t *testing.T) {
		_, err := ResolveLogSources(paths, "nope")
		if err == nil {
			t.Fatal("expected an error for an unknown source")
		}
		for _, choice := range []string{"all", "server", "err", "out", "proxy", "ngrok", "bridge"} {
			if !strings.Contains(err.Error(), choice) {
				t.Errorf("error %q should mention %q", err.Error(), choice)
			}
		}
	})
}

func TestInspectLogPaths(t *testing.T) {
	dir := t.TempDir()
	errP := filepath.Join(dir, "e.log")
	outP := filepath.Join(dir, "o.log")
	writeTestFile(t, errP, "0123456789")
	writeTestFile(t, outP, "abc")
	sources := []LogSource{
		{Key: "err", Label: "server", Path: errP},
		{Key: "out", Label: "server", Path: outP},
		{Key: "ngrok", Label: "ngrok", Path: filepath.Join(dir, "missing.log")},
	}
	infos := InspectLogPaths(sources)
	if len(infos) != 3 {
		t.Fatalf("got %d infos, want 3", len(infos))
	}
	if !infos[0].Exists || infos[0].Size != 10 || infos[0].Key != "err" || infos[0].Label != "server" || infos[0].Path != errP {
		t.Errorf("info[0] = %+v", infos[0])
	}
	if !infos[1].Exists || infos[1].Size != 3 {
		t.Errorf("info[1] = %+v", infos[1])
	}
	if infos[2].Exists || infos[2].Size != 0 || infos[2].Path == "" {
		t.Errorf("info[2] = %+v, want missing", infos[2])
	}
}

func TestStreamLogsInitialPass(t *testing.T) {
	dir := t.TempDir()
	errP := filepath.Join(dir, "wolfeden-server.err.log")
	outP := filepath.Join(dir, "wolfeden-server.log")
	ngP := filepath.Join(dir, "wolfeden-ngrok.log")
	writeTestFile(t, errP, "e1\ne2\ne3\n")
	writeTestFile(t, outP, "o1\no2\n")
	writeTestFile(t, ngP, "n1\nn2\nError: tunnel down\n")
	sources := []LogSource{
		{Key: "err", Label: "server", Path: errP},
		{Key: "out", Label: "server", Path: outP},
		{Key: "ngrok", Label: "ngrok", Path: ngP},
	}

	t.Run("default prefix per label", func(t *testing.T) {
		var buf bytes.Buffer
		if err := StreamLogs(context.Background(), sources, LogOptions{Lines: 2}, &buf, nil); err != nil {
			t.Fatal(err)
		}
		want := "[server] e2\n[server] e3\n[server] o1\n[server] o2\n[ngrok] n2\n[ngrok] Error: tunnel down\n"
		if buf.String() != want {
			t.Errorf("got %q, want %q", buf.String(), want)
		}
	})

	t.Run("raw drops prefixes even with a prefix func", func(t *testing.T) {
		var buf bytes.Buffer
		prefix := func(src LogSource) string { return "[X] " }
		opts := LogOptions{Lines: 1, Raw: true}
		if err := StreamLogs(context.Background(), sources, opts, &buf, prefix); err != nil {
			t.Fatal(err)
		}
		if want := "e3\no2\nError: tunnel down\n"; buf.String() != want {
			t.Errorf("got %q, want %q", buf.String(), want)
		}
	})

	t.Run("errors filter composes through StreamLogs", func(t *testing.T) {
		var buf bytes.Buffer
		opts := LogOptions{Lines: 10, ErrorsOnly: true, Raw: true}
		if err := StreamLogs(context.Background(), sources, opts, &buf, nil); err != nil {
			t.Fatal(err)
		}
		if want := "Error: tunnel down\n"; buf.String() != want {
			t.Errorf("got %q, want %q", buf.String(), want)
		}
	})

	t.Run("custom prefix func", func(t *testing.T) {
		var buf bytes.Buffer
		prefix := func(src LogSource) string { return "<" + src.Label + "> " }
		opts := LogOptions{Lines: 1}
		if err := StreamLogs(context.Background(), sources[:1], opts, &buf, prefix); err != nil {
			t.Fatal(err)
		}
		if want := "<server> e3\n"; buf.String() != want {
			t.Errorf("got %q, want %q", buf.String(), want)
		}
	})

	t.Run("missing sources are skipped silently", func(t *testing.T) {
		var buf bytes.Buffer
		missing := []LogSource{{Key: "ngrok", Label: "ngrok", Path: filepath.Join(dir, "gone.log")}}
		if err := StreamLogs(context.Background(), missing, LogOptions{Lines: 5, Raw: true}, &buf, nil); err != nil {
			t.Fatal(err)
		}
		if buf.Len() != 0 {
			t.Errorf("expected no output, got %q", buf.String())
		}
	})

	t.Run("negative lines fall back to the default", func(t *testing.T) {
		p := filepath.Join(dir, "many.log")
		var b strings.Builder
		for i := 0; i < 100; i++ {
			fmt.Fprintf(&b, "m%03d\n", i)
		}
		writeTestFile(t, p, b.String())
		var buf bytes.Buffer
		opts := LogOptions{Lines: -1, Raw: true}
		if err := StreamLogs(context.Background(), []LogSource{{Key: "out", Label: "server", Path: p}}, opts, &buf, nil); err != nil {
			t.Fatal(err)
		}
		lines := strings.Split(strings.TrimSuffix(buf.String(), "\n"), "\n")
		if len(lines) != DefaultLogLines {
			t.Fatalf("got %d lines, want %d", len(lines), DefaultLogLines)
		}
		if lines[0] != fmt.Sprintf("m%03d", 100-DefaultLogLines) {
			t.Errorf("first line = %q", lines[0])
		}
	})
}

func TestStreamLogsFollowAppends(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "a1\na2\n")
	sources := []LogSource{{Key: "err", Label: "server", Path: p}}

	out := followOutput(t, sources, LogOptions{Lines: 10}, func() {
		f, err := os.OpenFile(p, os.O_WRONLY|os.O_APPEND, 0o644)
		if err != nil {
			t.Fatalf("append: %v", err)
		}
		defer f.Close()
		if _, err := f.WriteString("a3\na4\n"); err != nil {
			t.Fatalf("write: %v", err)
		}
	})
	if !strings.Contains(out, "a3\n") || !strings.Contains(out, "a4\n") {
		t.Errorf("appended lines missing from output:\n%s", out)
	}
	if n := strings.Count(out, "a1"); n != 1 {
		t.Errorf("a1 emitted %d times, want 1:\n%s", n, out)
	}
}

func TestStreamLogsFollowLateCreation(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "wolfeden-ngrok.log") // does not exist yet
	sources := []LogSource{{Key: "ngrok", Label: "ngrok", Path: p}}

	out := followOutput(t, sources, LogOptions{Lines: 5}, func() {
		writeTestFile(t, p, "late1\nlate2\n")
	})
	if !strings.Contains(out, "late1\n") || !strings.Contains(out, "late2\n") {
		t.Errorf("late-created file lines missing:\n%s", out)
	}
}

func TestStreamLogsFollowTruncation(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "old1\nold2\nold3\n") // 15 bytes
	sources := []LogSource{{Key: "err", Label: "server", Path: p}}

	out := followOutput(t, sources, LogOptions{Lines: 10}, func() {
		f, err := os.OpenFile(p, os.O_WRONLY|os.O_TRUNC, 0o644)
		if err != nil {
			t.Fatalf("truncate: %v", err)
		}
		defer f.Close()
		if _, err := f.WriteString("new1\nnew2\n"); err != nil { // 10 bytes < 15
			t.Fatalf("write: %v", err)
		}
	})
	if !strings.Contains(out, "new1\n") || !strings.Contains(out, "new2\n") {
		t.Errorf("post-truncation lines missing:\n%s", out)
	}
	if n := strings.Count(out, "old1"); n != 1 {
		t.Errorf("old1 emitted %d times, want 1:\n%s", n, out)
	}
}

func TestStreamLogsFollowRotation(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "r1\nr2\nr3\nr4\n") // 16 bytes
	sources := []LogSource{{Key: "err", Label: "server", Path: p}}

	out := followOutput(t, sources, LogOptions{Lines: 10}, func() {
		if err := os.Rename(p, p+".1"); err != nil {
			t.Fatalf("rename: %v", err)
		}
		time.Sleep(50 * time.Millisecond) // let a tick see the gap
		writeTestFile(t, p, "fresh1\nfresh2\n")
	})
	if !strings.Contains(out, "fresh1\n") || !strings.Contains(out, "fresh2\n") {
		t.Errorf("post-rotation lines missing:\n%s", out)
	}
	if n := strings.Count(out, "r1"); n != 1 {
		t.Errorf("r1 emitted %d times, want 1:\n%s", n, out)
	}
}

func TestStreamLogsFollowUnchangedDoesNotDuplicate(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "u1\nu2\n")
	sources := []LogSource{{Key: "err", Label: "server", Path: p}}

	// ~15 ticks with no writes: output must stay exactly the initial pass.
	out := followOutput(t, sources, LogOptions{Lines: 5}, nil)
	if want := "u1\nu2\n"; out != want {
		t.Errorf("output = %q, want %q (unchanged file must not re-emit)", out, want)
	}
}

func TestStreamLogsFollowCancelReturnsNil(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "c1\n")
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	var buf bytes.Buffer
	err := StreamLogs(ctx, []LogSource{{Key: "err", Label: "server", Path: p}},
		LogOptions{Lines: 5, Follow: true, PollInterval: time.Millisecond, Raw: true}, &buf, nil)
	if err != nil {
		t.Fatalf("StreamLogs = %v, want nil", err)
	}
	if !strings.Contains(buf.String(), "c1") {
		t.Errorf("initial pass output missing: %q", buf.String())
	}
}

func TestStreamLogsPartialLineHeldUntilNewline(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "server.log")
	writeTestFile(t, p, "p1\n")
	sources := []LogSource{{Key: "err", Label: "server", Path: p}}

	out := followOutput(t, sources, LogOptions{Lines: 5}, func() {
		f, err := os.OpenFile(p, os.O_WRONLY|os.O_APPEND, 0o644)
		if err != nil {
			t.Fatalf("append: %v", err)
		}
		defer f.Close()
		if _, err := f.WriteString("half"); err != nil { // no newline yet
			t.Fatalf("write: %v", err)
		}
		time.Sleep(60 * time.Millisecond)
		if _, err := f.WriteString(" done\nnext\n"); err != nil {
			t.Fatalf("write: %v", err)
		}
	})
	if want := "p1\nhalf done\nnext\n"; out != want {
		t.Errorf("output = %q, want %q (partial line must wait for its newline)", out, want)
	}
}

func TestRotateLogIfOversized(t *testing.T) {
	dir := t.TempDir()

	t.Run("oversized rotates to .1", func(t *testing.T) {
		p := filepath.Join(dir, "a.log")
		writeTestFile(t, p, "0123456789A") // 11 bytes > 10
		rotateLogIfOversized(p, 10)
		if _, err := os.Stat(p); !os.IsNotExist(err) {
			t.Errorf("original still present: %v", err)
		}
		got, err := os.ReadFile(p + ".1")
		if err != nil || string(got) != "0123456789A" {
			t.Errorf("backup = %q, %v", got, err)
		}
	})

	t.Run("existing .1 is replaced", func(t *testing.T) {
		p := filepath.Join(dir, "b.log")
		writeTestFile(t, p, "0123456789A")
		writeTestFile(t, p+".1", "stale backup")
		rotateLogIfOversized(p, 10)
		got, err := os.ReadFile(p + ".1")
		if err != nil || string(got) != "0123456789A" {
			t.Errorf("backup = %q, %v", got, err)
		}
	})

	t.Run("small file untouched", func(t *testing.T) {
		p := filepath.Join(dir, "c.log")
		writeTestFile(t, p, "tiny")
		rotateLogIfOversized(p, 10)
		got, err := os.ReadFile(p)
		if err != nil || string(got) != "tiny" {
			t.Errorf("file = %q, %v", got, err)
		}
		if _, err := os.Stat(p + ".1"); !os.IsNotExist(err) {
			t.Errorf("unexpected backup: %v", err)
		}
	})

	t.Run("exactly max size untouched", func(t *testing.T) {
		p := filepath.Join(dir, "d.log")
		writeTestFile(t, p, "0123456789") // 10 bytes == max
		rotateLogIfOversized(p, 10)
		if _, err := os.Stat(p); err != nil {
			t.Errorf("file at exactly max should stay: %v", err)
		}
	})

	t.Run("missing file is a no-op", func(t *testing.T) {
		rotateLogIfOversized(filepath.Join(dir, "nope.log"), 10)
		if _, err := os.Stat(filepath.Join(dir, "nope.log.1")); !os.IsNotExist(err) {
			t.Errorf("unexpected backup created: %v", err)
		}
	})
}

func TestNgrokPIDPath(t *testing.T) {
	t.Run("honours CLAUDE_HOME", func(t *testing.T) {
		custom := t.TempDir()
		t.Setenv("CLAUDE_HOME", custom)
		if want := filepath.Join(custom, "wolfeden-ngrok.pid"); ngrokPIDPath() != want {
			t.Errorf("ngrokPIDPath = %q, want %q", ngrokPIDPath(), want)
		}
	})

	t.Run("falls back to home .claude", func(t *testing.T) {
		t.Setenv("CLAUDE_HOME", "   ")
		home, err := os.UserHomeDir()
		if err != nil {
			t.Skip("no home dir")
		}
		if want := filepath.Join(home, ".claude", "wolfeden-ngrok.pid"); ngrokPIDPath() != want {
			t.Errorf("ngrokPIDPath = %q, want %q", ngrokPIDPath(), want)
		}
	})
}
