package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"math/big"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

// The machines of a site pass public models and job images on to each other, whatever job or project they are for, so
// that each comes from Krater's storage about once for each site (docs/compute/models.md "Between the machines of a
// site"). This file is the agent's part, which gives files. sitefetch.go gets models, and imageshare.go images.
//
// The agent listens on the machine's private addresses only, and only while Krater says so and may use the machine. It
// gives one thing: the kept file with the id in the request, whole or as far as it came. The request needs a ticket for
// that id, which only Krater can make. Krater makes tickets for files of public models, and for images (imageshare.go) only
// for a machine that may have the image. What a job may have put there in a file's place is the asker's to find out: it
// checks every block of a model against Krater's sums, and an image as a whole.

const (
	shareNewKey  = 30 * time.Minute // a ticket works for one to two of these
	shareStreams = 16
)

var (
	// How long the server waits for a file that isn't there yet, and for one that comes to grow. The second is longer than
	// a machine takes to give up on storage (stallTimeout) and go on: else every machine behind it would leave at once.
	shareAppear = 20 * time.Second
	shareIdle   = 3 * time.Minute
	// How long a machine waits for a block of a machine that is there but sends nothing. One that is gone is noticed much
	// sooner, by the connection itself (openPeer).
	sharePatience = 4 * time.Minute
	shareLook     = 100 * time.Millisecond
)

// shareReport is what Krater needs to send other machines here.
type shareReport struct {
	Port      int            `json:"port"`
	Cert      string         `json:"cert"` // the sha256 of the certificate
	Key       string         `json:"key"`  // for the tickets
	Addresses []localAddress `json:"addresses"`
	Files     []string       `json:"files"`  // whole ones, by id
	Coming    []string       `json:"coming"` // of which there is a part
	Idle      []string       `json:"idle"`   // whole ones that no job here uses and that the agent can remove
}

type shareOrder struct {
	Port int `json:"port"`
}

type fileShare struct {
	places func() []string // the folders whose kept files it gives
	open   func() bool     // whether Krater may use the machine now
	images *imageCache     // it gives these too (imageshare.go); nil: none

	mu        sync.Mutex
	orders    map[string]int // the port, by the id of the machine that Krater told: a host can poll as several
	port      int
	cert      tls.Certificate
	sum       string
	key, last string
	since     time.Time
	listening map[string]net.Listener // by address
	said      string
	streams   chan struct{}
}

func newFileShare(places func() []string, open func() bool) *fileShare {
	return &fileShare{places: places, open: open, orders: map[string]int{}, listening: map[string]net.Listener{}, streams: make(chan struct{}, shareStreams)}
}

// follow does what Krater said last to the host's machines: listen on the port, or on none when no machine has one.
func (s *fileShare) follow(machine string, order *shareOrder, addresses []localAddress) {
	s.mu.Lock()
	defer s.mu.Unlock()
	delete(s.orders, machine)
	if order != nil && order.Port >= 1024 && order.Port < 65536 {
		s.orders[machine] = order.Port
	}
	port := 0
	for _, each := range s.orders {
		port = max(port, each)
	}
	want := map[string]bool{}
	if port != 0 {
		for _, a := range addresses {
			if private(a.Address) {
				want[a.Address] = true
			}
		}
	}
	for address, l := range s.listening {
		if !want[address] || port != s.port {
			l.Close()
			delete(s.listening, address)
		}
	}
	s.port = port
	if len(want) == 0 {
		if port != 0 {
			s.say("this machine has no private address, so it can't pass models on to others")
		}
		return
	}
	if s.sum == "" {
		if err := s.newCertificate(); err != nil {
			s.say("no certificate for sharing models: %v", err)
			return
		}
	}
	for address := range want {
		if s.listening[address] != nil {
			continue
		}
		l, err := tls.Listen("tcp4", net.JoinHostPort(address, strconv.Itoa(port)),
			&tls.Config{Certificates: []tls.Certificate{s.cert}, MinVersion: tls.VersionTLS13})
		if err != nil {
			s.say("this machine can't pass models on to others: port %d can't be opened", port)
			continue
		}
		s.said = ""
		s.listening[address] = l
		server := &http.Server{Handler: s, ReadHeaderTimeout: 10 * time.Second, IdleTimeout: 10 * time.Second, MaxHeaderBytes: 16 << 10,
			ErrorLog: log.New(io.Discard, "", 0)}
		go func() { _ = server.Serve(l) }()
	}
}

// private: the port is never open on an address that the internet may reach.
func private(address string) bool {
	at, err := netip.ParseAddr(address)
	return err == nil && at.Is4() && (at.IsPrivate() || (at.IsLoopback() && shareLoopback))
}

var shareLoopback = false // for the tests

// on: it listens, because Krater said so.
func (s *fileShare) on() bool { s.mu.Lock(); defer s.mu.Unlock(); return len(s.listening) > 0 }

