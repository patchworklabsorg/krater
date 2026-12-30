package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"syscall"
	"time"
)

var sha256Hex = regexp.MustCompile(`^[0-9a-f]{64}$`)

// SIF is a job's image, as Krater's answer names it. The URL is a credential: it is never logged or stored.
type SIF struct {
	SHA256 string `json:"sha256"`
	Bytes  int64  `json:"bytes"`
	URL    string `json:"url"`
}

// imageCache keeps SIF files by their sha256. Only the agent's user can read the folder, and no job's sandbox has it.
type imageCache struct {
	Dir     string
	Max     int64        // bytes; files that no job needs go, oldest use first, when a new one doesn't fit
	Reserve func() int64 // free disk to leave: the machine's own, and what jobs may still write
	HTTP    *http.Client
	Free    func(dir string) (int64, error)
	// Relieve makes room outside the cache until `enough`, for a job that finds none; optional.
	Relieve func(enough func() bool)

	mu     sync.Mutex
	active map[string]bool          // the files that are being downloaded now
	given  map[string][]string      // the machines that gave some of each part, until it is checked
	bad    map[string][]string      // those that gave a file with a wrong sum
	locks  map[string]chan struct{} // one download of a file at a time
	users  map[string]int           // how many jobs need each file
	coming map[string]int64         // the size of each file that is on its way: the disk has room for it
}

var (
	errWrongImage = errors.New("the image isn't what Krater said, twice")
	errNoRoom     = errors.New("no room on the disk for the image")
	errMismatch   = errors.New("the file isn't what Krater said")
)

// imageRetry is the wait between tries of a download that broke.
var imageRetry = 10 * time.Second

// hold says that a job needs the file (n = 1), or no longer needs it (n = -1).
func (c *imageCache) hold(sha string, n int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.users == nil {
		c.users, c.locks, c.coming = map[string]int{}, map[string]chan struct{}{}, map[string]int64{}
		c.active, c.given, c.bad = map[string]bool{}, map[string][]string{}, map[string][]string{}
	}
	if c.users[sha] += n; c.users[sha] <= 0 {
		delete(c.users, sha)
	}
	if c.locks[sha] == nil {
		c.locks[sha] = make(chan struct{}, 1)
	}
}

// Get returns the checked file. `latest` gives the image as Krater's latest answer has it, with a fresh URL. `ask` is
// for another machine of the site that has it (imageshare.go); nil: only storage. The caller must hold the file until
// its job has ended.
func (c *imageCache) Get(ctx context.Context, latest func() SIF, ask askImage) (string, error) {
	want := latest()
	if !sha256Hex.MatchString(want.SHA256) || want.Bytes <= 0 {
		return "", errors.New("the assignment names no image")
	}
	c.mu.Lock()
	lock := c.locks[want.SHA256]
	c.mu.Unlock()
	select {
	case lock <- struct{}{}:
	case <-ctx.Done():
		return "", ctx.Err()
	}
	defer func() { <-lock }()
	path := filepath.Join(c.Dir, want.SHA256+".sif")
	if _, err := os.Lstat(path); err == nil {
		// Checked before each run: a disk can lose bits, and nothing may run that Krater didn't make.
		if sum, err := fileSHA256(ctx, path); err == nil && sum == want.SHA256 {
			now := time.Now()
			_ = os.Chtimes(path, now, now)
			return path, nil
		} else if ctx.Err() != nil {
			return "", ctx.Err()
		}
		logf("a stored image changed on the disk: fetching it again")
		if err := os.Remove(path); err != nil {
			return "", err
		}
	}
	part := path + ".part"
	if err := c.makeRoom(want.SHA256, want.Bytes); err != nil {
		return "", err
	}
	defer func() { c.mu.Lock(); delete(c.coming, want.SHA256); c.mu.Unlock() }()
	defer c.starts(want.SHA256)()
	peers := &imagePeers{ask: ask}
	for bad := 0; ; {
		err := c.bring(ctx, latest, part, peers)
		if err == nil {
			return path, os.Rename(part, path)
		}
		switch {
		case ctx.Err() != nil:
			return "", ctx.Err()
		case errors.Is(err, errMismatch):
			if bad++; bad == 2 {
				return "", errWrongImage
			}
			logf("a downloaded image isn't what Krater said: trying once more")
		case errors.Is(err, syscall.ENOSPC):
			_ = os.Remove(part)
			return "", errNoRoom
		default:
			logf("fetching an image: %v; trying again", err)
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(imageRetry):
		}
	}
}

