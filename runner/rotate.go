package main

import (
	"context"
	"errors"
	"io/fs"
	"maps"
	"path"
	"regexp"
	"slices"
	"strings"
)

// rotation frees the stored copies of numbered checkpoints that a job on one machine deleted here, such as
// checkpoint-100 once checkpoint-300 is stored. A cluster's steps have rules of their own (Syncer.Steps).
//
// The stored copy is the job's only backup, so a deleted file alone proves nothing: many programs delete the old checkpoint
// before they write the new one. Its stored copy goes only when
//   - this machine had the file, and it was gone at two timed pushes in a row;
//   - one with the same name but for its numbers is here and newer, and all of it was stored by the earlier of the two
//     pushes and hasn't changed since; and
//   - the command is still running: nothing goes with the last push, or with one before the machine is taken away.
//
// What has no number in its name, and what was deleted with nothing newer like it, stays stored.
type rotation struct {
	// Stored files that were here and aren't any more, as they were stored.
	gone map[string]fileStamp
	// What the last push saw here, or nil when it couldn't look at everything. Something that isn't a finished file
	// has the stamp `unsettled`.
	here map[string]fileStamp
	// At the end of the last timed push: what was gone, and what was stored.
	wasGone, wasStored map[string]fileStamp
}

var unsettled = fileStamp{-1, -1}

var digits = regexp.MustCompile(`[0-9]+`)

// saw notes what a push found here. `stored` is Syncer.uploaded as it was before the push.
func (r *rotation) saw(here, stored map[string]fileStamp, all bool) {
	if !all {
		r.here = nil
		return
	}
	r.here = here
	if r.gone == nil {
		r.gone = map[string]fileStamp{}
	}
	for name, stamp := range stored {
		if _, is := here[name]; !is {
			r.gone[name] = stamp
		}
	}
	for name := range r.gone {
		if _, is := here[name]; is {
			delete(r.gone, name)
		}
	}
}

// replaced are the stored files that may go now.
func (r *rotation) replaced() []string {
	if r.here == nil || len(r.gone) == 0 || len(r.wasGone) == 0 {
		return nil
	}
	type found struct {
		newest  int64
		settled bool
	}
	parts := map[string]*found{} // each file here, and each folder with one
	for name, stamp := range r.here {
		was, stored := r.wasStored[name]
		settled := stored && was == stamp
		for part := name; part != "."; part = path.Dir(part) {
			f := parts[part]
			if f == nil {
				f = &found{settled: true}
				parts[part] = f
			}
			f.newest, f.settled = max(f.newest, stamp.modTime), f.settled && settled
		}
	}
	newest := map[string]int64{} // of the settled ones, by their name without its numbers
	for part, f := range parts {
		if like, ok := numbered(part); ok && f.settled {
			newest[like] = max(newest[like], f.newest)
		}
	}
	type lost struct {
		names  []string
		newest int64
	}
	all := map[string]*lost{} // by the outermost folder that is gone with them, or the file itself
	for name, stamp := range r.gone {
		top, left := name, false
		for part := name; part != "."; part = path.Dir(part) {
			if parts[part] != nil {
				_, left = r.here[part] // a link or a file took a folder's place: that isn't a deletion
				break
			}
			top = part
		}
		if left {
			continue
		}
		l := all[top]
		if l == nil {
			l = &lost{}
			all[top] = l
		}
		l.newest = max(l.newest, stamp.modTime)
		if _, was := r.wasGone[name]; was {
			l.names = append(l.names, name)
		}
	}
	var names []string
	for top, l := range all {
		if like, ok := numbered(top); ok && newest[like] > l.newest {
			names = append(names, l.names...)
		}
	}
	slices.Sort(names)
	return names
}

// numbered is a file's or folder's path with each number in its own name as #, and whether there is one.
func numbered(part string) (string, bool) {
	dir, name := path.Split(part)
	like := digits.ReplaceAllString(name, "#")
	return dir + like, like != name
}

// PushTimed is the push of the timer while the command runs: Push, and then the rotation.
func (s *Syncer) PushTimed(ctx context.Context) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	pushed, err := s.push(ctx)
	// Also when something didn't go up: with a full storage, this makes room for it.
	if s.Rotation != nil && ctx.Err() == nil {
		s.free(ctx)
	}
	return pushed, err
}

func (s *Syncer) free(ctx context.Context) {
	r := s.Rotation
	if r.here == nil {
		return // part of the folder wasn't looked at: the last whole look still counts
	}
	names := slices.DeleteFunc(r.replaced(), func(name string) bool {
		local, err := s.localPath(name)
		if err == nil {
			_, err = s.files().Stat(local)
		}
		return !errors.Is(err, fs.ErrNotExist) // it came back, or nobody can tell
	})
	freed := 0
	for batch := range slices.Chunk(names, deleteBatch) {
		if err := s.API.Delete(ctx, s.Area, batch); err != nil {
			if ctx.Err() == nil {
				logf("deleting old %s from storage failed: %v", s.Area, oneLine(err)) // the next push tries again
			}
			break
		}
		for _, name := range batch {
			delete(r.gone, name)
			delete(s.uploaded, name) // one of this name that comes again goes up again
		}
		freed += len(batch)
	}
	if freed > 0 {
		s.saveStamps()
		first, _, _ := strings.Cut(names[0], "/")
		logf("deleted %d %s files from storage that the job deleted here (%s, ...): newer ones are stored", freed, s.Area, quoted(first))
	}
	r.wasGone, r.wasStored = maps.Clone(r.gone), maps.Clone(s.uploaded)
}
