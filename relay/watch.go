package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"
)

var errStopped = errors.New("the relay is stopped")

// state is what must outlast a restart.
type state struct {
	Month   string            `json:"month"`
	Bytes   int64             `json:"bytes"`    // both ways, all slots, this month
	Slots   map[string]int64  `json:"slots"`    // the same for each
	ExtraGB int               `json:"extra_gb"` // what `resume` allowed on top, this month
	MoreLog map[string]int    `json:"more_log"` // slot, or blank for all: how many more times its log's limit `resume` allowed
	Stopped string            `json:"stopped"`  // why; blank: it isn't
	Cut     map[string]string `json:"cut"`      // slot: why
}

func statePath() string { return filepath.Join(*stateDir, "state.json") }

func readState() (*state, error) {
	s := &state{}
	data, err := os.ReadFile(statePath())
	if err == nil {
		err = json.Unmarshal(data, s)
	} else if errors.Is(err, fs.ErrNotExist) {
		err = nil
	}
	if s.Cut == nil {
		s.Cut = map[string]string{}
	}
	if s.MoreLog == nil {
		s.MoreLog = map[string]int{}
	}
	if s.Slots == nil {
		s.Slots = map[string]int64{}
	}
	return s, err // a file that can't be read doesn't count as "nothing happened"
}

func (s *state) save() error {
	data, _ := json.Marshal(s)
	return replaceFile(statePath(), data, 0o600)
}

func replaceFile(path string, data []byte, mode os.FileMode) error {
	if err := os.WriteFile(path+".new", data, mode); err != nil {
		return err
	}
	return os.Rename(path+".new", path)
}

// How the reasons start that are about the log's size.
const logOfSlot, logOfAll = "its connection log has more than", "the connection log has more than"

// logLimit is what a slot's log, or that of all, may have. An allowance ends when the log is back under its limit.
func (s *state) logLimit(slot string, mbytes int, size int64) int {
	if size <= int64(mbytes)*mb {
		delete(s.MoreLog, slot)
	}
	return mbytes * (1 + s.MoreLog[slot])
}

// resume works as the service's user. The folder is that user's, so for root a link in there could be a trap.
func resume(extraGB int) error {
	info, err := os.Stat(*stateDir)
	if err != nil {
		return err
	}
	if owner := info.Sys().(*syscall.Stat_t); os.Geteuid() == 0 && owner.Uid != 0 {
		if err := errors.Join(syscall.Setgroups(nil), syscall.Setgid(int(owner.Gid)), syscall.Setuid(int(owner.Uid))); err != nil {
			return err
		}
	}
	s, err := readState()
	if err != nil {
		return err
	}
	// The log stays, so without more room for it the next count would cut off or stop again.
	if strings.HasPrefix(s.Stopped, logOfAll) {
		s.MoreLog[""]++
	}
	for slot, why := range s.Cut {
		if strings.HasPrefix(why, logOfSlot) {
			s.MoreLog[slot]++
		}
	}
	s.Stopped, s.Cut = "", map[string]string{}
	s.ExtraGB += extraGB
	return s.save()
}

// connectionLog has one file for each slot and day. It answers "who connected to this address then?" and is deleted
// after log_days.
type connectionLog struct {
	day   string
	files map[string]*os.File
}

func (l *connectionLog) write(now time.Time, slot string, c connection) error {
	now = now.UTC()
	if day := now.Format(time.DateOnly); l.day != day {
		for _, f := range l.files {
			f.Close()
		}
		l.day, l.files = day, map[string]*os.File{}
	}
	if l.files[slot] == nil {
		path := filepath.Join(*logDir, "connections-"+slot+"-"+l.day+".log")
		f, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_APPEND, 0o600)
		if err != nil {
			return err
		}
		l.files[slot] = f
	}
	what := ""
	if c.ended {
		what = "end of "
	}
	_, err := fmt.Fprintf(l.files[slot], "%s %s %s%s port %d to %s port %d\n", now.Format(time.RFC3339), slot, what, c.protocol, c.port, c.to, c.toPort)
	return err
}

