package main

import (
	"context"
	"encoding/json"
	"fmt"
	"go/ast"
	"os"
	"strings"

	"sync"

	"golang.org/x/tools/go/analysis"
	"golang.org/x/tools/go/analysis/multichecker"

	"github.com/nikitatsym/tackbox/go/analyzers"
	"github.com/nikitatsym/tackbox/go/analyzers/unusedparams"
	"github.com/nikitatsym/tackbox/go/internal/astutil"
	"github.com/nikitatsym/tackbox/go/internal/markers"
	"github.com/nikitatsym/tackbox/go/internal/reporters"
	"github.com/nikitatsym/tackbox/go/internal/wrapcli"
	"github.com/nikitatsym/tackbox/go/report"
)

// version is injected at build time via -ldflags "-X main.version=...".
var version = "dev"

const reportersFlag = "--reporters="
const usageSinksFlag = "--usage-sinks="
const pathsFromFlag = "--paths-from"

const machineFlag = "--machine"

// shellSyntaxFlag makes erclint the parser of tackbox's shell gate instead.
const shellSyntaxFlag = "-shell-syntax"

const shellLintFlag = "-shell-lint"
const shellOutlineFlag = "-shell-outline"

func main() {
	if len(os.Args) == 2 && os.Args[1] == shellSyntaxFlag {
		shellSyntax()
		return
	}
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case shellLintFlag:
			wrapcli.Main("erclint", version, shellLint)
			return
		case shellOutlineFlag:
			wrapcli.Main("erclint", version, shellOutline)
			return
		}
	}
	var spec, usageSpec string
	var rest []string
	args := os.Args[1:]
	for i := 0; i < len(args); i++ {
		arg := args[i]
		switch {
		case arg == "--version" || arg == "-version":
			fmt.Printf("erclint %s\n", version)
			return
		case arg == machineFlag:
			markers.Checked = emitChecked
		case strings.HasPrefix(arg, reportersFlag):
			spec = arg[len(reportersFlag):]
		case strings.HasPrefix(arg, usageSinksFlag):
			usageSpec = arg[len(usageSinksFlag):]
		case arg == pathsFromFlag:
			if i+1 >= len(args) {
				report.Error(context.Background(), "read --paths-from",
					fmt.Errorf("%s requires a file argument", pathsFromFlag), nil, "erclint.pathsfrom")
				os.Exit(2)
			}
			i++
			// The package patterns ride a list-file instead of positional argv
			// (ARG_MAX safety); inject them where the positional args went.
			paths, err := wrapcli.ReadPathList(args[i])
			if err != nil {
				report.Error(context.Background(), "read --paths-from", err, nil, "erclint.pathsfrom")
				os.Exit(2)
			}
			rest = append(rest, paths...)
		default:
			rest = append(rest, arg)
		}
	}
	if spec != "" || usageSpec != "" {
		decls, err := reporters.Resolve(spec)
		if err == nil {
			var usage []astutil.DeclaredReporter
			usage, err = reporters.Resolve(usageSpec)
			for i := range usage {
				usage[i].Usage = true
			}
			decls = append(decls, usage...)
		}
		if err != nil {
			report.Error(context.Background(), "resolve .tackbox/reporters", err, nil, "erclint.reporters")
			os.Exit(2)
		}
		astutil.SetDeclaredReporters(decls)
	}
	for _, arg := range rest {
		switch arg {
		case "-json", "--json", "-json=true", "--json=true":
			markers.Suppressed = emitSuppressed
			unusedparams.EmitJSON = emitUnusedParams
		case "-json=false", "--json=false":
			markers.Suppressed = nil
			unusedparams.EmitJSON = nil
		}
	}
	os.Args = append([]string{os.Args[0]}, rest...)
	multichecker.Main(analyzers.All()...)
}

var outputMu sync.Mutex

func emitChecked(pass *analysis.Pass, file *ast.File) {
	path := pass.Fset.PositionFor(file.Package, false).Filename
	writeLine(pass.Analyzer.Name, map[string]string{"checked": path})
}

func emitSuppressed(pass *analysis.Pass, diagnostic analysis.Diagnostic, marker markers.Marker) {
	// Approvals address the physical line, which a //line directive would remap.
	finding := map[string]interface{}{
		"posn":        pass.Fset.PositionFor(diagnostic.Pos, false).String(),
		"message":     diagnostic.Message,
		"suppressed":  true,
		"marker_kind": marker.Kind.String(),
		"marker_line": pass.Fset.PositionFor(marker.Pos, false).Line,
	}
	writeJSON(pass, pass.Analyzer.Name, finding)
}

func emitUnusedParams(pass *analysis.Pass, variant string, diagnostic *analysis.Diagnostic) {
	item := map[string]interface{}{"variant": variant}
	if diagnostic == nil {
		item["record"] = "erc011-package-variant-v1"
	} else {
		item["posn"] = pass.Fset.Position(diagnostic.Pos).String()
		item["end"] = pass.Fset.Position(diagnostic.End).String()
		item["message"] = diagnostic.Message
	}
	writeJSON(pass, "unusedparams", item)
}

func writeJSON(pass *analysis.Pass, analyzer string, item map[string]interface{}) {
	writeLine(analyzer, map[string]interface{}{
		pass.Pkg.Path(): map[string]interface{}{analyzer: []interface{}{item}},
	})
}

func writeLine(analyzer string, record interface{}) {
	outputMu.Lock()
	defer outputMu.Unlock()
	if err := json.NewEncoder(os.Stdout).Encode(record); err != nil {
		report.Error(context.Background(), "write JSON output", err, map[string]string{"analyzer": analyzer}, "erclint.output")
		os.Exit(2)
	}
}
