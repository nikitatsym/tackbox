// Package checkskip requires an approved exception for inline check directives.
package checkskip

import (
	"bytes"
	"fmt"
	"go/ast"
	"regexp"
	"strings"

	"golang.org/x/tools/go/analysis"

	"github.com/nikitatsym/tackbox/go/internal/astutil"
	"github.com/nikitatsym/tackbox/go/internal/markers"
)

var Analyzer = &analysis.Analyzer{
	Name: "checkskip",
	Doc:  "ERC012: inline check suppressions require approval",
	Run:  run,
}

var directive = regexp.MustCompile(`^[ /]*nolint\b|^\s*(lint:(file-)?ignore|nosec)\b|(?m:^[ \t]*#nosec\b)|` +
	`ast-grep-ignore|NOSONAR|(?i:\b(nosem(grep)?|noopengrep)\b)`)

func run(pass *analysis.Pass) (interface{}, error) {
	for _, file := range pass.Files {
		if astutil.IsGenerated(file) || astutil.IsExcluded(pass, file) {
			continue
		}
		if err := check(pass, file); err != nil {
			return nil, err
		}
		// The other marker rules skip the same generated and excluded files.
		if markers.Checked != nil {
			markers.Checked(pass, file)
		}
	}
	return nil, nil
}

func check(pass *analysis.Pass, file *ast.File) error {
	tf := pass.Fset.File(file.Pos())
	var source []byte
	var marker markers.Marker
	var end int
	for _, group := range file.Comments {
		for _, c := range group.List {
			line := tf.Line(c.Pos())
			if end != line-1 {
				marker = markers.Marker{}
			}
			if directive.MatchString(c.Text[2:]) {
				target := pass
				if marker.Pos.IsValid() {
					target = markers.Suppress(pass, marker)
				}
				target.Reportf(c.Pos(), "ERC012: remove the directive or approve a check-skip marker above its line")
				marker = markers.Marker{}
				continue
			}
			if !strings.HasPrefix(c.Text, "//") {
				marker = markers.Marker{}
				continue
			}
			if m, ok := markers.Parse(c); ok && m.Kind == markers.CheckSkip {
				marker = m
			}
			if !marker.Pos.IsValid() {
				continue
			}
			// Go groups alone cannot distinguish a standalone marker from a trailing comment.
			if source == nil {
				data, err := pass.ReadFile(tf.Name())
				if err != nil {
					return fmt.Errorf("read marker source %s: %w", tf.Name(), err)
				}
				source = data
			}
			if len(bytes.TrimSpace(source[tf.Offset(tf.LineStart(line)):tf.Offset(c.Pos())])) == 0 {
				end = line
			} else {
				marker = markers.Marker{}
			}
		}
	}
	return nil
}
