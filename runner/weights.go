package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"io/fs"
	"math/rand/v2"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// The files that a job gets before its command, when they are large: its model's and its inputs (docs/compute/models.md).
// Where the job has its project's shared folder, they are kept there (fileKeep), so that the next job has them at once.
// The machines of a cluster share out what comes from storage, and pass it on to each other (clusterTeam.meet).

// ModelInfo is what /start says about the job's model.
type ModelInfo struct {
	Name string `json:"name"`
	// How many layers each machine gets; nil: all machines get all of it.
	Partition []int `json:"partition"`
	// For the job's log.
	Note string `json:"note"`
}

// modelManifest lists a model's files (krater/compute/model_layout.py).
type modelManifest struct {
	Version int          `json:"version"`
	Files   []modelPiece `json:"files"`
	Pieces  []modelPiece `json:"pieces"`
}

type modelPiece struct {
	ID     string  `json:"id"`
	File   string  `json:"file"` // blank: as Name
	Name   string  `json:"name"`
	Start  int64   `json:"start"`
	End    int64   `json:"end"`
	Header *string `json:"header"` // of a .safetensors file that these bytes make with it
	SHA256 string  `json:"sha256"` // of the bytes, without the header
	Layer  *int    `json:"layer"`
	// Of a whole file of a public model: the sums of its blocks. Then the site's machines pass it on (sitefetch.go).
	BlockBytes int64    `json:"block_bytes"`
	Blocks     []string `json:"blocks"`
	// It is stored in parts of this size (parts.go), and the sums come with them.
	PartBytes int64 `json:"part_bytes"`
}

// in is the file in the folder `dir`.
func (p modelPiece) in(dir string) (largeFile, error) {
	if !filepath.IsLocal(filepath.FromSlash(p.Name)) || !sha256Hex.MatchString(p.ID) || p.Start < 0 || p.End < p.Start {
		return largeFile{}, fmt.Errorf("%w: the model has a file %s that can't be right", errRejected, quoted(p.Name))
	}
	f := largeFile{ID: p.ID, Path: filepath.Join(dir, filepath.FromSlash(p.Name)), Stored: p.File, Start: p.Start, End: p.End,
		SHA256: p.SHA256, BlockBytes: p.BlockBytes, Blocks: p.Blocks, PartBytes: p.PartBytes, Whole: p.ID}
	if p.PartBytes < 0 || (p.PartBytes > 0 && (p.BlockBytes <= 0 || p.PartBytes%p.BlockBytes != 0)) {
		return largeFile{}, fmt.Errorf("%w: the model has a file %s that can't be right", errRejected, quoted(p.Name))
	}
	if f.Stored == "" {
		f.Stored = p.Name
	}
	if p.Header != nil {
		f.Prefix = append(littleEndian(uint64(len(*p.Header))), *p.Header...)
	}
	return f, nil
}

// largeFile is one of the files to get.
type largeFile struct {
	ID         string // the same one is the same content
	Path       string // in the job's folder
	Stored     string // its name in storage
	Start, End int64  // which bytes of that
	Prefix     []byte // comes before them
	SHA256     string // of the bytes, or blank
	Own        bool   // the job may change it: it gets a copy and not a link to what is kept
	Needs      []int  // the machines of the cluster that get it too
	BlockBytes int64  // of modelPiece
	Blocks     []string
	PartBytes  int64
	Whole      string // the id of the file that is stored in parts, when this is a piece of it
}

func (f largeFile) size() int64 { return int64(len(f.Prefix)) + f.End - f.Start }

var (
	// Smaller files come from storage each time.
	keepFrom   = int64(8 << 20)
	largeInput = int64(64 << 20)
	// How many files come at the same time, from storage and from other machines.
	filesAtOnce = 6
	// How long storage may be away.
	fileWindow = 30 * time.Minute
	// How long to wait for another machine that brings a file before getting it from storage as well.
	filePatience = 30 * time.Second
	fileLook     = time.Second
)

// errDamagedFile: it isn't what Krater says it is.
var errDamagedFile = errors.New("it came damaged")

// storedURLs are the addresses of files in storage. They last an hour.
type storedURLs struct {
	ask   func(ctx context.Context) (map[string]string, error)
	mu    sync.Mutex
	known map[string]string
	at    time.Time
}

