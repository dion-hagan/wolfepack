package den

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"

	"github.com/dion-hagan/wolfepack/packages/howl/internal/config"
)

// Log defaults shared by `howl logs` and `howl den logs`.
const (
	// DefaultLogLines is how many trailing lines each source shows by default.
	DefaultLogLines = 80
	// DefaultLogPollInterval is the follow-mode poll cadence.
	DefaultLogPollInterval = 200 * time.Millisecond

	// tailChunkSize is the backward-read chunk used by TailLines.
	tailChunkSize = 8192
	// streamReadSize is the forward-read buffer used by follow mode.
	streamReadSize = 32 * 1024
)

// LogSource is one resolvable log file with the label shown in output.
type LogSource struct {
	Key   string // err | out | proxy | ngrok | bridge
	Label string // server | proxy | ngrok | bridge
	Path  string
}

// LogPathInfo is a resolved source plus its on-disk state (for `howl logs --path`).
type LogPathInfo struct {
	Key    string
	Label  string
	Path   string
	Exists bool
	Size   int64
}

// LogOptions configures one StreamLogs run.
type LogOptions struct {
	Source       string
	Lines        int
	Follow       bool
	ErrorsOnly   bool
	Grep         string
	Raw          bool
	PollInterval time.Duration
}

// ResolveLogSources maps a source name (all|server|err|out|proxy|ngrok|bridge,
// case-insensitive; empty means all) to the log files behind it.
func ResolveLogSources(paths config.Paths, source string) ([]LogSource, error) {
	src := strings.ToLower(strings.TrimSpace(source))
	if src == "" {
		src = "all"
	}
	errLog := filepath.Join(paths.ClaudeHome, "wolfeden-server.err.log")
	outLog := filepath.Join(paths.ClaudeHome, "wolfeden-server.log")
	proxyLog := filepath.Join(paths.ClaudeHome, "wolfeden-proxy.log")
	ngrokLog := filepath.Join(paths.ClaudeHome, "wolfeden-ngrok.log")
	bridgeLog := strings.TrimSpace(os.Getenv("WOLFEPACK_BRIDGE_LOG_PATH"))
	if bridgeLog == "" {
		bridgeLog = filepath.Join(paths.HomeDir, ".wolfepack", "bridge-log.jsonl")
	}
	serverErr := LogSource{Key: "err", Label: "server", Path: errLog}
	serverOut := LogSource{Key: "out", Label: "server", Path: outLog}
	proxy := LogSource{Key: "proxy", Label: "proxy", Path: proxyLog}
	ngrok := LogSource{Key: "ngrok", Label: "ngrok", Path: ngrokLog}
	bridge := LogSource{Key: "bridge", Label: "bridge", Path: bridgeLog}
	switch src {
	case "all":
		return []LogSource{serverErr, serverOut, proxy, ngrok}, nil
	case "server":
		return []LogSource{serverErr, serverOut}, nil
	case "err":
		return []LogSource{serverErr}, nil
	case "out":
		return []LogSource{serverOut}, nil
	case "proxy":
		return []LogSource{proxy}, nil
	case "ngrok":
		return []LogSource{ngrok}, nil
	case "bridge":
		return []LogSource{bridge}, nil
	default:
		return nil, fmt.Errorf("unknown log source %q; choose one of: all, server, err, out, proxy, ngrok, bridge", source)
	}
}

// InspectLogPaths reports existence and size for each source.
func InspectLogPaths(sources []LogSource) []LogPathInfo {
	out := make([]LogPathInfo, 0, len(sources))
	for _, src := range sources {
		info := LogPathInfo{Key: src.Key, Label: src.Label, Path: src.Path}
		if st, err := os.Stat(src.Path); err == nil {
			info.Exists = true
			info.Size = st.Size()
		}
		out = append(out, info)
	}
	return out
}

// errorTokens match anywhere in a line, exactly as written (server.py and
// ngrok emit these with stable capitalisation).
var errorTokens = []string{
	"Traceback", "Error", "Exception", "lvl=eror", "lvl=crit", "ERR_NGROK",
}

// statusCodes are HTTP failure codes, always matched with their leading space
// so "1500" or "5001" never match. A code counts when it ends the line or is
// followed by a space or hyphen (e.g. " 500 ", " 500-", " 500" at end).
var statusCodes = []string{" 500", " 502", " 503", " 504"}

