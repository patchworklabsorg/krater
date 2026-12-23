package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// newImageKey is a throwaway key: the public one as a machine's configuration has it, and the private one's PEM file.
func newImageKey(t *testing.T) (imageKey, string) {
	t.Helper()
	public, private, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(private)
	if err != nil {
		t.Fatal(err)
	}
	file := filepath.Join(t.TempDir(), "private.pem")
	if err := os.WriteFile(file, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), 0o600); err != nil {
		t.Fatal(err)
	}
	return publicLine(t, public), file
}

func publicLine(t *testing.T, key any) imageKey {
	t.Helper()
	der, err := x509.MarshalPKIXPublicKey(key)
	if err != nil {
		t.Fatal(err)
	}
	return imageKey(base64.StdEncoding.EncodeToString(der))
}

func TestTheKeysOfImagesInTheConfiguration(t *testing.T) {
	one, _ := newImageKey(t)
	two, _ := newImageKey(t)
	curve, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	var many []imageKey
	for range maxImageKeys + 1 {
		k, _ := newImageKey(t)
		many = append(many, k)
	}
	config := func(keys any) (*AgentConfig, error) {
		var all map[string]any
		_ = json.Unmarshal([]byte(goodAgentConfig), &all)
		all["image_keys"] = keys
		data, _ := json.Marshal(all)
		return parseAgentConfig(data)
	}
	for name, keys := range map[string]any{
		"not base64": []string{"nonsense!"}, "not a key": []string{"bm90IGEga2V5"}, "another kind": []imageKey{publicLine(t, curve.Public())},
		"empty": []string{""}, "twice": []imageKey{one, two, one}, "too many": many, "a PEM file's text": []string{"-----BEGIN PUBLIC KEY-----\n" + string(one)},
		"lines": []string{string(one[:10]) + "\n" + string(one[10:])},
	} {
		if _, err := config(keys); err == nil || !strings.Contains(err.Error(), "image_keys") {
			t.Errorf("%s: %v", name, err)
		}
	}
	c, err := config([]imageKey{one, two})
	if err != nil {
		t.Fatal(err)
	}
	// As `openssl pkey -pubin -outform DER | sha256sum` says it, and as krater/signing_keys.py does.
	der, _ := base64.StdEncoding.DecodeString(string(two))
	if ids := imageKeyIDs(c.ImageKeys); len(ids) != 2 || ids[1] != sha(string(der)) {
		t.Errorf("ids %v", ids)
	}
}

// The same key and id as in tests/test_signing_keys.py: a machine and Krater must name a key alike.
func TestAKeysNameIsTheSameInKrater(t *testing.T) {
	const line = "MCowBQYDK2VwAyEA11qYAYKxCrfVS/7TyWQHOg7hcvPapiMlrwIaaPcHURo="
	if got := imageKey(line).id(); got != "06e3fd8fda29bb60ab59557de61edb0aecdb231134be30e75b455f8e1b792fa9" {
		t.Errorf("id %s", got)
	}
}

// fakeApptainer is a program with this shell text.
func fakeApptainer(t *testing.T, text string) string {
	t.Helper()
	file := filepath.Join(t.TempDir(), "apptainer")
	if err := os.WriteFile(file, []byte("#!/bin/sh\n"+text), 0o755); err != nil {
		t.Fatal(err)
	}
	return file
}