const urlsLast = 40 * time.Minute

func (u *storedURLs) of(ctx context.Context, name string) (string, error) {
	u.mu.Lock()
	defer u.mu.Unlock()
	if u.known == nil || time.Since(u.at) > urlsLast {
		known, err := u.ask(ctx)
		if err != nil {
			return "", err
		}
		u.known, u.at = known, time.Now()
	}
	if u.known[name] == "" {
		return "", fmt.Errorf("%w: %s isn't stored any more", errRejected, quoted(name))
	}
	return u.known[name], nil
}

func (u *storedURLs) refresh() {
	u.mu.Lock()
	defer u.mu.Unlock()
	if time.Since(u.at) > time.Minute {
		u.known = nil
	}
}

// loader gets files. `here` are those that are complete, with how to open them for another machine.
type loader struct {
	storage *http.Client
	files   tree
	keep    fileKeeper // nil: nothing is kept
	urls    *storedURLs
	area    string // for the count of transfers
	site    *site  // nil: only from storage and from the cluster's machines
	parts   *storedParts

	mu       sync.Mutex
	here     map[string]func() (*os.File, error)
	promised map[string]bool // what the others needn't get from storage, because this machine does
	stats    loaded
}

// loaded are bytes, by where they came from.
type loaded struct{ kept, stored, machines atomic.Int64 }

// fileKeeper keeps files for later jobs (keep_linux.go).
type fileKeeper interface {
	// Use says that this job needs these files: they stay while its runner is there.
	Use(ids []string) error
	// Get makes sure that the file is kept, whole and undamaged: `fill` writes what is missing of it. found: it was
	// there. errNotKept: there is no room.
	Get(ctx context.Context, f largeFile, fill func(out *os.File, have int64, sum hash.Hash) error) (found bool, err error)
	Open(id string) (*os.File, error)
	// Sum is what the file's sum was when it came, or blank.
	Sum(f largeFile) string
	Drop(id string)
	// Link makes the job see it, and says where.
	Link(id string) (string, error)
}

var errNotKept = errors.New("there is no room to keep it")

func newLoader(storage *http.Client, files tree, keep fileKeeper, urls *storedURLs, area string) *loader {
	if files == nil {
		files = osTree{}
	}
	return &loader{storage: storage, files: files, keep: keep, urls: urls, area: area, here: map[string]func() (*os.File, error){},
		promised: map[string]bool{}}
}

func (l *loader) has(id string) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.here[id] != nil
}

func (l *loader) open(id string) (*os.File, error) {
	l.mu.Lock()
	open := l.here[id]
	l.mu.Unlock()
	if open == nil {
		return nil, fs.ErrNotExist
	}
	return open()
}

// heldFiles is what one machine tells the others.
type heldFiles struct {
	Here   []string `json:"here"`
	Coming []string `json:"coming"` // from storage
}

func (l *loader) held(to *heldFiles) {
	l.mu.Lock()
	defer l.mu.Unlock()
	for id := range l.here {
		to.Here = append(to.Here, id)
	}
	for id := range l.promised {
		if l.here[id] == nil {
			to.Coming = append(to.Coming, id)
		}
	}
}

func (l *loader) promise(id string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.promised[id] = true
}

func (l *loader) missing(files []largeFile) []largeFile {
	return slices.DeleteFunc(slices.Clone(files), func(f largeFile) bool { return l.has(f.ID) })
}

// source opens a file's bytes from `at` on, counted from its Start.
type source func(ctx context.Context, at int64) (io.ReadCloser, error)

func (l *loader) fromStorage(f largeFile) source {
	if f.PartBytes > 0 {
		return l.fromParts(f)
	}
	return func(ctx context.Context, at int64) (io.ReadCloser, error) {
		address, err := l.urls.of(ctx, f.Stored)
		if err != nil {
			return nil, err
		}
		req, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
		if err != nil {
			return nil, errors.New("Krater gave an address that can't be right")
		}
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", f.Start+at, f.End-1))
		resp, err := l.storage.Do(req)
		if err != nil {
			return nil, err
		}
		if resp.StatusCode != http.StatusPartialContent {
			resp.Body.Close()
			if resp.StatusCode == http.StatusForbidden {
				l.urls.refresh()
			}
			return nil, fmt.Errorf("storage answered %d", resp.StatusCode)
		}
		return resp.Body, nil
	}
}

