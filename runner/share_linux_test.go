package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math/rand"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func quickShare(t *testing.T) {
	t.Helper()
	quickFiles(t)
	appear, idle, look, patience := shareAppear, shareIdle, shareLook, sharePatience
	shareAppear, shareIdle, shareLook, sharePatience, shareLoopback = 2*time.Second, 3*time.Second, time.Millisecond, 500*time.Millisecond, true
	t.Cleanup(func() {
		shareAppear, shareIdle, shareLook, sharePatience, shareLoopback = appear, idle, look, patience, false
	})
}

// aSite is a store and machines that share files, each with an address of its own on this computer.
type aSite struct {
	t       *testing.T
	store   *httptest.Server
	content []byte
	file    largeFile
	stored  atomic.Int64 // bytes that left the store
	machine []*siteMachine
	parts   func(context.Context, partsAsk) (partsAnswer, error)
}

type siteMachine struct {
	name  string
	root  string // with a folder for each project
	share *fileShare
	open  atomic.Bool
	port  int
}

// slowly writes at `rate` bytes a second; 0: at once. It counts each part in sent before writing it: a reader may
// have the last bytes and be done before Write returns, and a test that looks then must find them counted.
func slowly(w io.Writer, data []byte, rate int, sent *atomic.Int64) {
	for len(data) > 0 {
		part := data[:min(len(data), max(rate/100, 1))]
		if rate == 0 {
			part = data
		}
		sent.Add(int64(len(part)))
		m, err := w.Write(part)
		if err != nil {
			sent.Add(int64(m - len(part)))
			return
		}
		if f, ok := w.(http.Flusher); ok {
			f.Flush()
		}
		if data = data[m:]; rate > 0 {
			time.Sleep(10 * time.Millisecond)
		}
	}
}

func newSite(t *testing.T, machines, size, block, rate int) *aSite {
	quickShare(t)
	s := &aSite{t: t, content: make([]byte, size)}
	rand.New(rand.NewSource(1)).Read(s.content)
	s.store = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var from, to int
		_, _ = fmt.Sscanf(r.Header.Get("Range"), "bytes=%d-%d", &from, &to)
		w.WriteHeader(http.StatusPartialContent)
		slowly(w, s.content[from:to+1], rate, &s.stored)
	}))
	t.Cleanup(s.store.Close)
	s.file = largeFile{ID: hexSum(s.content), Stored: "m", End: int64(size), SHA256: hexSum(s.content), BlockBytes: int64(block)}
	for at := 0; at < size; at += block {
		s.file.Blocks = append(s.file.Blocks, hexSum(s.content[at:min(at+block, size)]))
	}
	for n := range machines {
		m := &siteMachine{name: "m-" + strconv.Itoa(n), root: t.TempDir()}
		m.open.Store(true)
		m.share = newFileShare(func() []string { return projectFolders(m.root) }, m.open.Load)
		free, err := net.Listen("tcp4", "127.0.0.1:0")
		must(t, err)
		m.port = free.Addr().(*net.TCPAddr).Port
		free.Close()
		m.share.follow(m.name, &shareOrder{m.port}, m.addresses())
		t.Cleanup(func() { m.share.follow(m.name, nil, nil) })
		s.machine = append(s.machine, m)
	}
	return s
}

func (m *siteMachine) addresses() []localAddress {
	return []localAddress{{Address: "127.0.0.1", Prefix: 8}}
}

func (m *siteMachine) peer(id string) *peerFile {
	r := m.share.report(m.addresses())
	return &peerFile{Machine: m.name, Address: "127.0.0.1", Port: r.Port, Cert: r.Cert, Ticket: ticket(r.Key, id)}
}

func (m *siteMachine) keep(t *testing.T, project string) *fileKeep {
	folder, err := projectFolder(m.root, project)
	must(t, err)
	return newKeep(t, folder, 1<<40)
}

