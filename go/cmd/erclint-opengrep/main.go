// Command erclint-opengrep runs opengrep with the bundled erclint
// ruleset. The rules are embedded into the binary at build time so
// the binary is self-contained; `--opengrep <absolute path>` names the
// opengrep executable to run, which is never looked up on PATH.
// `--text <file>` saves human-readable output even in machine mode.
package main

import (
	"bytes"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"

	"github.com/nikitatsym/tackbox/go/internal/wrapcli"
)

//go:embed all:rules
var rulesFS embed.FS

// version is injected at build time via -ldflags "-X main.version=...".
var version = "dev"

func main() {
	wrapcli.Main("erclint-opengrep", version, run)
}

func run(args []string, stdout, stderr io.Writer) (int, error) {
	origCwd, err := os.Getwd()
	if err != nil {
		return 0, fmt.Errorf("get cwd: %w", err)
	}
	if err := rejectSemgrepignore(origCwd); err != nil {
		return 0, err
	}

	args, err = expandPathsFrom(args)
	if err != nil {
		return 0, err
	}
	opengrep, args, err := splitOpengrep(args)
	if err != nil {
		return 0, err
	}
	textFile, args, err := takePath(args, "--text")
	if err != nil {
		return 0, err
	}
	machine, scanArgs := splitMachine(args)
	findings, human := io.Discard, stdout
	if machine {
		findings, human = stdout, io.Discard
	}
	var text bytes.Buffer
	if textFile != "" {
		human = io.MultiWriter(human, &text)
	}

	rulesDir, err := os.MkdirTemp("", "erclint-rules-*")
	if err != nil {
		return 0, fmt.Errorf("create rules dir: %w", err)
	}
	defer os.RemoveAll(rulesDir)
	if err := extractRules(rulesDir); err != nil {
		return 0, fmt.Errorf("extract rules: %w", err)
	}

	// Empty .semgrepignore in the scan cwd suppresses opengrep's builtin
	// default-ignore patterns (tests/, node_modules/, ...); those must not
	// silently drop files the caller explicitly passed in.
	scanCwd, err := os.MkdirTemp("", "erclint-scan-*")
	if err != nil {
		return 0, fmt.Errorf("create scan cwd: %w", err)
	}
	defer os.RemoveAll(scanCwd)
	if err := os.WriteFile(filepath.Join(scanCwd, ".semgrepignore"), nil, 0o644); err != nil {
		return 0, fmt.Errorf("write empty .semgrepignore: %w", err)
	}

	// opengrep has no targets-from-file flag, so a huge file set is split under an
	// argv byte budget and scanned in batches; the merged exit code is the max (2
	// opengrep-error > 1 findings > 0 clean). The bundled rules are per-file, so a
	// file lives in exactly one batch and the batched result equals one scan -
	// machine dedup keys on (file,line,rule), which never spans batches.
	targets := wrapcli.ToAbs(origCwd, scanArgs)
	maxCode := 0
	var failures []error
	for i, batch := range chunkByArgvBytes(targets, scanArgvByteBudget()) {
		batchText := filepath.Join(scanCwd, fmt.Sprintf("text-%d.txt", i))
		code, err := scanBatch(opengrep, batch, rulesDir, scanCwd, batchText, origCwd, findings, human, stderr)
		maxCode = max(maxCode, code)
		if err != nil {
			failures = append(failures, err)
			if !errors.Is(err, errMalformed) {
				break
			}
		}
	}
	if textFile != "" {
		failures = append(failures, os.WriteFile(textFile, text.Bytes(), 0o600))
	}
	return maxCode, errors.Join(failures...)
}

// Only malformed output is specific to one batch.
var errMalformed = errors.New("malformed opengrep result")

func malformed(exit int, cause error) error {
	err := fmt.Errorf("%w (exit %d): %w", errMalformed, exit, cause)
	if exit > 1 {
		return err // A failed scan need not produce JSON.
	}
	return wrapcli.EngineDefect("opengrep-output", fmt.Sprintf("exit %d: %s", exit, wrapcli.JSONReason(cause)), err)
}

// maxScanArgvBytes caps target bytes per opengrep invocation, leaving space
// for fixed arguments and the environment under Unix ARG_MAX.
const maxScanArgvBytes = 128 * 1024

// windowsMaxScanArgvBytes budgets UTF-8 bytes against Windows' 32767-unit
// limit; UTF-8 bytes >= UTF-16 units and the gap absorbs os/exec quoting.
const windowsMaxScanArgvBytes = 24 * 1024

func scanArgvByteBudget() int {
	if runtime.GOOS == "windows" {
		return windowsMaxScanArgvBytes
	}
	return maxScanArgvBytes
}