// fill writes what is missing of a file, `have` bytes of which are in `out` and in `sum` already (without the prefix).
// It goes on where it was when the transfer breaks off, for up to `window` without a byte.
func (l *loader) fill(ctx context.Context, f largeFile, from source, window time.Duration, count *atomic.Int64) func(*os.File, int64, hash.Hash) error {
	return func(out *os.File, have int64, sum hash.Hash) error {
		if have == 0 && len(f.Prefix) > 0 {
			if _, err := out.Write(f.Prefix); err != nil {
				return err
			}
			have = int64(len(f.Prefix))
		}
		at, last, wait := have-int64(len(f.Prefix)), time.Now(), retryFirstWait
		for at < f.End-f.Start {
			n, err := l.some(ctx, f, from, at, io.MultiWriter(out, sum), count)
			at += n
			if at == f.End-f.Start {
				break
			}
			if n > 0 {
				last, wait = time.Now(), retryFirstWait
			}
			var disk *fs.PathError
			var denied *ErrDenied
			switch {
			case ctx.Err() != nil:
				return ctx.Err()
			case errors.Is(err, errNotYet) && time.Since(last) < arrivePatience:
				if !waitFor(ctx, arriveLook) {
					return ctx.Err()
				}
				continue
			case err == nil:
				err = io.ErrUnexpectedEOF
			case errors.As(err, &disk), errors.As(err, &denied), errors.Is(err, errRejected), errors.Is(err, fs.ErrNotExist),
				errors.Is(err, errNoSite):
				return err
			}
			if time.Since(last) > window {
				return err
			}
			if !waitFor(ctx, wait) {
				return ctx.Err()
			}
			wait = min(wait*2, 32*time.Second)
		}
		if f.SHA256 != "" && hex.EncodeToString(sum.Sum(nil)) != f.SHA256 {
			return errDamagedFile
		}
		return nil
	}
}

func (l *loader) some(ctx context.Context, f largeFile, from source, at int64, out io.Writer, count *atomic.Int64) (int64, error) {
	ctx, moved, stop := watchStall(ctx)
	defer stop()
	body, err := from(ctx, at)
	if err != nil {
		return 0, transferError(ctx, err)
	}
	defer body.Close()
	if other, ok := body.(*blockReader); ok {
		count, other.moved = other.count, moved
	}
	n, err := io.Copy(countWriter{out, count}, io.LimitReader(progressReader{r: body, p: moved}, f.End-f.Start-at))
	if count == &l.stats.stored {
		transfers.counter(l.area, false).Add(uint64(n))
	}
	return n, transferError(ctx, err)
}

// countWriter counts as the bytes come: a model may be one file, and the job's page shows how far it is.
type countWriter struct {
	io.Writer
	count *atomic.Int64
}

func (w countWriter) Write(b []byte) (int, error) {
	n, err := w.Writer.Write(b)
	w.count.Add(int64(n))
	return n, err
}

// get brings one file to its place: from what is kept, or with `from`.
func (l *loader) get(ctx context.Context, f largeFile, from source, window time.Duration, count *atomic.Int64) error {
	fill := l.fill(ctx, f, from, window, count)
	if f.PartBytes > 0 && !l.fromMachine(count) {
		l.begun(ctx, f)
	}
	if l.keep != nil && f.size() >= keepFrom {
		for try := 1; ; try++ {
			found, err := l.keep.Get(ctx, f, fill)
			if err == nil {
				if err = l.place(f); err == nil {
					if found {
						l.stats.kept.Add(f.size())
					}
					l.done(f, func() (*os.File, error) { return l.keep.Open(f.ID) })
					return nil
				}
			}
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if errors.Is(err, errDamagedFile) && try < 3 {
				l.keep.Drop(f.ID)
				continue
			}
			if errors.Is(err, errNotKept) || (errors.Is(err, fs.ErrNotExist) && !l.fromMachine(count)) {
				break // to the job's own folder
			}
			return err
		}
	}
	if err := l.files.MkdirAll(filepath.Dir(f.Path)); err != nil {
		return err
	}
	open := func() (*os.File, error) { return l.files.Open(f.Path) }
	if l.isThere(f) {
		l.stats.kept.Add(f.size())
		l.done(f, open)
		return nil
	}
	for try := 1; ; try++ {
		err := l.write(f, fill)
		if err == nil {
			l.done(f, open)
			return nil
		}
		if !errors.Is(err, errDamagedFile) || try == 3 {
			return err
		}
	}
}