// loader is for one job on the machine; from says where Krater sends it.
func (s *aSite) loader(m *siteMachine, project string, from func(siteAsk) *peerFile) *loader {
	urls := &storedURLs{ask: func(context.Context) (map[string]string, error) { return map[string]string{"m": s.store.URL}, nil }}
	l := newLoader(http.DefaultClient, nil, m.keep(s.t, project), urls, "models")
	l.site = &site{ask: func(_ context.Context, q siteAsk) (siteAnswer, error) { return siteAnswer{from(q)}, nil }}
	if s.parts != nil {
		l.parts = newStoredParts(s.parts)
	}
	return l
}

func (s *aSite) get(l *loader) error {
	f := s.file
	f.Path = filepath.Join(s.t.TempDir(), "model.bin")
	if err := l.allFromStorage(context.Background(), []largeFile{f}); err != nil {
		return err
	}
	if got, err := os.ReadFile(f.Path); err != nil || !bytes.Equal(got, s.content) {
		return fmt.Errorf("the job sees another file: %d bytes, %v", len(got), err)
	}
	return nil
}

func nobody(siteAsk) *peerFile { return nil }

func projectID(n int) string { return fmt.Sprintf("00000000-0000-4000-8000-%012d", n) }

func TestTheMachinesOfASitePassAModelOnWhileItComes(t *testing.T) {
	const machines, size, rate = 6, 4 << 20, 4 << 20
	s := newSite(t, machines, size, 64<<10, rate)
	var wg sync.WaitGroup
	errs := make([]error, machines)
	began := time.Now()
	for n, m := range s.machine { // each for another project, one after the other in the line
		from := nobody
		if n > 0 {
			ahead := s.machine[n-1]
			from = func(siteAsk) *peerFile { return ahead.peer(s.file.ID) }
		}
		l := s.loader(m, projectID(n), from)
		wg.Go(func() { errs[n] = s.get(l) })
	}
	wg.Wait()
	took := time.Since(began)
	must(t, errors.Join(errs...))
	if got := s.stored.Load(); got != size {
		t.Errorf("%d bytes left the store, want %d: once", got, size)
	}
	// One copy takes about a second. One after the other they would take 6.
	if took > 3*time.Second {
		t.Errorf("it took %s: they waited for whole files", took)
	}
	t.Logf("%d machines had it after %s", machines, took.Round(time.Millisecond))
}

func TestAFileFromAnIdleMachineAndAnotherProject(t *testing.T) {
	s := newSite(t, 2, 1<<20, 64<<10, 0)
	must(t, s.get(s.loader(s.machine[0], projectID(1), nobody))) // that job is over
	s.stored.Store(0)
	l := s.loader(s.machine[1], projectID(2), func(siteAsk) *peerFile { return s.machine[0].peer(s.file.ID) })
	must(t, s.get(l))
	if s.stored.Load() != 0 || l.stats.machines.Load() != 1<<20 || l.stats.stored.Load() != 0 {
		t.Errorf("%d bytes from the store, %d from machines", s.stored.Load(), l.stats.machines.Load())
	}
	r := s.machine[1].share.report(s.machine[1].addresses())
	if !slices.Equal(r.Files, []string{s.file.ID}) || len(r.Coming) != 0 {
		t.Errorf("Krater hears of %v and %v", r.Files, r.Coming)
	}
}

func TestWhatAMachinePassesOnDamagedIsNotTaken(t *testing.T) {
	s := newSite(t, 2, 1<<20, 64<<10, 0)
	bad := bytes.Clone(s.content)
	bad[700_000]++ // a job of the other project changed it
	folder := filepath.Join(s.machine[0].root, projectID(1), keptFiles)
	must(t, errors.Join(os.MkdirAll(folder, 0o755), os.WriteFile(filepath.Join(folder, s.file.ID), bad, 0o644)))
	var asks []siteAsk
	l := s.loader(s.machine[1], projectID(2), func(q siteAsk) *peerFile {
		if asks = append(asks, q); len(q.Failed) > 0 {
			return nil
		}
		return s.machine[0].peer(s.file.ID)
	})
	must(t, s.get(l))
	good := int64(700_000 / (64 << 10) * (64 << 10)) // the blocks before the bad one
	if l.stats.machines.Load() != good || s.stored.Load() != int64(len(bad))-good {
		t.Errorf("%d bytes from the machine, %d from the store", l.stats.machines.Load(), s.stored.Load())
	}
	if len(asks) != 2 || !slices.Equal(asks[1].Failed, []string{"m-0"}) {
		t.Errorf("Krater was asked %+v", asks)
	}
}

