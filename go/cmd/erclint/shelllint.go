package main

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"

	"github.com/nikitatsym/tackbox/go/internal/shelllint"
	"github.com/nikitatsym/tackbox/go/internal/wrapcli"
)

// Each --paths-from line supplies its own dialect before the tab.
func shellLint(args []string, stdout, _ io.Writer) (int, error) {
	flags := flag.NewFlagSet(shellLintFlag, flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	list := flags.String("paths-from", "", "")
	machine := flags.Bool("machine", false, "")
	if err := flags.Parse(args[1:]); err != nil {
		return 0, err
	}
	lines, err := wrapcli.ReadPathList(*list)
	if err != nil {
		return 0, err
	}
	code := 0
	var failed error
	for _, line := range lines {
		dialect, path, _ := strings.Cut(line, "\t")
		findings, checked, err := checkShellFile(dialect, path)
		if err != nil {
			failed = errors.Join(failed, fmt.Errorf("%s: %w", path, err))
			continue
		}
		for _, finding := range findings {
			if !finding.Suppressed {
				code = 1
			}
			finding.File = path
			if err := writeShellFinding(stdout, finding, *machine); err != nil {
				return 0, errors.Join(failed, err)
			}
		}
		if *machine && checked {
			if err := json.NewEncoder(stdout).Encode(map[string]string{"checked": path}); err != nil {
				return 0, errors.Join(failed, err)
			}
		}
	}
	return code, failed
}

func checkShellFile(dialect, path string) ([]wrapcli.Finding, bool, error) {
	variant, err := shelllint.Dialect(dialect)
	if err != nil {
		return nil, false, err
	}
	src, err := os.ReadFile(path)
	if err != nil {
		return nil, false, err
	}
	return shelllint.Check(src, variant)
}

func writeShellFinding(out io.Writer, finding wrapcli.Finding, machine bool) error {
	if machine {
		return json.NewEncoder(out).Encode(finding)
	}
	if finding.Suppressed {
		return nil
	}
	_, err := fmt.Fprintf(out, "%s:%d: %s: %s\n", finding.File, finding.Line, finding.Rule, finding.Message)
	return err
}

// JSON null distinguishes an unchecked script from one with no markers.
func shellOutline(args []string, stdout, _ io.Writer) (int, error) {
	if len(args) != 2 {
		return 0, wrapcli.UsageError(shellOutlineFlag + " requires a dialect")
	}
	dialect, err := shelllint.Dialect(args[1])
	if err != nil {
		return 0, err
	}
	src, err := io.ReadAll(os.Stdin)
	if err != nil {
		return 0, fmt.Errorf("read shell text: %w", err)
	}
	outline, err := shelllint.Outlined(src, dialect)
	if err != nil {
		return 0, err
	}
	return 0, json.NewEncoder(stdout).Encode(outline)
}