func (l *loader) fromMachine(count *atomic.Int64) bool { return count == &l.stats.machines }

func (l *loader) done(f largeFile, open func() (*os.File, error)) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.here[f.ID] = open
}

func (l *loader) write(f largeFile, fill func(*os.File, int64, hash.Hash) error) error {
	tmp := f.Path + ".krater-partial"
	out, err := l.files.Create(tmp)
	if err != nil {
		return err
	}
	if err = errors.Join(fill(out, 0, sha256.New()), out.Close()); err == nil {
		err = l.files.Rename(tmp, f.Path)
	}
	if err != nil {
		_ = l.files.Remove(tmp)
	}
	return err
}

// isThere says if an earlier start of the job on this machine left the file, whole: a rented machine that stopped and
// goes on.
func (l *loader) isThere(f largeFile) bool {
	info, err := l.files.Stat(f.Path)
	if err != nil || info.Size() != f.size() || !info.Mode().IsRegular() {
		return false
	}
	if f.SHA256 == "" {
		return true // it got its name when all of it was there
	}
	in, err := l.files.Open(f.Path)
	if err != nil {
		return false
	}
	defer in.Close()
	sum, err := sumAfter(in, f.Prefix)
	return err == nil && sum == f.SHA256
}

// sumAfter reads a file that begins with `prefix`, and returns the sum of the rest.
func sumAfter(in io.Reader, prefix []byte) (string, error) {
	first := make([]byte, len(prefix))
	if _, err := io.ReadFull(in, first); err != nil {
		return "", err
	}
	if !bytes.Equal(first, prefix) {
		return "", errDamagedFile
	}
	sum := sha256.New()
	if _, err := io.CopyBuffer(sum, in, make([]byte, 1<<20)); err != nil {
		return "", err
	}
	return hex.EncodeToString(sum.Sum(nil)), nil
}

// place puts a kept file where the job looks for it.
func (l *loader) place(f largeFile) error {
	if err := l.files.MkdirAll(filepath.Dir(f.Path)); err != nil {
		return err
	}
	if job, ok := l.files.(*jailTree); ok && !f.Own {
		to, err := l.keep.Link(f.ID)
		if err != nil {
			return err
		}
		return job.Symlink(to, f.Path)
	}
	in, err := l.keep.Open(f.ID)
	if err != nil {
		return err
	}
	defer in.Close()
	return l.write(f, func(out *os.File, _ int64, _ hash.Hash) error {
		sum, err := sumAfter(io.TeeReader(in, out), f.Prefix)
		if err == nil && sum != l.keep.Sum(f) {
			err = errDamagedFile
		}
		return err
	})
}

// allFromStorage gets all files, for a job with one machine.
func (l *loader) allFromStorage(ctx context.Context, files []largeFile) error {
	l.use(files)
	return l.allOf(ctx, l.missing(files), func(error) bool { return false })
}

// allOf gets files from storage or from the site's machines. One that ends with an error that is `fine` is left out.
func (l *loader) allOf(ctx context.Context, files []largeFile, fine func(error) bool) error {
	var mu sync.Mutex
	var first error
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	each(files, func(f largeFile) {
		if ctx.Err() != nil {
			return
		}
		if err := l.get(ctx, f, l.fromBest(f), fileWindow, &l.stats.stored); err != nil && !fine(err) {
			mu.Lock()
			if first == nil {
				first = fmt.Errorf("%s: %w", quoted(filepath.Base(f.Path)), err)
			}
			mu.Unlock()
			cancel()
		}
	})
	return first
}

func (l *loader) use(files []largeFile) {
	if l.keep == nil {
		return
	}
	ids := make([]string, 0, len(files))
	for _, f := range files {
		ids = append(ids, f.ID)
	}
	if err := l.keep.Use(ids); err != nil {
		journalf("nothing is kept for later jobs: %v", err)
		l.keep = nil
	}
}

// each calls fn for all files, some at the same time.
func each(files []largeFile, fn func(largeFile)) {
	work := make(chan largeFile)
	var wg sync.WaitGroup
	for range min(filesAtOnce, len(files)) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for f := range work {
				fn(f)
			}
		}()
	}
	for _, f := range files {
		work <- f
	}
	close(work)
	wg.Wait()
}

