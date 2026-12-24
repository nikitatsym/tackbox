// Package skiptest enforces ERC008 on testing skip methods, including shared helpers.
package skiptest

import (
	"go/ast"

	"golang.org/x/tools/go/analysis"

	"github.com/nikitatsym/tackbox/go/internal/astutil"
	"github.com/nikitatsym/tackbox/go/internal/markers"
)

var Analyzer = &analysis.Analyzer{
	Name: "skiptest",
	Doc:  "ERC008: a skipped test requires an approved test-skip marker",
	Run:  run,
}

var skipMethods = map[string]bool{"Skip": true, "Skipf": true, "SkipNow": true}

func run(pass *analysis.Pass) (interface{}, error) {
	check := func(f *ast.File) {
		var idx *markers.Index
		ast.Inspect(f, func(n ast.Node) bool {
			// Check the method selection so assigning t.Skip to a callback also counts.
			sel, ok := n.(*ast.SelectorExpr)
			if !ok || !skipMethods[sel.Sel.Name] {
				return true
			}
			// Origin, not name: the method must resolve to package testing
			// (T, B, F, and the TB interface); a local type's own Skip is
			// not a test skip.
			obj := pass.TypesInfo.ObjectOf(sel.Sel)
			if obj == nil || obj.Pkg() == nil || obj.Pkg().Path() != "testing" {
				return true
			}
			if idx == nil {
				idx = markers.Build(pass.Fset, f)
			}
			markers.AbovePass(pass, idx, sel, markers.TestSkip).Reportf(sel.Pos(),
				"ERC008: run the test or approve test-skip above %s; an early return counts as a pass", sel.Sel.Name)
			return true
		})
	}
	astutil.EachFile(pass, check)
	astutil.EachTestFile(pass, check)
	return nil, nil
}
