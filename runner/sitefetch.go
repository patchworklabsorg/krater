package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"path/filepath"
	"slices"
	"sync"
	"sync/atomic"
	"time"
)

// How a machine gets a public model's file from another machine of the site (share.go). Krater says from which: from one
// that has it, or from one that began earlier and is still getting it. So the machines form a line, each passes on what
// it has so far, and only the first asks Krater's storage. When a machine ahead fails, the next in line asks Krater again
// and goes on from the byte where it was.

// siteAsk is the question to Krater, and siteAnswer its answer. No From: get it from storage.
type siteAsk struct {
	File   string   `json:"file"`
	Keeps  bool     `json:"keeps"`  // this machine can pass it on
	Failed []string `json:"failed"` // the machines that it can't have it from
}

type siteAnswer struct {
	From *peerFile `json:"from"`
}

// site gets files from the site's machines. It is one for all files of a job.
type site struct {
	ask func(ctx context.Context, q siteAsk) (siteAnswer, error)
	// With a cluster there is another way when the machines can't reach each other here: errNoSite, and not storage.
	cluster bool

	mu   sync.Mutex
	lost map[string]bool // machines without a connection
	off  bool
}

const siteTries = 2 // so many machines without a connection, and it is the network

var errNoSite = errors.New("the site's machines can't reach each other")

func (s *site) unreachable(machine string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.lost == nil {
		s.lost = map[string]bool{}
	}
	s.lost[machine] = true
	if len(s.lost) >= siteTries && !s.off {
		s.off = true
		logf("the site's machines can't reach each other for models: getting them another way")
	}
}

func (s *site) isOff() bool { s.mu.Lock(); defer s.mu.Unlock(); return s.off }

// shareable: every block of it can be checked as it comes.
func (l *loader) shareable(f largeFile) bool {
	size := f.End - f.Start
	return l.site != nil && !f.Own && f.Start == 0 && len(f.Prefix) == 0 && f.BlockBytes > 0 && f.BlockBytes <= 64<<20 && size > 0 &&
		f.size() >= keepFrom && (f.PartBytes > 0 || int64(len(f.Blocks)) == (size+f.BlockBytes-1)/f.BlockBytes)
}

// fromBest is fromStorage for a file that the site's machines may have.
func (l *loader) fromBest(f largeFile) source {
	storage := l.fromStorage(f)
	if !l.shareable(f) {
		return storage
	}
	var failed []string // one goroutine gets a file
	// While Krater doesn't have the next bytes no machine has them: then it's none of their fault, and there is nobody to ask.
	notYet := func(ctx context.Context, at int64) bool {
		if f.PartBytes == 0 {
			return false
		}
		_, err := l.parts.of(ctx, f.Whole, at/f.PartBytes)
		return errors.Is(err, errNotYet)
	}
	return func(ctx context.Context, at int64) (io.ReadCloser, error) {
		if notYet(ctx, at) {
			return nil, errNotYet
		}
		for len(failed) < 8 && !l.site.isOff() {
			answer, err := l.site.ask(ctx, siteAsk{File: f.ID, Keeps: l.keep != nil, Failed: failed})
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if err != nil || answer.From == nil {
				break
			}
			from := answer.From
			start := at - at%f.BlockBytes
			body, err := openPeer(ctx, from, f.ID, start, f.size())
			if err == nil {
				return &blockReader{body: body, f: f, at: start, skip: at - start, count: &l.stats.machines, sum: func(block int64) (string, error) {
					return l.blockSum(ctx, f, block)
				}, fails: func(at int64, why error) {
					if notYet(ctx, at) {
						return
					}
					logf("%s from another machine stopped: %v", quoted(filepath.Base(f.Path)), oneLine(why))
					failed = append(failed, from.Machine)
				}}, nil
			}
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			failed = append(failed, from.Machine)
			if errors.Is(err, errUnreachable) {
				l.site.unreachable(from.Machine)
			}
		}
		if l.site.cluster && l.site.isOff() {
			return nil, errNoSite
		}
		l.promise(f.ID) // a cluster's machines needn't get it from storage too
		return storage(ctx, at)
	}
}

// blockReader gives only bytes whose block has the sum that Krater named.
type blockReader struct {
	body  io.ReadCloser
	f     largeFile
	at    int64 // where the next block begins
	skip  int64 // of the first block: it was here already
	block []byte
	left  []byte
	count *atomic.Int64
	sum   func(block int64) (string, error)
	fails func(at int64, why error)
	moved *progress // of the transfer
	err   error
}

// waits keeps the transfer from counting as stalled while the other machine may be waiting itself.
func (r *blockReader) waits() (stop func()) {
	done, moved, body := make(chan struct{}), r.moved, r.body
	patience, again := sharePatience, min(stallTimeout/4, sharePatience/4) // read here: a goroutine may outlive this by a tick
	go func() {
		for end := time.Now().Add(patience); time.Now().Before(end); {
			moved.touch()
			select {
			case <-done:
				return
			case <-time.After(again):
			}
		}
	}()
	late := time.AfterFunc(patience, func() { body.Close() })
	return func() { late.Stop(); close(done) }
}

func (r *blockReader) Close() error { return r.body.Close() }

func (r *blockReader) Read(b []byte) (int, error) {
	if len(r.left) == 0 {
		if r.err == nil {
			r.next()
		}
		if r.err != nil {
			return 0, r.err
		}
	}
	n := copy(b, r.left)
	r.left = r.left[n:]
	return n, nil
}

func (r *blockReader) next() {
	n := min(r.f.BlockBytes, r.f.size()-r.at)
	if n <= 0 {
		r.err = io.EOF
		return
	}
	if r.block == nil {
		r.block = make([]byte, n)
	}
	stop := r.waits()
	_, err := io.ReadFull(r.body, r.block[:n])
	stop()
	if err != nil {
		err = errors.New("it broke off")
	} else if want, wrong := r.sum(r.at / r.f.BlockBytes); wrong != nil {
		err = wrong
	} else if sum := sha256.Sum256(r.block[:n]); hex.EncodeToString(sum[:]) != want {
		err = errors.New("it came damaged")
	}
	if err != nil {
		r.err = err
		r.fails(r.at, err)
		return
	}
	r.at, r.left, r.skip = r.at+n, r.block[r.skip:n], 0
}

// fromTheSite gets what it can of a cluster's files this way, and leaves the rest to its machines' own links.
func (l *loader) fromTheSite(ctx context.Context, files []largeFile) error {
	mine := slices.DeleteFunc(l.missing(files), func(f largeFile) bool { return !l.shareable(f) })
	if len(mine) == 0 {
		return nil
	}
	return l.allOf(ctx, mine, func(err error) bool { return errors.Is(err, errNoSite) })
}
