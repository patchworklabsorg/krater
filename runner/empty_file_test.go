package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

// Krater signs a file's length into its upload link, so storage refuses an upload that doesn't state it: also over
// HTTP/2, and also when the length is 0 (a checkpoint's DONE marker, an __init__.py).
func TestAnEmptyFilesUploadStatesItsLength(t *testing.T) {
	for _, h2 := range []bool{true, false} {
		for name, content := range map[string]string{"empty": "", "full": "weights"} {
			var length []string
			proto := 0
			storage := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				length, proto = r.Header.Values("Content-Length"), r.ProtoMajor
				if r.ContentLength != int64(len(content)) {
					w.WriteHeader(http.StatusForbidden)
				}
			}))
			storage.EnableHTTP2 = h2
			storage.StartTLS()
			local := filepath.Join(t.TempDir(), "DONE")
			if err := os.WriteFile(local, []byte(content), 0o600); err != nil {
				t.Fatal(err)
			}
			s := NewSyncer(nil, "checkpoints", filepath.Dir(local), storage.Client())
			_, status, err := s.putOnce(context.Background(), storage.URL, local, 0, int64(len(content)))
			if err != nil || status != http.StatusOK {
				t.Errorf("%s over HTTP/%d: status %d, %v, Content-Length %v", name, proto, status, err, length)
			}
			if want := map[bool]int{true: 2, false: 1}[h2]; proto != want {
				t.Errorf("%s: HTTP/%d, not %d", name, proto, want)
			}
			storage.Close()
		}
	}
}
