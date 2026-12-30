package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"path/filepath"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"
)

// What the runners of a cluster's machines ask each other, over the port in peernet.go. A machine's number is the last
// part of the address that its connection comes from: a machine can only send from its own (the links' AllowedIPs), and so
// it only ever gets to the copies of its own number.
//
//	GET  /ready                    204 once this machine has the checkpoint that the round starts from
//	POST /begin                    {step, round, files}: a copy of the caller's step; answers {have, done}
//	PUT  /file?step=&name=         one of its files
//	POST /finish?step=             all of them are there
//	GET  /list?step=               the files of the caller's step that are here
//	GET  /file?step=&name=         one of them, also from a Range on
//	GET  /kept                     the large files that this machine has, and those that it gets (weights.go)
//	GET  /kept?id=                 one of them, also from a Range on
type runnersPort struct {
	copies  *copyStore // nil: this machine keeps none
	network peerNetwork
	client  *http.Client
	ready   atomic.Bool
	files   []*jobFiles // what this machine can pass on

	mu   sync.Mutex
	told map[int]bool // the machines that heard that this one is ready
}

type beginCopy struct {
	Step  int64        `json:"step"`
	Round int          `json:"round"`
	Files []copiedFile `json:"files"`
}

type beganCopy struct {
	Have []string `json:"have"`
	Done bool     `json:"done"`
}

func newRunnersPort(copies *copyStore, network peerNetwork) *runnersPort {
	dial := func(ctx context.Context, _, address string) (net.Conn, error) {
		host, _, _ := net.SplitHostPort(address)
		number, err := strconv.Atoi(host)
		if err != nil || number < 1 || number > clusterMost {
			return nil, fmt.Errorf("%q isn't a machine's number", host)
		}
		return network.Dial(ctx, number)
	}
	// Sockets are few, so none is kept for later.
	return &runnersPort{copies: copies, network: network, told: map[int]bool{},
		client: &http.Client{Transport: &http.Transport{DialContext: dial, DisableKeepAlives: true, DisableCompression: true}}}
}

// serve answers the other runners until the links are down.
func (p *runnersPort) serve() {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /ready", func(w http.ResponseWriter, r *http.Request) {
		if !p.ready.Load() {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
		if at, err := netip.ParseAddrPort(r.RemoteAddr); err == nil && at.Addr().Unmap().Is4() {
			p.mu.Lock()
			p.told[int(at.Addr().Unmap().As4()[3])] = true
			p.mu.Unlock()
		}
	})
	// Copies are the caller's own.
	own := func(fn func(w http.ResponseWriter, r *http.Request, number int, step int64) error) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			at, err := netip.ParseAddrPort(r.RemoteAddr)
			step, wrong := strconv.ParseInt(r.URL.Query().Get("step"), 10, 64)
			if err != nil || !at.Addr().Unmap().Is4() || (wrong != nil && r.URL.Path != "/begin") || p.copies == nil {
				w.WriteHeader(http.StatusNotFound)
				return
			}
			from := at.Addr().Unmap().As4()
			err = fn(w, r, int(from[3]), step)
			switch {
			case err == nil:
			case errors.Is(err, errNoCopyRoom):
				w.WriteHeader(http.StatusInsufficientStorage)
			case errors.Is(err, fs.ErrNotExist):
				w.WriteHeader(http.StatusNotFound)
			default:
				journalf("a copy for machine %d: %v", from[3], oneLine(err))
				w.WriteHeader(http.StatusBadRequest)
			}
		}
	}
	mux.HandleFunc("POST /begin", own(func(w http.ResponseWriter, r *http.Request, number int, _ int64) error {
		var ask beginCopy
		if err := json.NewDecoder(io.LimitReader(r.Body, 128<<20)).Decode(&ask); err != nil {
			return err
		}
		if ask.Step < 0 {
			return errors.New("no such step")
		}
		have, done, err := p.copies.Begin(number, ask.Step, ask.Round, ask.Files)
		if err != nil {
			return err
		}
		return json.NewEncoder(w).Encode(beganCopy{Have: have, Done: done})
	}))
	mux.HandleFunc("PUT /file", own(func(w http.ResponseWriter, r *http.Request, number int, step int64) error {
		return p.copies.Put(number, step, r.URL.Query().Get("name"), r.Body)
	}))
	mux.HandleFunc("POST /finish", own(func(w http.ResponseWriter, _ *http.Request, number int, step int64) error {
		return p.copies.Finish(number, step)
	}))
	mux.HandleFunc("GET /list", own(func(w http.ResponseWriter, _ *http.Request, number int, step int64) error {
		list, err := p.copies.List(number, step)
		if err != nil {
			return err
		}
		return json.NewEncoder(w).Encode(list)
	}))
	mux.HandleFunc("GET /file", own(func(w http.ResponseWriter, r *http.Request, number int, step int64) error {
		f, err := p.copies.Open(number, step, r.URL.Query().Get("name"))
		if err != nil {
			return err
		}
		defer f.Close()
		w.Header().Set("Content-Type", "application/octet-stream")
		http.ServeContent(w, r, "", time.Time{}, f)
		return nil
	}))
	mux.HandleFunc("GET /kept", func(w http.ResponseWriter, r *http.Request) {
		id := r.URL.Query().Get("id")
		if id == "" {
			var held heldFiles
			for _, j := range p.files {
				j.held(&held)
			}
			_ = json.NewEncoder(w).Encode(held)
			return
		}
		for _, j := range p.files {
			if f, err := j.open(id); err == nil {
				defer f.Close()
				w.Header().Set("Content-Type", "application/octet-stream")
				http.ServeContent(w, r, "", time.Time{}, f)
				return
			}
		}
		w.WriteHeader(http.StatusNotFound)
	})
	server := &http.Server{Handler: mux, ReadHeaderTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second}
	_ = server.Serve(p.network)
	server.Close()
}

