package wrapcli

import (
	"context"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/nikitatsym/tackbox/go/report"
)

const childRunEnv = "WRAPCLI_TEST_CHILD_RUN"

// The test binary doubles as a wrapper command: Main ends its process.
func TestMain(m *testing.M) {
	switch os.Getenv(childRunEnv) {
	case "invalid input":
		Main("fixture", "test", func([]string, io.Writer, io.Writer) (int, error) {
			return 0, UsageError("missing argument")
		})
	case "returns an error":
		Main("fixture", "test", func([]string, io.Writer, io.Writer) (int, error) {
			return 0, errors.New("fixture failure")
		})
	case "captures and returns a code":
		Main("fixture", "test", func([]string, io.Writer, io.Writer) (int, error) {
			report.Error(context.Background(), "handled", errors.New("fixture failure"), nil, "wrapcli.fixture")
			return 1, nil
		})
	}
	m.Run()
}

func runChild(t *testing.T, mode, url string, wantCode int) string {
	t.Helper()
	child := exec.Command(os.Args[0])
	child.Env = append(os.Environ(), childRunEnv+"="+mode,
		"SENTRY_DSN="+strings.Replace(url, "://", "://key@", 1)+"/1")
	output, err := child.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != wantCode {
		t.Fatalf("want exit %d, got %v\n%s", wantCode, err, output)
	}
	return string(output)
}

func TestUsageErrorStaysLocal(t *testing.T) {
	var sent atomic.Bool
	receiver := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, _ *http.Request) {
		sent.Store(true)
	}))
	defer receiver.Close()
	if output := runChild(t, "invalid input", receiver.URL, 2); !strings.Contains(output, "missing argument") {
		t.Fatalf("missing local usage error:\n%s", output)
	}
	if sent.Load() {
		t.Fatal("usage error sent to the event receiver")
	}
}

func TestMainExitsOnlyAfterItsEventIsDelivered(t *testing.T) {
	for childRun, wantCode := range map[string]int{
		"returns an error":            2,
		"captures and returns a code": 1,
	} {
		t.Run(childRun, func(t *testing.T) {
			delivered := make(chan string, 8)
			receiver := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
				body, err := io.ReadAll(r.Body)
				if err != nil {
					t.Logf("the sender broke off: %v", err)
					return
				}
				// A sender that does not wait for the answer is gone before it.
				select {
				case <-r.Context().Done():
				case <-time.After(200 * time.Millisecond):
					delivered <- string(body)
				}
			}))
			defer receiver.Close()

			output := runChild(t, childRun, receiver.URL, wantCode)
			select {
			case event := <-delivered:
				if !strings.Contains(event, "fixture failure") {
					t.Fatalf("the event does not carry the error:\n%s", event)
				}
			default:
				t.Fatalf("the process exited before its event was delivered\n%s", output)
			}
		})
	}
}