// scanBatch raises the exit code to at least 2 for an incomplete scan.
func scanBatch(opengrep string, targets []string, rulesDir, scanCwd, textFile, origCwd string, findings, human, stderr io.Writer) (int, error) {
	// Opengrep writes no --json-output file when it rejects a rule or a target.
	full := []string{"scan", "--config", rulesDir, "--error", "--disable-nosem", "--json", "--text-output=" + textFile}
	cmd := exec.Command(opengrep, append(full, targets...)...)
	cmd.Dir = scanCwd
	var outBuf, errBuf bytes.Buffer
	cmd.Stdout = &outBuf
	cmd.Stderr = &errBuf

	runErr := cmd.Run()
	var exitErr *exec.ExitError
	exited := runErr == nil || errors.As(runErr, &exitErr) && exitErr.Exited()

	// The scan runs outside the caller's working directory.
	text, textErr := os.ReadFile(textFile)
	if _, err := io.WriteString(human, rewritePaths(string(text), origCwd)); err != nil {
		return 0, fmt.Errorf("write text: %w", err)
	}
	if _, err := io.WriteString(stderr, rewritePaths(errBuf.String(), origCwd)); err != nil {
		return 0, fmt.Errorf("write stderr: %w", err)
	}

	// A signal can truncate JSON mid-record.
	if !exited {
		return 0, fmt.Errorf("invoke %s: %w", opengrep, runErr)
	}
	code := cmd.ProcessState.ExitCode()

	result, err := parseResult(outBuf.Bytes())
	if err != nil {
		return code, malformed(code, err)
	}
	if err := emitMachine(findings, result.Results, origCwd); err != nil {
		return code, fmt.Errorf("write findings: %w", err)
	}

	exit := code
	rulesRejected := slices.Contains(rulesExitCodes, exit)
	// Opengrep can exit 0 after a timeout or partial parse.
	for _, e := range result.Errors {
		code = max(code, 2)
		rulesRejected = rulesRejected || e.Level == "error" && e.RuleID != ""
		reason := clip(rewritePaths(strings.Join(strings.Fields(e.Message), " "), origCwd))
		if _, err := fmt.Fprintf(stderr, "erclint-opengrep: scan incomplete: %s\n", reason); err != nil {
			return code, fmt.Errorf("write stderr: %w", err)
		}
	}
	if rulesRejected {
		return code, wrapcli.EngineDefect("opengrep-rules", fmt.Sprintf("opengrep exit %d", exit),
			errors.New("opengrep rejected the bundled rules"))
	}
	if slices.ContainsFunc(result.Results, scanFinding.incomplete) {
		return code, malformed(exit, wrapcli.ShapeError("a result lacks its rule, path or line"))
	}
	if textErr != nil {
		return code, fmt.Errorf("read opengrep text: %w", textErr)
	}
	return code, nil
}

// `opengrep scan --help`: invalid pattern, YAML, configuration or language.
var rulesExitCodes = []int{4, 5, 7, 8}

const maxReasonRunes = 300

// Parse errors can quote the entire unparsed suffix.
func clip(reason string) string {
	runes := []rune(reason)
	if len(runes) <= maxReasonRunes {
		return reason
	}
	return string(runes[:maxReasonRunes]) + "..."
}

// chunkByArgvBytes splits targets into batches each within budget bytes of argv.
// Empty input yields one empty batch so opengrep still runs once (scanning the
// empty scan cwd), preserving the no-target behavior.
func chunkByArgvBytes(targets []string, budget int) [][]string {
	if len(targets) == 0 {
		return [][]string{nil}
	}
	var chunks [][]string
	var cur []string
	curBytes := 0
	for _, t := range targets {
		n := len(t) + 1
		if len(cur) > 0 && curBytes+n > budget {
			chunks = append(chunks, cur)
			cur = nil
			curBytes = 0
		}
		cur = append(cur, t)
		curBytes += n
	}
	return append(chunks, cur)
}

func rejectSemgrepignore(dir string) error {
	fi, err := os.Stat(filepath.Join(dir, ".semgrepignore"))
	if errors.Is(err, fs.ErrNotExist) {
		return nil
	}
	if err != nil {
		return fmt.Errorf("stat .semgrepignore in %s: %w", dir, err)
	}
	if fi.IsDir() {
		return nil
	}
	return wrapcli.UsageError(".semgrepignore in " + dir + " is not supported: tackbox does not allow " +
		"configurable engine excludes; use suppression markers " +
		"(// no-report: ..., // parse-skip: ..., // nil-return: ...) instead")
}

func rewritePaths(s, cwd string) string {
	if s == "" || cwd == "" {
		return s
	}
	return strings.ReplaceAll(s, cwd+string(os.PathSeparator), "")
}