func (s *fileShare) say(format string, args ...any) {
	if text := fmt.Sprintf(format, args...); text != s.said {
		s.said = text
		logf("%s", text)
	}
}

func (s *fileShare) newCertificate() error {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	// Whoever connects knows its sum from Krater, and looks at nothing in it.
	content := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: time.Unix(0, 0), NotAfter: time.Unix(1<<33, 0)}
	der, err := x509.CreateCertificate(rand.Reader, content, content, &key.PublicKey, key)
	if err != nil {
		return err
	}
	s.cert = tls.Certificate{Certificate: [][]byte{der}, PrivateKey: key}
	sum := sha256.Sum256(der)
	s.sum = hex.EncodeToString(sum[:])
	return nil
}

// report is for the next poll. Nil: this machine passes nothing on.
func (s *fileShare) report(addresses []localAddress) *shareReport {
	s.mu.Lock()
	defer s.mu.Unlock()
	if len(s.listening) == 0 {
		return nil
	}
	if s.key == "" || time.Since(s.since) > shareNewKey {
		fresh := make([]byte, 32)
		_, _ = rand.Read(fresh)
		s.last, s.key, s.since = s.key, hex.EncodeToString(fresh), time.Now()
	}
	r := &shareReport{Port: s.port, Cert: s.sum, Key: s.key, Addresses: []localAddress{}}
	for _, a := range addresses {
		if s.listening[a.Address] != nil {
			r.Addresses = append(r.Addresses, a)
		}
	}
	r.Files, r.Coming = keptIDs(s.places(), 1000)
	if s.images != nil { // first: Krater reads so many
		whole, coming := s.images.sharedIDs(maxImages)
		r.Files, r.Coming = append(whole, r.Files...), append(coming, r.Coming...)
	}
	return r
}

// ticket is what Krater gives a machine that may have the file.
func ticket(key, id string) string {
	mac := hmac.New(sha256.New, []byte(key))
	mac.Write([]byte(id))
	return hex.EncodeToString(mac.Sum(nil))
}

func (s *fileShare) allows(said, id string) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	good := s.key != "" && hmac.Equal([]byte(said), []byte(ticket(s.key, id)))
	return good || (s.last != "" && hmac.Equal([]byte(said), []byte(ticket(s.last, id))))
}

