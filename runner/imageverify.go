package main

import (
	"context"
	"crypto/ed25519"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/hex"
	"encoding/pem"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
	"time"
)

// The check of an image's signature (docs/compute/images.md "Signing"). Krater's answer names a SIF file and its sha256,
// and whoever can change Krater's storage and database can change both. So the agent asks Apptainer if the file has a
// signature of a key in this machine's own configuration, which Krater can't change. The runner compares the same file
// with the same sha256 once more right before the start (sifjob_linux.go), so what runs is what was checked here.

// maxImageKeys is how many keys Krater takes in a poll (krater/signing_keys.py).
const maxImageKeys = 16

// errUnverified: the file is all there, and nobody that this machine trusts signed it as it is.
var errUnverified = errors.New("the image failed verification")

// imageKey is a public key as the configuration has it: the line between the first and the last of its PEM file.
type imageKey string

func (k imageKey) der() ([]byte, error) {
	bad := errors.New("image_keys: each is an Ed25519 public key on one line, as Krater's admins give it")
	der, err := base64.StdEncoding.Strict().DecodeString(string(k))
	if err != nil || base64.StdEncoding.EncodeToString(der) != string(k) { // it reads over a line's end
		return nil, bad
	}
	key, err := x509.ParsePKIXPublicKey(der)
	if _, right := key.(ed25519.PublicKey); err != nil || !right {
		return nil, bad
	}
	return der, nil
}

// id is how a poll names the key: Krater gives this machine only images of these keys.
func (k imageKey) id() string {
	der, _ := k.der() // parseAgentConfig has checked it
	sum := sha256.Sum256(der)
	return hex.EncodeToString(sum[:])
}

func checkImageKeys(keys []imageKey) error {
	for i, k := range keys {
		if _, err := k.der(); err != nil {
			return err
		}
		if slices.Contains(keys[:i], k) {
			return errors.New("image_keys names a key twice")
		}
	}
	if len(keys) > maxImageKeys {
		return fmt.Errorf("image_keys has more than %d keys", maxImageKeys)
	}
	return nil
}

func imageKeyIDs(keys []imageKey) (ids []string) {
	for _, k := range keys {
		ids = append(ids, k.id())
	}
	return ids
}

// verifyImage says if the SIF file has a good signature of one of the keys, and nothing in it that no signature covers.
// An errUnverified is about the file. Any other error is this machine's, and the file runs no more than with the first.
// `scratch` is a folder for the keys and for what Apptainer writes in its home.
func verifyImage(ctx context.Context, apptainer, image, scratch string, keys []imageKey) error {
	if len(keys) == 0 {
		return errors.New("there is no key to check the image with")
	}
	home, err := os.MkdirTemp(scratch, "verify-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(home)
	var refused error
	for _, k := range keys { // Apptainer takes one key, and wants every signature in the file to be its
		der, err := k.der()
		if err != nil {
			return err
		}
		f, err := os.CreateTemp(home, "key-*.pem")
		if err != nil {
			return err
		}
		if err := errors.Join(pem.Encode(f, &pem.Block{Type: "PUBLIC KEY", Bytes: der}), f.Close()); err != nil {
			return err
		}
		cmd := exec.CommandContext(ctx, apptainer, "verify", "--key", f.Name(), image)
		// Nothing of the agent's environment: APPTAINER_VERIFY_* would change what is checked.
		cmd.Env, cmd.Dir, cmd.WaitDelay = []string{"PATH=/usr/bin:/bin", "HOME=" + home}, home, time.Second
		out, err := cmd.CombinedOutput()
		switch {
		case ctx.Err() != nil:
			return ctx.Err()
		case err == nil:
			return nil
		case !blamesFile(string(out)):
			return fmt.Errorf("apptainer can't check the image: %w: %s", err, printable(truncate(string(out), 500)))
		}
		refused = fmt.Errorf("%w: %s", errUnverified, printable(truncate(lastLine(string(out)), 300)))
	}
	return refused
}

// blamesFile says if what `apptainer verify` printed is about the image, which the agent could read a moment before, and
// so stays as it is when the job is tried again. Apptainer 1.6.1 panics on some broken headers.
func blamesFile(said string) bool {
	_, why, found := strings.Cut(said, "Failed to verify container: ")
	if !found {
		return strings.Contains(said, "panic: runtime error: ")
	}
	return !strings.HasPrefix(why, "open ") && !strings.Contains(why, "input/output error")
}

func lastLine(s string) string {
	s = strings.TrimSpace(s)
	return s[strings.LastIndexByte(s, '\n')+1:]
}