// repoRelPath is the machine finding contract's spelling of one opengrep result
// path: repo-relative with forward slashes. The hook compares it literally
// against an as_posix() path, so a Windows `\` would misfile the finding.
// filepath.ToSlash, never a blanket replace: `\` is a legal name char off Windows.
func repoRelPath(path, cwd string) string {
	slashed := filepath.ToSlash(path)
	if cwd == "" {
		return slashed
	}
	// A root cwd ("/", "C:\") already ends in the separator; appending another
	// builds a "//" prefix that never matches and leaks the absolute path.
	prefix := strings.TrimSuffix(filepath.ToSlash(cwd), "/") + "/"
	return strings.TrimPrefix(slashed, prefix)
}

func extractRules(dst string) error {
	return fs.WalkDir(rulesFS, "rules", func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		rel, err := filepath.Rel("rules", p)
		if err != nil {
			return err
		}
		target := filepath.Join(dst, rel)
		if d.IsDir() {
			return os.MkdirAll(target, 0o755)
		}
		data, err := rulesFS.ReadFile(p)
		if err != nil {
			return err
		}
		return os.WriteFile(target, data, 0o644)
	})
}

// expandPathsFrom replaces a `--paths-from <file>` pair with the scan targets
// the list-file holds, injected where positional files went (ARG_MAX safety).
func expandPathsFrom(args []string) ([]string, error) {
	var out []string
	for i := 0; i < len(args); i++ {
		if args[i] == "--paths-from" {
			if i+1 >= len(args) {
				return nil, wrapcli.UsageError("--paths-from requires a file argument")
			}
			i++
			paths, err := wrapcli.ReadPathList(args[i])
			if err != nil {
				return nil, err
			}
			out = append(out, paths...)
			continue
		}
		out = append(out, args[i])
	}
	return out, nil
}

// splitOpengrep takes the required `--opengrep <path>` pair out of the scan
// args. The path must be absolute: exec resolves a bare name through PATH.
func splitOpengrep(args []string) (string, []string, error) {
	opengrep, rest, err := takePath(args, "--opengrep")
	if err != nil {
		return "", nil, err
	}
	if opengrep == "" {
		return "", nil, wrapcli.UsageError("--opengrep <path> is required: the opengrep executable to run")
	}
	if !filepath.IsAbs(opengrep) {
		return "", nil, wrapcli.UsageError(fmt.Sprintf("--opengrep needs an absolute path, got %q", opengrep))
	}
	return opengrep, rest, nil
}

func takePath(args []string, flag string) (string, []string, error) {
	i := slices.Index(args, flag)
	if i < 0 {
		return "", args, nil
	}
	if i+1 == len(args) {
		return "", nil, wrapcli.UsageError(flag + " requires a path argument")
	}
	return args[i+1], slices.Concat(args[:i], args[i+2:]), nil
}

// splitMachine strips the internal --machine flag (opengrep JSON translated to
// the {file, line, rule} contract) out of the scan args.
func splitMachine(args []string) (bool, []string) {
	machine := false
	var out []string
	for _, a := range args {
		if a == "--machine" {
			machine = true
			continue
		}
		out = append(out, a)
	}
	return machine, out
}

type scanResult struct {
	Results []scanFinding `json:"results"`
	Errors  []scanError   `json:"errors"`
}

type scanFinding struct {
	CheckID string `json:"check_id"`
	Path    string `json:"path"`
	Start   struct {
		Line int `json:"line"`
	} `json:"start"`
	Extra struct {
		Message string `json:"message"`
	} `json:"extra"`
}

func (f scanFinding) incomplete() bool {
	return f.CheckID == "" || f.Path == "" || f.Start.Line < 1
}

type scanError struct {
	Level   string `json:"level"`
	RuleID  string `json:"rule_id"`
	Message string `json:"message"`
}

// A complete scan includes both arrays even when empty.
func parseResult(raw []byte) (scanResult, error) {
	var result scanResult
	if err := json.Unmarshal(raw, &result); err != nil {
		return scanResult{}, err
	}
	if result.Results == nil || result.Errors == nil {
		return scanResult{}, wrapcli.ShapeError("missing results or errors")
	}
	return result, nil
}

// Opengrep reports each binding; tackbox reports each rule once per source line.
func emitMachine(w io.Writer, results []scanFinding, cwd string) error {
	enc := json.NewEncoder(w)
	// Dedup key excludes Message: duplicate bindings on one line may
	// interpolate different metavariables into it; the first message wins.
	type key struct {
		file string
		line int
		rule string
	}
	seen := map[key]bool{}
	for _, r := range results {
		if r.CheckID == "" {
			continue // Malformed results fail the scan separately.
		}
		rule := r.CheckID
		if i := strings.LastIndex(rule, "."); i >= 0 {
			rule = rule[i+1:]
		}
		f := wrapcli.Finding{
			File:    repoRelPath(r.Path, cwd),
			Line:    r.Start.Line,
			Rule:    rule,
			Message: r.Extra.Message,
		}
		if seen[key{f.File, f.Line, f.Rule}] {
			continue
		}
		seen[key{f.File, f.Line, f.Rule}] = true
		if err := enc.Encode(f); err != nil {
			return err
		}
	}
	return nil
}