// ServeHTTP answers `GET /file?id=&from=&size=` with the file's bytes from `from` to `size`, as they come.
func (s *fileShare) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	id := q.Get("id")
	from, wrong := strconv.ParseInt(q.Get("from"), 10, 64)
	size, wrong2 := strconv.ParseInt(q.Get("size"), 10, 64)
	switch {
	case r.Method != http.MethodGet || r.URL.Path != "/file":
		w.WriteHeader(http.StatusNotFound)
		return
	case !sha256Hex.MatchString(id) || !s.allows(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "), id):
		w.WriteHeader(http.StatusForbidden)
		return
	case errors.Join(wrong, wrong2) != nil || from < 0 || from >= size:
		w.WriteHeader(http.StatusBadRequest)
		return
	case !s.open():
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	select {
	case s.streams <- struct{}{}:
		defer func() { <-s.streams }()
	default:
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	var f *os.File
	grows := func() bool { return true } // a runner may be getting it, and the agent doesn't know
	for end := time.Now().Add(shareAppear); ; {
		if s.images != nil {
			if image, more := s.images.openShared(id, from, size); image != nil {
				f, grows = image, more
				break
			}
		}
		if f = openKept(s.places(), id, from, size); f != nil {
			break
		}
		if time.Now().After(end) || !s.open() || !waitFor(r.Context(), shareLook) {
			w.WriteHeader(http.StatusNotFound)
			return
		}
	}
	defer f.Close()
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Length", strconv.FormatInt(size-from, 10))
	w.WriteHeader(http.StatusOK)
	out := http.NewResponseController(w)
	at, moved := from, time.Now()
	if info, err := f.Stat(); err == nil && time.Since(info.ModTime()) > shareIdle {
		moved = moved.Add(shareAppear - shareIdle) // nobody may be getting it any more: give what is here, and wait less
	}
	for at < size && s.open() {
		_ = out.SetWriteDeadline(time.Now().Add(shareIdle)) // a machine that takes nothing holds no place
		more := grows()                                     // before the read: what came until then is in it
		n, err := io.Copy(w, io.NewSectionReader(f, at, min(size-at, 8<<20)))
		if at += n; err != nil {
			return
		}
		if n > 0 {
			moved = time.Now()
			continue
		}
		_ = out.Flush()
		if !more || time.Since(moved) > shareIdle || !waitFor(r.Context(), shareLook) {
			return
		}
	}
}

// projectFolders are the shared folders of the projects.
func projectFolders(root string) (folders []string) {
	entries, _ := os.ReadDir(root)
	for _, e := range entries {
		if e.IsDir() && uuidPattern.MatchString(e.Name()) {
			folders = append(folders, filepath.Join(root, e.Name()))
		}
	}
	return folders
}

// eachKeep calls fn with the open folder of kept files of each place. No path leads out of a project's folder.
func eachKeep(places []string, fn func(files *os.Root) (more bool)) {
	for _, place := range places {
		project, err := os.OpenRoot(place)
		if err != nil {
			continue
		}
		files, err := project.OpenRoot(keptFiles)
		project.Close()
		if err != nil {
			continue
		}
		more := fn(files)
		files.Close()
		if !more {
			return
		}
	}
}

const keptFiles = ".krater/files"

// openKept opens the file, or the part of it that has come furthest.
func openKept(places []string, id string, from, size int64) *os.File {
	var best *os.File
	have := int64(-1)
	eachKeep(places, func(files *os.Root) bool {
		for _, name := range []string{id, id + ".part"} {
			f, err := files.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
			if err != nil {
				continue
			}
			info, err := f.Stat()
			if err != nil || !info.Mode().IsRegular() || info.Size() > size || (name == id && info.Size() != size) || info.Size() <= have {
				f.Close()
				continue
			}
			if best != nil {
				best.Close()
			}
			best, have = f, info.Size()
		}
		return have < size
	})
	return best
}

func keptIDs(places []string, most int) (whole, coming []string) {
	whole, coming = []string{}, []string{}
	seen := map[string]bool{}
	eachKeep(places, func(files *os.Root) bool {
		dir, err := files.Open(".")
		if err != nil {
			return true
		}
		defer dir.Close()
		names, _ := dir.Readdirnames(10_000)
		for _, name := range names {
			id, part := strings.CutSuffix(name, ".part")
			if !sha256Hex.MatchString(id) || seen[name] || len(seen) >= most {
				continue
			}
			if part {
				if info, err := files.Lstat(name); err != nil || time.Since(info.ModTime()) > shareIdle {
					continue // left over: nobody is getting it
				}
			}
			seen[name] = true
			if part {
				coming = append(coming, id)
			} else {
				whole = append(whole, id)
			}
		}
		return true
	})
	return whole, coming
}

// --- the asker's side of a connection ---

// peerFile is where Krater sends a machine for a file.
type peerFile struct {
	Machine string `json:"machine"` // Krater's name for it
	Address string `json:"address"`
	Port    int    `json:"port"`
	Cert    string `json:"cert"`
	Ticket  string `json:"ticket"`
}

// errUnreachable: no connection to the other machine, so the site's network may not allow any.
var errUnreachable = errors.New("no way to the machine")

// openPeer asks another machine for the file's bytes from `at` on.
func openPeer(ctx context.Context, p *peerFile, id string, at, size int64) (io.ReadCloser, error) {
	if !private(p.Address) || !sha256Hex.MatchString(p.Cert) {
		return nil, errUnreachable
	}
	transport := &http.Transport{
		DisableKeepAlives: true, DisableCompression: true, TLSHandshakeTimeout: 10 * time.Second,
		ResponseHeaderTimeout: shareAppear + 10*time.Second,
		// A machine without power or network says nothing. Then this ends the connection after about 20 s, long before the
		// machines behind this one lose their patience.
		DialContext: (&net.Dialer{Timeout: 5 * time.Second,
			KeepAliveConfig: net.KeepAliveConfig{Enable: true, Idle: 5 * time.Second, Interval: 5 * time.Second, Count: 3}}).DialContext,
		TLSClientConfig: &tls.Config{MinVersion: tls.VersionTLS13, InsecureSkipVerify: true, // its sum says more than a name
			VerifyConnection: func(state tls.ConnectionState) error {
				if len(state.PeerCertificates) > 0 {
					if sum := sha256.Sum256(state.PeerCertificates[0].Raw); hex.EncodeToString(sum[:]) == p.Cert {
						return nil
					}
				}
				return errors.New("another machine answered")
			}},
	}
	query := url.Values{"id": {id}, "from": {strconv.FormatInt(at, 10)}, "size": {strconv.FormatInt(size, 10)}}
	address := "https://" + net.JoinHostPort(p.Address, strconv.Itoa(p.Port)) + "/file?" + query.Encode()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, address, nil)
	if err != nil {
		return nil, errUnreachable
	}
	req.Header.Set("Authorization", "Bearer "+p.Ticket)
	resp, err := transport.RoundTrip(req)
	if err != nil {
		var dial *net.OpError
		if errors.As(err, &dial) && dial.Op == "dial" {
			return nil, errUnreachable
		}
		return nil, errors.New("it broke off") // the error itself names an address
	}
	if resp.StatusCode != http.StatusOK {
		resp.Body.Close()
		return nil, fmt.Errorf("it answered %d", resp.StatusCode)
	}
	return resp.Body, nil
}