func TestAMachineThatGoesAwayIsReplacedWhereItWas(t *testing.T) {
	s := newSite(t, 3, 2<<20, 64<<10, 2<<20)
	first, second, third := s.machine[0], s.machine[1], s.machine[2]
	var wg sync.WaitGroup
	errs := make([]error, 2)
	head := s.loader(first, projectID(1), nobody)
	wg.Go(func() { errs[0] = s.get(head) })
	last := s.loader(third, projectID(3), func(q siteAsk) *peerFile {
		if len(q.Failed) > 0 {
			return first.peer(s.file.ID)
		}
		return second.peer(s.file.ID)
	})
	middle := s.loader(second, projectID(2), func(siteAsk) *peerFile { return first.peer(s.file.ID) })
	ctx, stop := context.WithCancel(context.Background())
	f := s.file
	f.Path = filepath.Join(t.TempDir(), "x")
	wg.Go(func() { _ = middle.allFromStorage(ctx, []largeFile{f}) })
	wg.Go(func() { errs[1] = s.get(last) })
	until(t, "the last one has some of it", func() bool { return last.stats.machines.Load() > 300_000 })
	stop()
	second.open.Store(false) // the partner uses it
	wg.Wait()
	must(t, errors.Join(errs...))
	if s.stored.Load() != 2<<20 || last.stats.machines.Load() != 2<<20 {
		t.Errorf("%d bytes from the store, the last got %d from machines", s.stored.Load(), last.stats.machines.Load())
	}
}

func TestMachinesThatCantReachEachOtherTakeTheOldWay(t *testing.T) {
	s := newSite(t, 1, 1<<20, 64<<10, 0)
	free, err := net.Listen("tcp4", "127.0.0.1:0")
	must(t, err)
	closed := free.Addr().(*net.TCPAddr).Port
	free.Close()
	asks := 0
	none := func(siteAsk) *peerFile {
		asks++
		return &peerFile{Machine: "m-" + strconv.Itoa(asks), Address: "127.0.0.1", Port: closed, Cert: s.file.ID, Ticket: "x"}
	}
	l := s.loader(s.machine[0], projectID(1), none)
	l.site.cluster = true
	must(t, l.fromTheSite(context.Background(), []largeFile{s.file}))
	if asks != siteTries || s.stored.Load() != 0 || l.has(s.file.ID) {
		t.Errorf("asked %d times, %d bytes from the store", asks, s.stored.Load())
	}
	l = s.loader(s.machine[0], projectID(2), none) // without a cluster there is storage
	must(t, s.get(l))
	if s.stored.Load() != 1<<20 {
		t.Errorf("%d bytes from the store", s.stored.Load())
	}
}

