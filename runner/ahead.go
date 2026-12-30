package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"slices"
	"time"
)

// aheadFiles are what Krater wants here before a job needs it: images, and one model for each machine. Under Agent.mu.
type aheadFiles struct {
	wanted map[string][]aheadItem // by machine, from Krater's latest answer to it
	coming string                 // the key of the one that is on its way
	stop   context.CancelFunc
	failed map[string]time.Time // no new try before
	models map[string]time.Time // when they were all here
}

type aheadItem struct {
	key   string
	what  string // for the log
	sif   *SIF
	model *aheadModel
	token string // of the machine that Krater told
	// Whose shared folder a model goes to; blank: the machine's store.
	project string
}

// aheadModel is a model that a waiting job of the project needs. The addresses last an hour, and each answer has new ones.
type aheadModel struct {
	ID       string            `json:"id"`
	Project  string            `json:"project"`
	Manifest string            `json:"manifest"`
	Files    map[string]string `json:"files"`
	Shares   bool              `json:"shares"` // the site's machines pass its files on
	Public   bool              `json:"public"` // it goes into the machine's store, for any project
}

type closingKeeper interface {
	fileKeeper
	Close()
}

var (
	// aheadAgain is the wait after one that didn't come or had no room.
	aheadAgain = 10 * time.Minute
	// aheadModelAgain is when a model that was here is looked at again. That reads all of it.
	aheadModelAgain = 6 * time.Hour
)

// fetchAhead takes what Krater's answer to the machine wants. Without a machine, all is off.
func (a *Agent) fetchAhead(m *machine, images []SIF, model *aheadModel) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if m == nil {
		a.ahead.wanted = nil
	} else {
		if a.ahead.wanted == nil {
			a.ahead.wanted = map[string][]aheadItem{}
		}
		var items []aheadItem
		for _, sif := range images[:min(len(images), maxImages)] {
			if sha256Hex.MatchString(sif.SHA256) && sif.Bytes > 0 && sif.Bytes <= biggestImage {
				items = append(items, aheadItem{key: sif.SHA256, what: "an image", sif: &sif, token: m.token})
			}
		}
		if model != nil && uuidPattern.MatchString(model.ID) && uuidPattern.MatchString(model.Project) && a.Config.SharedGB > 0 {
			item := aheadItem{key: model.Project + "/" + model.ID, what: "a model", model: model, token: m.token, project: model.Project}
			if model.Public && a.models != nil {
				item.key, item.project = "store/"+model.ID, ""
			}
			items = append(items, item)
		}
		a.ahead.wanted[m.ID] = items
	}
	a.lookAhead()
}

// lookAhead starts a download, or stops the one that runs: there is one at a time, and none while the partner uses the
// machine or a job gets ready, which it could take the network and the room from. What came so far stays for the next
// try, also for a job's own. a.mu is held.
func (a *Agent) lookAhead() {
	getsReady := false
	for _, j := range a.jobs {
		getsReady = getsReady || (!j.gone && j.phase == phaseStarting)
	}
	var wanted []aheadItem
	if a.busy == "" && !getsReady {
		for _, m := range a.machines {
			wanted = append(wanted, a.ahead.wanted[m.ID]...)
		}
	}
	if a.ahead.coming != "" {
		if !slices.ContainsFunc(wanted, func(each aheadItem) bool { return each.key == a.ahead.coming }) {
			a.ahead.stop()
		}
		return
	}
	here := a.images.Names(1 << 20)
	for _, item := range wanted {
		if time.Now().Before(a.ahead.failed[item.key]) || (item.sif != nil && slices.Contains(here, item.key)) ||
			(item.model != nil && (a.full[item.project] || time.Since(a.ahead.models[item.key]) < aheadModelAgain)) {
			continue
		}
		ctx, stop := context.WithCancel(context.Background())
		a.ahead.coming, a.ahead.stop = item.key, stop
		if item.project != "" {
			a.sharedUse.change(item.project)
		}
		go a.getAhead(ctx, item)
		return
	}
}