// IsErrorLine reports whether a log line looks like an error: a traceback, an
// exception, an Error/lvl=eror/lvl=crit record, an ngrok failure, or an HTTP
// 5xx status.
func IsErrorLine(line string) bool {
	for _, tok := range errorTokens {
		if strings.Contains(line, tok) {
			return true
		}
	}
	for _, code := range statusCodes {
		for i := 0; ; {
			idx := strings.Index(line[i:], code)
			if idx < 0 {
				break
			}
			pos := i + idx + len(code)
			if pos >= len(line) || line[pos] == ' ' || line[pos] == '-' {
				return true
			}
			i += idx + 1
		}
	}
	return false
}

// BuildLineFilter composes the --errors and --grep filters (logical AND).
// Grep is a case-insensitive regex; an invalid pattern degrades to a
// case-insensitive literal substring match so plain searches never crash.
func BuildLineFilter(errorsOnly bool, grepPattern string) (func(string) bool, error) {
	var match *regexp.Regexp
	if grepPattern != "" {
		re, err := regexp.Compile("(?i)" + grepPattern)
		if err != nil {
			re, err = regexp.Compile("(?i)" + regexp.QuoteMeta(grepPattern))
			if err != nil {
				return nil, fmt.Errorf("invalid --grep pattern %q: %w", grepPattern, err)
			}
		}
		match = re
	}
	return func(line string) bool {
		if errorsOnly && !IsErrorLine(line) {
			return false
		}
		if match != nil && !match.MatchString(line) {
			return false
		}
		return true
	}, nil
}

// TailLines returns the trailing n lines of path plus the file size at read
// time (the offset a follow session should start from). A missing file is not
// an error: it yields (nil, 0, nil). n <= 0 yields (nil, fileSize, nil).
// Windows CRLF line endings are normalised (the \r is stripped).
func TailLines(path string, n int) ([]string, int64, error) {
	info, err := os.Stat(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, 0, nil
		}
		return nil, 0, err
	}
	size := info.Size()
	if n <= 0 {
		return nil, size, nil
	}
	f, err := os.Open(path)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, 0, nil
		}
		return nil, 0, err
	}
	defer f.Close()

	// Read backwards in chunks until the window is safe to cut: n+1 newlines
	// guarantees that even a line sliced mid-way by the chunk boundary can be
	// excluded, or until the file start is reached.
	var chunks [][]byte
	offset := size
	newlines := 0
	need := n + 1
	for offset > 0 {
		readN := int64(tailChunkSize)
		if readN > offset {
			readN = offset
		}
		offset -= readN
		chunk := make([]byte, readN)
		if _, rerr := f.ReadAt(chunk, offset); rerr != nil && rerr != io.EOF {
			return nil, size, rerr
		}
		chunks = append(chunks, chunk)
		newlines += bytes.Count(chunk, []byte{'\n'})
		if newlines >= need {
			break
		}
	}
	var buf []byte
	for i := len(chunks) - 1; i >= 0; i-- {
		buf = append(buf, chunks[i]...)
	}
	if len(buf) == 0 {
		return nil, size, nil
	}

	// Walk backwards to the window start: past the n-th newline from the end,
	// or past the (n+1)-th when the buffer ends in a newline (that terminator
	// only closes the last line). start stays 0 when the file holds fewer
	// lines than n.
	start := 0
	want := n
	if buf[len(buf)-1] == '\n' {
		want = n + 1
	}
	count := 0
	for i := len(buf) - 1; i >= 0; i-- {
		if buf[i] == '\n' {
			count++
			if count == want {
				start = i + 1
				break
			}
		}
	}

	lines := strings.Split(string(buf[start:]), "\n")
	if len(lines) > 0 && lines[len(lines)-1] == "" {
		// A trailing newline does not open an extra line.
		lines = lines[:len(lines)-1]
	}
	for i, ln := range lines {
		lines[i] = strings.TrimSuffix(ln, "\r")
	}
	if len(lines) > n {
		lines = lines[len(lines)-n:]
	}
	return lines, size, nil
}

// fileState tracks one followed file across poll ticks.
type fileState struct {
	offset  int64
	partial string
	info    os.FileInfo
	exists  bool
}

var (
	sameFileOnce    sync.Once
	sameFileWorksAt bool
)

