package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"maps"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// Syncer keeps a local directory and the job's stored area ("checkpoints" or "outputs") in step. Files go up only
// through presigned URLs Krater hands out for this job; the machine never holds storage credentials.
type Syncer struct {
	API     *API
	Area    string
	Dir     string
	Storage *http.Client
	// Manifest keeps folders, symlinks, permissions and deletions too (a box's /workspace; see workspace.go).
	Manifest bool
	// What was last uploaded, by relative name: size and modification time.
	uploaded map[string]fileStamp
	// With Manifest: the manifest last stored, and whether the stored workspace was fully restored.
	lastManifest []byte
	restored     bool
	// With Manifest: the entries of the manifest last read or stored (manifestRead: one was read or there was none),
	// and whether storage has been pruned to it.
	storedEntries []manifestEntry
	manifestRead  bool
	pruned        bool
	// StampPath, when set, keeps `uploaded` in a file (outside Dir) so that a restart on the same machine knows which
	// local files it already uploaded and which the command changed since (see restoreFiles).
	StampPath string
	// Files is how the runner reaches Dir; nil means plain file calls. It is a jailTree when untrusted code outside
	// the runner's own container can write there (tree.go).
	Files tree
	// Steps: this is a cluster's machine, whose checkpoints are folders step-<n>. One that the job deleted here, when a
	// later one is stored, goes from storage too: with a folder for each step nothing is ever written over.
	Steps bool
	// Rotation, when set, frees the stored copies of numbered checkpoints that the job deleted here (rotate.go).
	Rotation *rotation
	// Later: Restore only learns which step folders are stored. One of the cluster's machines may have a newer step, and
	// what this machine needs it gets when all of them know that (RestoreSteps).
	Later bool
	// MayGo is a cluster's word on which stored steps may go: those before the one that it returns. `full`: the
	// project's storage is. Nil: what is stored here decides alone.
	MayGo func(full bool) int64
	// Large leaves a file out of Restore, for `large`: it comes in another way (weights.go). Optional.
	Large func(RemoteFile) bool
	large []RemoteFile
	// The steps whose DONE is in storage.
	whole   map[int64]bool
	wholeMu sync.Mutex
	// Held while files DONE go up (clusterTeam.rewind).
	dones sync.Mutex
	// One push at a time: the timed sync and a save Krater asks for can overlap.
	mu sync.Mutex
	// What the push that runs now set out to upload, and how fast uploads go (limit.go).
	goingFiles, goingBytes atomic.Int64
	Speed                  *uploadSpeed
}

type fileStamp struct {
	size    int64
	modTime int64 // Unix nanoseconds
}

func stampOf(info fs.FileInfo) fileStamp {
	return fileStamp{info.Size(), info.ModTime().UnixNano()}
}

func NewSyncer(api *API, area, dir string, storage *http.Client) *Syncer {
	return &Syncer{API: api, Area: area, Dir: dir, Storage: storage, uploaded: map[string]fileStamp{}}
}

func (s *Syncer) files() tree {
	if s.Files == nil {
		return osTree{}
	}
	return s.Files
}

// Restore downloads every stored file that isn't already here at the same size (with Manifest: see restore).
func (s *Syncer) Restore(ctx context.Context) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.Manifest {
		return s.restore(ctx, false)
	}
	files, err := s.API.List(ctx, s.Area)
	if err != nil {
		return 0, err
	}
	if s.Steps {
		files = s.learn(files)
	}
	if s.Large != nil {
		s.large = nil
		files = slices.DeleteFunc(files, func(f RemoteFile) bool {
			if s.Large(f) {
				s.large = append(s.large, f)
				return true
			}
			return false
		})
	}
	return s.restoreFiles(ctx, files, false)
}

// notHere is the time in the stamp of a stored file that this machine doesn't have.
const notHere = -1

// learn notes which steps are stored. With Later it returns the files that aren't of a step.
func (s *Syncer) learn(files []RemoteFile) []RemoteFile {
	var others []RemoteFile
	for _, f := range files {
		n, file, ok := stepOf(f.Name)
		if ok && file == stepDone {
			s.storedStep(n, true)
		}
		if !ok || !s.Later {
			others = append(others, f)
		} else if _, known := s.uploaded[f.Name]; !known {
			s.uploaded[f.Name] = fileStamp{f.Size, notHere}
		}
	}
	return others
}

