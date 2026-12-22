package main

import (
	"crypto/ecdh"
	"crypto/rand"
	"encoding/base64"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
)

// relayKey is this machine's key for one place at the relay. The machine makes it, and only the public part leaves it.
type relayKey struct{ File, Public string }

// relayKeys returns the keys of the first n places, and makes those that aren't there.
func relayKeys(state string, n int) ([]relayKey, error) {
	dir := filepath.Join(state, "relay")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, err
	}
	var keys []relayKey
	for i := range n {
		path := filepath.Join(dir, fmt.Sprintf("%d.key", i))
		data, err := os.ReadFile(path)
		if errors.Is(err, os.ErrNotExist) {
			private := make([]byte, 32)
			if _, err := rand.Read(private); err != nil {
				return nil, err
			}
			private[0] &= 248 // as `wg genkey` does
			private[31] = private[31]&127 | 64
			data = []byte(base64.StdEncoding.EncodeToString(private) + "\n")
			err = writeFile(path, data)
		}
		if err != nil {
			return nil, err
		}
		public, err := relayPublic(string(data))
		if err != nil {
			return nil, fmt.Errorf("this machine's key for place %d at the relay can't be used", i) // not the error: it is a key
		}
		keys = append(keys, relayKey{path, public})
	}
	return keys, nil
}

func relayPublic(private string) (string, error) {
	raw, err := base64.StdEncoding.DecodeString(strings.TrimSpace(private))
	if err != nil {
		return "", err
	}
	key, err := ecdh.X25519().NewPrivateKey(raw)
	if err != nil {
		return "", err
	}
	return base64.StdEncoding.EncodeToString(key.PublicKey().Bytes()), nil
}
