package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"slices"
	"syscall"
	"time"
)

// The machines of a site pass job images on to each other as they do models (share.go), so that an image comes from
// Krater's storage about once for each site. Images can be private: Krater makes a ticket only for a machine that it
// would send the same image from storage now, and only the agent has them, on both sides.
//
// The asker checks the sum of the whole file before any use, so there are no sums of blocks. A file with a wrong sum is
// removed and comes again, but from no machine that gave a part of it.

// imageID is an image's name among the files that machines share. Never the id of a model's file: a ticket for one is
// none for the other. Krater makes the same (`image_id` in krater/partner/model_sharing.py).
func imageID(sha string) string {
	sum := sha256.Sum256([]byte("image/" + sha))
	return hex.EncodeToString(sum[:])
}

// askImage asks Krater which machine has the image. failed are the machines that it can't have it from.
type askImage func(ctx context.Context, sha string, failed []string) (siteAnswer, error)

// imagePeers is one download's use of the site's machines.
type imagePeers struct {
	ask    askImage
	failed []string
	lost   int // machines without a connection
}

// fromPeers adds to the part what the site's machines give. No error: storage gives the rest, if there is one.
func (c *imageCache) fromPeers(ctx context.Context, sif SIF, part string, peers *imagePeers) error {
	for peers.ask != nil && len(peers.failed) < 8 && peers.lost < siteTries {
		f, have, err := openPart(part, sif.Bytes)
		if err != nil {
			return err
		}
		if have == sif.Bytes {
			return f.Close()
		}
		c.mu.Lock()
		failed := append(append([]string{}, peers.failed...), c.bad[sif.SHA256]...)
		c.mu.Unlock()
		answer, err := peers.ask(ctx, sif.SHA256, failed)
		if err != nil || answer.From == nil || slices.Contains(failed, answer.From.Machine) {
			f.Close()
			return ctx.Err()
		}
		err = c.fromPeer(ctx, answer.From, sif, f, have)
		f.Close()
		switch {
		case err == nil:
			return nil
		case ctx.Err() != nil:
			return ctx.Err()
		case errors.Is(err, syscall.ENOSPC):
			return err
		case errors.Is(err, errUnreachable):
			peers.lost++
		}
		logf("an image from another machine stopped: %v", oneLine(err))
		peers.failed = append(peers.failed, answer.From.Machine)
	}
	return ctx.Err()
}

// fromPeer adds what is missing after the first `have` bytes. The machine may be getting the file itself.
func (c *imageCache) fromPeer(ctx context.Context, from *peerFile, sif SIF, f *os.File, have int64) error {
	body, err := openPeer(ctx, from, imageID(sif.SHA256), have, sif.Bytes)
	if err != nil {
		return err
	}
	defer body.Close()
	c.mu.Lock()
	if !slices.Contains(c.given[sif.SHA256], from.Machine) {
		c.given[sif.SHA256] = append(c.given[sif.SHA256], from.Machine)
	}
	c.mu.Unlock()
	patience := sharePatience
	late := time.AfterFunc(patience, func() { body.Close() })
	defer late.Stop()
	n, err := io.Copy(f, io.LimitReader(readerFunc(func(b []byte) (int, error) { // no more than was asked for
		n, err := body.Read(b)
		if n > 0 {
			late.Reset(patience)
		}
		return n, err
	}), sif.Bytes-have))
	switch {
	case errors.Is(err, syscall.ENOSPC):
		return err
	case err != nil || n != sif.Bytes-have:
		return fmt.Errorf("it broke off after %d MB", n>>20) // the error itself names an address
	}
	return f.Sync()
}

type readerFunc func([]byte) (int, error)

func (r readerFunc) Read(b []byte) (int, error) { return r(b) }

// starts says that the file is being downloaded, until the returned function is called.
func (c *imageCache) starts(sha string) (ends func()) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.active[sha] = true
	return func() { c.mu.Lock(); defer c.mu.Unlock(); delete(c.active, sha) }
}

// took ends the count of the machines that gave a part. After a wrong sum none of them is asked for this image again.
// It returns whether there were any.
func (c *imageCache) took(sha string, wrong bool) bool {
	c.mu.Lock()
	defer c.mu.Unlock()
	given := c.given[sha]
	delete(c.given, sha)
	if wrong && len(given) > 0 {
		c.bad[sha] = append(c.bad[sha], given...)
	}
	return len(given) > 0
}

// sharedIDs are the images that are here and those on their way, by their names among the shared files.
func (c *imageCache) sharedIDs(most int) (whole, coming []string) {
	for _, sha := range c.Names(most) {
		whole = append(whole, imageID(sha))
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	for sha := range c.active {
		coming = append(coming, imageID(sha))
	}
	return whole, coming
}

// openShared opens the image with this name, or what has come of it. `grows` says whether more comes.
func (c *imageCache) openShared(id string, from, size int64) (f *os.File, grows func() bool) {
	files, _ := filepath.Glob(filepath.Join(c.Dir, "*.sif*"))
	for _, path := range files {
		sha, kind := filepath.Base(path), ""
		if len(sha) > 64 {
			sha, kind = sha[:64], sha[64:]
		}
		if !sha256Hex.MatchString(sha) || (kind != ".sif" && kind != ".sif.part") || imageID(sha) != id {
			continue
		}
		f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
		if err != nil {
			continue
		}
		grows := func() bool { c.mu.Lock(); defer c.mu.Unlock(); return c.active[sha] }
		info, err := f.Stat()
		if err == nil && info.Mode().IsRegular() && (info.Size() == size || (kind != ".sif" && info.Size() < size && (info.Size() > from || grows()))) {
			return f, grows
		}
		f.Close()
	}
	return nil, nil
}
