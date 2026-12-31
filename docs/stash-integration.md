# Stash integration

Stash ([patchworklabsorg/stash](https://github.com/patchworklabsorg/stash)) is the Patchwork Labs archive. It takes a
URL and keeps a durable copy of what was at that URL: a web page, a repository, a document, a video. Krater asks Stash
to archive every link of the project a team gives it (the repository, the demo, slides and other links, the links in
the write-up and in progress updates), so a reviewer can see what was submitted after the member changes or deletes it.
While a project is approved, Krater also asks Stash to follow its repository, so Stash archives it again on a
schedule and a reviewer can see how the project grew ("Following the repository").

The contract is Stash's `docs/api.md`. The `stash` scope is a Weave `client_credentials` scope on the Krater app.

## How it works

```mermaid
sequenceDiagram
  participant M as Member
  participant S as Krater service
  participant DB as Postgres (stash_archives)
  participant Wk as Krater worker
  participant W as Weave
  participant St as Stash
  M->>S: submit the proposal or the completion
  S->>DB: the submission + one pending row per link (one transaction)
  S-->>M: "Submitted for review" (archiving is never on this path)
  Wk->>DB: SELECT next pending row FOR UPDATE SKIP LOCKED
  Wk->>W: POST /oauth/token (client_credentials, scope=stash), cached
  W-->>Wk: access_token
  Wk->>St: POST /api/v1/archives (Bearer access_token)
  St-->>Wk: 201 new / 200 known / 422 / 503 / ...
  Wk->>DB: archived (id, page_url, status), retry later, or failed; commit
  Wk->>St: GET /api/v1/archives/{id} until the status is final
```

1. A member submits a proposal, an amendment or a completion. In the same transaction, `projects.submit` and
   `projects.submit_completion` call `krater.services.stash_archives.sync_project`. A progress update or a top-up
   request calls `stash_archives.sync_update` in the transaction that posts it.
2. `sync_project` adds a pending `stash_archives` row for each submitted link the project has no row for yet. If the
   transaction rolls back, the rows go too. The member's request never waits on Stash to archive, and a submission
   never fails because Stash is down. The one call a request makes is the access check below, and it fails open.
3. The worker task `stash_archive` runs every minute. A web action that commits also defers `stash_archive_now`, so a
   request usually reaches Stash in seconds.
4. The sender (`krater.stash.sender`) asks Stash to archive each due row, oldest first, one row for each transaction.
   Then it reads back the archives Stash is still working on, so the project page shows their status.
5. The project page shows reviewers and admins a link to each archive's Stash page, with its status.

Code map:

| Code | Job |
| --- | --- |
| `krater.models.StashArchive` | The `stash_archives` table: one row per project and URL, in `seq` order |
| `krater.services.stash_archives` | Which links of a submission or an update get a row, the backfill, and what the page says about each |
| `krater.backfill_stash_archives` | The one-off command that runs the backfill |
| `krater.backfill_stash_follows` | The one-off command that starts the follows of projects approved before this release |
| `krater.repair_stash_links` | The one-off command that repairs links to `localhost:3000` ("Links to localhost") |
| `krater.models.StashFollow` | The `stash_follows` table: one row per project and followed URL |
| `krater.models.StashLastArchive` | The `stash_last_archives` table: one row for each stop of a follow ("The last archive") |
| `krater.models.StashOutputArchive` | The `stash_output_archives` table: one row for each update and published work it lists |
| `krater.services.stash_follows` | When a follow starts, renews and stops, and what the page says about it |
| `krater.stash.client` | `POST {KRATER_STASH_URL}/api/v1/archives`, `GET .../archives/{id}`, `GET .../api/v1/access`, `POST .../follows`, `GET` and `DELETE .../follows/{id}`, and `PUT` and `DELETE .../results/{project id}`. The only code that knows Stash's URLs |
| `krater.stash.access` | `AccessChecker`: the fail-open access check of one request |
| `krater.services.repo_access` | Which link the access check asks about, and the field error it gives |
| `krater.stash.sender` | Order, locks, retries, backoff and the status refresh. Each run also runs `krater.stash.follows` |
| `krater.stash.follows` | Sends the follows' actions and reads the running follows back |
| `krater.stash.results` | Sends and removes the staff-only record of a completed project's results ([result-archive.md](compute/result-archive.md#the-record-in-stash)) |
| `krater.web.routers.stash_events` | `POST /stash/events`: checks the signature, keeps the event and answers |
| `krater.stash.signature` | The HMAC and timestamp check of an event |
| `krater.services.stash_events`, `krater.models.StashEvent` | Which events count, the repeats, and which rows an event makes due |
| `krater.weave` (`WeaveClient.stash_token`) | The client_credentials token with the `stash` scope |
| `krater.worker.app` | `stash_archive` (every minute) and `stash_archive_now` (the kick after a commit) |

## The access check at submit

Stash reads private GitHub repositories as pwlbot ([github.com/pwlbot](https://github.com/pwlbot)), Patchwork
Labs' GitHub account. A team that links a private repository must invite pwlbot to it with read access, or Stash
keeps only a sign-in wall. So Krater asks Stash before it takes the link (Stash's `docs/api.md`, "Check access
first"). Krater has no GitHub token of its own.

- **What.** The project's repository link (`repo_url`), when its host is `github.com`. Other links are not checked:
  they are often other people's work, and the team can't invite pwlbot there.
- **When.** When the team submits a proposal, an amendment or a completion, and only when the submit could go
  through (`projects.may_submit`: the person is on the team, there is an unsubmitted draft, and the status allows
  it). So a refused or repeated post spends none of Stash's 20 checks a minute per token, which share the token's
  limit of 120 a minute with the worker. The route asks before it locks the project row. An `async` route runs the
  call in the thread pool, so it never holds the event loop. Saving a draft is never checked: a draft can hold a
  repository the team hasn't shared yet.
- **The call.** `GET {KRATER_STASH_URL}/api/v1/access?url=<repo_url>` with the same `stash` token as the archive
  requests (`WeaveClient.stash_token`, cached). The web process gets the token the same way as the worker: it has
  the same `KRATER_WEAVE_CLIENT_ID` and `KRATER_WEAVE_CLIENT_SECRET`.
- **`needs_access`.** GitHub answered 404 to pwlbot: the repository is private and pwlbot can't read it, or it
  doesn't exist (GitHub answers the same for both). Krater refuses the submission, keeps the draft, and shows on
  the repository field: "Krater can't read this repository. If it is private, invite pwlbot
  (https://github.com/pwlbot) to it with read access, then submit again (it can take up to a minute to count). If
  not, check the URL." The message at the top of the page names the link. After "Save and submit for review" the
  page redirects to the edit page, and the session carries the field error there once, so Krater doesn't ask Stash
  again. Stash accepts pwlbot's pending invitation itself, so the team only invites and submits again. Stash keeps
  a `needs_access` answer for 30 seconds (and a `readable` one for 10 minutes), so an invitation can take that long
  to count. When Stash has no GitHub token (`bot` is `null`), the message says to make the repository public
  instead, and doesn't name pwlbot. Krater uses its own words, not Stash's `hint`.
- **`readable`, `not_checked`.** Krater takes the link.
- **Fail open.** Krater takes the link unchecked when `KRATER_STASH_URL` is blank, Weave gives no token, Stash
  doesn't connect within 3 seconds or answer within `KRATER_STASH_ACCESS_TIMEOUT_SECONDS`, Stash answers anything
  but `200` (a `5xx`, a `429`, a `401` ...), or anything else goes wrong in the check. A timeout is not a refusal.
  It logs a warning without the token. A submission never fails because Stash or GitHub is down;
  the archive tells the team later. In stub mode a real Stash refuses the fake token, so the check takes the link.

## What Krater sends

Krater archives the project's links in a submission, and every link of a progress update:

| Source | Where the link is | When |
| --- | --- | --- |
| `repo_url` | `projects.repo_url` | The first submission that carries it: a proposal, a resubmission after changes, an amendment, a completion |
| `demo_url` | `project_revisions.demo_url` of a completion revision | When the completion is submitted |
| `links` | `project_revisions.links`: the form's "Other links" (slides, a paper, a video), one per line, 10 at most | The first submission that carries it. They carry to the next draft, as the other answers do |
| `write_up` | Each absolute `http(s)` link written in the write-up, plain or Markdown | The first submission that carries it |
| `update` | Each link in a progress update's text or a top-up's reason | When the update is posted |
| `output` | `project_updates.links`: the update form's "Published work" (a dataset, a model, a demo), one per line, 10 at most | Each time an update lists it |

Published work changes while the project runs, so it has a table of its own (`stash_output_archives`), with one row for
each update and URL. An update that lists a link again asks for a new archive (`reference.submission` is
`<project id>/update/<update id>`). Stash shares the files that did not change. A link that is in the update's text too
gets this row only. Under Progress updates the project page
tells the team which published work Stash couldn't copy for a reason it can act on (private, dead, on a private network,
too large, or refused), for 30 days after the update that listed it.

The fields (`repo_url`, `demo_url`, `links`) always count. A link with a user name or password in it
(`https://user:token@host/`) is refused in a field and left out of text, so Stash never keeps the secret. Krater takes at most 25 links from the text of one
revision or one update (`stash_archives.MAX_TEXT_LINKS`), so a write-up full of citations can't flood Stash. A link
is archived once per project: the first source that carries it names the row. Relative links, such as the images
Krater hosts for a write-up, are Krater's own and get no copy.

The links in the other answers (`summary`, `experience`, `affiliation_detail`, `compute_use`, `training_data`,
`open_source_obstacles`) get no archive: they point at a member's earlier projects, a contest, a dataset and other
outside sources, not at the project. Rows Krater added for them before this rule stay, with their archives.

A draft's links wait until the draft is submitted, so a reviewer sees archives of what was actually sent in. A
resubmission with a new link adds a row; the old row and its archive stay. When a project is withdrawn,
its rows that Stash hasn't been asked about yet become `skipped`: nobody reviews a withdrawn project, so its links
need no copy. Archives Stash already has stay.

The request body:

```json
{
  "url": "https://github.com/someone/project",
  "note": "Ganymede project 'Rover' (repo_url, <Project.id>). Team: PWL5A1B2C3D4, PWL9F8E7D6C5.",
  "reference": {
    "patch": "ganymede",
    "submission": "<Project.id>/<ProjectRevision.id that carried the link>",
    "project": "<the Krater Project.id>",
    "project_title": "Rover",
    "revision": "<the ProjectRevision.id that carried the link>",
    "source": "repo_url",
    "submitter": "PWL5A1B2C3D4",
    "team": "PWL5A1B2C3D4 PWL9F8E7D6C5",
    "project_url": "{KRATER_BASE_URL}/projects/<Project.id>"
  }
}
```

`reference.submission` is the Krater `Project.id` and the revision that carried the link; `reference.project` is
the `Project.id` alone, the same id Quilt knows the submission by (`external_id` in `docs/quilt-integration.md`).
Stash is idempotent on the same submission and URL: a second request answers `200` with the first archive, so a
retry never makes a second copy, and a newer revision with the same link gets a new archive (see "What the team
sees"). A link from an update has no revision: its `submission` is the `Project.id` alone and its `revision` is
empty. The note and the reference name the project's title and its team, the lead first, then the members who
accepted, by Patchwork ID only (`docs/weave-integration.md` "Member data"). The note also carries the project id
(the title cut to 200 characters, so the team always fits). Stash's search matches the note, so a search for a
project's title, its id or a member's Patchwork ID finds every archive of it; Stash's own `Archive.matching` also
matches the reference's values from its commit 28d85a2 on.

## Delivery

- **One row per transaction, in `seq` order.** The sender takes each row with `SELECT ... FOR UPDATE SKIP LOCKED`,
  so two workers never ask for the same URL twice.
- **Token.** The sender gets one token for each run from `WeaveClient.stash_token`. Weave's answer is cached until
  30 seconds before it expires. If Weave can't give a token, the run stops and no row changes.

What each answer to `POST /api/v1/archives` does:

| Stash answers | Row state | What happens |
| --- | --- | --- |
| `201` (new), `200` (the same submission and URL again) | `archived` | `archive_id`, `page_url` and `archive_status` are set from the body |
| `5xx`, `503 weave_unavailable`, no answer | `pending` | Retry with backoff |
| `429 rate_limited` | `pending` | Wait `Retry-After` (a minute without it). No attempt is counted. The run stops: the limit is per token, so the rest of the run would get it too |
| `401` | `pending` | Retry with backoff. Krater drops its cached token. The run stops and logs a configuration error |
| `403`, or another unexpected status such as `404` | `pending` | Retry with backoff. The run stops and logs a configuration error |
| `422` (not an `http(s)` URL, or too long), `413` | `failed` | No retry. The page shows "Not archivable" |

The backoff is 30 seconds after the first failed attempt, then twice as long each time, up to 1 hour
(`next_attempt_at`). Each attempt sets `attempts`, `last_status` and `last_error`; the first one sets
`first_attempted_at`, for the backlog alert.

One run makes at most `KRATER_STASH_BATCH_SIZE` requests and as many status reads: 60 with the default, so a kicked
run in the same minute as the periodic one stays under Stash's limit of 120 requests a minute per token.

### The status refresh

Stash archives in the background: an archive starts `queued`, then `running`, and ends `done`, `partial` (some
captures failed) or `failed`. After the requests, each run reads back the archives that are not final yet, least
recently looked at first, and at most `KRATER_STASH_BATCH_SIZE` of them. A row is read again only after a minute
without a change, so a run never re-reads what it just created, and one slow archive never holds the others. Only
one run goes at a time (`STASH_RUN_LOCK`), and no lock on a row is held while Stash answers a read. A `404 not_found`
means an admin deleted the archive in Stash: the row's status becomes `missing`, which is final, and the page says
"Archive removed". A `429` ends the reads for this run; the next run carries on.

## Events from Stash

The polls work without anything from Stash, but they are late: up to a minute for an archive, up to an hour for a
follow, and never for an archive that ran again after it was final. So Stash can also tell Krater at once (Stash's
`docs/api.md`, "Events"): it posts a signed event to `POST /stash/events` on the portal.

An event is a hint. It says which archive or follow changed, and Krater then reads that one back from Stash with the
code of the poll. Krater takes no state from the event itself, so one that is late, repeated, out of order or lost does
no harm, and there is one way state enters Krater.

1. The portal checks the request (the table below), keeps the event's id, type and the ids it names in `stash_events`,
   answers `204`, and defers `stash_archive_now`. It waits for no archive or follow row and never calls Stash.
2. The worker's run, before its reads, sets `refresh_due_at` on the `stash_archives`, `stash_last_archives`, `stash_output_archives` and
   `stash_follows` rows with those ids. If the kick was lost, the run of the next minute does it.
3. The same run reads the due rows with its other reads, in the same budget. A due archive is read also when its status
   is final, and a due follow also when it stopped. When Stash answers `200` or `404 not_found`, the row is no longer
   due. After another answer the row is due again in 5 minutes (after a `429`, at the next run).

| Event | What Krater reads back |
| --- | --- |
| `archive.finished` | The archive, and its follow when a follow made it. An archive that ran again shows its new status and problem |
| `follow.archived` | The follow: its archive count and last archive |
| `follow.history_rewritten` | The follow. Krater doesn't show the rewrite; Stash's timeline does |
| `follow.stopped` | The follow: its state and `stop_reason` |

Krater keeps no row for an archive that a follow made, only the follow's count and its newest archive. An event that
names nothing Krater knows gets a `204` and a line in the worker's log.

| The request | Answer |
| --- | --- |
| `KRATER_STASH_EVENTS_SECRET` is blank | `404` |
| The body is over 64 KB | `413` |
| No signature, a wrong one, or a timestamp more than 5 minutes from now | `401`, without a reason |
| Signed, but not an event (no JSON object, no `id` or no `type`) | `400` |
| An event Krater has already, or an unknown `type` | `204`, and nothing else happens |
| A new event | `204` |

The signature is the only authentication: no session and no CSRF token. A handled event stays 7 days, to drop repeats;
Stash gives up on an event after about a day. The general limit of 120 posts a minute for each address holds here too:
Stash tries a `429` again later.

## What reviewers see

The project page lists the archives under the application, for reviewers and admins only. Each line shows the
link as it was submitted, where it came from (Repo, Demo, Other link, Write-up, Update ...), a link to its Stash page (`page_url`) once Stash has answered, and a status:

| Row | Status on the page |
| --- | --- |
| `pending` | Archive pending |
| `archived`, Stash `queued` or `running` | Archiving |
| `archived`, Stash `done` | Archived |
| `archived`, Stash `partial` | Partly archived |
| `archived`, Stash `failed` | Archive failed |
| `archived`, Stash answered `404` | Archive removed |
| `failed` | Not archivable |
| `skipped` | Not archived (the project was withdrawn first) |

### When a capture failed

A `partial` or `failed` archive carries Stash's `problem`: the failed capture that matters most to the submitter,
with an error code, a `hint` for a person and a `message` for whoever debugs (Stash's `docs/api.md`, "When a
capture fails"). The refresh copies the three onto the row (`problem_code`, `problem_hint`, `problem_message`), and
clears them when a later body has none. The label then comes from the code, with the hint under the link:

| `problem.code` | Label | Who can fix it |
| --- | --- | --- |
| `not_public` | Link is private | the member: invite pwlbot to a private GitHub repository, share the source, or send a public URL |
| `not_found` | Link is dead | the member: send the right URL |
| `blocked` | Site refused the archiver | nobody here; Stash can run it again later |
| `too_large` | Too large to archive | Stash's operators |
| `timeout` | Archive timed out | Stash's operators |
| `tool_failed`, `unexpected`, or no code | Partly archived or Archive failed | Stash's operators |

## What the team sees

The team sees nothing of Stash, with one exception: a link Stash could not keep a copy of because of the link
itself (`not_public` or `not_found`, `StashArchive.submitter_can_fix`), among the links the project submits
today. The project page then shows a notice with the link, the label and a sentence in Krater's words (Stash's
hint speaks to a Stash user), and asks the team to fix the link and send it again: in an amendment when the
project is approved, in the resubmitted application when changes were requested, or at the next of those when
the review is still pending. A new URL gets its own row and its own archive; the old row keeps its problem for
the reviewers, and leaves the team's notice because the project no longer submits that link. The same URL in a
newer revision (the member made the repository public) asks Stash again: `sync_project` resets the row to
`pending` for the new revision, and the request's `reference.submission` is `<project id>/<revision id>`, so Stash
makes a new archive instead of answering with the failed one.

The sentence for `not_public` on a `github.com` link, when Stash's hint names pwlbot (Stash has a GitHub token), is
"Stash can't read this repository. If it is private, invite pwlbot (https://github.com/pwlbot) to it with read
access, or make it public, then send it again." Any other `not_public` link keeps "This link needs a sign-in or a
share. Make it public, or send a public URL."

Stash pages need a signed-in person with Stash's `viewer` role. Krater doesn't check that: a reviewer without it sees
Stash's sign-in page.

## Following the repository

A follow makes Stash archive a URL again and again until the follow ends (Stash's `docs/api.md`, "Follow a URL over
time"). Stash looks at the source every 15 minutes: a GitHub repository gets a new archive once the pushes have stopped
for 30 minutes, and at most every 6 hours. Krater drives the follow of each approved project's repository
(`projects.repo_url`). The demo and the other links are not followed in this version: they get one archive each, as
above.

### When Krater starts, renews and stops it

`krater.services.stash_follows.sync` decides, in the transaction that changes the project, and writes the decision
on the project's `stash_follows` row as `action`. The worker sends it later, so a member's request never waits on
Stash.

| Event | Where | What the row gets |
| --- | --- | --- |
| The proposal is approved | `projects.record_review`, `projects.admin_decide` | A new row for the repository, `action` `renew` (start) |
| The team posts a progress update | `project_updates.post` | `renew` |
| The team submits an amendment or a top-up | `projects.submit` | `renew` |
| A review, a completion submission, any reviewer's edit | `projects`, `application_edits` | `renew` only when Stash ended or stopped the follow, or there is none yet |
| The repository link changes (a submitted amendment, or a reviewer's edit with no draft open) | `projects.submit`, `application_edits.edit` | The old row `stop`, a new row for the new URL `renew` |
| The completion is approved | `projects.record_review`, `projects.admin_decide` | `stop` |
| The project is withdrawn | `projects.withdraw` | `stop` |

Krater follows the repository in the statuses in which the team works on an approved project: `approved`,
`pending_completion_review` and `completion_changes_requested`. A link with a user name or password is not followed,
for the same reason it is not archived.

**An open draft.** The repository link lives on the project, so a draft that changes it changes `repo_url` at once,
before anybody reviews it. While a draft is open, the follow stays on the repository it has; the draft's link counts
when the draft is submitted. A project with an open draft and no follow yet follows the repository of its last
submission, taken from its `repo_url` archive row. A completion or a withdrawal still stops the follow.

**One follow per normalized URL.** Stash keys a follow on its caller, the URL in a normal form (lowercase scheme and
host, no default port, no fragment, no tracking parameters such as `utm_*`, sorted query, no trailing slash) and
`reference.project`. `sync` compares URLs in the same form (`stash_follows.normalized`), so a link that differs only
in that way does not move the follow. The worker also never sends a stop for a follow that a wanted row of the same
project holds, by id or by normalized URL.

**Renewals.** Krater has no program or cohort end date, so it sends no `ends_at`. Each start or renewal makes the
follow last 90 days from that call (Stash's default). A team that posts an update or an amendment at least once in 90
days keeps its repository followed until the project ends; a quiet project's follow ends by itself, and the next
update starts it again. A renewal starts again a follow that ended or that its owner stopped. It does not start a
follow Stash stopped at its limit of 100 archives (`stop_reason` `archive_limit`): Stash answers such a renewal with
the stopped follow, so Krater asks no more for that URL; a new repository link gets a new follow. A URL Stash refused
(`422`, `413`) stays refused while the project links to it; when the link moves away, the refusal is cleared, so a
later move back asks again. A follow Krater gave up on (Stash kept answering without a follow) is asked again at the
next `sync`. If Krater gets a program end date one day,
`StashClient.create_follow` already takes `ends_at`.

**A stop without a follow id.** When Krater asked for a follow but never heard back (a lost answer, a request still
on its way when the project stopped, or `200`s without a follow), the stop looks the follow up with
`GET /api/v1/follows?url=<url>` and deletes each active follow whose `reference.project` is this project. A
`403 not_owner` is another caller's follow: Krater skips it. A `200` without a list of follows is not Stash's answer,
and Krater retries with backoff, as after no answer. The deletes count towards the run's budget; when it runs
out, the next run carries on. Stash lists at most 50 follows of a URL, newest first: when 50 come back and none is
this project's, the worker logs a warning, because an older one may be missing from the list. A request that comes back after `sync` stopped the row leaves its follow id on the row, and the row
gets a `stop`.

### The last archive

A follow waits for the pushes to stop before it archives, so a push shortly before Krater stops the follow is in no
archive yet. So after each stop Krater asks Stash for one more archive of the same URL.

1. When Stash has taken a `stop` (`200`, `403 not_owner` or `404 not_found`), the worker adds one row to
   `stash_last_archives`, in the transaction that records the stop (`stash_archives.add_last`). A stop that Stash has
   not taken adds none, however often it is tried again. If the worker dies before that transaction commits, the next
   run sends the stop again, and Stash takes it again.
2. The same run sends the row as it sends a submitted link, and before those: the same request, retries, status refresh
   and events ("Delivery"). `reference.project` is the `Project.id`, and `reference.revision` is empty.
3. `reference.submission` is `<Project.id>/stop/<the row's id>`. A retry has the same one, so Stash answers it with the
   archive it made. A follow that starts again and stops again gets a new row, and so a new archive.

A follow that ended in Stash (its 90 days passed, or it reached the archive limit) gets its last archive when Krater
stops it, when the project ends or its repository link changes. A project that is withdrawn gets one too: Stash has
followed its repository, and the last push would otherwise be lost. So does one whose start got no answer from Stash,
even when the stop then finds no follow ("A stop without a follow id"). No archive is made when `sync` starts the
follow again while the stop is on its way, or when Krater dropped the follow before it asked Stash.

The row has its own table because `stash_archives` keeps one row per project and URL, and that row is the copy of what
the team submitted.

### The request

```json
{
  "url": "https://github.com/someone/project",
  "reference": {
    "patch": "ganymede",
    "project": "<the Krater Project.id>",
    "project_title": "Rover",
    "source": "repo_url",
    "submitter": "PWL5A1B2C3D4",
    "team": "PWL5A1B2C3D4 PWL9F8E7D6C5",
    "project_url": "{KRATER_BASE_URL}/projects/<Project.id>"
  }
}
```

`reference.project` keys the follow in Stash: one per caller, URL and project. The same request again is a renewal
(`200`), so a retry never makes a second follow. Stash copies the reference onto each archive the follow makes, so a
search in Stash for the project finds them too.

### Delivery

The follows go in the same worker run as the archives, first, with the same token. A run makes at most
`KRATER_STASH_BATCH_SIZE` requests that change something and as many reads, follows and archives together; every
follow request counts, a refused one and a lookup too. The follows get at most half of each (at least one), so the
archives always get the rest. After 3 follow requests in a row that end in a `5xx` or no answer, the follow part of
the run stops quietly and the archives go on. A row that raises an error in Krater is backed off with the error in
`last_error`, and the run goes on with the next row.

The worker claims a row (`SELECT ... FOR UPDATE SKIP LOCKED`, counts the attempt, and sets `next_attempt_at` 5
minutes ahead as a lease) and commits before it asks Stash. A member's request that changes the row meanwhile waits
only for the database, never for Stash. After the answer the worker reads the row again. If `sync` changed the
decision meanwhile, the newer decision stays, and only Stash's facts (the follow's id and state) are copied.

| Stash answers | `renew` (`POST /api/v1/follows`) | `stop` (`DELETE /api/v1/follows/{id}`) |
| --- | --- | --- |
| `201`, `200` with a follow | Done. The row keeps the follow's id, state, `stop_reason`, end time, count and timeline | Done (`200`). The state is `stopped` |
| `200`, `201` without a follow | Retry with backoff; after 5 such answers in a row Krater stops asking, and the page says "Not followed" | (as `200`) |
| `403 not_owner` | A configuration error (below) | Done: the state is `stopped`, and the follow ends by itself |
| `404 not_found` | A configuration error (below) | Done: the state is `missing` |
| `404` without a JSON error | Stash has no follow API (or `KRATER_STASH_URL` is wrong). Retry with backoff; the follow part of the run stops, quietly. The archives go on | The same |
| `5xx`, no answer | Retry with backoff | Retry with backoff |
| `429` | Wait `Retry-After`; no attempt counted; the whole run stops (the limit is per token) | The same |
| `401` | Retry with backoff; Krater drops its token; the whole run stops and logs a configuration error | The same |
| another `4xx` | Retry with backoff; the follow part of the run stops and logs a configuration error. The archives go on | The same |
| `422`, `413` | Done, no retry. The page says "Not followable" | (not sent) |

The backoff is the archives' one: 30 seconds, then twice as long each time, up to 1 hour.

**The read-back.** Each run reads back the running follows (state `active`, nothing to send) that nobody read for an
hour, least recently read first, so the page shows how many archives each made. The read is claimed and committed
before the request, as above. A `404 not_found` means an admin deleted the follow in Stash: the state becomes
`missing`, and the next renewal starts a new follow. A `429` ends the reads for this run and leaves the row for the
next one. A follow that is `stopped` or `ended` is not read again, unless an event names it ("Events from Stash").

### What reviewers see

Under "Archived copies", after the lines of the submitted links, the page shows one line for each last archive: "Repo,
last copy", with the same statuses and link as the others. After those, the page lists each follow once, with the
number of archives it made and a link to Stash's timeline of the URL:

| Row | Status on the page |
| --- | --- |
| `renew` waiting, and Stash has not confirmed a running follow | Follow pending |
| Stash state `active` | Followed |
| Stash state `ended` | Follow ended |
| Stash state `stopped` at the archive limit | Archive limit reached |
| Stash state `stopped`, or Krater stopped it | Follow stopped |
| Stash answered `404` | Follow removed |
| Stash answered `422` or `413` to the last request | Not followable |
| Stash kept answering without a follow | Not followed |

A follow Krater dropped before Stash had it shows nothing. The team sees nothing of the follow.

## When `KRATER_STASH_URL` is blank

The services still write every row, archives and follows. The sender does nothing and logs once per worker process
that the links wait. When an operator sets `KRATER_STASH_URL`, the worker sends the backlog, oldest first. Nothing
is lost.

In production `KRATER_STASH_URL` must be blank or an `https://` URL. In stub mode the Stash token is a fixed fake
(`stub-stash-token`), and a real Stash refuses it.

## Setup

1. Deploy Stash.
2. In Weave, an admin allows the `stash` scope on the Krater app. Without it, Weave refuses the token and Krater logs
   "Weave refused Krater a client_credentials token for scope 'stash'". Weave's list of app scopes
   (`app_scopes` in `config/initializers/doorkeeper.rb`) must name `stash` too, or Weave refuses it once it
   enforces configured scopes.
3. In Weave, a superadmin allows the `introspect` scope on the Stash app, so Stash can check Krater's token.
4. Set `KRATER_STASH_URL` (for example `https://stash.patchworklabs.org`) on the portal and the worker, and restart
   them.
5. For events (optional), set `KRATER_STASH_EVENTS_SECRET` on the portal, and in Stash's environment the endpoint
   (Stash's `docs/deploy.md`): `EVENTS_KRATER_URL` is `{KRATER_BASE_URL}/stash/events`, `EVENTS_KRATER_SECRET` is the
   same secret, and `EVENTS_KRATER_CLIENT_ID` is this Krater's `KRATER_WEAVE_CLIENT_ID`: Stash knows Krater by the
   `client_id` of its token. Staging and production each have their own.

Settings:

| Setting | Default | Meaning |
| --- | --- | --- |
| `KRATER_STASH_URL` | blank | Stash's base URL. Blank means "don't archive yet" |
| `KRATER_STASH_TIMEOUT_SECONDS` | `10` | The HTTP timeout for each request |
| `KRATER_STASH_ACCESS_TIMEOUT_SECONDS` | `15` | The read timeout of the access check at submit (connecting gets 3 seconds). Stash answers in about 10 seconds at most; past this, the link is taken unchecked |
| `KRATER_STASH_BATCH_SIZE` | `30` | The most requests that change something (archives and follows), and the most reads, one run makes |
| `KRATER_STASH_EVENTS_SECRET` | blank | The secret Stash signs its events with. Blank turns `POST /stash/events` off. In production, at least 32 characters. Only the portal reads it |

The Weave token uses the same `KRATER_WEAVE_CLIENT_ID` and `KRATER_WEAVE_CLIENT_SECRET` as sign-in, the directory
and Quilt.

## Alerts

A worker run that ends in an error, or that stops because of the setup (no token, `401`, `403`, an unexpected
status), counts towards the admin alert "Archiving submission links in Stash keeps failing"
(`krater.services.ops_alerts`, key `stash`). A row Krater has been trying to send for 30 minutes opens "Archive
requests to Stash are backing up" (`stash_backlog`). A `422` from Stash is not an error: the page shows the link as
not archivable, and the worker logs a warning. A `429` is not an error either. The backlog alert counts archive
rows only: a follow that keeps failing shows in the worker's log. A setup fault of the follows (`403`, another `4xx`)
opens the "stash" alert while the archives go on; a `404` without a JSON error (a Stash without the follow API) and
3 follow `5xx` answers in a row do not. The record of a result archive that Stash
refuses (`413`, `422`) opens "Stash refused the record of a completed project's results" (`stash_result_refused`) at
once. One that Stash keeps failing, or whose removal it does, counts for `stash_backlog` after about half an hour.

## Backfill

Projects submitted before Krater archived a kind of link have no rows for it. Run the backfill once where the portal
runs, after the release that adds a kind of link:

```sh
python -m krater.backfill_stash_archives
```

For each project that is not a draft and not withdrawn, it adds a pending row for every link of the latest
submitted revision (not an open draft) and of every progress update, where the project has no row for that URL yet.
The worker then sends them, oldest first, at most `KRATER_STASH_BATCH_SIZE` a run, so a submission made just after a
large backfill waits behind it: run it at a quiet time. It is safe to run again: a second run adds nothing.

The repository link lives on the project, not on the revision. When a project has an open draft, the backfill can't
tell which repository link was submitted, so it skips that project's repository link; its next submission adds it.

### Follows

Projects approved before Krater followed repositories have no follow. Run this once where the portal runs, after the
release that adds follows (after the archive backfill, so a project with an open draft can use its repository's
archive row):

```sh
python -m krater.backfill_stash_follows
```

It runs `stash_follows.sync` on each project that is `approved`, `pending_completion_review` or
`completion_changes_requested`. A project with an open draft follows the repository of its last submission, from its
`repo_url` archive row; a project without such a row is skipped, and gets its follow at its next submission. The
worker sends the rows within the follows' half of each run. It is safe to run again: a second run adds nothing.

### Links to localhost

Until its pull request #119 (2026-12-26), a deployed Stash named `localhost:3000` in the `page_url` and `timeline_url` of
its API, and Krater stored those links. Krater does not read a final archive again, so its link stays wrong. After Stash
is deployed with that change, run this once where the portal runs, on staging and on production:

```sh
python -m krater.repair_stash_links
```

It puts `KRATER_STASH_URL` in place of `https://localhost:3000` (and `http://`) at the start of `stash_archives.page_url`,
`stash_last_archives.page_url`, `stash_output_archives.page_url` and `stash_follows.timeline_url`. It is safe to run again. It does nothing when
`KRATER_STASH_URL` is blank, local or not `https`.

## Limits

- Krater archives links only. A file the team uploads (the primary image, the write-up's images) stays in Krater's
  own storage.
- Links in reviews, Slack and the team's compute jobs are not archived.
- Only the repository link is followed.
- There is no admin Retry for a `failed` row: Stash refused the URL itself, so the member has to submit another link.