func (s *Syncer) storedStep(n int64, there bool) {
	s.wholeMu.Lock()
	defer s.wholeMu.Unlock()
	if s.whole == nil {
		s.whole = map[int64]bool{}
	}
	if there {
		s.whole[n] = true
	} else {
		delete(s.whole, n)
	}
}

func (s *Syncer) isStored(n int64) bool {
	s.wholeMu.Lock()
	defer s.wholeMu.Unlock()
	return s.whole[n]
}

// storedSteps are the newest finished steps in storage.
func (s *Syncer) storedSteps(most int) []int64 {
	s.wholeMu.Lock()
	defer s.wholeMu.Unlock()
	return sortedSteps(s.whole, most)
}

// RestoreSteps downloads one step from storage, or with nil all that are there. Each one's DONE comes last.
func (s *Syncer) RestoreSteps(ctx context.Context, only *int64) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	files, err := s.API.List(ctx, s.Area)
	if err != nil {
		return err
	}
	var rest, dones []RemoteFile
	for _, f := range files {
		n, file, ok := stepOf(f.Name)
		switch {
		case !ok || (only != nil && n != *only):
		case file == stepDone:
			dones = append(dones, f)
		default:
			rest = append(rest, f)
		}
	}
	if only != nil && len(dones) == 0 {
		return fmt.Errorf("step %d isn't in storage any more", *only)
	}
	for _, part := range [][]RemoteFile{rest, dones} {
		if _, err := s.restoreFiles(ctx, part, false); err != nil {
			return err
		}
	}
	return nil
}

// adopt is for a step that came from a machine: what storage has of it already needn't go up again. s.mu is held.
//
// Only when storage has all of it. Without a DONE the stored files can be of a run that was given up, and they have the
// same sizes as the ones here.
func (s *Syncer) adopt(step int64) {
	if !s.isStored(step) {
		return
	}
	for name, stamp := range s.uploaded {
		if n, _, ok := stepOf(name); !ok || n != step || stamp.modTime != notHere {
			continue
		}
		local, err := s.localPath(name)
		if err != nil {
			continue
		}
		if info, err := s.files().Stat(local); err == nil && info.Size() == stamp.size {
			s.uploaded[name] = stampOf(info)
		}
	}
}

// restoreFiles downloads each listed file that isn't here at the same size; with `onlyMissing`, only those not
// here at all.
//
// With StampPath, a file that is here is downloaded only when it is exactly as this machine last uploaded or
// restored it and storage now holds something else. Any other local file was written by the command on this machine
// since (the container restarted, as when Vast outbids an interruptible machine and resumes it), and is newer than
// the stored copy: it is kept, and left out of `uploaded` so that the next Push sends it. Without the stamps, a
// growing log of a different size was rolled back to the stored copy, and an overwritten checkpoint of the same size
// counted as uploaded.
func (s *Syncer) restoreFiles(ctx context.Context, files []RemoteFile, onlyMissing bool) (int, error) {
	recorded := s.loadStamps()
	var names []string
	var targets []pendingDownload
	kept := 0
	for _, f := range files {
		local, err := s.localPath(f.Name)
		if err != nil {
			logf("skipping stored file %q: %v", f.Name, err)
			continue
		}
		info, statErr := s.files().Stat(local)
		if statErr == nil && s.StampPath != "" && !onlyMissing {
			stamp := stampOf(info)
			prev, ok := recorded[f.Name]
			if !ok || prev != stamp {
				kept++
				continue
			}
			if prev.size == f.Size {
				s.uploaded[f.Name] = stamp
				continue
			}
		} else if statErr == nil && (onlyMissing || info.Size() == f.Size) {
			if info.Size() == f.Size {
				s.uploaded[f.Name] = stampOf(info)
			}
			continue
		}
		names = append(names, f.Name)
		targets = append(targets, pendingDownload{f.URL, local})
	}
	if kept > 0 {
		logf("kept %d %s files written here since they were last uploaded; they go up next", kept, s.Area)
	}
	defer s.saveStamps()
	restored := 0
	var firstErr error
	for i, err := range s.downloadAll(ctx, targets) {
		if err != nil {
			if firstErr == nil {
				firstErr = fmt.Errorf("restoring %s: %w", quoted(names[i]), err)
			}
			continue
		}
		if info, err := s.files().Stat(targets[i].local); err == nil {
			s.uploaded[names[i]] = stampOf(info)
		}
		restored++
	}
	return restored, firstErr
}

// transferWorkers is how many files go up or down at once. Small files are most of a workspace (a Python virtual
// environment is thousands), and each is a round trip to storage.
var transferWorkers = 16

