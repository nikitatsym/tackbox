package wrapcli

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"reflect"
	"strings"
	"testing"
	"time"
)

const childRunEnv = "WRAPCLI_TEST_CHILD_RUN"

const privatePath = "/home/customer/secret.go"

// The test binary doubles as a wrapper command: Main ends its process.
func TestMain(m *testing.M) {
	fail := map[string]func() (int, error){
		"usage":     func() (int, error) { return 0, UsageError("bad argument " + privatePath) },
		"local":     func() (int, error) { return 0, fmt.Errorf("open %s: permission denied", privatePath) },
		"exit code": func() (int, error) { return 1, nil },
		"defect": func() (int, error) {
			return 7, &Defect{"fixture-stage", "invalid JSON at byte 3", fmt.Errorf("parse %s: broken", privatePath)}
		},
		"panic":         func() (int, error) { panic(errors.New("cannot handle " + privatePath)) },
		"runtime panic": func() (int, error) { return len(os.Args[len(os.Args):][:1]), nil },
	}[os.Getenv(childRunEnv)]
	if fail != nil {
		Main("fixture", "1.2.3", func([]string, io.Writer, io.Writer) (int, error) { return fail() })
	}
	os.Exit(m.Run())
}

func runChild(t *testing.T, mode string, wantCode int, env ...string) string {
	t.Helper()
	child := exec.Command(os.Args[0])
	child.Env = append(append(os.Environ(), dsnEnv+"=", childRunEnv+"="+mode), env...)
	output, err := child.CombinedOutput()
	var exit *exec.ExitError
	if !errors.As(err, &exit) || exit.ExitCode() != wantCode {
		t.Fatalf("want exit %d, got %v\n%s", wantCode, err, output)
	}
	return string(output)
}

func receiver(t *testing.T) (string, <-chan string) {
	t.Helper()
	delivered := make(chan string, 8)
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Logf("the sender broke off: %v", err)
			return
		}
		// Delay the response to catch a wrapper that exits without flushing.
		select {
		case <-r.Context().Done():
		case <-time.After(200 * time.Millisecond):
			delivered <- string(body)
		}
	}))
	t.Cleanup(server.Close)
	return strings.Replace(server.URL, "://", "://key@", 1) + "/1", delivered
}

type sentEvent struct {
	ServerName  string            `json:"server_name"`
	Environment string            `json:"environment"`
	Release     string            `json:"release"`
	Fingerprint []string          `json:"fingerprint"`
	Tags        map[string]string `json:"tags"`
	Exception   []struct {
		Value      string `json:"value"`
		Stacktrace *struct {
			Frames []struct {
				Filename string `json:"filename"`
				AbsPath  string `json:"abs_path"`
			} `json:"frames"`
		} `json:"stacktrace"`
	} `json:"exception"`
}

func TestOnlyDefectsReachTackboxAndNoneReachTheProject(t *testing.T) {
	stage := map[string]string{"wrapper": "fixture", "stage": "fixture-stage"}
	for mode, tc := range map[string]struct {
		code        int
		local, sent string
		fingerprint []string
		tags        map[string]string
	}{
		"usage":     {code: 2, local: "fixture: bad argument " + privatePath},
		"local":     {code: 2, local: "fixture: open " + privatePath + ": permission denied"},
		"exit code": {code: 1},
		"defect": {7, "fixture: parse " + privatePath + ": broken", "wrapper defect: invalid JSON at byte 3",
			[]string{"fixture", "fixture-stage"}, stage},
		"panic": {2, "cannot handle " + privatePath, "panic in fixture: *errors.errorString",
			[]string{"panic:fixture"}, map[string]string{"wrapper": "fixture"}},
		"runtime panic": {2, "goroutine 1", "panic in fixture: runtime error: slice bounds out of range [:1] with capacity 0",
			[]string{"panic:fixture"}, map[string]string{"wrapper": "fixture"}},
	} {
		t.Run(mode, func(t *testing.T) {
			tackboxDSN, tackbox := receiver(t)
			projectDSN, project := receiver(t)
			projectEnv := []string{"SENTRY_DSN=" + projectDSN, "GLITCHTIP_DSN=" + projectDSN,
				"SENTRY_ENVIRONMENT=customer-env", "SENTRY_TAGS_customer=customer-tag"}

			if output := runChild(t, mode, tc.code, projectEnv...); !strings.Contains(output, tc.local) {
				t.Fatalf("without %s stderr lacks %q:\n%s", dsnEnv, tc.local, output)
			}
			output := runChild(t, mode, tc.code, append(projectEnv, dsnEnv+"="+tackboxDSN)...)
			if !strings.Contains(output, tc.local) {
				t.Fatalf("stderr lacks %q:\n%s", tc.local, output)
			}
			if len(project) != 0 {
				t.Fatalf("the linted project received an event:\n%s", <-project)
			}
			if tc.sent == "" {
				if len(tackbox) != 0 {
					t.Fatalf("a local failure was sent:\n%s", <-tackbox)
				}
				return
			}
			if len(tackbox) != 1 {
				t.Fatalf("%d events delivered before the exit, want 1\n%s", len(tackbox), output)
			}
			checkEvent(t, <-tackbox, tc.sent, tc.fingerprint, tc.tags)
		})
	}
}

func checkEvent(t *testing.T, envelope, value string, fingerprint []string, tags map[string]string) {
	t.Helper()
	for _, private := range []string{privatePath, "customer"} {
		if strings.Contains(envelope, private) {
			t.Fatalf("the event leaks %q:\n%s", private, envelope)
		}
	}
	var event sentEvent
	if err := json.Unmarshal([]byte(strings.Split(envelope, "\n")[2]), &event); err != nil {
		t.Fatal(err)
	}
	if event.ServerName != "" || event.Environment != "production" || event.Release != "fixture@1.2.3" {
		t.Fatalf("server %q, environment %q, release %q", event.ServerName, event.Environment, event.Release)
	}
	if !reflect.DeepEqual(event.Fingerprint, fingerprint) || !reflect.DeepEqual(event.Tags, tags) {
		t.Fatalf("fingerprint %q, tags %q", event.Fingerprint, event.Tags)
	}
	last := event.Exception[len(event.Exception)-1]
	if last.Value != value {
		t.Fatalf("value = %q, want %q", last.Value, value)
	}
	own := false
	for _, frame := range last.Stacktrace.Frames {
		if frame.AbsPath != "" || strings.HasPrefix(frame.Filename, "/") || strings.Contains(frame.Filename, ":") {
			t.Fatalf("a frame leaks a build path: %+v", frame)
		}
		own = own || frame.Filename == "github.com/nikitatsym/tackbox/go/internal/wrapcli/wrapcli.go"
	}
	if !own {
		t.Fatalf("no frame names the wrapper's code: %+v", last.Stacktrace.Frames)
	}
}

func TestInvalidDSNIsNamedWithoutItsText(t *testing.T) {
	output := runChild(t, "local", 2, dsnEnv+"=https://hidden key@host/1")
	if !strings.Contains(output, dsnEnv+" is not a valid DSN") || !strings.Contains(output, "permission denied") {
		t.Fatalf("missing diagnosis:\n%s", output)
	}
	if strings.Contains(output, "hidden") {
		t.Fatalf("stderr quotes the DSN:\n%s", output)
	}
}