// ask sends one request and returns the body of a good answer. The caller closes it.
func (p *runnersPort) ask(ctx context.Context, method string, machine int, path string, query url.Values, body io.Reader,
	size int64, from int64) (*http.Response, error) {
	address := fmt.Sprintf("http://%d%s?%s", machine, path, query.Encode())
	req, err := http.NewRequestWithContext(ctx, method, address, body)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.ContentLength = size
		if size == 0 {
			req.Body = http.NoBody
		}
	}
	if from > 0 {
		req.Header.Set("Range", fmt.Sprintf("bytes=%d-", from))
	}
	resp, err := p.client.Do(req)
	if err != nil {
		return nil, transferError(ctx, err)
	}
	switch {
	case resp.StatusCode == http.StatusInsufficientStorage:
		err = errNoCopyRoom
	case resp.StatusCode == http.StatusNotFound:
		err = fs.ErrNotExist
	case resp.StatusCode/100 != 2, from > 0 && resp.StatusCode != http.StatusPartialContent:
		err = fmt.Errorf("machine %d answered %d", machine, resp.StatusCode)
	}
	if err != nil {
		resp.Body.Close()
		return nil, err
	}
	return resp, nil
}

func stepQuery(step int64, name string) url.Values {
	q := url.Values{"step": {strconv.FormatInt(step, 10)}}
	if name != "" {
		q.Set("name", name)
	}
	return q
}

// pacedReader gives at most `rate` bytes a second.
type pacedReader struct {
	ctx  context.Context
	r    io.Reader
	rate int64
	due  *time.Time
}

func (p pacedReader) Read(b []byte) (int, error) {
	if ahead := time.Until(*p.due); ahead > 0 && !waitFor(p.ctx, ahead) {
		return 0, p.ctx.Err()
	}
	n, err := p.r.Read(b[:min(len(b), 256<<10)])
	if now := time.Now(); p.due.Before(now) {
		*p.due = now
	}
	*p.due = p.due.Add(time.Duration(float64(n) / float64(p.rate) * float64(time.Second)))
	return n, err
}