// uploadBatch is how many uploads one call to Krater begins. Each call is a quota check over the whole project, so
// one per file was too slow; URLs last an hour, so a batch's are used well before they expire.
var uploadBatch = 250

// errStorageFull: Krater gave no upload for a file because the project's storage is full. The words are Krater's.
var errStorageFull = errors.New("")

type pendingUpload struct {
	name  string // stored name
	local string
	size  int64
}

type pendingDownload struct {
	url   string
	local string
}

// uploadAll uploads the files, beginning them a batch at a time and sending each batch's transferWorkers at a
// time. It returns each file's error (nil once stored) and the number of calls to Krater it made. `finished`, when
// not nil, is called as each file is done, with its index and error, one call at a time.
func (s *Syncer) uploadAll(ctx context.Context, files []pendingUpload, finished func(i int, err error)) ([]error, int) {
	errs := make([]error, len(files))
	var mu sync.Mutex
	report := func(i int, err error) {
		errs[i] = err
		if finished != nil {
			mu.Lock()
			defer mu.Unlock()
			finished(i, err)
		}
	}
	calls := 0
	for start := 0; start < len(files); start += uploadBatch {
		chunk := files[start:min(start+uploadBatch, len(files))]
		asks := make([]UploadAsk, len(chunk))
		for i, f := range chunk {
			asks[i] = UploadAsk{Name: f.name, Size: f.size}
		}
		calls++
		ups, err := s.API.BeginUploads(ctx, s.Area, asks)
		if err == nil && len(ups) != len(chunk) {
			err = fmt.Errorf("krater answered %d uploads for %d files", len(ups), len(chunk))
		}
		if err != nil {
			for i := range chunk {
				report(start+i, err)
			}
			var denied *ErrDenied
			if errors.As(err, &denied) {
				for i := start + len(chunk); i < len(files); i++ {
					report(i, err)
				}
				break
			}
			continue
		}
		parallel(len(chunk), func(i int) {
			up, f := ups[i], chunk[i]
			switch {
			case up.Error != "" && up.Full:
				report(start+i, fmt.Errorf("%w%s", errStorageFull, up.Error))
			case up.Error != "":
				report(start+i, errors.New(up.Error))
			case up.Name != f.name:
				report(start+i, fmt.Errorf("krater answered for %q", up.Name))
			default:
				report(start+i, s.send(ctx, f.name, f.local, f.size, &up.Upload))
			}
		})
	}
	return errs, calls
}

// downloadAll downloads the files transferWorkers at a time and returns each one's error.
func (s *Syncer) downloadAll(ctx context.Context, files []pendingDownload) []error {
	errs := make([]error, len(files))
	parallel(len(files), func(i int) {
		errs[i] = s.download(ctx, files[i].url, files[i].local)
	})
	return errs
}

// parallel calls fn(0) to fn(n-1), transferWorkers at a time, and returns when all have.
func parallel(n int, fn func(i int)) {
	work := make(chan int)
	var wg sync.WaitGroup
	for w := 0; w < min(transferWorkers, n); w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := range work {
				fn(i)
			}
		}()
	}
	for i := 0; i < n; i++ {
		work <- i
	}
	close(work)
	wg.Wait()
}

// Push uploads every file that changed since it was last uploaded. Files still being written may change again;
// the next push picks them up.
func (s *Syncer) Push(ctx context.Context) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.push(ctx)
}