// bring completes the part, from the site's machines as far as they can give it and else from storage, and checks it.
// errMismatch: storage alone gave another file, which is removed.
func (c *imageCache) bring(ctx context.Context, latest func() SIF, part string, peers *imagePeers) error {
	for {
		want, err := latest(), error(nil)
		if peers.ask != nil {
			err = c.fromPeers(ctx, want, part, peers)
			want = latest() // that may have taken long
		}
		if err == nil {
			err = c.download(ctx, want, part)
		}
		if err == nil {
			var sum string
			if sum, err = fileSHA256(ctx, part); err == nil && sum == want.SHA256 {
				c.took(want.SHA256, false)
				return os.Chmod(part, 0o400)
			} else if err == nil {
				err = errMismatch
			}
		}
		if !errors.Is(err, errMismatch) {
			return err
		}
		_ = os.Remove(part)
		if !c.took(want.SHA256, true) {
			return err
		}
		logf("an image from another machine isn't what Krater said: getting it again, not from there")
	}
}

// download adds to `part` what is missing. The address must be https and is followed nowhere else.
func (c *imageCache) download(ctx context.Context, sif SIF, part string) error {
	f, have, err := openPart(part, sif.Bytes)
	if err != nil {
		return err
	}
	defer f.Close()
	if have == sif.Bytes {
		return nil
	}
	if !strings.HasPrefix(sif.URL, "https://") {
		return errors.New("there is no https address for it yet")
	}
	ctx, moved, stop := watchStall(ctx)
	defer stop()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, sif.URL, nil)
	if err != nil {
		return errors.New("its address can't be used") // not the error itself: it quotes the address
	}
	if have > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", have))
	}
	resp, err := withoutRedirects(c.HTTP).Do(req)
	if err != nil {
		return withoutURL(err)
	}
	defer resp.Body.Close()
	switch {
	case resp.StatusCode == http.StatusOK: // from the start, whatever was asked
		if have, err = f.Seek(0, io.SeekStart); err == nil {
			err = f.Truncate(0)
		}
		if err != nil {
			return err
		}
	case resp.StatusCode == http.StatusPartialContent &&
		strings.HasPrefix(resp.Header.Get("Content-Range"), fmt.Sprintf("bytes %d-", have)):
	case resp.StatusCode == http.StatusRequestedRangeNotSatisfiable:
		return errMismatch
	default:
		return fmt.Errorf("storage answered %d", resp.StatusCode)
	}
	left := sif.Bytes - have
	n, err := io.Copy(f, io.LimitReader(progressReader{r: resp.Body, p: moved}, left+1))
	switch {
	case n > left:
		return errMismatch
	case errors.Is(err, syscall.ENOSPC):
		return err
	case err != nil:
		return withoutURL(err)
	case n < left:
		return io.ErrUnexpectedEOF
	}
	return f.Sync()
}

// openPart opens the part, or makes it, at its end, and returns how much there is.
func openPart(part string, size int64) (*os.File, int64, error) {
	f, err := os.OpenFile(part, os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0o600)
	if errors.Is(err, fs.ErrPermission) { // it was complete, and the machine stopped before it got its name
		_ = os.Remove(part)
	}
	if err != nil {
		return nil, 0, err
	}
	have, err := f.Seek(0, io.SeekEnd)
	if err == nil && have > size {
		err = errMismatch
	}
	if err != nil {
		f.Close()
		return nil, 0, err
	}
	return f, have, nil
}