// send copies a finished step of this machine's to another one. The job may change or delete it meanwhile: then the copy
// never counts.
func (p *runnersPort) send(ctx context.Context, files tree, checkpoints string, order copyOrder, round int, rate int64) (int64, error) {
	dir := filepath.Join(checkpoints, stepName(order.Step))
	list, err := stepFiles(files, dir)
	if err != nil {
		return 0, err
	}
	ask, err := json.Marshal(beginCopy{Step: order.Step, Round: round, Files: list})
	if err != nil {
		return 0, err
	}
	var began beganCopy
	resp, err := p.ask(ctx, http.MethodPost, order.To, "/begin", nil, bytes.NewReader(ask), int64(len(ask)), 0)
	if err != nil {
		return 0, err
	}
	err = json.NewDecoder(io.LimitReader(resp.Body, 128<<20)).Decode(&began)
	resp.Body.Close()
	if err != nil || began.Done {
		return 0, err
	}
	have := map[string]bool{}
	for _, name := range began.Have {
		have[name] = true
	}
	sent, due := int64(0), time.Now()
	for _, f := range list { // its DONE is the last
		if have[f.Name] {
			continue
		}
		if err := p.sendFile(ctx, files, dir, order, f, rate, &due); err != nil {
			return sent, err
		}
		sent += f.Size
	}
	if now, err := stepFiles(files, dir); err != nil || !slices.Equal(now, list) {
		return sent, errors.New("the job changed it meanwhile")
	}
	resp, err = p.ask(ctx, http.MethodPost, order.To, "/finish", stepQuery(order.Step, ""), nil, 0, 0)
	if err != nil {
		return sent, err
	}
	return sent, resp.Body.Close()
}

func (p *runnersPort) sendFile(ctx context.Context, files tree, dir string, order copyOrder, f copiedFile, rate int64, due *time.Time) error {
	in, err := files.Open(filepath.Join(dir, filepath.FromSlash(f.Name)))
	if err != nil {
		return err
	}
	defer in.Close()
	ctx, moved, stop := watchStall(ctx)
	defer stop()
	body := io.Reader(progressReader{r: io.LimitReader(in, f.Size), p: moved})
	if rate > 0 {
		body = pacedReader{ctx: ctx, r: body, rate: rate, due: due}
	}
	resp, err := p.ask(ctx, http.MethodPut, order.To, "/file", stepQuery(order.Step, f.Name), body, f.Size, 0)
	if err != nil {
		return err
	}
	return resp.Body.Close()
}

const fetchTries = 3 // in a row without a byte

// fetch gets a step of this machine's from the machine that has a copy, at full speed: all of them wait for it.
func (p *runnersPort) fetch(ctx context.Context, files tree, checkpoints string, step int64, from int) (int64, error) {
	var list []copiedFile
	for try := 1; ; try++ {
		resp, err := p.ask(ctx, http.MethodGet, from, "/list", stepQuery(step, ""), nil, 0, 0)
		if err == nil {
			err = json.NewDecoder(io.LimitReader(resp.Body, 128<<20)).Decode(&list)
			resp.Body.Close()
		}
		if err == nil {
			break
		}
		if ctx.Err() != nil {
			return 0, ctx.Err()
		}
		if errors.Is(err, fs.ErrNotExist) || try == fetchTries {
			return 0, err
		}
		if !waitFor(ctx, time.Second) {
			return 0, ctx.Err()
		}
	}
	dir, total := filepath.Join(checkpoints, stepName(step)), int64(0)
	slices.SortStableFunc(list, func(a, b copiedFile) int { return btoi(a.Name == stepDone) - btoi(b.Name == stepDone) })
	for _, f := range list {
		if !filepath.IsLocal(filepath.FromSlash(f.Name)) {
			return total, errOutsideJail
		}
		if err := p.fetchFile(ctx, files, filepath.Join(dir, filepath.FromSlash(f.Name)), step, f, from); err != nil {
			return total, err
		}
		total += f.Size
	}
	return total, nil
}