// push is Push for a caller that holds mu.
func (s *Syncer) push(ctx context.Context) (int, error) {
	if s.Manifest {
		return s.pushWorkspace(ctx)
	}
	var names []string
	stamps := map[string]fileStamp{}
	still := map[string]fileStamp{}    // of `uploaded`, what is still there
	here := map[int64]bool{}           // the steps with files here: true when its DONE is stored as it is now
	finished := map[string]fileStamp{} // the DONE of each step
	seen := map[string]fileStamp{}     // with Rotation: everything here but folders
	walkErr := s.files().WalkDir(s.Dir, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			if os.IsNotExist(err) {
				return nil
			}
			return err
		}
		if d.IsDir() {
			return nil
		}
		rel, err := filepath.Rel(s.Dir, path)
		if err != nil {
			return nil
		}
		name := filepath.ToSlash(rel)
		if s.Rotation != nil {
			seen[name] = unsettled
		}
		if !d.Type().IsRegular() {
			return nil
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		if isPartial(name) {
			// Still being written (the usual pattern: write to a temporary name, then rename).
			return nil
		}
		stamp := stampOf(info)
		if s.Rotation != nil {
			seen[name] = stamp
		}
		n, file, ofStep := stepOf(name)
		if ofStep {
			here[n] = here[n]
			if file == stepDone {
				finished[name] = stamp
			}
		}
		if prev, ok := s.uploaded[name]; ok {
			still[name] = prev
			if prev == stamp {
				if ofStep && file == stepDone {
					here[n] = true
				}
				return nil
			}
		}
		names = append(names, name)
		stamps[name] = stamp
		return nil
	})
	if s.Steps {
		for name, stamp := range s.uploaded { // a step's file is known until it is gone from storage
			if _, _, ok := stepOf(name); ok {
				if _, is := still[name]; !is {
					still[name] = stamp
				}
			}
		}
	}
	if s.Rotation != nil {
		s.Rotation.saw(seen, s.uploaded, walkErr == nil)
	}
	if walkErr != nil && !errors.Is(walkErr, errPartWalked) {
		return 0, walkErr
	}
	if s.Files != nil {
		s.uploaded = still // else a job fills the memory with names it used once; a step's stay while they are stored
	}
	if len(names) > 0 && ctx.Err() != nil { // with nothing left to save, a cut-off changes nothing
		return 0, ctx.Err()
	}
	var firstErr error
	if s.Steps {
		// Half a step (one that the job writes again or deletes, or a broken fetch) must not spoil a whole one in storage.
		names = slices.DeleteFunc(names, func(name string) bool {
			n, file, ok := stepOf(name)
			_, whole := finished[strings.TrimSuffix(name, file)+stepDone]
			return ok && !whole && s.isStored(n)
		})
		var again []string
		names, again, firstErr = s.reopen(ctx, names)
		for _, name := range again {
			if stamp, ok := finished[name]; ok && !slices.Contains(names, name) {
				names, stamps[name] = append(names, name), stamp
			}
		}
	}
	// A DONE says that the rest of its folder is there. So these go up last, and each only when all of its folder did.
	// Another folder's failure doesn't count: with a full quota the newest step fails each time, and an older one that is
	// up must still be finished, so that the steps before it can go.
	sort.Slice(names, func(i, j int) bool {
		if a, b := goesLast(names[i]), goesLast(names[j]); a != b {
			return b
		}
		return names[i] < names[j]
	})
	last := slices.IndexFunc(names, goesLast)
	if last < 0 {
		last = len(names)
	}
	upload := func(names []string) []error {
		todo := make([]pendingUpload, 0, len(names))
		going := int64(0)
		for _, name := range names {
			local, _ := s.localPath(name) // from the walk: always inside the directory
			todo = append(todo, pendingUpload{name, local, stamps[name].size})
			going += stamps[name].size
		}
		s.goingFiles.Store(int64(len(todo)))
		s.goingBytes.Store(going)
		began := time.Now()
		errs, _ := s.uploadAll(ctx, todo, nil)
		if !slices.ContainsFunc(errs, func(err error) bool { return err != nil }) {
			s.Speed.note(going, time.Since(began))
		}
		return errs
	}
	errs := upload(names[:last])
	if last < len(names) && ctx.Err() == nil {
		stored := maps.Clone(s.uploaded) // as it is now
		for i, err := range errs {
			if err == nil {
				stored[names[i]] = stamps[names[i]]
			}
		}
		var missing, gone []string
		for i, err := range errs {
			if vanished(err) {
				gone = append(gone, names[i])
			} else if err != nil {
				missing = append(missing, names[i])
			}
		}
		s.dones.Lock()
		same := slices.DeleteFunc(slices.Clone(names[last:]), func(name string) bool {
			folder := strings.TrimSuffix(name, stepDone)
			if slices.ContainsFunc(missing, func(other string) bool { return strings.HasPrefix(other, folder) }) {
				return true
			}
			// One that was written again meanwhile speaks for files that aren't up yet.
			local, _ := s.localPath(name)
			info, err := s.files().Stat(local)
			if err != nil {
				return true // it was deleted
			}
			if stampOf(info) != stamps[name] || slices.ContainsFunc(gone, func(other string) bool { return strings.HasPrefix(other, folder) }) {
				err = errChanged
			} else if _, file, ok := stepOf(name); ok && file == stepDone {
				err = s.allStored(ctx, path.Dir(name), stored)
			}
			if err != nil && firstErr == nil {
				firstErr = fmt.Errorf("%s isn't finished in storage: %w", quoted(path.Dir(name)), oneLine(err))
			}
			return err != nil
		})
		names = append(names[:last:last], same...)
		sent := upload(same)
		errs = append(errs, sent...)
		for i, name := range same {
			if n, file, ok := stepOf(name); ok && file == stepDone && sent[i] == nil {
				s.storedStep(n, true)
				here[n] = true
			}
		}
		s.dones.Unlock()
	}
	names = names[:len(errs)]
	full := slices.ContainsFunc(errs, func(err error) bool { return errors.Is(err, errStorageFull) })
	pushed, failed := 0, 0
	for i, name := range names {
		if err := errs[i]; vanished(err) {
			continue // deleted or renamed since the walk: nothing to keep
		} else if err != nil {
			// Keep going: one refused file (the project's storage quota, say) mustn't stop the others.
			if ctx.Err() == nil && !errors.As(err, new(*noConnection)) {
				// Not when the caller cancelled it (the command ended mid-sync): the final push uploads it again. Nor
				// without a connection, which is the same for every file: the caller gets the first one's error.
				if failed++; failed <= maxFailureLines {
					logf("uploading %s failed: %v", quoted(name), oneLine(err))
				}
			}
			if firstErr == nil || (passing(err) && !passing(firstErr)) { // one that passes is worth another try soon
				firstErr = fmt.Errorf("uploading %s: %w", quoted(name), oneLine(err))
			}
			continue
		}
		s.uploaded[name] = stamps[name]
		pushed++
	}
	for name, stamp := range stamps { // failed, or held back
		if n, _, ok := stepOf(name); ok && s.uploaded[name] != stamp {
			here[n] = false // not all of it is stored
		}
	}
	if failed > maxFailureLines {
		logf("uploading %d more %s files failed", failed-maxFailureLines, s.Area)
	}
	// Also when something didn't go up: these make room for it.
	if s.Steps && walkErr == nil && ctx.Err() == nil {
		if given := s.stepsGiven(here, full); len(given) > 0 {
			if err := s.deleteStored(ctx, given); err == nil {
				for _, name := range given {
					delete(s.uploaded, name)
				}
				s.saveStamps()
			} else if ctx.Err() == nil {
				logf("deleting old checkpoints from storage failed: %v", oneLine(err)) // the next push tries again
			}
		}
	}
	if pushed > 0 {
		s.saveStamps()
	}
	if firstErr == nil {
		firstErr = walkErr // what the walk left out stays unsaved; the rest is up
	}
	return pushed, firstErr
}

