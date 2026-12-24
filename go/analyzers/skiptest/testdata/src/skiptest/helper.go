package skiptest

import "testing"

func RequireDevice(t testing.TB) {
	t.Helper()
	t.Skip("no device") // want `ERC008:.*Skip`
}