func (p *runnersPort) fetchFile(ctx context.Context, files tree, path string, step int64, f copiedFile, from int) error {
	if err := files.MkdirAll(filepath.Dir(path)); err != nil {
		return err
	}
	tmp := path + ".krater-partial"
	out, err := files.Create(tmp)
	if err != nil {
		return err
	}
	have := int64(0)
	for try := 1; ; {
		n, err := p.fetchRest(ctx, out, step, f, from, have)
		have += n
		if err == nil && have == f.Size {
			break
		}
		if err == nil {
			err = io.ErrUnexpectedEOF
		}
		var disk *fs.PathError
		if try++; n > 0 {
			try = 2
		}
		if ctx.Err() != nil {
			err = ctx.Err()
		}
		if ctx.Err() != nil || try > fetchTries || errors.As(err, &disk) || errors.Is(err, fs.ErrNotExist) || !waitFor(ctx, time.Second) {
			out.Close()
			_ = files.Remove(tmp)
			return err
		}
	}
	if err := out.Close(); err != nil {
		return err
	}
	// With its owner's time the step is still the one that the copy is of. Else the next order to copy it would first
	// remove that copy, which may be the only one.
	if err := files.Chtimes(tmp, time.Unix(0, f.Time)); err != nil {
		return err
	}
	return files.Rename(tmp, path)
}

func (p *runnersPort) fetchRest(ctx context.Context, out io.Writer, step int64, f copiedFile, from int, have int64) (int64, error) {
	if have == f.Size && have > 0 {
		return 0, nil
	}
	ctx, moved, stop := watchStall(ctx)
	defer stop()
	resp, err := p.ask(ctx, http.MethodGet, from, "/file", stepQuery(step, f.Name), nil, 0, have)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	n, err := io.Copy(out, io.LimitReader(progressReader{r: resp.Body, p: moved}, f.Size-have))
	return n, transferError(ctx, err)
}

// readyAt waits until the machine has what it must get before the round can start.
func (p *runnersPort) readyAt(ctx context.Context, machine int) error {
	for {
		once, cancel := context.WithTimeout(ctx, 15*time.Second)
		resp, err := p.ask(once, http.MethodGet, machine, "/ready", nil, nil, 0, 0)
		cancel()
		if err == nil {
			return resp.Body.Close()
		}
		if !waitFor(ctx, readyPause) {
			return ctx.Err()
		}
	}
}

// tellAll waits until all the others have heard that this machine is ready. Its command could end at once, and the links
// with it, and one that hasn't heard would wait for ever.
func (p *runnersPort) tellAll(ctx context.Context, others int) error {
	for {
		p.mu.Lock()
		told := len(p.told)
		p.mu.Unlock()
		if told >= others {
			return nil
		}
		if !waitFor(ctx, readyPause/4) {
			return ctx.Err()
		}
	}
}

var readyPause = time.Second // a variable for the tests

// inUse are those of this machine's addresses that its links to the others go over.
func inUse(addresses []localAddress, peers []clusterPeer) []localAddress {
	return slices.DeleteFunc(slices.Clone(addresses), func(a localAddress) bool {
		return !slices.ContainsFunc(peers, func(p clusterPeer) bool { return p.Local == a.Address })
	})
}

func slowest(addresses []localAddress) int {
	mbps := 0
	for _, a := range addresses {
		if a.Mbps > 0 && (mbps == 0 || a.Mbps < mbps) {
			mbps = a.Mbps
		}
	}
	return mbps
}

// copyRate is a quarter of the network, in bytes a second: the rest is the job's. A card whose speed isn't known counts
// as 1 Gb/s.
func copyRate(mbps int) int64 {
	if mbps == 0 {
		mbps = 1000
	}
	return int64(mbps) * 1e6 / 8 / 4
}