// tidyLogs deletes the days that are over, and returns each slot's size of the others.
func tidyLogs(now time.Time, days int) (map[string]int64, error) {
	files, err := filepath.Glob(filepath.Join(*logDir, "connections-*-????-??-??.log"))
	if err != nil {
		return nil, err
	}
	oldest := now.UTC().AddDate(0, 0, -days).Format(time.DateOnly)
	size := map[string]int64{}
	for _, path := range files {
		name := strings.TrimSuffix(strings.TrimPrefix(filepath.Base(path), "connections-"), ".log")
		slot, day := name[:len(name)-len("-2006-01-02")], name[len(name)-len("2006-01-02"):]
		if day < oldest {
			if err := os.Remove(path); err != nil {
				return nil, err
			}
		} else if info, err := os.Stat(path); err == nil {
			size[slot] += info.Size()
		}
	}
	return size, nil
}

// watcher decides, from the counts and the connections, when a slot is cut off and when everything stops.
type watcher struct {
	c       *Config
	s       *state
	last    map[string]int64 // counters at the count before
	minute  time.Time
	refused map[string]int64 // in this minute
	reached map[string]*destinations
	cutPeer func(Peer) error
	alert   func(text, all string)
}

// destinations are the different addresses of one slot.
type destinations struct{ minute, day map[string]bool }

func (w *watcher) newMinute(now time.Time) {
	newDay := now.UTC().YearDay() != w.minute.UTC().YearDay()
	w.minute, w.refused = now, map[string]int64{}
	for _, r := range w.reached {
		r.minute = map[string]bool{}
		if newDay {
			r.day = map[string]bool{}
		}
	}
}

func (w *watcher) cut(p Peer, why string) error {
	if w.s.Cut[p.Name] != "" {
		return nil
	}
	w.s.Cut[p.Name] = why
	w.alert(p.Name+" is cut off: "+why, w.wrong())
	return errors.Join(w.cutPeer(p), w.s.save())
}

// wrong lists all that a person has to look at: a line for each slot at most, so that a second cut hides no first one.
func (w *watcher) wrong() string {
	var b strings.Builder
	if w.s.Stopped != "" {
		b.WriteString("the relay stops: " + w.s.Stopped + "\n")
	}
	for _, p := range w.c.Peers {
		if why := w.s.Cut[p.Name]; why != "" {
			b.WriteString(p.Name + " is cut off: " + why + "\n")
		}
	}
	return b.String()
}

func (w *watcher) stop(why string) error {
	w.s.Stopped = why
	w.alert("the relay stops: "+why, w.wrong())
	return errors.Join(fmt.Errorf("%w: %s", errStopped, why), w.s.save())
}

func (w *watcher) connected(p Peer, address string) error {
	r := w.reached[p.Name]
	if r == nil {
		r = &destinations{map[string]bool{}, map[string]bool{}}
		w.reached[p.Name] = r
	}
	if w.s.Cut[p.Name] != "" { // it can't add to the lists either
		return nil
	}
	r.minute[address], r.day[address] = true, true
	if len(r.minute) > w.c.Cut.Destinations {
		return w.cut(p, fmt.Sprintf("connections to more than %d addresses in a minute", w.c.Cut.Destinations))
	}
	if len(r.day) > w.c.Cut.DayTotal {
		return w.cut(p, fmt.Sprintf("connections to more than %d addresses in a day", w.c.Cut.DayTotal))
	}
	return nil
}

const gb, mb = int64(1e9), int64(1e6)