// goesLast: a file DONE speaks for its folder. Deeper in a step's folder it is one of the files that the step's speaks for.
func goesLast(name string) bool {
	_, file, ok := stepOf(name)
	return path.Base(name) == stepDone && (!ok || file == stepDone)
}

// errChanged: a step isn't in storage as it is here now. The next push sends the rest.
var errChanged = errors.New("it changed while it was uploaded")

// reopen is for stored steps that were written again: a stored file of theirs changed, or a file came with a new DONE.
// Their DONE goes from storage before the first new file comes, else new and old files would pass for one step. A file
// that is only added to a finished step harms nothing. It returns the names that can go up now, and the DONEs that must
// go up again.
func (s *Syncer) reopen(ctx context.Context, names []string) (can, again []string, err error) {
	for _, name := range names {
		_, file, ok := stepOf(name)
		done := strings.TrimSuffix(name, file) + stepDone
		_, known := s.uploaded[name]
		if !ok || file == stepDone || (!known && !slices.Contains(names, done)) || slices.Contains(again, done) {
			continue
		}
		if _, known := s.uploaded[done]; known {
			again = append(again, done)
		}
	}
	if len(again) == 0 {
		return names, nil, nil
	}
	if err := s.deleteStored(ctx, again); err != nil {
		held := func(name string) bool {
			return slices.ContainsFunc(again, func(done string) bool { return strings.HasPrefix(name, strings.TrimSuffix(done, stepDone)) })
		}
		return slices.DeleteFunc(names, held), nil, fmt.Errorf("a step that was written again can't go up yet: %w", oneLine(err))
	}
	for _, done := range again {
		delete(s.uploaded, done)
	}
	return names, again, nil
}