func withoutRedirects(client *http.Client) *http.Client {
	c := *client
	c.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	return &c
}

// withoutURL drops the address that net/http puts in its errors: a presigned one is a credential.
func withoutURL(err error) error {
	var urlErr *url.Error
	if errors.As(err, &urlErr) {
		err = urlErr.Err
	}
	return errors.New(scrub(err.Error()))
}

// makeRoom removes images that no job needs until the disk has the reserve, with room for the images on their way and
// for a new one of `size` bytes, which is on its way from then on. Without a new one (blank), it only makes that room.
func (c *imageCache) makeRoom(sha string, size int64) error { return c.room(sha, size, true) }

func (c *imageCache) room(sha string, size int64, comes bool) error {
	reserve := c.Reserve() // it counts files, so not under the lock
	c.mu.Lock()
	defer c.mu.Unlock()
	entries, err := os.ReadDir(c.Dir)
	if err != nil {
		return err
	}
	var idle []fs.FileInfo
	total, missing := int64(0), size
	for _, bytes := range c.coming {
		missing += bytes
	}
	for _, e := range entries {
		info, err := e.Info()
		if err != nil {
			continue
		}
		total += info.Size()
		name, kind, _ := strings.Cut(e.Name(), ".")
		if c.users[name] == 0 {
			idle = append(idle, info)
		}
		if _, isComing := c.coming[name]; kind == "sif.part" && (isComing || name == sha) {
			missing -= info.Size() // written already
		}
	}
	total += missing
	sort.Slice(idle, func(i, j int) bool { return idle[i].ModTime().Before(idle[j].ModTime()) })
	for {
		free, err := c.Free(c.Dir)
		if err != nil {
			return err
		}
		fits := free-missing >= reserve
		if fits && (total <= c.Max || len(idle) == 0) { // the cache's limit gives way to live jobs, the disk's doesn't
			if sha != "" && comes {
				c.coming[sha] = size
			}
			return nil
		}
		if len(idle) == 0 && comes && c.Relieve != nil {
			c.Relieve(func() bool {
				free, err := c.Free(c.Dir)
				return err != nil || free-missing >= reserve
			})
			if free, err = c.Free(c.Dir); err == nil && free-missing >= reserve {
				continue
			}
		}
		if len(idle) == 0 {
			return errNoRoom
		}
		if err := os.Remove(filepath.Join(c.Dir, idle[0].Name())); err != nil {
			return err
		}
		logf("removed an image that no job uses (%d MB)", idle[0].Size()>>20)
		total -= idle[0].Size()
		idle = idle[1:]
	}
}

func fileSHA256(ctx context.Context, path string) (string, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return "", err
	}
	defer f.Close()
	h := sha256.New()
	buf := make([]byte, 1<<20)
	for ctx.Err() == nil {
		n, err := f.Read(buf)
		h.Write(buf[:n])
		if errors.Is(err, io.EOF) {
			return hex.EncodeToString(h.Sum(nil)), nil
		}
		if err != nil {
			return "", err
		}
	}
	return "", ctx.Err()
}

// Ahead gets an image that no job needs yet. It goes for any image that a job does need. One try with storage: the caller
// has a fresh address for the next.
func (c *imageCache) Ahead(ctx context.Context, latest func() SIF, ask askImage) error {
	sif := latest()
	c.hold(sif.SHA256, 0) // makes its lock
	c.mu.Lock()
	lock := c.locks[sif.SHA256]
	c.mu.Unlock()
	select {
	case lock <- struct{}{}:
	default:
		return nil // a job gets it
	}
	defer func() { <-lock }()
	path := filepath.Join(c.Dir, sif.SHA256+".sif")
	if _, err := os.Lstat(path); err == nil {
		return nil
	}
	if err := c.room(sif.SHA256, sif.Bytes, false); err != nil {
		return err
	}
	part := path + ".part"
	defer c.starts(sif.SHA256)()
	if err := c.bring(ctx, latest, part, &imagePeers{ask: ask}); err != nil {
		if errors.Is(err, syscall.ENOSPC) {
			_ = os.Remove(part)
		}
		return err
	}
	return os.Rename(part, path)
}