// count takes the counters, the size of each slot's log, and what is free on that disk.
func (w *watcher) count(now time.Time, counters map[string]counter, logs map[string]int64, free int64) error {
	if month := now.UTC().Format("2006-01"); month > w.s.Month { // a clock that goes back gives no new allowance
		w.s.Month, w.s.Bytes, w.s.Slots, w.s.ExtraGB = month, 0, map[string]int64{}, 0
	}
	var all int64
	for _, p := range w.c.Peers {
		grown := func(kind string, value int64) int64 {
			before := w.last[kind+p.Name]
			w.last[kind+p.Name] = value
			if value < before { // the rules were loaded again
				return value
			}
			return value - before
		}
		bytes := grown("up-", counters["up-"+p.Name].Bytes) + grown("down-", counters["down-"+p.Name].Bytes)
		w.s.Bytes += bytes
		w.s.Slots[p.Name] += bytes
		w.refused[p.Name] += grown("refused-", counters["refused-"+p.Name].Packets)
		all += logs[p.Name]
		logLimit := w.s.logLimit(p.Name, w.c.Limits.LogMBytes, logs[p.Name])
		var err error
		switch {
		case w.refused[p.Name] > int64(w.c.Cut.Refused):
			err = w.cut(p, fmt.Sprintf("more than %d refused packets in a minute", w.c.Cut.Refused))
		case w.s.Slots[p.Name] > int64(w.c.Limits.GBytesPerMonth+w.s.ExtraGB)*gb:
			err = w.cut(p, fmt.Sprintf("more than %d GB this month", w.c.Limits.GBytesPerMonth+w.s.ExtraGB))
		case logs[p.Name] > int64(logLimit)*mb:
			err = w.cut(p, fmt.Sprintf("%s %d MB", logOfSlot, logLimit))
		}
		if err != nil {
			return err
		}
	}
	if now.Sub(w.minute) >= time.Minute {
		w.newMinute(now)
	}
	logLimit := w.s.logLimit("", w.c.Total.LogMBytes, all)
	switch {
	case w.s.Bytes > int64(w.c.Total.GBytesPerMonth+w.s.ExtraGB)*gb:
		return w.stop(fmt.Sprintf("more than %d GB this month", w.c.Total.GBytesPerMonth+w.s.ExtraGB))
	case all > int64(logLimit)*mb:
		return w.stop(fmt.Sprintf("%s %d MB", logOfAll, logLimit))
	case free < int64(w.c.Total.MinFreeMBytes)*mb:
		return w.stop(fmt.Sprintf("less than %d MB is free on the log's disk", w.c.Total.MinFreeMBytes))
	}
	return w.s.save()
}

type counter struct{ Packets, Bytes int64 }

func parseCounters(listed string) (map[string]counter, error) {
	var reply struct {
		Nftables []struct {
			Counter *struct {
				Name string
				counter
			}
		}
	}
	if err := json.Unmarshal([]byte(listed), &reply); err != nil {
		return nil, err
	}
	out := map[string]counter{}
	for _, entry := range reply.Nftables {
		if entry.Counter != nil {
			out[entry.Counter.Name] = entry.Counter.counter
		}
	}
	return out, nil
}

// metrics are for Prometheus's node exporter, which reads such files. They name slots, never a job's destination.
func (w *watcher) metrics(now time.Time, counters map[string]counter, logs map[string]int64) string {
	var b strings.Builder
	b.WriteString("krater_relay_up 1\n")
	var logSize int64
	for _, p := range w.c.Peers {
		fmt.Fprintf(&b, "krater_relay_bytes_total{slot=%q,direction=\"up\"} %d\n", p.Name, counters["up-"+p.Name].Bytes)
		fmt.Fprintf(&b, "krater_relay_bytes_total{slot=%q,direction=\"down\"} %d\n", p.Name, counters["down-"+p.Name].Bytes)
		fmt.Fprintf(&b, "krater_relay_connections_total{slot=%q} %d\n", p.Name, counters["new-"+p.Name].Packets)
		fmt.Fprintf(&b, "krater_relay_refused_packets_total{slot=%q} %d\n", p.Name, counters["refused-"+p.Name].Packets)
		fmt.Fprintf(&b, "krater_relay_slot_month_bytes{slot=%q} %d\n", p.Name, w.s.Slots[p.Name])
		logSize += logs[p.Name]
		cut := 0
		if w.s.Cut[p.Name] != "" {
			cut = 1
		}
		fmt.Fprintf(&b, "krater_relay_cut{slot=%q} %d\n", p.Name, cut)
	}
	stopped := 0
	if w.s.Stopped != "" {
		stopped = 1
	}
	fmt.Fprintf(&b, "krater_relay_throttled_packets_total %d\n", counters["throttled"].Packets)
	fmt.Fprintf(&b, "krater_relay_month_bytes %d\nkrater_relay_month_limit_bytes %d\n", w.s.Bytes, int64(w.c.Total.GBytesPerMonth+w.s.ExtraGB)*gb)
	fmt.Fprintf(&b, "krater_relay_log_bytes %d\nkrater_relay_stopped %d\nkrater_relay_updated_seconds %d\n", logSize, stopped, now.Unix())
	return b.String()
}