// allStored looks at a step's folder once more before its DONE goes up: all of its files must be stored as they are here,
// and nothing else with them. `stored` is what storage has.
func (s *Syncer) allStored(ctx context.Context, folder string, stored map[string]fileStamp) error {
	local, err := s.localPath(folder)
	if err != nil {
		return err
	}
	list, err := stepFiles(s.files(), local)
	if err != nil {
		return err
	}
	is := map[string]bool{}
	for _, f := range list {
		name := folder + "/" + f.Name
		is[name] = true
		if f.Name != stepDone && stored[name] != (fileStamp{f.Size, f.Time}) {
			return errChanged
		}
	}
	if !s.Steps {
		return nil // only a cluster's machine may delete here
	}
	var others []string // of another save of this step
	for name := range stored {
		if strings.HasPrefix(name, folder+"/") && !is[name] {
			others = append(others, name)
		}
	}
	if len(others) == 0 {
		return nil
	}
	if err := s.deleteStored(ctx, others); err != nil {
		return err
	}
	for _, name := range others {
		delete(s.uploaded, name)
	}
	return nil
}

// stepsGiven are the stored files of the steps whose folder isn't here, before the newest step that is here and stored
// as it is. `here` has the steps with a folder, and says for each if all of it is stored. Of a cluster's steps only those
// go that no machine can need any more: this one doesn't know what the others have.
func (s *Syncer) stepsGiven(here map[int64]bool, full bool) []string {
	newest := int64(-1)
	for n, stored := range here {
		if stored {
			newest = max(newest, n)
		}
	}
	if s.MayGo != nil {
		newest = min(newest, s.MayGo(full))
	}
	var given []string
	for name := range s.uploaded {
		if n, _, ok := stepOf(name); ok && n < newest {
			if _, is := here[n]; !is {
				given = append(given, name)
			}
		}
	}
	return given
}

func (s *Syncer) deleteStored(ctx context.Context, names []string) error {
	// A folder's DONE goes first, so that what is left of it never passes for a whole step.
	slices.SortFunc(names, func(a, b string) int {
		if x, y := path.Base(a) == stepDone, path.Base(b) == stepDone; x != y {
			if x {
				return -1
			}
			return 1
		}
		return strings.Compare(a, b)
	})
	for batch := range slices.Chunk(names, deleteBatch) {
		for _, name := range batch { // before the call: it can work without an answer
			if n, file, ok := stepOf(name); ok && file == stepDone {
				s.storedStep(n, false)
			}
		}
		if err := s.API.Delete(ctx, s.Area, batch); err != nil {
			return err
		}
	}
	return nil
}

// maxFailureLines bounds what one push writes to the log about files that failed.
const maxFailureLines = 10

// quoted is a file's name for a line of the log: a job picks the names, and one with a line break could pass for a line
// of the runner's own.
func quoted(name string) string { return fmt.Sprintf("%q", truncate(name, 200)) }

// oneLine drops the path from a file error, for the same reason.
func oneLine(err error) error {
	var file *fs.PathError
	if errors.As(err, &file) {
		return fmt.Errorf("%s: %w", file.Op, file.Err)
	}
	return err
}

// loadStamps reads the stamps a Syncer with StampPath saved (on an earlier start on this machine); none without.
func (s *Syncer) loadStamps() map[string]fileStamp {
	out := map[string]fileStamp{}
	if s.StampPath == "" {
		return out
	}
	data, err := os.ReadFile(s.StampPath)
	if err != nil {
		if !os.IsNotExist(err) {
			logf("can't read %s: %v", s.StampPath, err)
		}
		return out
	}
	var saved map[string][2]int64 // name -> [size, modification time in Unix nanoseconds]
	if err := json.Unmarshal(data, &saved); err != nil {
		logf("ignoring %s: %v", s.StampPath, err)
		return out
	}
	for name, v := range saved {
		out[name] = fileStamp{v[0], v[1]}
	}
	return out
}

// saveStamps records `uploaded` at StampPath, by way of a temporary name so a restart never reads half a file.
// Failing only costs uploading those files again after a restart.
func (s *Syncer) saveStamps() {
	if s.StampPath == "" {
		return
	}
	saved := make(map[string][2]int64, len(s.uploaded))
	for name, st := range s.uploaded {
		saved[name] = [2]int64{st.size, st.modTime}
	}
	data, _ := json.Marshal(saved)
	tmp := s.StampPath + ".krater-partial"
	if err := os.WriteFile(tmp, data, 0o644); err != nil {
		logf("can't save %s: %v", s.StampPath, err)
		return
	}
	if err := os.Rename(tmp, s.StampPath); err != nil {
		logf("can't save %s: %v", s.StampPath, err)
	}
}