// --- a cluster's machines ---

// sharer gets a machine's files together with the others: each file comes from storage once, to the machine whose turn it
// is, and the others get it from there.
type sharer struct {
	*loader
	port   *runnersPort
	number int
	others []int

	mu     sync.Mutex
	queue  []largeFile
	owner  map[string]int
	coming map[string]bool
	held   map[int]map[string]bool // what each of the others has
	gets   map[string]bool         // what they get from storage
	heard  map[int]bool            // who answered at least once
	not    map[string]time.Time    // "<machine> <id>": not from there before
	moved  time.Time               // when a file last came
}

func (l *loader) withOthers(ctx context.Context, port *runnersPort, number, machines int, files []largeFile) error {
	s := &sharer{loader: l, port: port, number: number, owner: map[string]int{}, coming: map[string]bool{},
		held: map[int]map[string]bool{}, heard: map[int]bool{}, not: map[string]time.Time{}, moved: time.Now()}
	for n := 1; n <= machines; n++ {
		if n != number {
			s.others = append(s.others, n)
		}
	}
	turn := map[string]int{} // the machines that share a file take turns
	for _, f := range files {
		who := fmt.Sprint(f.Needs)
		if len(f.Needs) > 0 {
			s.owner[f.ID] = f.Needs[turn[who]%len(f.Needs)]
		}
		turn[who]++
	}
	s.queue = l.missing(files)
	if len(s.queue) == 0 {
		return nil
	}
	for _, f := range s.queue {
		if owner := s.owner[f.ID]; owner == number || owner == 0 {
			l.promise(f.ID)
		}
	}
	ctx, cancel := context.WithCancelCause(ctx)
	var looks sync.WaitGroup
	looks.Go(func() { s.look(ctx) })
	defer looks.Wait()
	defer cancel(nil) // before the wait
	var wg sync.WaitGroup
	for range min(filesAtOnce, len(s.queue)) {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				f, from, more := s.next()
				if !more || ctx.Err() != nil {
					return
				}
				if f == nil {
					waitFor(ctx, fileLook/2)
					continue
				}
				if err := s.bring(ctx, *f, from); err != nil {
					cancel(fmt.Errorf("%s: %w", quoted(filepath.Base(f.Path)), err))
					return
				}
			}
		}()
	}
	wg.Wait()
	if len(l.missing(files)) == 0 {
		return nil
	}
	return context.Cause(ctx)
}

// next is the file to get now and the machine to get it from (0: storage), or nil when that is nobody's turn. more: not
// all are here or on their way.
func (s *sharer) next() (file *largeFile, from int, more bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var mine *largeFile
	var late []*largeFile // nobody gets them
	for i := range s.queue {
		f := &s.queue[i]
		if s.coming[f.ID] {
			continue
		}
		more = true
		var there []int
		for machine, ids := range s.held {
			if ids[f.ID] && time.Now().After(s.not[fmt.Sprint(machine, " ", f.ID)]) {
				there = append(there, machine)
			}
		}
		if len(there) > 0 {
			s.coming[f.ID] = true
			return f, there[rand.IntN(len(there))], true
		}
		if owner := s.owner[f.ID]; mine == nil && (owner == s.number || owner == 0) {
			mine = f
		}
		if !s.gets[f.ID] {
			late = append(late, f)
		}
	}
	// Before the others have said what they have, nothing needs to come from storage: one that takes a lost machine's place
	// gets all from them.
	if len(s.heard) < len(s.others) && time.Since(s.moved) <= filePatience {
		return nil, 0, more
	}
	if mine == nil && len(late) > 0 && time.Since(s.moved) > filePatience {
		mine = late[rand.IntN(len(late))]
		s.promise(mine.ID)
	}
	if mine != nil {
		s.coming[mine.ID] = true
		s.moved = time.Now()
	}
	return mine, 0, more
}

