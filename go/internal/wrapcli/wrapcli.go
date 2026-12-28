// Package wrapcli handles CLI exits and defect reports for engine wrappers.
package wrapcli

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"runtime"
	"strings"

	"github.com/getsentry/sentry-go"

	"github.com/nikitatsym/tackbox/go/report"
)

// SENTRY_DSN and GLITCHTIP_DSN belong to the linted project.
const dsnEnv = "TACKBOX_DSN"

// UsageError is an expected refusal, not an incident for the developer.
type UsageError string

func (e UsageError) Error() string { return string(e) }

// Defect reports expose Stage and Reason. Keep paths, source and arguments in Err only.
type Defect struct {
	Stage, Reason string
	Err           error
}

func (d *Defect) Error() string { return d.Err.Error() }
func (d *Defect) Unwrap() error { return d.Err }

// EngineDefect leaves failures of user-installed engines local.
func EngineDefect(stage, reason string, err error) error {
	if os.Getenv("TACKBOX_USE_INSTALLED") == "1" {
		return err
	}
	return &Defect{Stage: stage, Reason: reason, Err: err}
}

// ShapeError must not quote input: its text can leave the machine.
type ShapeError string

func (e ShapeError) Error() string { return string(e) }

// JSONReason describes a parse failure without quoting input.
func JSONReason(err error) string {
	var shape ShapeError
	if errors.As(err, &shape) {
		return string(shape)
	}
	var syntax *json.SyntaxError
	if errors.As(err, &syntax) {
		return fmt.Sprintf("invalid JSON at byte %d", syntax.Offset)
	}
	var mismatch *json.UnmarshalTypeError
	if errors.As(err, &mismatch) {
		return fmt.Sprintf("want %v at byte %d", mismatch.Type, mismatch.Offset)
	}
	return "unexpected JSON shape"
}

// Run returns an exit code. A non-nil error raises it to at least 2.
type Run func(args []string, stdout, stderr io.Writer) (int, error)

// Main reports only defects and panics to TACKBOX_DSN, if set.
func Main(name, version string, run Run) {
	for _, a := range os.Args[1:] {
		if a == "--version" || a == "-version" {
			fmt.Printf("%s %s\n", name, version)
			return
		}
	}
	// no-report: report itself failed, capture would be a no-op
	if err := report.Init(report.Options{
		DSN:           os.Getenv(dsnEnv),
		Release:       name + "@" + version,
		Environment:   "production", // else the SDK takes the project's SENTRY_ENVIRONMENT
		SilentMissing: true,
		LogWriter:     io.Discard, // runAndFlush prints every failure itself
	}); err != nil {
		// err can quote the DSN.
		fmt.Fprintln(os.Stderr, name+": "+dsnEnv+" is not a valid DSN, defects are not reported")
	}
	if report.Ready() {
		sentry.CurrentHub().Client().AddEventProcessor(anonymize(name))
	}
	// no-report: normal exit
	os.Exit(runAndFlush(name, run))
}

// runAndFlush is apart from Main because os.Exit skips deferred calls.
func runAndFlush(name string, run Run) int {
	defer report.Flush()
	defer func() {
		if r := recover(); r != nil {
			report.Panic(name, panicReason(r))
			panic(r)
		}
	}()
	code, err := run(os.Args[1:], os.Stdout, os.Stderr)
	if err == nil {
		return code
	}
	fmt.Fprintln(os.Stderr, name+":", err)
	var defect *Defect
	if errors.As(err, &defect) {
		report.Error(context.Background(), "wrapper defect", errors.New(defect.Reason),
			map[string]string{"stage": defect.Stage}, "wrapcli.defect")
	}
	return max(code, 2)
}

// Application panic values may contain user data.
func panicReason(recovered any) string {
	if err, ok := recovered.(runtime.Error); ok {
		return err.Error()
	}
	return fmt.Sprintf("%T", recovered)
}

// The SDK adds host, project and build details by default.
func anonymize(name string) sentry.EventProcessor {
	return func(event *sentry.Event, _ *sentry.EventHint) *sentry.Event {
		event.ServerName = ""
		tags := map[string]string{"wrapper": name}
		if stage := event.Tags["stage"]; stage != "" {
			tags["stage"] = stage
			event.Fingerprint = []string{name, stage}
		}
		event.Tags = tags // the SDK adds the project's SENTRY_TAGS_*
		for _, exception := range event.Exception {
			if exception.Stacktrace == nil {
				continue
			}
			for i := range exception.Stacktrace.Frames {
				frame := &exception.Stacktrace.Frames[i]
				if frame.AbsPath != "" {
					frame.Filename = frame.Module + "/" + filepath.Base(frame.AbsPath)
					frame.AbsPath = ""
				}
			}
		}
		return event
	}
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

// Finding omits unknown locations; line 0 is invalid on the wire.
type Finding struct {
	File       string `json:"file,omitempty"`
	Line       int    `json:"line,omitempty"`
	Rule       string `json:"rule"`
	Message    string `json:"message,omitempty"`
	Suppressed bool   `json:"suppressed,omitempty"`
	MarkerKind string `json:"marker_kind,omitempty"`
	MarkerLine int    `json:"marker_line,omitempty"`
}