func TestWhatApptainerSaysOfAnImage(t *testing.T) {
	old, _ := newImageKey(t)
	current, _ := newImageKey(t)
	t.Setenv("APPTAINER_VERIFY_ALL", "0")
	const refuse = "echo 'FATAL:   Failed to verify container: integrity: signature object 4 not valid' >&2; exit 255\n"
	for _, c := range []struct {
		name, program string
		is            error
		says          string
	}{
		{"good", `[ "$1 $2 $4" = "verify --key /the/image" ] && grep -q "BEGIN PUBLIC KEY" "$3" && [ -z "$APPTAINER_VERIFY_ALL" ] && [ -d "$HOME" ]`, nil, ""},
		{"good by the second key", "grep -qF '" + string(current) + "' $3 && exit 0\n" + refuse, nil, ""},
		{"refused", refuse, errUnverified, "not valid"},
		{"no signature", "echo 'FATAL:   Failed to verify container: integrity: signature not found for object group 1' >&2; exit 255", errUnverified, "not found"},
		{"not a SIF", "echo 'FATAL:   Failed to verify container: invalid SIF magic' >&2; exit 255", errUnverified, "magic"},
		{"a header that breaks Apptainer", "echo 'panic: runtime error: makeslice: len out of range' >&2; exit 2", errUnverified, "makeslice"},
		{"not there", "echo 'FATAL:   Failed to verify container: open /the/image: no such file or directory' >&2; exit 255", nil, "can't check the image"},
		{"a bad disk", "echo 'FATAL:   Failed to verify container: integrity: read /the/image: input/output error' >&2; exit 255", nil, "can't check the image"},
		{"a bad key file", "echo 'FATAL:   Failed to load key material: permission denied' >&2; exit 255", nil, "can't check the image"},
		{"silent", "exit 1", nil, "can't check the image"},
	} {
		scratch := t.TempDir()
		err := verifyImage(context.Background(), fakeApptainer(t, c.program), "/the/image", scratch, []imageKey{old, current})
		if (c.says == "") != (err == nil) || err != nil && !strings.Contains(err.Error(), c.says) || errors.Is(err, errUnverified) != (c.is != nil) {
			t.Errorf("%s: %v", c.name, err)
		}
		if left, _ := os.ReadDir(scratch); len(left) != 0 {
			t.Errorf("%s: %d files left", c.name, len(left))
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if err := verifyImage(ctx, fakeApptainer(t, refuse), "/the/image", t.TempDir(), []imageKey{old}); !errors.Is(err, context.Canceled) {
		t.Errorf("stopped: %v", err)
	}
	if err := verifyImage(context.Background(), "/no/such/program", "/the/image", t.TempDir(), []imageKey{old}); err == nil || errors.Is(err, errUnverified) {
		t.Errorf("no program: %v", err)
	}
	if err := verifyImage(context.Background(), fakeApptainer(t, "exit 0"), "/the/image", t.TempDir(), nil); err == nil {
		t.Error("without a key an image is good")
	}
}

func TestNothingRunsOfAnImageThatIsNotVerified(t *testing.T) {
	key, _ := newImageKey(t)
	setup := func(t *testing.T, h *fakeHost, keys ...imageKey) (*Agent, *pollKrater) {
		k := newPollKrater(t)
		a := newAgent(t, k, h)
		a.Config.ImageKeys = keys
		return a, k
	}
	ended := func(t *testing.T, a *Agent, k *pollKrater) pollJob {
		k.set(func() { k.answer.Jobs = []assignment{k.job(job1, 0)} })
		a.pollAll()
		until(t, "it ends", func() bool { return a.held(nil)[0].gone })
		k.set(func() { k.answer.Jobs = nil })
		a.pollAll()
		return k.last().Jobs[0]
	}
	t.Run("no trusted signature", func(t *testing.T) {
		h := &fakeHost{unsigned: fmt.Errorf("%w: other key", errUnverified)}
		a, k := setup(t, h, key)
		if j := ended(t, a, k); !j.ImageUnverified || j.Phase != phaseInterrupted || *j.Detail != "the image failed verification" {
			t.Errorf("%+v", j)
		}
		if h.process(job1) != nil {
			t.Error("it ran")
		}
		if !k.last().Available || !slices.Equal(k.last().ImageKeys, []string{key.id()}) {
			t.Errorf("the machine: %+v", k.last())
		}
	})
	t.Run("not the file that Krater named", func(t *testing.T) {
		h := &fakeHost{}
		a, k := setup(t, h, key)
		job := k.job(job1, 0)
		k.set(func() { k.image = "OTHER"; k.answer.Jobs = []assignment{job} })
		a.pollAll()
		until(t, "it ends", func() bool { return a.held(nil)[0].gone })
		a.pollAll()
		if j := k.last().Jobs[0]; !j.ImageUnverified || h.process(job1) != nil {
			t.Errorf("%+v", j)
		}
	})
	t.Run("a check that can't be done", func(t *testing.T) {
		h := &fakeHost{unsigned: errors.New("no room")}
		a, k := setup(t, h, key)
		if j := ended(t, a, k); j.ImageUnverified || *j.Detail != "the image's signature can't be checked" || h.process(job1) != nil {
			t.Errorf("%+v", j)
		}
	})
	t.Run("a good one", func(t *testing.T) {
		h := &fakeHost{}
		a, k := setup(t, h, key)
		running(t, a, k, h, k.job(job1, 0))
		if p := h.process(job1); !slices.Equal(h.verified, []string{p.spec.SIF}) {
			t.Errorf("checked %v and ran %s", h.verified, p.spec.SIF)
		}
	})
	t.Run("without keys", func(t *testing.T) {
		h := &fakeHost{unsigned: errUnverified}
		a, k := setup(t, h)
		running(t, a, k, h, k.job(job1, 0))
		if len(h.verified) != 0 || k.last().ImageKeys != nil {
			t.Errorf("checked %v, keys %v", h.verified, k.last().ImageKeys)
		}
	})
}