func (s *sharer) bring(ctx context.Context, f largeFile, from int) error {
	var err error
	if from == 0 {
		err = s.get(ctx, f, s.fromStorage(f), fileWindow, &s.stats.stored)
	} else {
		err = s.get(ctx, f, s.fromAnother(f, from), 0, &s.stats.machines)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if err == nil {
		s.moved = time.Now()
		return nil
	}
	if from == 0 || ctx.Err() != nil || ofThisDisk(err) {
		return err
	}
	logf("%s can't be had from machine %d: %v", quoted(filepath.Base(f.Path)), from, oneLine(err))
	s.not[fmt.Sprint(from, " ", f.ID)] = time.Now().Add(filePatience)
	delete(s.coming, f.ID)
	return nil
}

func (s *sharer) fromAnother(f largeFile, machine int) source {
	return func(ctx context.Context, at int64) (io.ReadCloser, error) {
		resp, err := s.port.ask(ctx, http.MethodGet, machine, "/kept", url.Values{"id": {f.ID}}, nil, 0, int64(len(f.Prefix))+at)
		if err != nil {
			return nil, err
		}
		return resp.Body, nil
	}
}

// look asks the others again and again what they have.
func (s *sharer) look(ctx context.Context) {
	type word struct {
		gets []string
		at   time.Time
	}
	last := map[int]word{}
	for {
		gets := map[string]bool{}
		for _, machine := range s.others {
			once, cancel := context.WithTimeout(ctx, 15*time.Second)
			var said heldFiles
			resp, err := s.port.ask(once, http.MethodGet, machine, "/kept", nil, nil, 0, 0)
			if err == nil {
				err = json.NewDecoder(io.LimitReader(resp.Body, 16<<20)).Decode(&said)
				resp.Body.Close()
			}
			cancel()
			if ctx.Err() != nil {
				return
			}
			held := map[string]bool{}
			for _, id := range said.Here {
				held[id] = true
			}
			// One that misses a look still gets what it said: else another would get the same from storage.
			if err == nil {
				last[machine] = word{said.Coming, time.Now()}
			}
			if time.Since(last[machine].at) <= filePatience {
				for _, id := range last[machine].gets {
					gets[id] = true
				}
			}
			s.mu.Lock()
			s.held[machine] = held // nothing, when it didn't answer
			if err == nil {
				s.heard[machine] = true
			}
			s.mu.Unlock()
		}
		s.mu.Lock()
		s.gets = gets
		s.mu.Unlock()
		if !waitFor(ctx, fileLook) {
			return
		}
	}
}

// --- what a job gets ---

// jobFiles are the large files of a job, and what is left to do for them.
type jobFiles struct {
	*loader
	what  string // for the log
	list  []largeFile
	after func() error // once all are there; optional
	began time.Time
	said  string // how it went; blank: not all are there yet
}

func (j *jobFiles) all() (total int64) {
	for _, f := range j.list {
		total += f.size()
	}
	return total
}

// arriving is what is on its way now, for the heartbeats: the job's page shows how far it is.
var arriving atomic.Pointer[jobFiles]

func addArriving(beat map[string]any) {
	if j := arriving.Load(); j != nil {
		beat["files_bytes"] = min(j.stats.stored.Load()+j.stats.machines.Load()+j.stats.kept.Load(), j.all())
		beat["files_total"] = j.all()
	}
}

func megabytes(n int64) string {
	if n < 10e9 {
		return fmt.Sprintf("%d MB", max(n/1e6, 1))
	}
	return fmt.Sprintf("%.1f GB", float64(n)/1e9)
}

func (j *jobFiles) finish() error {
	if j.said != "" { // of an earlier start of the command
		return nil
	}
	if j.after != nil {
		if err := j.after(); err != nil {
			return err
		}
	}
	var from []string
	for _, part := range []struct {
		n    int64
		text string
	}{{j.stats.stored.Load(), "from Krater's storage"}, {j.stats.machines.Load(), "from other machines"},
		{j.stats.kept.Load(), "were on this machine already"}} {
		if part.n > 0 && part.n >= j.all()/100 {
			from = append(from, megabytes(part.n)+" "+part.text)
		}
	}
	j.said = fmt.Sprintf("%s: %s ready after %s (%s)", j.what, megabytes(j.all()), time.Since(j.began).Round(time.Second), strings.Join(from, ", "))
	return nil
}

func (j *jobFiles) alone(ctx context.Context) error {
	arriving.Store(j)
	defer arriving.Store(nil)
	if err := j.allFromStorage(ctx, j.list); err != nil {
		return err
	}
	return j.finish()
}

func (j *jobFiles) together(ctx context.Context, port *runnersPort, number, machines int) error {
	if j.said != "" && len(j.missing(j.list)) == 0 {
		return nil
	}
	arriving.Store(j)
	defer arriving.Store(nil)
	j.began = time.Now()
	logf("getting %s: %s, shared out with the other machines", j.what, megabytes(j.all()))
	j.use(j.list)
	if err := j.fromTheSite(ctx, j.list); err != nil {
		return err
	}
	if err := j.withOthers(ctx, port, number, machines, j.list); err != nil {
		return err
	}
	err := j.finish()
	logf("%s", j.said)
	return err
}

// largeInputs are inputs that Restore left out (Syncer.Large).
func largeInputs(s *Syncer, keep fileKeeper, machines int) *jobFiles {
	urls := &storedURLs{ask: func(ctx context.Context) (map[string]string, error) {
		files, err := s.API.List(ctx, s.Area)
		known := map[string]string{}
		for _, f := range files {
			known[f.Name+"\n"+f.Version] = f.URL
		}
		return known, err
	}}
	job := &jobFiles{loader: newLoader(s.Storage, s.Files, keep, urls, s.Area), what: "the job's large inputs", began: time.Now()}
	for _, f := range s.large {
		local, err := s.localPath(f.Name)
		if err != nil {
			logf("skipping stored file %q: %v", f.Name, err)
			continue
		}
		job.list = append(job.list, largeFile{ID: f.Version, Path: local, Stored: f.Name + "\n" + f.Version, End: f.Size, Own: true,
			Needs: upTo(machines)})
	}
	return job
}

func upTo(machines int) []int {
	every := make([]int, machines)
	for i := range every {
		every[i] = i + 1
	}
	return every
}

// jobModel reads which files of the model this machine gets, into `dir`. A public model's are kept in the machine's
// `store`, if it has one, and a project's own in `keep`.
func jobModel(ctx context.Context, api *API, info *StartInfo, dir string, files tree, storage *http.Client, keep, store fileKeeper) (*jobFiles, error) {
	var answer struct {
		Manifest string            `json:"manifest"`
		Files    map[string]string `json:"files"`
		Shares   bool              `json:"shares"` // the site's machines pass its files on
		Public   bool              `json:"public"` // anyone can have it
	}
	ask := func(ctx context.Context) (map[string]string, error) {
		err := api.post(ctx, "/model", nil, &answer)
		return answer.Files, err
	}
	urls := &storedURLs{ask: ask}
	l := newLoader(storage, files, keep, urls, "inputs")
	var said modelManifest
	var refused error
	err := retry(ctx, fileWindow, func() error {
		known, err := ask(ctx)
		if errors.Is(err, errRejected) {
			refused = err
			return nil
		}
		if err != nil {
			return err
		}
		urls.mu.Lock()
		urls.known, urls.at = known, time.Now()
		urls.mu.Unlock()
		data, err := (&Syncer{Storage: storage, Area: "inputs"}).fetch(ctx, answer.Manifest)
		if err != nil {
			return err
		}
		return json.Unmarshal(data, &said)
	})
	if err = errors.Join(refused, err); err != nil {
		return nil, err
	}
	if answer.Public && store != nil {
		l.keep = store
	}
	number, machines := 1, 1
	if info.Cluster != nil {
		number, machines = info.Cluster.Number, info.Cluster.Machines
	}
	if answer.Shares {
		l.site = &site{cluster: machines > 1, ask: func(ctx context.Context, q siteAsk) (from siteAnswer, err error) {
			err = api.post(ctx, "/model/source", q, &from)
			return from, err
		}}
	}
	l.parts = newStoredParts(func(ctx context.Context, q partsAsk) (parts partsAnswer, err error) {
		err = api.post(ctx, "/model/parts", q, &parts)
		return parts, err
	})
	wholes := map[string]modelPiece{} // the files that are stored in parts
	for _, p := range said.Files {
		if p.PartBytes > 0 {
			wholes[p.Name] = p
		}
	}
	everyone := upTo(machines)
	job := &jobFiles{loader: l, what: "the model " + info.Model.Name, began: time.Now()}
	add := func(p modelPiece, needs []int) error {
		f, err := p.in(dir)
		if err != nil {
			return err
		}
		if whole, ok := wholes[f.Stored]; ok {
			f.PartBytes, f.BlockBytes, f.Whole = whole.PartBytes, whole.BlockBytes, whole.ID
		}
		f.Needs = needs
		job.list = append(job.list, f)
		return nil
	}
	if len(info.Model.Partition) == 0 {
		for _, p := range said.Files {
			if err := add(p, everyone); err != nil {
				return nil, err
			}
		}
		return job, nil
	}
	first, last := layersOf(info.Model.Partition, number)
	var mine []modelPiece
	for _, p := range said.Pieces {
		needs := everyone
		switch {
		case p.Layer != nil:
			needs = []int{number}
			if *p.Layer < first || *p.Layer > last {
				continue
			}
		case p.Header != nil: // the first machine reads what goes in, the last one makes what comes out
			needs = []int{1, machines}
			if number != 1 && number != machines {
				continue
			}
		case strings.HasSuffix(p.Name, ".safetensors.index.json"):
			continue // it is of the files as they were
		}
		if p.Header != nil {
			mine = append(mine, p)
		}
		if err := add(p, needs); err != nil {
			return nil, err
		}
	}
	job.what = fmt.Sprintf("the layers %d to %d of the model %s", first, last, info.Model.Name)
	job.after = func() error { return writeIndexes(l.files, dir, mine) }
	return job, nil
}

func littleEndian(n uint64) []byte {
	b := make([]byte, 8)
	for i := range b {
		b[i] = byte(n >> (8 * i))
	}
	return b
}

// layersOf are the first and the last layer of a machine.
func layersOf(partition []int, number int) (first, last int) {
	for _, n := range partition[:min(number-1, len(partition))] {
		first += n
	}
	if number <= len(partition) {
		return first, first + partition[number-1] - 1
	}
	return first, first - 1
}

// modelEnv tells the command about its model.
func modelEnv(info *StartInfo, dir string) []string {
	env := []string{"KRATER_MODEL_DIR=" + dir, "KRATER_MODEL=" + info.Model.Name}
	if len(info.Model.Partition) > 0 && info.Cluster != nil {
		first, last := layersOf(info.Model.Partition, info.Cluster.Number)
		var counts []string
		for _, n := range info.Model.Partition {
			counts = append(counts, strconv.Itoa(n))
		}
		env = append(env, fmt.Sprintf("KRATER_MODEL_LAYERS=%d-%d", first, last), "KRATER_MODEL_PARTITION="+strings.Join(counts, ","))
	}
	return env
}

// writeIndexes writes which tensor is in which of the pieces, as programs that load a model in several files expect it.
func writeIndexes(files tree, dir string, pieces []modelPiece) error {
	type index struct {
		Metadata map[string]int64  `json:"metadata"`
		Weights  map[string]string `json:"weight_map"`
	}
	indexes := map[string]*index{}
	for _, p := range pieces {
		var tensors map[string]json.RawMessage
		if err := json.Unmarshal([]byte(*p.Header), &tensors); err != nil {
			return fmt.Errorf("%w: a file of the model has no proper header", errRejected)
		}
		stored := p.File
		if stored == "" {
			stored = p.Name
		}
		stem := strings.TrimSuffix(stored, ".safetensors")
		if at := strings.LastIndex(stem, "-of-"); at > 0 { // model-00001-of-00004
			if dash := strings.LastIndexByte(stem[:at], '-'); dash > 0 {
				stem = stem[:dash]
			}
		}
		of := indexes[stem]
		if of == nil {
			of = &index{Metadata: map[string]int64{}, Weights: map[string]string{}}
			indexes[stem] = of
		}
		of.Metadata["total_size"] += p.End - p.Start
		for name := range tensors {
			if name != "__metadata__" {
				of.Weights[name] = path.Base(p.Name)
			}
		}
	}
	for stem, of := range indexes {
		data, err := json.Marshal(of)
		if err != nil {
			return err
		}
		at := filepath.Join(dir, filepath.FromSlash(stem)+".safetensors.index.json")
		if err := files.MkdirAll(filepath.Dir(at)); err != nil {
			return err
		}
		out, err := files.Create(at)
		if err != nil {
			return err
		}
		_, err = out.Write(data)
		if err = errors.Join(err, out.Close()); err != nil {
			return err
		}
	}
	return nil
}