// meet is done at each start of the command, when the links are up: this machine gets the checkpoint that the round
// starts from if it hasn't it, waits for the others that need theirs, and then copies new ones beside the command.
func (t *clusterTeam) meet(outer context.Context, network peerNetwork) error {
	ctx, cancel := context.WithCancel(outer)
	defer cancel()
	t.running(func(string) { cancel() }) // also when the round is past already
	defer t.running(nil)
	t.mu.Lock()
	joined, round, rate := t.joined, t.round, copyRate(t.mbps)
	t.mu.Unlock()
	port := newRunnersPort(t.copies, network)
	port.files = t.files
	up, down := context.WithCancel(context.Background())
	go func() { defer down(); port.serve() }()
	err := t.getStep(ctx, port, joined)
	for _, files := range t.files {
		if err == nil {
			if err = files.together(ctx, port, t.info.Number, t.info.Machines); err != nil && ctx.Err() == nil {
				err = fmt.Errorf("%w: getting %s: %w", errNoCluster, files.what, oneLine(err))
			}
		}
	}
	if err == nil {
		port.ready.Store(true)
		if t.waits {
			err = t.waitForAll(ctx, port)
		}
	}
	if err == nil {
		for _, f := range joined.Fetch {
			if f.Machine == t.info.Number {
				if err = port.tellAll(ctx, t.info.Machines-1); err != nil {
					break
				}
				continue
			}
			logf("waiting until machine %d has its checkpoint of step %d", f.Machine, f.Step)
			if err = port.readyAt(ctx, f.Machine); err != nil {
				break
			}
		}
	}
	if err != nil {
		if outer.Err() == nil && t.past() && !errors.Is(err, errInterrupted) {
			return errPast
		}
		return err
	}
	go t.copySteps(up, port, round, rate, copyLook, copyAgain)
	return nil
}

// waitForAll waits until all machines have the model: the commands wait for each other no longer than their program lets
// them, and one that ends early would take its files with it.
func (t *clusterTeam) waitForAll(ctx context.Context, port *runnersPort) error {
	for n := 1; n <= t.info.Machines; n++ {
		if n != t.info.Number {
			if err := port.readyAt(ctx, n); err != nil {
				return err
			}
		}
	}
	return port.tellAll(ctx, t.info.Machines-1)
}