// sameFileIdentity reports whether os.SameFile can be trusted on this
// platform to distinguish two stats of the same file. Go's identity support
// is platform-dependent, so probe once instead of assuming: when the probe
// fails, rotation detection falls back to the size check alone (never
// re-reading an unchanged file, which SameFile=false on every tick would do).
func sameFileIdentity() bool {
	sameFileOnce.Do(func() {
		sameFileWorksAt = false
		dir, err := os.MkdirTemp("", "howl-samefile-probe")
		if err != nil {
			return
		}
		defer os.RemoveAll(dir)
		p := filepath.Join(dir, "probe.log")
		if err := os.WriteFile(p, []byte("probe"), 0o644); err != nil {
			return
		}
		fi1, err := os.Stat(p)
		if err != nil {
			return
		}
		fi2, err := os.Stat(p)
		if err != nil {
			return
		}
		sameFileWorksAt = os.SameFile(fi1, fi2)
	})
	return sameFileWorksAt
}

// StreamLogs prints the trailing lines of each source and, with Follow, keeps
// emitting new lines until ctx is cancelled. Truncation, rotation and late
// file creation are handled by re-reading the changed file from its start.
// Lines carry the formatPrefix(src) label unless opts.Raw is set; when
// formatPrefix is nil and not raw, a plain "[label] " prefix is used.
func StreamLogs(ctx context.Context, sources []LogSource, opts LogOptions, out io.Writer, formatPrefix func(src LogSource) string) error {
	if opts.Lines < 0 {
		opts.Lines = DefaultLogLines
	}
	if opts.PollInterval <= 0 {
		opts.PollInterval = DefaultLogPollInterval
	}
	filter, err := BuildLineFilter(opts.ErrorsOnly, opts.Grep)
	if err != nil {
		return err
	}
	prefix := formatPrefix
	if prefix == nil && !opts.Raw {
		prefix = func(src LogSource) string { return "[" + src.Label + "] " }
	}
	emit := func(src LogSource, line string) {
		if !filter(line) {
			return
		}
		if !opts.Raw && prefix != nil {
			fmt.Fprintln(out, prefix(src)+line)
			return
		}
		fmt.Fprintln(out, line)
	}

	states := make([]fileState, len(sources))
	for i, src := range sources {
		st := &states[i]
		info, statErr := os.Stat(src.Path)
		switch {
		case statErr == nil:
			st.exists = true
			st.info = info
		case os.IsNotExist(statErr):
			continue // nothing to show yet; follow mode picks the file up if it appears
		default:
			return statErr
		}
		lines, endOffset, tailErr := TailLines(src.Path, opts.Lines)
		if tailErr != nil {
			return tailErr
		}
		st.offset = endOffset
		for _, ln := range lines {
			emit(src, ln)
		}
	}
	if !opts.Follow {
		return nil
	}

	ticker := time.NewTicker(opts.PollInterval)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
			for i, src := range sources {
				pollSource(src, &states[i], emit)
			}
		}
	}
}

// pollSource advances one followed file: detect truncation/rotation/late
// creation, then read and emit every complete new line. The file handle is
// opened and closed per tick so Windows writers can rotate or overwrite the
// log without sharing violations.
func pollSource(src LogSource, st *fileState, emit func(LogSource, string)) {
	info, err := os.Stat(src.Path)
	if err != nil {
		if os.IsNotExist(err) {
			// Gone (rotated away or stopped): reset so a re-created file is
			// read from its start.
			st.exists = false
			st.offset = 0
			st.partial = ""
			st.info = nil
		}
		return
	}
	switch {
	case !st.exists:
		// Created after the follow session started.
		st.exists = true
		st.offset = 0
		st.partial = ""
	case info.Size() < st.offset:
		// Truncated in place.
		st.offset = 0
		st.partial = ""
	case st.info != nil && sameFileIdentity() && !os.SameFile(st.info, info):
		// Replaced by a different file (rename-rotate then recreate).
		st.offset = 0
		st.partial = ""
	}
	st.info = info
	if info.Size() <= st.offset {
		return
	}
	f, err := os.Open(src.Path)
	if err != nil {
		return
	}
	if _, serr := f.Seek(st.offset, io.SeekStart); serr != nil {
		f.Close()
		return
	}
	buf := make([]byte, streamReadSize)
	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			data := st.partial + string(buf[:n])
			st.partial = ""
			for {
				idx := strings.IndexByte(data, '\n')
				if idx < 0 {
					break
				}
				emit(src, strings.TrimSuffix(data[:idx], "\r"))
				data = data[idx+1:]
			}
			st.partial = data
			st.offset += int64(n)
		}
		if rerr != nil {
			break
		}
	}
	f.Close()
}
