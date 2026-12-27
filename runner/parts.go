package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"sync"
	"time"
)

// Large files of a public model are stored in parts, each an object of its own (krater/compute/model_parts.py). So a
// machine can get those that are there while the rest still comes from Hugging Face.

// errNotYet: Krater doesn't have this part of the file yet, and it is coming.
var errNotYet = errors.New("Krater is still getting this from Hugging Face")

var (
	arriveLook = 5 * time.Second
	// So long without a new part, and the transfer fails.
	arrivePatience = time.Hour
)

type partsAsk struct {
	File  string `json:"file"`
	First int64  `json:"first"`
}

type partsAnswer struct {
	Parts  []storedPart `json:"parts"`
	Coming bool         `json:"coming"`
}

type storedPart struct {
	URL    string   `json:"url"`
	Blocks []string `json:"blocks"`
	at     time.Time
}

// storedParts knows where the parts of a model's files are.
type storedParts struct {
	ask   func(ctx context.Context, q partsAsk) (partsAnswer, error)
	mu    sync.Mutex
	known map[string]map[int64]storedPart
	turn  chan struct{} // of the file that is waited for: they come one after the other
}

func newStoredParts(ask func(ctx context.Context, q partsAsk) (partsAnswer, error)) *storedParts {
	return &storedParts{ask: ask, known: map[string]map[int64]storedPart{}, turn: make(chan struct{}, 1)}
}

func (p *storedParts) of(ctx context.Context, file string, number int64) (storedPart, error) {
	p.mu.Lock()
	part, ok := p.known[file][number]
	p.mu.Unlock()
	if ok && time.Since(part.at) < urlsLast {
		return part, nil
	}
	answer, err := p.ask(ctx, partsAsk{file, number})
	switch {
	case err != nil:
		return storedPart{}, err
	case len(answer.Parts) == 0 && answer.Coming:
		return storedPart{}, errNotYet
	case len(answer.Parts) == 0:
		return storedPart{}, fmt.Errorf("%w: a file of the model isn't stored any more", errRejected)
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.known[file] == nil {
		p.known[file] = map[int64]storedPart{}
	}
	for i, each := range answer.Parts {
		each.at = time.Now()
		p.known[file][number+int64(i)] = each
	}
	return p.known[file][number], nil
}

func (p *storedParts) forget(file string, number int64) {
	p.mu.Lock()
	defer p.mu.Unlock()
	delete(p.known[file], number)
}

// begun waits until the file's first bytes are there, so that nothing is held for it before. Any other trouble is for the
// transfer itself.
func (l *loader) begun(ctx context.Context, f largeFile) {
	if l.keep != nil {
		if kept, err := l.keep.Open(f.ID); err == nil {
			kept.Close()
			return
		}
	}
	select {
	case l.parts.turn <- struct{}{}:
		defer func() { <-l.parts.turn }()
	case <-ctx.Done():
		return
	}
	for end := time.Now().Add(arrivePatience); time.Now().Before(end); {
		if _, err := l.parts.of(ctx, f.Whole, f.Start/f.PartBytes); !errors.Is(err, errNotYet) || !waitFor(ctx, arriveLook) {
			return
		}
	}
}

// blockSum is the sum of a file's block, by its number.
func (l *loader) blockSum(ctx context.Context, f largeFile, number int64) (string, error) {
	if f.PartBytes == 0 {
		return f.Blocks[number], nil
	}
	each := f.PartBytes / f.BlockBytes
	part, err := l.parts.of(ctx, f.Whole, number/each)
	if err != nil {
		return "", err
	}
	if number%each >= int64(len(part.Blocks)) {
		return "", errors.New("Krater gave no sum for it")
	}
	return part.Blocks[number%each], nil
}

// partsReader reads a file's stored bytes from `at` to `end`, part after part.
type partsReader struct {
	ctx     context.Context
	l       *loader
	f       largeFile
	at, end int64
	body    io.ReadCloser // of the part that `at` is in
	left    int64         // of it
}

func (l *loader) fromParts(f largeFile) source {
	return func(ctx context.Context, at int64) (io.ReadCloser, error) {
		r := &partsReader{ctx: ctx, l: l, f: f, at: f.Start + at, end: f.End}
		return r, r.open()
	}
}

func (r *partsReader) open() error {
	number := r.at / r.f.PartBytes
	part, err := r.l.parts.of(r.ctx, r.f.Whole, number)
	if err != nil {
		return err
	}
	first := number * r.f.PartBytes
	r.left = min(first+r.f.PartBytes, r.end) - r.at
	req, err := http.NewRequestWithContext(r.ctx, http.MethodGet, part.URL, nil)
	if err != nil {
		return errors.New("Krater gave an address that can't be right")
	}
	req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", r.at-first, r.at-first+r.left-1))
	resp, err := r.l.storage.Do(req)
	if err != nil {
		return err
	}
	if resp.StatusCode != http.StatusPartialContent {
		resp.Body.Close()
		r.l.parts.forget(r.f.Whole, number) // its address may be too old, or the file came anew
		return fmt.Errorf("storage answered %d", resp.StatusCode)
	}
	r.body = resp.Body
	return nil
}

func (r *partsReader) Read(b []byte) (int, error) {
	if r.at >= r.end {
		return 0, io.EOF
	}
	if r.left == 0 {
		_ = r.Close()
		if err := r.open(); err != nil {
			return 0, err
		}
	}
	n, err := r.body.Read(b[:min(int64(len(b)), r.left)])
	r.at, r.left = r.at+int64(n), r.left-int64(n)
	if errors.Is(err, io.EOF) {
		if err = nil; r.left > 0 {
			err = io.ErrUnexpectedEOF
		}
	}
	return n, err
}

func (r *partsReader) Close() error {
	if r.body == nil {
		return nil
	}
	_, _ = io.CopyN(io.Discard, r.body, 1) // its end, so that the connection serves the next part
	err := r.body.Close()
	r.body = nil
	return err
}