func (t *clusterTeam) getStep(ctx context.Context, port *runnersPort, joined *joinAnswer) error {
	i := slices.IndexFunc(joined.Fetch, func(f stepFetch) bool { return f.Machine == t.info.Number })
	if i < 0 {
		return nil
	}
	s, f := t.checkpoints, joined.Fetch[i]
	if slices.Contains(finishedSteps(s.files(), s.Dir), f.Step) {
		return nil // from an earlier start in this round
	}
	began := time.Now()
	if err := t.clearStep(f.Step); err != nil {
		return fmt.Errorf("%w: its folder for step %d can't be emptied: %w", errNoCluster, f.Step, oneLine(err))
	}
	if f.From == 0 {
		logf("getting step %d from storage", f.Step)
		var full error
		err := retry(ctx, checkpointRestoreWindow, func() error {
			err := s.RestoreSteps(ctx, &f.Step)
			if ofThisDisk(err) {
				full = err
				return nil
			}
			return err
		})
		if full != nil {
			return t.cantTake(ctx, f, full)
		}
		if err != nil && ctx.Err() == nil {
			return fmt.Errorf("%w: its checkpoint of step %d can't be downloaded: %w", errNoCluster, f.Step, oneLine(err))
		}
		return err
	}
	s.mu.Lock() // no upload looks at half a step
	defer s.mu.Unlock()
	if err := ctx.Err(); err != nil {
		return err
	}
	var err error
	if f.From == t.info.Number {
		err = errors.New("this machine keeps no copies")
		if job, ok := s.Files.(*jailTree); ok && t.copies != nil {
			err = t.copies.GiveBack(f.Machine, f.Step, job, s.Dir)
		}
	} else {
		logf("getting step %d from machine %d", f.Step, f.From)
		var bytes int64
		if bytes, err = port.fetch(ctx, s.files(), s.Dir, f.Step, f.From); err == nil {
			logf("got step %d: %d MB in %s", f.Step, bytes>>20, time.Since(began).Round(time.Second))
		}
	}
	if err == nil {
		s.adopt(f.Step)
		return nil
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	if f.From != t.info.Number && ofThisDisk(err) {
		return t.cantTake(ctx, f, err)
	}
	logf("step %d can't be had from machine %d: %v", f.Step, f.From, oneLine(err))
	return t.fetchFailed(ctx, f, false)
}

// ofThisDisk says if a step didn't come because this machine can't write it: its disk is full, say.
func ofThisDisk(err error) bool {
	var local *fs.PathError
	return errors.As(err, &local)
}

// cantTake tells Krater that this machine has no room for its step, and gives the job back. The copy is good, so without
// another machine in this one's place, all would go on from an older step, and lose the work since.
func (t *clusterTeam) cantTake(ctx context.Context, f stepFetch, why error) error {
	logf("this machine can't store its checkpoint of step %d: %v", f.Step, oneLine(why))
	if err := t.fetchFailed(ctx, f, true); ctx.Err() != nil {
		return err
	}
	return fmt.Errorf("%w: this machine can't store its checkpoint of step %d", errInterrupted, f.Step)
}

// clearStep empties the folder of a step that comes from elsewhere, once in a round: files that an earlier start or a
// broken fetch left there would pass for part of it.
func (t *clusterTeam) clearStep(step int64) error {
	t.mu.Lock()
	first := t.cleared != t.round
	t.cleared = t.round
	t.mu.Unlock()
	if !first {
		return nil
	}
	s := t.checkpoints
	s.mu.Lock()
	defer s.mu.Unlock()
	for folder, n := range stepFolders(s.files(), s.Dir) {
		if n == step {
			if err := s.files().RemoveAll(filepath.Join(s.Dir, folder)); err != nil {
				return err
			}
		}
	}
	return nil
}

// fetchFailed tells Krater, which then has the machines start again without that copy, or with another machine in place of
// this one when its disk is full.
func (t *clusterTeam) fetchFailed(ctx context.Context, f stepFetch, full bool) error {
	t.mu.Lock()
	round := t.round
	t.mu.Unlock()
	for {
		var answer joinAnswer
		err := t.api.post(ctx, "/cluster/fetch-failed", map[string]any{"round": round, "step": f.Step, "from": f.From, "full": full}, &answer)
		var denied *ErrDenied
		switch {
		case ctx.Err() != nil:
			return ctx.Err()
		case errors.As(err, &denied):
			return err
		case errors.Is(err, errRejected):
			return fmt.Errorf("%w: Krater didn't understand that a checkpoint can't be copied", errNoCluster)
		case err == nil && answer.State == "over":
			t.end(true)
			return errPast
		case err == nil && answer.Round > round:
			t.mu.Lock()
			t.named = max(t.named, answer.Round)
			t.mu.Unlock()
			return errPast
		}
		if !waitFor(ctx, clusterRetry) {
			return ctx.Err()
		}
	}
}

var (
	copyLook  = 5 * time.Second // variables for the tests
	copyAgain = time.Minute     // after a copy that failed
)

// copySteps copies the steps that Krater names to the machine that it names, until the links are down.
func (t *clusterTeam) copySteps(ctx context.Context, port *runnersPort, round int, rate int64, look, again time.Duration) {
	var done copyOrder
	var said string
	pause := look
	for waitFor(ctx, pause) {
		pause = look
		t.mu.Lock()
		order, keep, same := t.copy, t.keep, t.round == round
		t.mu.Unlock()
		if !same {
			return
		}
		if t.copies != nil && keep != nil { // nil: Krater didn't say yet
			t.copies.Keep(keep)
		}
		if order == nil || *order == done || order.To == t.info.Number {
			continue
		}
		began := time.Now()
		sent, err := port.send(ctx, t.checkpoints.files(), t.checkpoints.Dir, *order, round, rate)
		switch {
		case ctx.Err() != nil:
			return
		case err == nil:
			done, said = *order, ""
			if sent > 0 {
				logf("copied step %d to machine %d: %d MB in %s", order.Step, order.To, sent>>20, time.Since(began).Round(time.Second))
			}
		default:
			pause = again
			if why := fmt.Sprintf("step %d isn't copied to machine %d: %v", order.Step, order.To, oneLine(err)); why != said {
				said = why
				logf("%s", why)
			}
		}
	}
}

// keepOwn is for the end of the runner. The job's folder goes, and the cluster may go on here later.
func (t *clusterTeam) keepOwn() {
	t.mu.Lock()
	round, closed := t.round, t.closed
	t.mu.Unlock()
	if job, ok := t.checkpoints.Files.(*jailTree); ok && t.copies != nil && !closed {
		t.copies.KeepOwn(t.info.Number, round, job, t.checkpoints.Dir)
	}
}