func TestAMachineGivesNothingWithoutAProperTicket(t *testing.T) {
	s := newSite(t, 1, 1<<20, 64<<10, 0)
	m := s.machine[0]
	must(t, s.get(s.loader(m, projectID(1), nobody)))
	files := filepath.Join(m.root, projectID(1), keptFiles)
	secret := strings.Repeat("ab", 32)
	must(t, os.WriteFile(filepath.Join(m.root, "outside"), []byte("host"), 0o600))
	must(t, os.Symlink("../../../outside", filepath.Join(files, secret)))
	good := m.peer(s.file.ID)
	try := func(change func(p *peerFile), id string, at, size int64) string {
		p := *good
		change(&p)
		body, err := openPeer(context.Background(), &p, id, at, size)
		if err != nil {
			return err.Error()
		}
		defer body.Close()
		data, _ := io.ReadAll(body)
		return fmt.Sprint(len(data))
	}
	shareAppear = 10 * time.Millisecond
	size := s.file.size()
	for name, c := range map[string]struct{ got, want string }{
		"good":               {try(func(*peerFile) {}, s.file.ID, 0, size), "1048576"},
		"another's ticket":   {try(func(p *peerFile) { p.Ticket = m.peer(secret).Ticket }, s.file.ID, 0, size), "it answered 403"},
		"none":               {try(func(p *peerFile) { p.Ticket = "" }, s.file.ID, 0, size), "it answered 403"},
		"no id":              {try(func(p *peerFile) { p.Ticket = m.peer("../x").Ticket }, "../x", 0, size), "it answered 403"},
		"a link out":         {try(func(p *peerFile) { p.Ticket = m.peer(secret).Ticket }, secret, 0, 4), "it answered 404"},
		"an odd range":       {try(func(*peerFile) {}, s.file.ID, size, size), "it answered 400"},
		"another's key":      {try(func(p *peerFile) { p.Cert = secret }, s.file.ID, 0, size), "it broke off"},
		"a public address":   {try(func(p *peerFile) { p.Address = "8.8.8.8" }, s.file.ID, 0, size), errUnreachable.Error()},
		"a file it hasn't":   {try(func(p *peerFile) { p.Ticket = m.peer(hexSum(nil)).Ticket }, hexSum(nil), 0, size), "it answered 404"},
		"another size of it": {try(func(*peerFile) {}, s.file.ID, 0, size+1), "it answered 404"},
	} {
		if c.got != c.want {
			t.Errorf("%s: %s, want %s", name, c.got, c.want)
		}
	}
	m.share.since = time.Now().Add(-time.Hour)
	fresh := m.peer(s.file.ID) // a new key: the old ticket works for one more
	if fresh.Ticket == good.Ticket || try(func(*peerFile) {}, s.file.ID, 0, size) != "1048576" {
		t.Error("a ticket ended with its key at once")
	}
	m.share.since = time.Now().Add(-time.Hour)
	_ = m.peer(s.file.ID)
	if got := try(func(*peerFile) {}, s.file.ID, 0, size); got != "it answered 403" {
		t.Errorf("an old ticket: %s", got)
	}
	m.open.Store(false)
	if got := try(func(p *peerFile) { *p = *m.peer(s.file.ID) }, s.file.ID, 0, size); got != "it answered 503" {
		t.Errorf("while the partner uses the machine: %s", got)
	}
	m.share.follow(m.name, nil, m.addresses())
	if m.share.report(m.addresses()) != nil {
		t.Error("it still says that it shares")
	}
	if got := try(func(*peerFile) {}, s.file.ID, 0, size); got != errUnreachable.Error() {
		t.Errorf("turned off: %s", got)
	}
}

func TestAnAgentSharesOnlyWhenKraterSaysSo(t *testing.T) {
	quickShare(t)
	k, h := newPollKrater(t), &fakeHost{addresses: []localAddress{{Address: "127.0.0.1", Prefix: 8}, {Address: "8.8.8.8", Prefix: 24}}}
	a := newAgent(t, k, h)
	a.Config.SharedGB = 3
	a.pollAll()
	if p := k.last(); !p.SharesModels || p.Share != nil {
		t.Errorf("before Krater's word it said %v, %+v", p.SharesModels, p.Share)
	}
	free, err := net.Listen("tcp4", "127.0.0.1:0")
	must(t, err)
	port := free.Addr().(*net.TCPAddr).Port
	free.Close()
	k.set(func() { k.answer.Share = &shareOrder{port} })
	a.pollAll()
	a.pollAll()
	if r := k.last().Share; r == nil || r.Port != port || len(r.Key) != 64 || len(r.Addresses) != 1 || r.Addresses[0].Address != "127.0.0.1" {
		t.Errorf("it says %+v", r)
	}
	k.set(func() { k.answer.Share = nil })
	a.pollAll()
	a.pollAll()
	if r := k.last().Share; r != nil {
		t.Errorf("turned off it says %+v", r)
	}
}

