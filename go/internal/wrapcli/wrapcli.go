// Package wrapcli holds the shared entrypoint scaffolding for the engine
// wrapper commands (erclint-opengrep, tackbox-jscpd): --version handling,
// optional Sentry report init, and the run-to-exit contract.
package wrapcli

import (
	"context"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"github.com/nikitatsym/tackbox/go/report"
)

// UsageError is an expected refusal, not an incident for the developer.
type UsageError string

func (e UsageError) Error() string { return string(e) }

// Run returns an exit code or an error to diagnose with exit 2.
type Run func(args []string, stdout, stderr io.Writer) (int, error)

// Main reports operational failures to Sentry when configured. Usage errors
// go only to stderr.
func Main(name, version string, run Run) {
	for _, a := range os.Args[1:] {
		if a == "--version" || a == "-version" {
			fmt.Printf("%s %s\n", name, version)
			return
		}
	}
	if dsn := report.DSNFromEnv(); dsn != "" {
		// no-report: report itself failed, capture would be a no-op
		if err := report.Init(report.Options{
			DSN:           dsn,
			Release:       name,
			SilentMissing: true,
		}); err != nil {
			fmt.Fprintln(os.Stderr, name+": report init:", err)
		}
	}
	// no-report: normal exit
	os.Exit(runAndFlush(name, run))
}

// runAndFlush is apart from Main because os.Exit skips deferred calls.
func runAndFlush(name string, run Run) int {
	defer report.Flush()
	code, err := run(os.Args[1:], os.Stdout, os.Stderr)
	if err == nil {
		return code
	}
	if _, expected := err.(UsageError); !expected {
		report.Error(context.Background(), "wrapper failed", err, map[string]string{"area": "wrapcli.run", "bin": name}, "wrapcli.run")
	}
	fmt.Fprintln(os.Stderr, name+":", err)
	return 2
}

// ReadPathList reads a newline-separated list-file (UTF-8), returning its
// non-empty lines. Engines take the file/package list through such a file, not
// as thousands of positional args, so the spawn stays under ARG_MAX (E2BIG) on
// large repos.
func ReadPathList(path string) ([]string, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, fmt.Errorf("read path list %s: %w", path, err)
	}
	var out []string
	for _, line := range strings.Split(string(data), "\n") {
		line = strings.TrimSuffix(line, "\r")
		if line != "" {
			out = append(out, line)
		}
	}
	return out, nil
}

// ToAbs resolves each non-absolute arg against cwd, leaving absolutes alone.
func ToAbs(cwd string, args []string) []string {
	out := make([]string, len(args))
	for i, a := range args {
		if filepath.IsAbs(a) {
			out[i] = a
			continue
		}
		out[i] = filepath.Join(cwd, a)
	}
	return out
}

// Finding is the internal machine-mode contract: one JSON object per located
// finding.
type Finding struct {
	File       string `json:"file"`
	Line       int    `json:"line"`
	Rule       string `json:"rule"`
	Message    string `json:"message,omitempty"`
	Suppressed bool   `json:"suppressed,omitempty"`
	MarkerKind string `json:"marker_kind,omitempty"`
	MarkerLine int    `json:"marker_line,omitempty"`
}