func (a *Agent) getAhead(ctx context.Context, item aheadItem) {
	began := time.Now()
	var bytes int64
	var err error
	if item.sif != nil {
		latest := func() SIF { return *a.latestAhead(item).sif }
		bytes, err = item.sif.Bytes, a.images.Ahead(ctx, latest, a.askImage(item.token))
	} else {
		bytes, err = a.modelAhead(ctx, item)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	remember := func(in *map[string]time.Time, at time.Time) {
		if *in == nil || len(*in) > 1000 {
			*in = map[string]time.Time{}
		}
		(*in)[item.key] = at
	}
	switch {
	case err == nil:
		logf("%s that a job may need soon is here (%d MB in %s)", item.what, bytes>>20, time.Since(began).Round(time.Second))
		if item.model != nil {
			remember(&a.ahead.models, time.Now())
		}
	case ctx.Err() != nil: // it goes on from there
	default:
		if errors.Is(err, errNoRoom) || errors.Is(err, errNotKept) {
			logf("no room for %s that a job may need soon", item.what)
		} else {
			logf("%s that a job may need soon didn't come: %v", item.what, withoutURL(err))
		}
		remember(&a.ahead.failed, time.Now().Add(aheadAgain))
	}
	a.ahead.stop()
	a.ahead.coming = ""
	a.forgetWritten()
	a.lookAhead()
	if item.project != "" {
		go a.countShared(item.project)
	}
}

// latestAhead is the item as Krater's latest answer has it, with fresh addresses.
func (a *Agent) latestAhead(item aheadItem) aheadItem {
	a.mu.Lock()
	defer a.mu.Unlock()
	for _, items := range a.ahead.wanted {
		for _, each := range items {
			if each.key == item.key {
				return each
			}
		}
	}
	return item
}

// askImage asks Krater where the machine with this token gets an image from. Nil while nobody here passes files on.
func (a *Agent) askImage(token string) askImage {
	if !a.share.on() {
		return nil
	}
	return func(ctx context.Context, sha string, failed []string) (from siteAnswer, err error) {
		err = a.ask(ctx, "source", token, imageAsk{Image: sha, Failed: failed}, &from)
		return from, err
	}
}

type imageAsk struct {
	Image  string   `json:"image"`
	Failed []string `json:"failed"`
}

// askSource asks Krater where this machine gets a model's file from.
func (a *Agent) askSource(ctx context.Context, token string, q siteAsk) (from siteAnswer, err error) {
	err = a.ask(ctx, "source", token, q, &from)
	return from, err
}

// askParts asks Krater for the stored parts of one.
func (a *Agent) askParts(ctx context.Context, token string, q partsAsk) (parts partsAnswer, err error) {
	err = a.ask(ctx, "parts", token, q, &parts)
	return parts, err
}

func (a *Agent) ask(ctx context.Context, path, token string, q, out any) error {
	answer, err := a.send(ctx, path, token, q)
	if err == nil && answer.status != http.StatusOK {
		err = fmt.Errorf("Krater answered %d", answer.status)
	}
	if err == nil {
		err = json.Unmarshal(answer.text, out)
	}
	return err
}

// modelAhead brings the model's large files to the machine's store or the project's shared folder, where the job's runner looks for them
// (keep_linux.go), and returns their size. The small ones come with the job.
func (a *Agent) modelAhead(ctx context.Context, item aheadItem) (int64, error) {
	data, err := (&Syncer{Storage: a.HTTP, Area: "models"}).fetch(ctx, item.model.Manifest)
	if err != nil {
		return 0, err
	}
	var said modelManifest
	if err := json.Unmarshal(data, &said); err != nil {
		return 0, errors.New("the model's list of files can't be read")
	}
	folder, most := a.modelsAt, a.modelsBytes()
	if item.project != "" {
		most = a.Config.SharedGB << 30 / 10 * 8
		if folder, err = a.shared.Folder(item.project); err != nil {
			return 0, err
		}
	}
	spare := func() int64 {
		free, err := a.Host.Free(folder)
		if err != nil {
			return 0
		}
		return free - a.keepFree()
	}
	keep, err := openKeep(folder, most, spare)
	if err != nil {
		return 0, err
	}
	defer keep.Close()
	urls := &storedURLs{ask: func(context.Context) (map[string]string, error) { return a.latestAhead(item).model.Files, nil }}
	l := newLoader(a.HTTP, nil, keep, urls, "models")
	if item.model.Shares {
		l.site = &site{ask: func(ctx context.Context, q siteAsk) (siteAnswer, error) { return a.askSource(ctx, item.token, q) }}
	}
	l.parts = newStoredParts(func(ctx context.Context, q partsAsk) (partsAnswer, error) { return a.askParts(ctx, item.token, q) })
	var files []largeFile
	var ids []string
	var total int64
	for _, p := range said.Files {
		f, err := p.in("")
		if err != nil {
			return 0, err
		}
		if f.size() >= keepFrom {
			files, ids, total = append(files, f), append(ids, f.ID), total+f.size()
		}
	}
	if err := keep.Use(ids); err != nil {
		return 0, err
	}
	for _, f := range files { // one after the other: the machine's jobs use the network too
		fill := l.fill(ctx, f, l.fromBest(f), fileWindow, &l.stats.stored)
		_, err := keep.Get(ctx, f, fill)
		if errors.Is(err, errDamagedFile) {
			keep.Drop(f.ID)
			_, err = keep.Get(ctx, f, fill)
		}
		if err != nil {
			return 0, err
		}
	}
	return total, nil
}