func TestAModelInAdvanceComesFromAnotherMachine(t *testing.T) {
	k, h := newPollKrater(t), &fakeHost{}
	a := newAgent(t, k, h)
	model, large, asked := storedModel(t, k)
	s := newSite(t, 1, 10, 10, 0)
	id := hexSum([]byte(large))
	files := filepath.Join(s.machine[0].root, projectID(9), keptFiles)
	must(t, errors.Join(os.MkdirAll(files, 0o755), os.WriteFile(filepath.Join(files, id), []byte(large), 0o444)))
	mux, usual := http.NewServeMux(), k.Config.Handler
	mux.Handle("/", usual)
	mux.HandleFunc("/stored/manifest", func(w http.ResponseWriter, _ *http.Request) {
		_ = json.NewEncoder(w).Encode(modelManifest{Version: 1, Files: []modelPiece{{ID: id, Name: "model.safetensors", End: int64(len(large)),
			SHA256: id, BlockBytes: 1 << 20, Blocks: []string{id}}}})
	})
	var token atomic.Value
	mux.HandleFunc("/partner/v1/source", func(w http.ResponseWriter, r *http.Request) {
		token.Store(r.Header.Get("Authorization"))
		_ = json.NewEncoder(w).Encode(siteAnswer{s.machine[0].peer(id)})
	})
	k.Config.Handler = mux
	a.Config.SharedGB, model.Shares = 3, true
	k.set(func() { k.answer.PrefetchModel = model })
	a.pollAll()
	until(t, "the model is here", func() bool { a.mu.Lock(); defer a.mu.Unlock(); return len(a.ahead.models) == 1 })
	if asked.Load() != 0 || token.Load() != "Bearer "+a.machines[0].token {
		t.Errorf("%d reads of the store; asked with %v", asked.Load(), token.Load())
	}
}

func TestAMachineThatHangsIsLeftForAnother(t *testing.T) {
	s := newSite(t, 1, 1<<20, 64<<10, 0)
	hangs := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(s.content[:300_000])
		_ = http.NewResponseController(w).Flush()
		<-r.Context().Done()
	}))
	hangs.StartTLS()
	t.Cleanup(hangs.Close)
	at := hangs.Listener.Addr().(*net.TCPAddr).Port
	peer := &peerFile{Machine: "m-9", Address: "127.0.0.1", Port: at, Cert: hexSum(hangs.Certificate().Raw), Ticket: "x"}
	l := s.loader(s.machine[0], projectID(1), func(q siteAsk) *peerFile {
		if len(q.Failed) > 0 {
			return nil
		}
		return peer
	})
	must(t, s.get(l))
	if whole := int64(4 * 64 << 10); l.stats.machines.Load() != whole || s.stored.Load() != 1<<20-whole {
		t.Errorf("%d bytes from the machine, %d from the store", l.stats.machines.Load(), s.stored.Load())
	}
}

func TestAPartThatNobodyGetsIsNotComing(t *testing.T) {
	s := newSite(t, 1, 1<<20, 64<<10, 0)
	m, files := s.machine[0], filepath.Join(s.machine[0].root, projectID(1), keptFiles)
	part := filepath.Join(files, s.file.ID+".part")
	must(t, errors.Join(os.MkdirAll(files, 0o755), os.WriteFile(part, s.content[:1000], 0o644)))
	if r := m.share.report(m.addresses()); !slices.Equal(r.Coming, []string{s.file.ID}) {
		t.Errorf("a fresh part: %v", r.Coming)
	}
	old := time.Now().Add(-time.Hour)
	must(t, os.Chtimes(part, old, old))
	if r := m.share.report(m.addresses()); len(r.Coming) != 0 {
		t.Errorf("a part from an hour ago: %v", r.Coming)
	}
}

func TestAHostThatPollsAsTwoMachinesKeepsItsPort(t *testing.T) {
	m := newSite(t, 1, 10, 10, 0).machine[0]
	l := m.share.listening["127.0.0.1"]
	m.share.follow("other", nil, m.addresses())
	if m.share.listening["127.0.0.1"] != l || l == nil {
		t.Error("the port closed because another machine of the host has no order")
	}
	m.share.follow("other", &shareOrder{m.port}, m.addresses())
	m.share.follow(m.name, nil, m.addresses())
	if m.share.listening["127.0.0.1"] != l {
		t.Error("the port closed while a machine of the host has an order")
	}
	m.share.follow("other", nil, m.addresses())
	if len(m.share.listening) != 0 {
		t.Error("the port is still open")
	}
}
