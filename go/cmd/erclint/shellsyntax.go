package main

import (
	"context"
	"encoding/json"
	"io"
	"os"

	"github.com/nikitatsym/tackbox/go/internal/shellsyntax"
	"github.com/nikitatsym/tackbox/go/report"
)

// shellSyntax reads Bash text on stdin and writes its shellsyntax.Reply as
// JSON: tackbox's shell gate runs it once per gate-naming command.
func shellSyntax() {
	text, err := io.ReadAll(os.Stdin)
	if err != nil {
		report.Error(context.Background(), "read shell text", err, nil, "erclint.shellsyntax")
		os.Exit(2)
	}
	if err := json.NewEncoder(os.Stdout).Encode(shellsyntax.Parse(string(text))); err != nil {
		report.Error(context.Background(), "write shell syntax", err, nil, "erclint.shellsyntax")
		os.Exit(2)
	}
}