func (s *Syncer) localPath(name string) (string, error) {
	clean := filepath.Clean(filepath.FromSlash(name))
	if filepath.IsAbs(clean) || clean == "." || strings.HasPrefix(clean, ".."+string(filepath.Separator)) || clean == ".." {
		return "", fmt.Errorf("not a relative path")
	}
	return filepath.Join(s.Dir, clean), nil
}

func (s *Syncer) download(ctx context.Context, from, local string) error {
	if err := s.files().MkdirAll(filepath.Dir(local)); err != nil {
		return err
	}
	reqCtx, p, stop := watchStall(ctx)
	defer stop()
	req, err := http.NewRequestWithContext(reqCtx, http.MethodGet, from, nil)
	if err != nil {
		return err
	}
	resp, err := s.Storage.Do(req)
	if err != nil {
		return transferError(reqCtx, err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("storage answered %d", resp.StatusCode)
	}
	tmp := local + ".krater-partial"
	out, err := s.files().Create(tmp)
	if err != nil {
		return err
	}
	if _, err := io.Copy(out, progressReader{resp.Body, p, transfers.counter(s.Area, false)}); err != nil {
		out.Close()
		_ = s.files().Remove(tmp)
		return transferError(reqCtx, err)
	}
	if err := out.Close(); err != nil {
		return err
	}
	return s.files().Rename(tmp, local)
}

// uploadFile stores the local file `local` as `name`.
func (s *Syncer) uploadFile(ctx context.Context, name, local string, size int64) error {
	up, err := s.API.BeginUpload(ctx, s.Area, name, size)
	if err != nil {
		return err
	}
	return s.send(ctx, name, local, size, up)
}

// send uploads the file to the URLs Krater handed out for it, and finishes a multipart upload.
func (s *Syncer) send(ctx context.Context, name, local string, size int64, up *Upload) error {
	if up.URL != "" {
		_, err := s.put(ctx, up.URL, local, 0, size)
		return err
	}
	if up.PartBytes <= 0 || len(up.Parts) == 0 {
		return fmt.Errorf("krater sent no upload URL")
	}
	etags := make([]string, 0, len(up.Parts))
	for i, url := range up.Parts {
		offset := int64(i) * up.PartBytes
		length := up.PartBytes
		if offset+length > size {
			length = size - offset
		}
		etag, err := s.put(ctx, url, local, offset, length)
		if err != nil {
			return fmt.Errorf("part %d: %w", i+1, err)
		}
		etags = append(etags, etag)
	}
	return s.API.CompleteUpload(ctx, s.Area, name, up.UploadID, etags)
}

// putTries is how many times a PUT is tried when storage is briefly unavailable or rate-limits (429, 5xx), or the
// connection breaks or stalls on the way.
const putTries = 4

// stallTimeout abandons a transfer that has moved no bytes for this long, so that it is tried again (an upload) or
// fails (a download) instead of waiting forever: the storage client has no overall timeout, since a big part at a
// slow link takes as long as it takes.
var stallTimeout = 2 * time.Minute

// errStalled is the cause of a transfer abandoned by stallTimeout.
var errStalled = errors.New("no progress")

// progress records when a transfer last moved a byte.
type progress struct{ last atomic.Int64 }

func (p *progress) touch() { p.last.Store(time.Now().UnixNano()) }

// progressReader touches `p` on every read, and once more at the end of the body, so that the wait for storage's
// answer after the last byte counts from then. It adds the bytes to `count` (transfers.go) when there is one.
type progressReader struct {
	r     io.Reader
	p     *progress
	count *atomic.Uint64
}

func (r progressReader) Read(b []byte) (int, error) {
	n, err := r.r.Read(b)
	if n > 0 || err != nil {
		r.p.touch()
	}
	if n > 0 && r.count != nil {
		r.count.Add(uint64(n))
	}
	return n, err
}

// watchStall returns a context that ends with errStalled once `p` hasn't been touched for stallTimeout, and the
// function that stops watching.
func watchStall(ctx context.Context) (context.Context, *progress, func()) {
	ctx, cancel := context.WithCancelCause(ctx)
	p := &progress{}
	p.touch()
	stop := make(chan struct{})
	limit := stallTimeout // read here: the watcher may outlive the transfer by a tick
	go func() {
		ticker := time.NewTicker(max(limit/8, time.Millisecond))
		defer ticker.Stop()
		for {
			select {
			case <-stop:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				if time.Since(time.Unix(0, p.last.Load())) >= limit {
					cancel(errStalled)
					return
				}
			}
		}
	}()
	return ctx, p, func() {
		close(stop)
		cancel(nil)
	}
}

// transferError is a failed transfer's error for the log and for Krater. It says that a transfer was abandoned for
// making no progress, in place of the bare "context canceled", and leaves out the URL that Go's HTTP errors quote: a
// presigned one works for whoever reads it.
func transferError(ctx context.Context, err error) error {
	if err != nil && errors.Is(context.Cause(ctx), errStalled) {
		return fmt.Errorf("no progress for %s: %w", stallTimeout, errStalled)
	}
	var withURL *url.Error
	if errors.As(err, &withURL) {
		var none *noConnection
		if errors.As(err, &none) {
			return none
		}
		return &unanswered{withURL.Err}
	}
	return err
}

// unanswered is a request to storage that broke before an answer came.
type unanswered struct{ err error }

func (e *unanswered) Error() string { return "storage didn't answer: " + e.err.Error() }
func (e *unanswered) Unwrap() error { return e.err }

// put uploads `length` bytes of `local` from `offset` and returns the ETag storage answered with.
func (s *Syncer) put(ctx context.Context, url, local string, offset, length int64) (string, error) {
	wait := retryFirstWait / 4
	for try := 1; ; try++ {
		etag, status, err := s.putOnce(ctx, url, local, offset, length)
		// status 0: the request never got an answer (a broken or stalled connection, production 2026-12-12: an
		// HTTP/2 PROTOCOL_ERROR from the storage proxy halfway through a 60 MB part). Each try sends the part anew.
		retryable := status == 0 || status == http.StatusTooManyRequests || status >= 500
		if err == nil || try == putTries || !retryable || ctx.Err() != nil {
			return etag, err
		}
		if !errors.As(err, new(*noConnection)) { // the line says that once for all files
			logf("uploading to storage failed (%v); trying again", err)
		}
		select {
		case <-ctx.Done():
			return "", ctx.Err()
		case <-time.After(wait):
		}
		wait *= 2
	}
}

func (s *Syncer) putOnce(ctx context.Context, url, local string, offset, length int64) (string, int, error) {
	file, err := s.files().Open(local)
	if err != nil {
		// Not a storage error: trying again won't help (the file was deleted or renamed since the scan).
		return "", http.StatusBadRequest, err
	}
	defer file.Close()
	reqCtx, p, stop := watchStall(ctx)
	defer stop()
	sent := transfers.counter(s.Area, true)
	req, err := http.NewRequestWithContext(reqCtx, http.MethodPut, url, progressReader{io.NewSectionReader(file, offset, length), p, sent})
	if err != nil {
		return "", http.StatusBadRequest, err
	}
	req.ContentLength = length
	// With GetBody, Go's HTTP/2 client sends the body again itself when the server refuses a stream it may retry
	// (without it: "cannot retry err ... after Request.Body was written; define Request.GetBody").
	req.GetBody = func() (io.ReadCloser, error) {
		return io.NopCloser(progressReader{io.NewSectionReader(file, offset, length), p, sent}), nil
	}
	if length == 0 {
		// A length of 0 next to a body means "unknown" to Go's client, which then sends no Content-Length over HTTP/2.
		// Krater signs the length into the link, so storage refused every empty file with a 403.
		req.Body, req.GetBody = http.NoBody, nil
	}
	resp, err := s.Storage.Do(req)
	if err != nil {
		return "", 0, transferError(reqCtx, err)
	}
	defer resp.Body.Close()
	io.Copy(io.Discard, io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode/100 != 2 {
		return "", resp.StatusCode, &answerError{resp.StatusCode, fmt.Sprintf("storage answered %d", resp.StatusCode)}
	}
	return resp.Header.Get("ETag"), resp.StatusCode, nil
}

// vanished reports whether an upload failed because its file was gone by the time it was opened: deleted or renamed
// since the scan. Installers write that way (production 2026-12-12: pip's `.name.so.ynXfNK`, renamed into place
// while the save ran), and each such file failed the whole save.
func vanished(err error) bool {
	return err != nil && errors.Is(err, fs.ErrNotExist)
}

func isPartial(name string) bool {
	for _, suffix := range []string{".tmp", ".partial", ".krater-partial"} {
		if strings.HasSuffix(name, suffix) {
			return true
		}
	}
	return false
}
