package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

// Each machine has a token of its own (docs/compute/partner.md "Tokens"). The agent makes it, keeps it in its folder,
// and sends Krater its sum, signed in with the site's token. From then on the site's token doesn't work for this machine.

// What Krater says to a machine that asks for its token (krater/partner/machine_tokens.py).
const (
	tokenAssigned  = "assigned"  // it works from now on
	tokenWaiting   = "waiting"   // an admin must approve it
	tokenCancelled = "cancelled" // an admin cancelled this one: make another
	tokenTaken     = "taken"     // Krater knows this machine with another token
)

var ownToken = regexp.MustCompile(`^[0-9a-f]{64}$`)

func (a *Agent) tokenPath(m *machine) string { return filepath.Join(a.State, "tokens", m.ID) }

// findTokens reads each machine's token, or makes it. One that is there and can't be read is an error: with a new one
// the machine would wait for an admin, and nobody would know why.
func (a *Agent) findTokens() error {
	for _, m := range a.machines {
		data, err := os.ReadFile(a.tokenPath(m))
		if errors.Is(err, os.ErrNotExist) {
			if err := a.newToken(m); err != nil {
				return err
			}
			continue
		}
		if err != nil {
			return fmt.Errorf("the token of %s can't be read: %w", m.ID, err)
		}
		if m.token = strings.TrimSpace(string(data)); !ownToken.MatchString(m.token) {
			return fmt.Errorf("the file with the token of %s holds something else: %s", m.ID, a.tokenPath(m))
		}
	}
	return nil
}

// newToken is on the disk before Krater hears of it: a machine that forgot its token would need an admin.
func (a *Agent) newToken(m *machine) error {
	raw := make([]byte, 32)
	if _, err := rand.Read(raw); err != nil {
		return err
	}
	token := hex.EncodeToString(raw)
	if err := writeFile(a.tokenPath(m), []byte(token+"\n")); err != nil {
		return fmt.Errorf("the token of %s can't be kept: %w", m.ID, err)
	}
	m.token = token
	return nil
}

func tokenSum(token string) string {
	sum := sha256.Sum256([]byte(token))
	return hex.EncodeToString(sum[:])
}

// fingerprint is what an admin compares with Krater's page before approving the machine. It says nothing about the token.
func fingerprint(token string) string {
	sum := tokenSum(token)
	return sum[0:4] + " " + sum[4:8] + " " + sum[8:12] + " " + sum[12:16]
}

// answered is what Krater said to one request.
type answered struct {
	status int
	header http.Header
	text   []byte
	at     time.Time
}

func (r answered) refused() bool {
	return r.status == http.StatusForbidden || r.status == http.StatusUnauthorized
}

// report sends the machine's report and returns the answer: with the machine's own token, or with the site's while Krater
// has no token for the machine. All of it is in one turn, because a machine that waits a few minutes loses its jobs.
func (a *Agent) report(ctx context.Context, m *machine, r pollRequest) (answered, error) {
	if !m.onSiteToken {
		if answer, err := a.send(ctx, "poll", m.token, r); err != nil || !answer.refused() {
			return answer, err
		}
	}
	state, answer, err := a.askForToken(ctx, m, r)
	if state == tokenCancelled {
		logf("%s: an admin of Krater cancelled this machine's token. It makes another one", m.ID)
		if err := a.newToken(m); err != nil {
			return answered{}, err
		}
		state, answer, err = a.askForToken(ctx, m, r)
	}
	if state == "" && !(err == nil && (answer.status == http.StatusNotFound || answer.status == http.StatusMethodNotAllowed)) {
		// The question failed. That must not cost a machine its jobs while the site's token still works for it. The next
		// turn begins with its own token again.
		return a.send(ctx, "poll", a.Token, r)
	}
	switch state {
	case tokenAssigned:
		m.onSiteToken = false
		m.say("%s: this machine has a token of its own, with the fingerprint %s", m.ID, fingerprint(m.token))
		return a.send(ctx, "poll", m.token, r)
	case tokenWaiting:
		m.say("%s: THIS MACHINE WAITS FOR AN ADMIN OF KRATER and gets no jobs until then. The fingerprint of its token, to compare: %s",
			m.ID, fingerprint(m.token))
	case tokenTaken:
		m.say("%s: KRATER KNOWS THIS MACHINE WITH ANOTHER TOKEN than the one here. If nobody else should have it, an admin of Krater must cancel it. The fingerprint of the one here: %s",
			m.ID, fingerprint(m.token))
	case "":
		m.say("%s: this Krater has no tokens for machines yet: using the site's", m.ID)
	default:
		return answered{}, errors.New("Krater's answer about this machine's token is one that this agent doesn't know")
	}
	m.onSiteToken = true
	return a.send(ctx, "poll", a.Token, r)
}

// askForToken returns Krater's word, or the answer that holds none.
func (a *Agent) askForToken(ctx context.Context, m *machine, r pollRequest) (string, answered, error) {
	answer, err := a.send(ctx, "token", a.Token, struct {
		pollRequest
		TokenSHA256 string `json:"token_sha256"`
	}{r, tokenSum(m.token)})
	if err != nil || answer.status != http.StatusOK {
		return "", answer, err
	}
	var said struct {
		State string `json:"state"`
	}
	if json.Unmarshal(answer.text, &said) != nil || said.State == "" {
		return "", answer, errors.New("Krater's answer about this machine's token can't be read")
	}
	return said.State, answer, nil
}

// say logs what changed about the machine's token, and not the same at each poll.
func (m *machine) say(format string, args ...any) {
	if text := fmt.Sprintf(format, args...); text != m.said {
		m.said = text
		logf("%s", text)
	}
}