// Names are the images that are here, by their sums.
func (c *imageCache) Names(most int) []string {
	files, _ := filepath.Glob(filepath.Join(c.Dir, "*.sif"))
	names := []string{}
	for _, f := range files {
		if sha := strings.TrimSuffix(filepath.Base(f), ".sif"); sha256Hex.MatchString(sha) && len(names) < most {
			names = append(names, sha)
		}
	}
	return names
}

// stored is what all images take, also the parts of those on their way.
func (c *imageCache) stored() (total int64) {
	c.mu.Lock()
	defer c.mu.Unlock()
	entries, _ := os.ReadDir(c.Dir)
	for _, e := range entries {
		if info, err := e.Info(); err == nil {
			total += info.Size()
		}
	}
	return total
}

// spare is what the images that no job needs take, less what is still to come of the images in `need` (sum and size).
func (c *imageCache) spare(need map[string]int64) int64 {
	c.mu.Lock()
	defer c.mu.Unlock()
	entries, _ := os.ReadDir(c.Dir)
	total := int64(0)
	for _, e := range entries {
		sha, _, _ := strings.Cut(e.Name(), ".")
		info, err := e.Info()
		if err != nil {
			continue
		}
		if size, needed := need[sha]; needed {
			total += min(info.Size(), size)
		} else if c.users[sha] == 0 {
			total += info.Size()
		}
	}
	for _, size := range need {
		total -= size
	}
	return total
}

const runnerMaxBytes = 200 << 20

// fetchRunner gets the runner that Krater names into dir/<sha256>, and checks it before each use. After a deploy
// Krater serves another one: that is an errMismatch, and Krater's next answer names the new one.
func fetchRunner(ctx context.Context, client *http.Client, dir, base, sha string) (string, error) {
	if !sha256Hex.MatchString(sha) {
		return "", errors.New("the assignment names no runner")
	}
	path := filepath.Join(dir, sha)
	if sum, err := fileSHA256(ctx, path); err == nil && sum == sha {
		now := time.Now()
		return path, os.Chtimes(path, now, now)
	}
	f, sum, err := getRunner(ctx, client, dir, base)
	if err != nil {
		return "", err
	}
	defer os.Remove(f)
	if sum != sha {
		return "", errMismatch
	}
	return path, os.Rename(f, path)
}

// getRunner gets the runner that Krater serves now into a new file in dir, and returns its name and sum.
func getRunner(ctx context.Context, client *http.Client, dir, base string) (path, sum string, err error) {
	if !strings.HasPrefix(base, "https://") {
		return "", "", errors.New("the runner's address isn't https")
	}
	ctx, moved, stop := watchStall(ctx)
	defer stop()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimSuffix(base, "/")+"/runner/v1/krater-runner", nil)
	if err != nil {
		return "", "", err
	}
	resp, err := withoutRedirects(client).Do(req)
	if err != nil {
		return "", "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return "", "", fmt.Errorf("Krater answered %d for the runner", resp.StatusCode)
	}
	f, err := os.CreateTemp(dir, ".part-")
	if err != nil {
		return "", "", err
	}
	h := sha256.New()
	_, err = io.Copy(io.MultiWriter(f, h), io.LimitReader(progressReader{r: resp.Body, p: moved}, runnerMaxBytes))
	if err = errors.Join(err, f.Chmod(0o500), f.Sync(), f.Close()); err != nil {
		_ = os.Remove(f.Name())
		return "", "", err
	}
	return f.Name(), hex.EncodeToString(h.Sum(nil)), nil
}
