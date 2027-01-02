# Krater — Project Ganymede Approval & Compute Allocation Portal

Revised Sep 26, 2026. Supersedes the Sep 24 draft (drafted with @Adam). Roles live in Weave (maintainer decision,
Oct 7, 2026; see "Roles & authentication").
The previous draft was checked against the Weave codebase and the SkyPilot docs and source. This revision fixes the
places where it assumed capabilities that don't exist. On 2026-10-11 SkyPilot was dropped for Krater Compute, Krater's
own layer on Vast.ai (SkyPilot's Vast support couldn't rent a machine, copied the organization's Vast key onto
members' hosts and ignored the hourly cap). The integration details are in
[weave-integration.md](weave-integration.md), [compute/](compute/README.md) and
[quilt-integration.md](quilt-integration.md).

## What changed from the Sep 24 draft

| Area | Sep 24 draft | This revision | Why |
| --- | --- | --- | --- |
| Budget enforcement | Handed to "SkyPilot's internal budgeting" | **Krater rents the machines and enforces it** (Krater Compute, since 2026-10-11) | SkyPilot had no dollar budgets, and its Vast support couldn't be fixed from outside |
| Reviewer role | "A claim Krater reads from Weave" | **Weave owns roles** as app-defined roles on Krater's Weave app, sent in a `roles` claim and re-checked through Weave's directory API | Weave's original claims had no roles; the Weave work adds app roles and a directory API |
| Slack membership | "Weave users are already Slack members" | **Only full Slack members can submit**, checked with Weave's `slack_member`, else with Slack itself | Weave signup is open, new users are single-channel guests, and some never join Slack |
| Reviews | Attached to the project | Attached to a **project revision** | Otherwise approvals of an old version count toward a resubmitted one |
| Amendments | Approved → back through review | Approved project **stays approved** while an amendment revision is reviewed | Otherwise compute is cut off during review |
| Budget | `budget_approved` column + `BudgetReclaim` table | **Append-only budget ledger** | One place for the ceiling and for the audit trail |
| Comments | Mirrored from Slack into Krater's DB | **Not mirrored in v1**; Krater links to the channel | Mirroring means handling Slack edits, deletes and threads, for little gain |
| Deployment | "Two containers" | Portal, worker, Postgres, S3 storage | That's what it actually takes |

## Overview & scope

**Krater** is the web portal for Project Ganymede (Patchwork Labs). It does three things:

1. Reviews and approves member-submitted project proposals.
2. Allocates a dollar-denominated compute budget to approved projects, runs members' jobs and boxes on Vast.ai
   within it, and **enforces** it.
3. Hosts a public gallery of completed Ganymede projects.

**Compute** (Krater Compute, [compute/](compute/README.md)): Krater's worker rents Vast.ai machines itself. A job waits
until an offer at or under the member's target price appears, runs with Krater's runner, and ends with its machine
destroyed; a box is an SSH workspace stopped when idle, whose `/workspace` is saved into a workspace the team can
continue in a later box, browse and download. The organization's Vast key never leaves the worker. Production
has run with compute on since Nov 12, 2026 ([compute/README.md](compute/README.md)).

Each job runs on one provider (added Nov 26, 2026). Krater can have several enabled (`KRATER_COMPUTE_PROVIDERS`), and
the member picks one per job from those the project may use: the ones a reviewer or admin chose for the project when its proposal was
approved or later (see "Proposal & review workflow", step 4), and only those whose own checks the project passes. A project
approved before that choice came in, and that never got one, may use every enabled provider, except one that needs an admin's yes for
each project (partner compute). With one provider to choose from, the job form doesn't ask. A provider the project may not use is never shown to them (decided Dec 23, 2026), and the job form asks only
for what the chosen provider can do. "Run again" on a job whose provider the project has lost asks where to run it, so a
job never moves to another provider, and its price, by itself.

A job may be CPU only (added Nov 27, 2026): no GPU (`num_gpus = 0`), with the CPU cores it needs (1 to 512) and,
optionally, at least so much memory. Only a provider with CPU-only machines (`ProviderInfo.cpu_only`) runs one; Vast
has none, so submit refuses a CPU-only job for Vast, naming it. The job form offers the choice only when a provider
the project may use has CPU-only machines, so a Vast-only Krater looks as before. A GPU job may give cores and memory
as minimums too.

**Core capabilities**

- Proposal submission, with drafts and resubmission after rejection
- A configurable approval policy (reviewer sign-off), with review happening in a private Slack channel per project
- Dollar-based compute budgets, enforced by Krater on the machines it rents
- A two-stage lifecycle: proposal review, then a separate completion review before a project goes public
- A public gallery of completed, open-source projects
- Admin override at every stage, fully audited

## Roles & authentication

Three roles:

- **Submitter:** any Ganymede member who is also a **full Slack member** (see below). Can draft, submit, edit and
  resubmit after rejection, amend an approved project, and submit their project for completion review. The submitter
  leads the project's **team** (see "Project teams").
- **Reviewer:** can approve or reject proposals and completion requests, and edit a submitted application (see
  "Reviewer edits"). Can't review or edit a project they lead, are on the team of, or are invited to.
- **Admin:** a *Ganymede* admin. Can override the normal flow at any point: approve or reject at either stage, and adjust
  or reclaim budget, and set a project's hourly cap. Not on a project they lead, are on the team of or are invited to,
  though: there they can't decide it, add budget or raise its cap (cutting budget or the cap, reclaiming and withdrawing
  are still fine). This is **not** Weave's existing `admin` flag, which means Weave operations admin.

A "logged in but can't submit" tier and a public/anonymous tier are still deferred. The gallery itself is public.

**Authentication** is OIDC against Weave (Authorization Code + PKCE; Weave enforces PKCE). Krater asks for the scopes
`openid profile email groups roles slack patches`. All Weave access goes through one adapter module (`WeaveClient`) so Weave
changes don't spread through the app. The contract is in [weave-integration.md](weave-integration.md).

**Weave owns roles** (maintainer decision, Oct 7, 2026). Krater never stores a role as its own source of truth:

- **Every Patchwork member can use Krater and submit a proposal** (maintainer decision, Oct 30, 2026). Weave decides
  who that is through the Krater app's access policy: whoever Weave signs in to Krater, or its directory returns, is
  `ganymede:member`. There is no member role in Weave.
- Krater is an OAuth app in Weave with two app-defined role keys: `reviewer` and `admin`. A Weave admin gives them to
  people or groups (on staging, the Ganymede Reviewer and Ganymede Admin groups). Weave sends the keys a user holds in
  the `roles` claim and in each directory record.
- The `roles` field is the source of truth. Only when Weave sends no `roles` field at all (absent, not empty) does Krater
  fall back to group slugs linked to the Krater app: `krater-reviewers` and `krater-admins`. The keys and slugs are
  settings (`KRATER_WEAVE_ROLE_*`, `KRATER_WEAVE_GROUP_*`).
- Weave is moving these roles to the Ganymede patch (weave#288): the patch role keys `krater:reviewer` and
  `krater:admin` in the `patches` claim (settings `KRATER_WEAVE_PATCH`, `KRATER_WEAVE_PATCH_ROLE_*`). During the move
  Krater holds the union of the patch roles and the app roles (`docs/weave-integration.md` "Patch roles").
- Inside Krater the roles keep the names `ganymede:member`, `ganymede:reviewer` and `ganymede:admin`, so review snapshots
  and approval policies read the same. `krater.weave` translates at the boundary. Later tiers
  (`ganymede:reviewer:<tier>`) will need a matching Weave role key.
- Every state-changing action re-checks Weave: web actions through `fresh_actor`, Slack Approve/Reject clicks through
  the same `users.authorize`. Krater asks Weave's directory API for the user by `sub`, with an access token of its own
  OAuth app (client_credentials). A 404 or an inactive account refuses the action. If Weave
  can't be reached, the action fails rather than guessing. These lookups are never cached; only page views may reuse
  a directory answer, for up to 60 seconds.
- Krater keeps `users.roles_cached` (what Weave said last) for display and navigation only.
- To shut someone out of Krater, an admin removes their role or the app access in Weave, and revokes their tokens there.
  Krater has no disable switch of its own.

**Slack membership gate.** Signing in through Weave doesn't guarantee Slack membership. Weave signup is open, new users
join Slack as single-channel guests until they accept the code of conduct, and Slack won't add guests to another
channel.

- On draft → submit, Krater uses Weave's `slack_member` from the fresh directory record when Weave gives one.
- When Weave doesn't say, Krater asks Slack about the user's `users.slack_user_id` (Weave's `slack_id`) with
  `users.info`: the account must exist and not be deleted, `is_restricted` or `is_ultra_restricted`. No Slack id
  from Weave means the check fails. Krater keeps no emails, so it never looks Slack accounts up by email.
- If Slack can't be reached, the submission fails with an error rather than guessing either way.
- If the check fails, the user can still save drafts but sees "Join the Patchwork Labs Slack and accept the code of
  conduct before you can submit.", with a link to Weave.
- Weave decides who needs Slack at all (its directory's `slack_required` and `code_of_conduct_required`, weave#274).
  A member of a sponsored project whose group waives the Patchwork Slack, such as HackBoston, passes the gate and
  follows the review on the project page; channel invites skip them like any member Slack refuses. Someone Weave
  exempts from the code of conduct alone still needs full membership, but Weave promotes guests only when they accept
  the code, so Krater tells them to ask a Slack admin to make them a full member. A missing field means required.
- Channel invites use the team's stored Slack ids (from Weave). Reviewers come from Weave's directory (`?role=reviewer`), with Weave's `slack_id`. Krater doesn't pre-filter
  guests: invites use Slack's `force` flag, and anyone Slack refuses (a guest, a deactivated or stale id) is skipped and
  logged, so one person's Slack account never stops the channel, the rest of the team's invites or the review message.

**OSPool.** OSPool (the Open Science Pool) runs NSF-funded donated capacity. It approves every user and every
project after Patchwork's own review, and only US residents may use it. Weave checks residency (not citizenship) at
identity verification, and its directory says `us_resident: true` while a yes result stands. Weave never sends the
state.

- A project may use OSPool capacity only when every team member is a verified US resident: `us_resident: true`.
  False, a missing field and a 404 all count as no. If Weave can't be reached, the check fails.
- `/reviews?us_residents=true` shows the pending queue and the approved projects, each only when the whole team is
  verified US residents. Each project page tells reviewers and admins who is not. Reviewers use this to pick the
  projects to send to OSPool. The lookups run only with the filter on, and a down Weave costs one timeout.
- The gate's message names nobody, because a team member may read it.
- The OSPool job type (docs/compute/ospool.md, not built yet) must call `krater.services.residency.require_us_residents`
  before it submits a job.

**Funder packet.** Admins share proposals with OSPool from `/admin/funders/ospool` (linked from `/admin` as "Share
with OSPool"), as a PDF they send themselves. Krater sends nothing to a funder, and a funder has no Krater account.
Rules (`krater.services.funder_packet`; how-to in [guides/share-with-ospool.md](guides/share-with-ospool.md)):

- **Which projects.** The admin chooses. The page lists every project and proposal, newest first, whatever its status,
  with nothing ticked; each shows its status, the amounts requested and granted, and whether its whole team is
  verified US residents (the OSPool rule above). The PDF holds exactly the ticked projects. Maintainer decision
  (Oct 31, 2026): a manual selection replaced the automatic list of approved, all-resident teams.
- **Which fields.** The admin ticks them on the page too (`funder_packet.FIELDS`); the title always goes. Ticked when
  the page opens: summary (the one sentence), how the compute is used, where the training data comes from, status
  (with the funding hold, if any), the proof-of-concept compute (the approved revision's estimate, not an amendment in
  review; for a project never approved, its newest revision's: card or CPU-only instances, cores and RAM, count, hours with the total
  GPU-hours or core-hours, interruptible or on-demand), the team's names and size, and whether every team member is a verified
  US resident, the OSPool usage of a project with an OSPool grant (see "OSPool grants"), and the reviewers' notes for
  OSPool of a project that has them (see "Reviewer notes"; never the internal notes). Unticked until the
  admin ticks them: the write-up, the experience answer, the contest or professor,
  the open-source answer, the repo link and the finished-project compute (hardware and hours). Compute asks go as
  hardware and hours, never dollars: the packet holds no amount requested or granted. Maintainer decision (Dec 15,
  2026). The admin picks, for each export, how members
  under 18 are named: full name (the default), first name only, or not named. It is its own choice, not the public
  gallery's setting, since OSPool reviews the team (maintainer decision, Dec 15, 2026), and the audit records it. A
  member Weave doesn't return is counted, not named. Nothing else, whatever
  is ticked: no emails, Patchwork IDs, demographics, secrets or compute logs. Weave never sends a member's country, so
  the packet gives US residency only. Maintainer decision (Nov 7, 2026): the admin picks the fields.
- **Fresh.** The page may use the directory cache, and still lists every project when Weave is down. The export reads
  names and residency fresh, and makes no file when Weave can't be reached.
- **Audit.** Each export writes a `funder_packet_export` `AuditEvent`: the admin, the funder, the format (`pdf`), and
  the projects and the fields in the file. Admins may export packets that include their own projects: sharing grants nothing.

**Reviewer notes.** Each project has two notes that reviewers and admins write on its page
(`krater.services.reviewer_notes`): internal notes, which never leave Krater, and notes for OSPool, which go in the
funder packet when the admin ticks them (the project page labels them *Notes for partners*: see "Named only on
a granted project"). Reviewers and admins read and edit both, except on a project they lead, are
on or are invited to; the team never sees either. Each note is at most 10,000 characters, and each save that changes
one writes a `reviewer_notes_update` `AuditEvent` with the new text. Maintainer decision (Dec 15, 2026): two editable
notes, not a comment thread.

**Team edits in review.** While its proposal waits for review (`pending_review`), the team can change it in place
from **Edit application** on the project page (`krater.services.team_edits`, issue #124), so a team needn't keep a
draft unsubmitted to go on improving it. Maintainer decisions (Dec 20, 2026):
- **What:** everything the team's form asks, the budget included: both estimates and the amount asked for. The
  application must stay complete: an edit that leaves an answer missing or too long is refused, as a submit would
  be. A new GitHub repository link must be one Stash can read, as at submit.
- **Reviews stand,** before and after approvals. An approval that chose no amount of its own grants what the
  revision asks for when the decision is made, so a changed amount is called out in the channel.
- **A record:** each save that changes something needs a one-line note for reviewers, and writes an `AuditEvent`
  (`team_edit_application`) with each field's old and new value. The project page lists it under the revision,
  marked "(team)", with the reviewers' edits, and the project's channel is told what changed and the note.
- Not for amendments, top-ups or completions in review: those still wait for a decision.

**Reviewer edits.** A submitted revision is frozen for its team (but see "Team edits in review"), but reviewers and admins can fix it in place at any
point, from **Edit application** on the project page (`krater.services.application_edits`): a typo, a clearer
answer, or what a funder needs to read while the project waits on them. Maintainer decision (Dec 16, 2026).
- **Who:** the same people as the reviewer notes: reviewers and admins, except on a project they lead, are on or are
  invited to.
- **What:** the title, the repo link and the application's answers (summary, experience, write-up, contest or
  professor, how the compute is used, training data, open source, other links). Never the budget, the estimates or
  the amount asked for: those change only through a review decision or an admin's budget action. Checked like the
  team's form (word limits, the summary's length, full http(s) links).
- **Which revision:** the one in review, else the approved one (what the funder packet and the gallery read), else
  the newest submitted one. A completion revision isn't an application. If the team has a draft open, it takes the
  change to any answer the team hasn't changed itself, so resubmitting doesn't undo it; under an amendment or top-up
  in review, the approved revision takes it the same way, so a rejection doesn't undo it either. Only the changed
  answers are checked, so an answer from before a rule existed doesn't block fixing another.
- **A record:** a change needs a reason, which the team reads. Each save writes a `reviewer_edit_application`
  `AuditEvent` with every changed field's old and new value, so the audit log is the revision's history; the project
  page lists the edits under the revision (who, when, which answers, why), and the project's channel is told. A title
  change goes to Quilt, and new links in the answers to Stash. A new repository link on an approved project moves
  Stash's follow to it.
- **Reviews stand:** an edit while the revision is in review doesn't reset the approvals already given. Reviewers see
  it in the channel and can say so there.

**Demographics gate.** Funders need demographic answers from the members they fund. Weave keeps the answers sealed
and never sends them to Krater. Weave's directory record says `demographics_answered: true` once the member saved an
answer.

- On submit of a proposal or an amendment, Krater asks the directory fresh about the member who submits. The
  submission goes through only when `demographics_answered` is true.
- If not, the project page says why and links to Weave's form with `return_to` set to the project page. Weave sends
  the member back after they save. The draft stays as it was, and they submit again.
- A 404 from the directory blocks, the same as the verification check. If Weave can't be reached, the submission fails
  with "try again".
- A record without the field does not block. Krater logs a warning, the same choice as a record without `minor`.
- Saving a draft and submitting a completion are not gated. Details: [weave-integration.md](weave-integration.md#demographics-gate).

**Repository access check.** Stash archives a private GitHub repository through pwlbot, Patchwork Labs' GitHub
account. On submit of a proposal, an amendment or a completion whose repository link (`repo_url`) is on GitHub,
Krater asks Stash once whether it can read the repository.

- If Stash answers `needs_access` (GitHub says the repository is private to pwlbot, or doesn't exist), the submission
  is refused with an error on the repository field: "Krater can't read this repository. If it is private, invite
  pwlbot (https://github.com/pwlbot) to it with read access, then submit again (it can take up to a minute to
  count). If not, check the URL." The draft stays as it was. When Stash has no GitHub token, the message doesn't name pwlbot.
- Krater asks only when the submit could otherwise go through (on the team, an unsubmitted draft, a status that
  allows it).
- It fails open: when Stash isn't set up, can't be reached, times out or answers anything else, the link is taken.
- Saving a draft is not checked. Details: [stash-integration.md](stash-integration.md#the-access-check-at-submit).

## Data model

Postgres. All money is stored as **integer cents** (`*_cents`). Names are suggestions; refine during implementation.

**User** (Krater's handle on a Weave account; no names, emails or role data of its own, see
[weave-integration.md](weave-integration.md#member-data))
- `id`, `weave_sub` (Weave's `p_id`, e.g. `PWL5A1B2C3D4`; unique), `slack_user_id` (nullable, unique; Weave's
  `slack_id`), `roles_cached` (the Krater role names Weave reported last; display only), `last_login_at`

**Project**
- `id`, `title`, `submitter_id`, `status`, `current_revision_id`, `approved_revision_id`, `repo_url`,
  `slack_channel_id`,
  `created_at`, `updated_at`
- `status` values:
  - `draft`
  - `pending_review`
  - `changes_requested`
  - `approved`
  - `pending_completion_review`
  - `completion_changes_requested`
  - `completed`
  - `withdrawn`

**ProjectRevision** (an immutable snapshot of what was reviewed)
- `id`, `project_id`, `number`, `kind` (`proposal` | `amendment` | `completion`), `write_up`,
  `budget_requested_cents`, completion fields (`demo_url`, `screenshot_keys[]` (the primary image, at most one),
  `image_keys[]` (the write-up's images), `tags[]`),
  `submitted_at`, `outcome` (`pending` | `approved` | `rejected` | `superseded`)
- Drafts are edited in place. Submitting freezes them into a revision, and resubmitting creates the next one. Only
  reviewers and admins change a submitted revision after that (see "Reviewer edits"), each change audited.

**Review**
- `id`, `revision_id`, `reviewer_id`, `decision` (`approve` | `reject`), `reason` (required on reject), `source`
  (`slack` | `web`), `created_at`

**BudgetEntry** (append-only ledger; the project's ceiling is the sum of its entries)
- `id`, `project_id`, `kind` (`initial_approval` | `amendment` | `admin_adjustment` | `reclaim`), `amount_cents`
  (signed), `actor_id`, `reason`, `revision_id` (nullable), `created_at`

**SpendSnapshot** (written by Krater Compute's spend loop; see [compute/scheduler.md](compute/scheduler.md))
- `id`, `project_id`, `estimated_spend_cents`, `source` (`vast_estimate`; older rows `skypilot_cost_report`),
  `taken_at`

**ApprovalPolicy** (configuration, not code)
- `id`, `stage` (`proposal` | `completion`), `min_budget_cents` (nullable; for tiering by budget size),
  `min_approvals` (currently 1), `required_group` (nullable; e.g. `ganymede:reviewer:senior`)

**AuditEvent**
- `id`, `actor_id`, `action` (e.g. `admin_approve`, `admin_reject`, `budget_adjust`, `policy_change`,
  `launch_blocked`, `teardown`), `project_id`, `payload` (jsonb), `reason`, `created_at`

**GalleryEntry:** a view over `completed` projects plus their approved completion revision. It isn't a separate table.

## The application

The proposal form (`projects/_application.html`) asks, in three parts:

- **You.** Name, email and Patchwork ID are shown from Weave, not asked; country, age and parental approval are
  Weave's to confirm, not the form's. Then: *Who are you, and what's your experience in this field?* (300 words at most), and *Applying as a
  group?*: teammates invited by Patchwork ID (see "Project teams"; more can be added later).
- **The project.** A name; *What is your project, in a sentence normal people would understand?* (one sentence, 300
  characters); *What is it, what does it build on or depart from, and why does it matter?* (the write-up, 500 words at
  most); an optional repo link; optional other links (slides, a paper, a video: one per line, 10 at most, carried
  to the next draft); *Are you doing this as part of a contest or with the help of a professor?* (neither, a
  contest, a professor or both, and which); *Is there anything that would stop you from open-sourcing the project?*
  (a checkbox that starts at no; ticking it asks what would, which submitting then needs. The gallery shows
  open-source work only, so reviewers see this early).
- **Compute.** *How are you going to use the compute?*, *Where does your training data come from?* (the
  Submission Criteria ask applicants to name their data sources), then two estimates: the **proof
  of concept** and the **finished product**. Each says where it runs: a rented machine at Vast's current rates, or, where
  Krater has it, **partner compute**, whose one price for an hour of a machine is multiplied by the machines at once (1 to 64) and
  the hours, whatever the GPUs. It is only what the team asks for: admins decide which providers a project uses. Each is a card and about how many hours (plus rental type and safety
  margin), and each can be overridden twice over: the team can give its own price per card-hour (also how a card
  Krater has no price for is estimated), and can request a different amount than the estimate. Instead of a card, the
  team can pick **CPU only**: the cores and RAM (GB) of each instance, and how many instances run at once (one
  instance is one machine or job, as on the OSPool; up to 512 cores, 2,048 GB and 100,000 instances), priced at
  cores × instances × hours × the admins' **CPU price per core-hour** (`/admin/compute`), $0.05 until an admin sets
  one (maintainer decision, Dec 17, 2026). RAM isn't priced. The team can give one instance's price per hour instead. An estimate made before RAM and instances
  were asked is one instance with no RAM given (Krater Compute runs CPU-only jobs only on a provider that has
  such machines: see "Overview & scope"). Partner compute has no CPU-only machines, rental type or price of
  the team's own. Reviewers see the estimate, Krater's own price when the team gave theirs, and the amount requested, flagged
  when they differ a lot.

Only the proof of concept is approved at first: its amount is `budget_requested_cents`. The finished product's amount
is information for reviewers and never enters the budget ledger; the team asks for more with an amendment, which
reuses the form. There the first estimate is the extra compute the next stage needs (it starts as the finished
product's estimate), and the amount is the project's new total: the budget approved so far plus that estimate,
which the team can change, lower included. Drafts can be saved incomplete or over the
word limits; submitting needs every answer and both estimates (`krater.services.projects.application_errors`). An
amendment or a reopened draft starts with every answer of the revision it follows.

Submitting a proposal or amendment also needs the box *I've read the Ganymede Submission Criteria, and my project
meets them* ticked, next to the Submit button; it links the criteria document (`KRATER_SUBMISSION_CRITERIA_URL`). It
is asked again on every submission, and when it was ticked is kept on the revision (`criteria_read_at`).

### Private keys

Krater refuses a private key (PEM, OpenSSH, PGP or PuTTY, encrypted or not) in anything a member writes, before it is
stored: every answer, link and tag of a draft, a completion or an edit in review, an edit's note, an update, a top-up's
reason, a withdrawal's reason, and a job's name and command (`krater.services.private_keys`). The message says to
replace the key and never repeats it. Project secrets aren't checked: that is where a job's key belongs. The CLI checks
the files it uploads as inputs, which go straight to storage. Files a machine saves, and text stored before this rule,
aren't checked.

### Before you can submit

A draft's project page (under *Your actions*) and its edit page (in the submit box) list everything a submit checks
now, for the team member looking, each item done or to do (`krater.services.submit_checks`, issue #123): every
required answer (or how many are missing, linking the edit page that marks them), the member's Slack membership (the
same gate as the submit; "not needed" when Weave says their project needs no Slack, "ask a Slack admin" for an exempt
guest), their demographics answers in Weave (linking Weave's form, which returns to the page), a GitHub repository
Stash can read (the invite instructions otherwise), and the Submission Criteria box. With nothing left but the box
it says **Ready to submit**, and the *Not submitted yet* banner counts what's left.

The list only reads: it changes nothing on the application, and the submit checks everything again. The Slack and demographics
items are the member's own, as the gates are the submitter's: one member who passes them can submit for the team. A
check that can't be made now (Slack down, Stash busy) doesn't count as a blocker. The page never waits on Stash: it
loads the repository item afterwards (`/projects/<id>/submit-checks/repository`, team only), and asks Stash about a
link at most once a minute. A clear answer is kept on the draft (`project_revisions.repo_check`) for the admin list
below.

The submit box and the *Not submitted yet* banner also say that a submit isn't final, so a team needn't hold a draft
until it is perfect: a proposal can be edited while it's in review and submitted again after a rejection, a rejected
completion can be submitted again, and a rejected amendment leaves the project approved, free to send another (#125).

### Unsubmitted drafts

`/admin/drafts` (admins only; reviewers get a 403) lists every proposal and amendment draft a submit would take now,
with the one left alone longest first (`krater.services.drafts`, issue #127): the title, when it was started and last
saved (`project_revisions.edited_at`), how many answers are missing, the repository, and for each team member what
would stop their submit. The checks are the submit's own (`krater.services.submit_checks`), and a draft counts as
blocked only when nobody on the team could submit it. Completion write-ups aren't listed.

The page stores nothing about members: names, Slack membership and demographics come from Weave each time. A failed
lookup leaves that member "not checked", and the page says so; after 3 in a row it stops asking. A page shows 25
drafts and asks Weave about at most 100 members. It never asks Slack or Stash, however many drafts there are: a
repository shows the last clear answer Krater got, when the team looked at its draft or a reminder went out, with its
date, or "not checked".

### Draft reminders

The worker can message each member of a team whose draft waits (the drafts of the list above), from Krater's Slack app,
once a week (`krater.services.draft_reminders`, issue #126). It is **off** until an admin turns it on at
`/admin/drafts`, which shows the text, how many drafts are due, and each draft's reminders so far.

- **When:** nobody saved the draft for 7 days, no reminder about the project in the last 7 days, and fewer than 3 about
  this draft. Admins set the first and the last number (`site_settings`), with a reason in the audit log. A draft a
  rejection opens counts anew. The worker sends on weekdays, 15:00 to 17:00 UTC, to at most 10 teams an hour.
- **What:** the project's title and a link to the edit page, that saving doesn't send it, that a submit isn't final, and
  what would stop that member's submit now (the submit's own checks; the worker does ask Slack and Stash), or that
  Krater knows of nothing. It says how many reminders there are at most.
- **Never twice:** each reminder is committed to `draft_reminders` before its first message, with the project locked and
  the draft checked again, so a submit or a withdrawal stops it. A crash after that loses messages and never repeats
  one, and a message that may have arrived isn't tried again. Each message is one request to Slack that is never sent
  again. Only when an error that stops the run (below) meets a team before anyone got a message, and Slack clearly
  refused it, is the reminder taken back.
- **Who:** the members on the team as each message goes out, in the Slack account Weave's directory gives at that time,
  never the stored one: the text holds what that person still has to do. A member with no Slack account there, or no
  longer active in Weave, is skipped; a team with nobody to message uses up no reminder.
- **Failures:** an error about one member's Slack account skips that member, and a team where Slack refuses everyone has
  still used up its reminder. An error every message would meet (the token, a scope, a rate limit) stops the run. Any
  other refusal ends that team's reminder, and stops the run when a second team meets the same one. A member Weave can't
  answer about holds up only their own teams; 3 failed lookups in a row stop the run. The admin alert "Draft reminders
  keep failing" opens after 2 runs with a problem in 73 hours, longer than a weekend between two runs.

## Proposal & review workflow

1. **Draft.** The team fills in the application (see "The application"). They can save and come back later.
2. **Submit.** Krater runs the Slack membership check, the repository access check and the demographics gate, freezes the draft into revision N, sets `pending_review`, creates
   the project's private Slack channel if it doesn't exist yet, invites the submitter and all current reviewers
   (every active user Weave's directory lists with the `reviewer` role), posts the review message with Approve/Reject
   buttons in the project's reviewers-only channel (created the same way), tells the team's channel it's in review,
   and posts a line in the master feed channel.
3. **Review.** Reviewers discuss with the team in the project channel, and among themselves in the reviewers-only one. Decisions come in through the buttons, or through the web UI as a
   fallback. For every decision, Krater:
   - finds the clicker's Krater user by stored Slack id (from Weave's `slack_id`), then checks their roles with Weave's
     directory by `sub` right now (not from anything cached);
   - rejects self-review (anyone on the team, or invited to it);
   - records the Review against the current revision;
   - asks `ApprovalPolicyService` whether the policy is now satisfied.
4. **Approve.** When the policy is satisfied, the revision is approved and the project moves to `approved`, whether
   or not the team is verified yet. Its `BudgetEntry(initial_approval)` is written then if Weave clears every team
   member, and is held until it does otherwise (see "Verification before funding"). A reviewer approving on the web
   can instead approve it as *awaiting funding* or *awaiting 3rd party review* (see "Funding holds").
   **Granting another amount.** An approver on the web (the reviewer's Approve form, or the admin override) may grant
   less or more than the proposal asks for, or approve an amendment that adds budget for another new total (still
   above today's ceiling). Any amount above zero is allowed; there is no cap at the request. Another amount needs a
   reason, which the team sees on the project page and in the Slack decision. The amount is kept on the review
   (`reviews.budget_cents`); when the policy is met the approval grants the lowest amount any approval chose, where an
   approval with no amount chose the request (the admin override's own amount wins, and its audit event records the
   amount and the request), and keeps it on the revision (`project_revisions.budget_approved_cents`, null for the full
   request). An amount above the request sizes the approval policy (`ApprovalPolicy.min_budget_cents` is compared with
   the larger of the request and the largest amount a counting approval chose), so granting more never needs fewer
   approvals than asking for it would. Slack's Approve button grants the amount asked for, and its review message
   says so.
   **Choosing where its jobs run** (decided Jan 1, 2027). A project has nowhere to run jobs until a reviewer or admin
   chooses, and that is part of approving its proposal. Both approve forms ask, and the approver ticks at least one of the
   enabled providers; the choice is saved at once as the project's list, with an audit event, also while the policy waits
   for more approvals. With several approvals the last one's choice counts. An approval with Slack's button counts as
   always and chooses nothing: the project is approved with an empty list and runs nothing until a reviewer or admin who
   isn't on its team chooses on its page. Once somebody has chosen, only an admin changes it, in the project's compute
   settings. Until then its page, the decision in Slack, `/reviews` and `/admin` ("Nowhere to run jobs") say so, naming no
   provider to the team, and its budget stays committed in Quilt. A project that an admin gave an empty list is none of
   these: it was turned off, and only an admin turns it on again. Amendments and completions never change the list. Nothing is asked while compute
   is off, or for a project a partner grant funds.
5. **Reject.** A reason is required. The project moves to `changes_requested`, and the submitter edits and resubmits
   (step 2, same project, new revision).
6. **Amend.** An `approved` project can have its scope or budget amended. This creates an `amendment` revision reviewed
   under the same policy. **The project stays `approved` and keeps its current ceiling while the amendment is
   reviewed.** If the amendment is approved, the budget difference is written to the ledger. If it's rejected, nothing
   changes. The team can discard an amendment or completion draft it hasn't submitted (`projects.discard_draft`), which
   puts the project back as it was; completion can't be started while an amendment is in review. Saving a draft that
   a teammate has changed meanwhile is refused and shown, and saving again replaces their change.
7. **Progress updates and top-ups.** While a project is approved (or its completion is in review) its team posts
   progress updates (`project_updates`, Markdown): the team, reviewers and admins read them on the project page, and
   Krater posts each to the project's channel (from the worker, and the periodic Slack job posts any it missed for 3
   days). An update can list published work (`links`: datasets, models, demos), and Stash copies each one again every
   time an update lists it (`docs/stash-integration.md`). Each records the ceiling, the spend and the jobs and boxes started since the previous update. A **top-up
   request** is an update with an amount and a reason (the progress is optional, though that's what it's for): it
   opens and submits an amendment with the approved answers unchanged and a new total of the ceiling plus the amount
   (`revision_id`), so it is reviewed and granted exactly like an amendment (step 6), with the reason and progress
   shown to reviewers in place of the application. One amendment or top-up is in review at a time. Top-ups are asked
   for on the web, which asks for the Submission Criteria box and passes the submission gates; `krater update` posts
   plain updates.
8. **Withdraw.** The submitter or an admin can withdraw a project at any point. Unspent budget is reclaimed and the
   workspace is torn down; the channels are archived a week later.

Only approvals on the **current** revision count. A new revision marks earlier pending ones as `superseded`.

`ApprovalPolicyService` is its own module from day one. Given a revision, it finds the matching `ApprovalPolicy` rows
(by stage and budget size) and decides whether the approvals so far meet them. Multi-approval and reviewer tiers are then
just new rows.

## Slack integration

Slack is where review happens, not just where notifications go. Krater gets **its own Slack app**. Weave's app already
uses the one interactivity URL a Slack app can have, for code-of-conduct acceptance.

**Per-project private channel:** created on first submission and reused for amendments and the completion review.
Members are the team (the lead and everyone who has accepted an invitation; a new teammate is invited when they
join), and all reviewers. When someone gets the `reviewer` role in
Weave, a periodic job invites them to open project channels. Someone who leaves the team, or is removed from it, is
removed from the channel (`conversations.kick`), unless they're a reviewer, who belong in every open channel. The
channel is archived **a week after** the project ends up `completed` or `withdrawn` (`finished_at`), for last
questions and thanks: when it finishes, Krater posts in its channels the date they'll be archived, and the periodic
job archives them then. Projects that finished before `finished_at` existed are archived at once.

**Per-project reviewers-only channel** (`ganymede-rev-<slug>-<id>`): created with the first review message posted
after it came in (never for older projects all at once) and reused after that. Members are every current reviewer
**except** anyone the project's lead or has invited to its team, accepted or not: they may never review it. The review
message and its buttons are posted here; the team's channel gets a notice that the revision is in review. A decision
posts a new message in both channels, with the amount and any reason; the team's mentions the lead. The review message
and the notice then show the outcome too. The periodic job invites new reviewers and takes out a reviewer
who has joined or been invited to the team (accepting an invitation does it at once). It's archived with the project
channel. A revision whose review message was posted before this keeps it in the team channel, and is decided there.
If the job that posts a submission's review message fails (Slack down, a bad bot token), the periodic job posts it
later, with the channel, the invites and the feed line. It waits 10 minutes after the submission, so it doesn't race
the submission's own job. It does the same for a decision that didn't reach one of the channels, for a week.

**Extra members** (`KRATER_SLACK_EXTRA_MEMBER_IDS`, empty by default): Slack accounts that belong in every project
channel of both kinds without being reviewers or on a team, such as the community's bot or a shared admin account.
Krater invites them when it makes a channel, and the periodic job invites them to the open ones. They get no rights in
Krater, and leaving a team doesn't take them out of its channel. The reviewer channel's rule still wins: one who leads
the project or is invited to its team is kept out of it, and taken out. An account Slack refuses to add or take out is
logged, and holds up nobody else and no review message. An account taken off the list stays in the channels it's in, and
Krater no longer takes it out of a reviewer channel: an admin does that in Slack.

**Admin alerts channel:** the worker posts there when something behind the portal keeps failing (Quilt delivery,
Slack tasks, the compute scheduler, background jobs ending in errors or stuck, prices not refreshed, storage
that takes no writes, partner machines that stopped polling), again every 6 hours while it lasts (once a day for partner
machines), and when it clears (`krater.services.ops_alerts`). A dead
worker can't post: `/healthz/worker` answers 503 once its heartbeat is 5 minutes old, for an uptime check outside Krater.

**Master feed channel:** one top-level post per new submission, for visibility across Ganymede. It carries no decisions.

**Source of truth:** Krater's database holds decisions, budgets and state. Slack holds discussion. Comments are **not**
mirrored into Krater in v1; the project page links to the channel instead.

**App requirements**
- Bot scopes: `groups:write` (creating, archiving, and removing people from project channels), `groups:read`
  (finding a project's channel by name when creating it answers `name_taken`), `groups:write.invites`,
  `chat:write`, `users:read` (the membership gate, when Weave has no `slack_member` for someone). A workspace that
  restricts who may remove members from private channels refuses the removal; Krater logs it, and an admin removes
  the person by hand.
- An HTTPS interactivity endpoint on the portal, reachable by Slack.
- Slack signature verification (`X-Slack-Signature` with the signing secret, and a check on how old the timestamp is).
  Weave's `SlackSignatureVerification` concern is a working reference.
- Slack must get an acknowledgement within 3s. Do the real work in the worker, then update the message.
- Invites and posts must be safe to retry: `already_in_channel` counts as success, and failures are retried from the
  worker. Invites use `force`: without it Slack invites nobody if any one invitee fails, including people who are
  already in the channel.

**Not needed:** a separate completion announcement. The gallery is enough (revisit later).

## Project teams

A project has one **lead** (its submitter) and any number of **team members**. Anyone on the team, or an admin, can
invite a Patchwork member by Patchwork ID (the Weave ID on their Weave account page), at any time until the project is
completed or withdrawn. Krater finds them in Weave's directory and stores only their Patchwork ID. It can't find
people by email: Weave's directory has no search by email, and with no member role there is no member list to search.
The invitation grants nothing until they accept it from their Krater home page or the project page; then they can do everything the lead can except withdraw the
project or remove others: edit and submit drafts, start amendments and the completion, see compute output and files,
manage project secrets, and run jobs and boxes. A member can leave; the lead or an admin can remove anyone, but not
while that person has a job or box on the project that hasn't finished (it would keep running on the project's
budget and secrets).

Being invited already counts as a conflict of interest: an invitee can't review the project, and an approval from a
reviewer who later joins (or is invited to) the team stops counting toward the approval policy. Invitations, joins,
declines and removals are written to the audit log. The gallery credits the team.

## Completion flow & public gallery

The submitter fills in the completion fields (final write-up, primary image, demo link, repo link,
other links, tags) and submits them as a `completion` revision. The project moves to `pending_completion_review`. Review happens in
the same channel, under the `completion` stage policy.

**The final write-up is Markdown**: CommonMark plus what GitHub adds (tables, strikethrough, task lists, bare
addresses turned into links) and footnotes; a single line break stays a line break. The project page and the gallery
render it with `krater.web.textfmt.markdown`: raw HTML is shown as text, never passed through; `javascript:`,
`vbscript:`, `file:` and `data:` links are dropped; every link gets `rel="nofollow ugc noopener noreferrer"`; and
headings start at h3, under the page's own. The application's answers stay plain text with line breaks.

**Images.** A completion has one **primary image**, which the gallery shows on its list and at the top of the
project's page; uploading another replaces it. The write-up's own images (up to 20) are uploaded beside the text box,
which puts `![Describe the image](/projects/{id}/images/{name})` in the text where the cursor was. Krater hosts them
all: the renderer shows an image only at exactly that path, and turns any other image into a link to it (the
Content-Security-Policy would block an image from another site, and one could track gallery visitors).
`GET /projects/{id}/images/{name}` redirects to a short-lived storage URL for a name in the project's current
revision's `image_keys`: to anyone once the project is `completed`, before that only to people who may see the
project, and a 404 otherwise. A rejected completion's next draft keeps both, since the text names its images.

**Preview.** The completion form's "Preview in the gallery" button posts the unsaved fields to
`POST /projects/{id}/gallery-preview` (team only, CSRF, saves nothing) in a new tab. It shows the project's card as
the gallery list would and its whole gallery page, from the same templates the gallery uses, under a "Preview, not
published" banner. A link the form would refuse to save is left out. `GET` on the same path previews the draft
as saved, for a browser that opens the new tab without the form.

- **Approved:** the project becomes `completed`. It's published to the gallery, spend is frozen at its final value,
  unspent budget is reclaimed to the ledger, and its machines are destroyed.
- **Rejected:** the project moves to `completion_changes_requested`. The submitter revises and resubmits.

**Public gallery** (no auth). Each entry shows the write-up, primary image, demo link, repo link, the team,
compute spent (latest reconciled estimate, labelled as an estimate), and tags for browsing.
The team is named as Weave names them, except members under 18: an admin setting on `/admin` (audited) shows their
full name, their first name only (the default), or no name ("and 1 more team member"). A member whose age Weave
doesn't say counts as under 18 here.

**Projects from before Krater.** People finished Project Ganymede projects before Krater existed. The gallery lists
them after Krater's own, on the same pages, with the month they finished in place of a compute spend. They have no
proposal, budget or compute here, so they are `PastProject` rows, not projects (`krater.services.past_projects`).

- Admins add them on `/admin/gallery`, or invite the people who built them, by Patchwork ID. Adding one is by
  invitation only: an invited member writes theirs on `/past-projects` and submits it, and an admin publishes it or
  sends it back with a note. Withdrawing an invitation stops new ones and submissions; what they added stays.
- Until it's published only admins and whoever added it can see an entry or its images; to anyone else it's a 404.
  Its owner can't change it while it waits for an admin (they can take it back) or once it's public.
- To be submitted or published it needs a one-sentence summary, a write-up and at least one person credited.
- People with a Patchwork account are credited by Patchwork ID and named as the gallery names any team, with the same
  setting for members under 18. People without one are credited by a typed name, the one place Krater stores a name
  (`docs/weave-integration.md` "Member data"); whoever writes it confirms they agreed to it, and it may not hold an
  email address.
- Every invitation, submission, submission taken back, decision, edit of a public entry and deletion is in the audit log. Slack tells the
  admins' alerts channel about a submission, and the member about an invitation or a decision.

**Image storage:** S3-compatible object storage, as a placeholder until a provider is chosen (see Open questions).
Uploads use presigned URLs, and only objects from approved completion revisions and published past projects are
served publicly.


## Budget handling

- The **ceiling** is the sum of the project's `BudgetEntry` rows. Approvals, amendments, admin adjustments and reclaims
  all add entries, so the ledger doubles as the audit trail.
- **Spend** is Krater's live estimate from the price each machine was actually rented at (disk from create, GPU only
  while running), corrected every hour from Vast's own charges. A correction downwards reaches Quilt as
  `spend.corrected`.
- **Price multiplier** (added Nov 26, 2026). An admin can set, per provider, the multiple of its own price a budget
  pays: at 0.2× a $1.00/h machine costs the budget $0.20/h. A rental keeps the multiplier it was rented at. Budgets,
  holds, a job's target and max, and its spend cap count the multiplied price; the organization's spending caps and
  the credit reserve count the provider's own. Vast takes bids, so it stays at 1.00×.
- **Fixed price** (decided Dec 23, 2026). A provider can have one price for an hour of a machine, whatever its GPUs and
  however many of them a job uses, and nothing else to pay: partner compute, $0.15 until an admin sets another. The
  member names no price there. A queued job starts at the price of that moment; a running one keeps its own.
- **Longest max runtime** (decided Dec 23, 2026). Set per provider by admins: 30 days on partner compute and 7 days
  elsewhere by default. Jobs already queued or running keep theirs.
- **Saving at a limit** (decided Dec 26, 2026). A batch job is stopped a little before its max runtime or its spend cap,
  timed so that its outputs and checkpoints are stored at the limit. It may go over by up to 10 minutes when saving takes
  longer than estimated. The job form, the job's page and the guide say so.
- **Priorities** (decided Dec 23, 2026). Admins give a project's jobs, or one job, one of five priorities, from Lowest
  to Highest, with a reason. Queued jobs start by priority, then by the longest wait. A priority never stops a running
  job, except for a cluster job as below.
- **Cluster jobs** (decided Dec 23, 2026; [compute/clusters.md](compute/clusters.md)). On partner compute, one job can run
  on several machines that start together and reach each other over encrypted links. Admins set the most machines of one
  job; until then there are none. Each machine costs the price of a machine. A lost machine is replaced, and the command
  starts again everywhere from the newest checkpoint that every machine has or can get. Machines keep copies of each
  other's checkpoints; when one can't be had and the only choice left is to start from nothing, the job ends as failed
  instead. Machines that finish are kept free for the
  cluster next in line. Krater may stop smaller jobs to replace a lost machine, and only if an admin allows it to start a
  cluster; never a job with a higher priority. Machines' addresses go only to the same cluster's runners.
- **Models** (added Dec 25, 2026; [compute/models.md](compute/models.md)). A job can name a public model on Hugging Face,
  or a folder of its project's inputs, and finds it on the machine before its command starts. Krater checks each download,
  and refuses a model that asks for a licence, because it can't accept one for a member. Partner machines keep models
  for the next job. On a cluster job, each machine can get only its own layers.
- **Files of another job** (added Dec 25, 2026; [compute/runner.md](compute/runner.md)). A finished job's outputs and
  checkpoints can be inputs of a later job, and a job on one machine can start from another one's checkpoints. Both only
  within one project. The earlier job's files stay as they are, and use no storage quota a second time.
- **Deleting a job's files** (added Dec 30, 2026; [guides/compute-jobs.md](guides/compute-jobs.md#deleting-a-jobs-files)).
  The team, or an admin, can delete a finished job's outputs, checkpoints and logs, all, by kind, or file by file and
  folder by folder, while the project
  goes on: never while a job still to finish reads them or its machine may still upload, and not once the project has
  finished (its files then stay until their deletion date, if there is one). Each delete is in the audit log.
  **Admins can delete any project's files no matter what** (decided Dec 30, 2026: admins are all powerful): job files,
  inputs, workspaces and uploaded SIFs, past every rule above, a box holding its workspace and a job using a SIF. Where
  a rule would stop the team, the admin gives a reason, which the audit event keeps with the rules set aside. A box
  whose workspace an admin deleted can't save it any more. Krater's own short hold on a SIF it is reading still waits.
- **Partner machines' use** (decided Dec 23, 2026). A partner machine's agent reports the machine's own CPU, memory,
  disk, network and GPU use, and nothing while the partner uses the machine or outside the site's hours. Admins see the newest figures and charts of
  the last 24 hours, one reading per 5 minutes, deleted with job metrics. Admins also see on a cluster job's page how
  fast data goes over its machines' links; members don't. No page shows an address. Nothing is billed or stopped on these figures.
- **Who pays** (added Nov 26, 2026). Each provider is funded by `cash` (Vast), `credits` (a cloud's credits) or is
  `free` (nothing billed). Cash and credits spend both count against the budget: the ceiling, the warnings and the
  stop read the total. Quilt hears only the cash part. A free provider's machines accrue nothing and hold no budget, so
  they start with no budget left and the budget stop leaves them running; an admin's limit on one project's jobs at
  once there (`max_concurrent_per_project`, under **Providers** on `/admin/compute`) rations them.
- **Enforcement** (details in [compute/scheduler.md](compute/scheduler.md)): Krater only rents within the project's
  hourly cap and remaining budget (holding a job's expected cost), warns the project channel at 80% of the ceiling and
  again at 95% (a final warning to save work), and stops and destroys the project's machines one minute before it
  would pass 100%. There is no grace period past the ceiling (decided in patchworklabsorg/krater#2). The warnings go
  to Slack right after the scheduler pass that writes them, but the time between the final warning and the stop is
  not guaranteed: a fast burn, a small ceiling or an hourly correction from Vast's charges can put both in one pass.
- **No automatic expiry.** Stalled projects are reclaimed manually by an admin (`BudgetEntry(reclaim)`).
- **Quilt.** Krater tells Quilt (Patchwork Labs finance) about each submission, each ledger entry and each change of
  spend, through Quilt's patch API. The events go through an outbox table in the same transaction as the change.
  See [quilt-integration.md](quilt-integration.md).

## Verification before funding

Changed Nov 6, 2026. A project can be submitted, reviewed and approved before anyone on the team is verified. What
waits is everything that funds it: the budget its approval grants, and its compute. Krater adds no budget and starts
nothing for it until Weave has cleared every team member. Weave owns the checks, so every Patchwork Labs app can use
them, and Krater stores none of them (`krater.services.clearance`, `krater.services.grants`).

- **ID verification.** Weave's identity verification (a document, reviewed by Weave's identity team). Weave's
  directory sends `verification_status`: `needs_submission`, `pending`, `verified` or `ineligible`. Only `verified`
  clears the member. A record without the field (an older Weave) doesn't clear them, and Krater logs a warning.
- **The guardian, under 18.** Weave asks a parent or guardian to consent by email for a member under 18, and its ID
  verification passes a member under 18 only with that consent granted and the parent or guardian on the call
  (Weave's docs/KYC.md "Pass rules"). An email link proves control of an inbox, not parenthood; the call checks the
  guardian too. So for a minor, `verified` already includes the guardian, and Krater clears them on it. (Changed Nov
  12, 2026: Krater used to also wait for the directory's `guardian_verified`, which only a separate Weave admin step
  sets, so minors who had passed with their guardian on the call stayed held.) Until a minor passes, the reason shown
  says a parent or guardian consents and joins the call. A record without `minor` is treated as "not known to be a
  minor", and Krater logs a warning.
- **No directory record.** Weave's directory answers 404 for anyone the Krater app may not serve, a minor whose
  guardian consent is missing or was revoked included. A 404 doesn't clear, and the member is listed as "not
  available in Weave (no access to Krater)".
- **The team** is the project's lead plus its accepted members, as it stands when the budget is released or compute
  is asked for. While anyone is waiting, the project page and the new-job page list the whole team, each member
  marked *Verified* or *Not yet* with the reason, so who has already passed shows too.
- **The budget is held.** A proposal approval, an amendment approval that raises the ceiling, and an admin increase
  write their `BudgetEntry` at once only if Weave clears the team right then. Otherwise the grant is held (a
  `HeldGrant`): the approval goes through, but the ledger, and so Quilt's `budget.committed`, has nothing yet, and
  the project's ceiling stays where it was ($0 for a new project). A worker task asks Weave every five minutes and
  writes the held entry, with the approver as its actor, once every member is cleared. The project page shows the
  held amount, and the project's Slack channel hears when it's held and when it's released. Each team member it waits
  on also gets a Slack DM from the app with a link to Weave's verification page (the same words for everyone: Krater
  doesn't keep why someone isn't cleared). Admins see every held grant at the top of `/admin`.
  - **"Awaiting verification."** While its budget is held for verification, or Weave hasn't cleared its team, an
    approved project's status reads *Approved · awaiting verification* on its page, the home page, `/admin`, Slack's
    decision message and the funder packet. Nobody sets it: it goes once Weave clears the team. A funding hold
    (see "Funding holds") shows instead while one is set. Nothing about verification stops a member submitting or a
    reviewer approving; under-18s without guardian consent, and members not yet ID-verified, can do both.
  - **One at a time.** While a grant is held, nothing else may change the project's budget: amendments can't be
    started or approved, and admins can't adjust or reclaim it. The amount decided at approval stays right. The one
    exception is an amendment while a funding hold is set (see "Funding holds").
  - **Cancelled** when the project is withdrawn or completed first. Nothing was granted, so there's nothing to give
    back.
  - A cut (an amendment that lowers the ceiling, an admin cut, a reclaim) grants nothing, so it never waits.
- **What else waits.**
  - Queueing a job or a box: web, API and CLI all go through `compute_jobs.submit_job`.
  - Resuming a stopped box.
  - The scheduler renting a machine for a queued job. A job queued before a member's verification lapsed waits in
    the queue, with the reason on its page, and spends none of the provider's search quota.
  - Someone joining a team whose project already has budget, since they could reach a machine that's running.
- **What doesn't.** Submitting, reviewing and approving. A machine that's already running isn't stopped when a member's verification lapses, and the
  scheduler still starts a machine that stopped itself after losing contact with Krater: both were rented while the
  team was cleared.
- **When.** Krater asks Weave's directory fresh at each of those points, the same way it checks roles. The scheduler
  asks once per project per pass, and the release task once per held grant per run.
- **No override.** This is a safety rule. An admin can't clear a member or release a held grant in Krater, and
  Krater has no setting to turn it off.
- **Weave down.** A grant decided then is held, and nothing starts, with "try again". Krater never guesses.
- **The project page and the new-job page** list the members Weave hasn't cleared and the reason for each, and link
  to Weave's verification page.

```mermaid
flowchart TD
    A[Grant budget, queue a job, resume a box, rent for a queued job, or join a funded team] --> B[Ask Weave's directory, fresh, for each team member]
    B -->|Weave can't be reached| X[Hold: try again]
    B -->|404, no record| N[Hold, and list the member: not available in Weave]
    B --> V{verification_status: verified?}
    V -->|no or missing| H[Hold, and list the member with the status]
    V -->|yes, which for a minor includes the guardian| OK[Member is clear]
    OK --> E{Every member clear?}
    E -->|yes| G[Write the budget entry, or start]
```

Until Nov 6, 2026 the guardian check blocked the approval itself (Oct 12, 2026), and ID verification wasn't checked.

## Funding holds

Some projects are worth approving before Patchwork can pay for them: the money isn't there yet, or a third party
(a funder such as OSPool) has to review the project first. A reviewer approving on the web, or an admin deciding, picks
*Fund it now?*: yes, or approve it as **awaiting funding** or **awaiting 3rd party review** (`Project.funding_hold`,
`krater.services.funding_holds`). Approvals from Slack can't pick one. With more than one approval needed, a hold
any approving reviewer asked for applies once the approval counts.

While the hold is set:
- the approval counts and the project is `approved`; the team, reviewers and `/admin` see *Approved · awaiting
  funding* (or *· awaiting 3rd party review*);
- every grant (the approval's, an amendment's, an admin increase) is held as a `HeldGrant` whatever the team's
  verification, so nothing reaches the ledger and Quilt hears of the budget only once it's granted;
- no compute starts: new jobs and box resumes are refused, and jobs already queued wait. Machines already running
  are left alone, and budget already granted isn't taken back;
- the team can still amend (or ask for a top-up), since a funder's review can take a long time and the team may need
  to change the application meanwhile. The amendment's new total is set against the budget approved so far, counting
  what's held (`grants.committed_cents`), and approving it replaces the held grant: the old one is cancelled and the
  new total less the ledger's ceiling is held instead (`grants.replace_pending`), so there's still one hold, and an
  amendment that only changes the text keeps the amount. A held approval stays an approval in the ledger when it's
  released. The approved revision moves to the amendment, so the funder packet shows the new answers. If the hold is
  cleared while the amendment is in review and the team still waits on verification, approving it replaces that hold
  the same way. A rejected amendment changes nothing. A held admin increase is never replaced: it blocks starting or
  approving an amendment until it's released. Maintainer decision (Dec 16, 2026).

An admin sets, changes or clears the hold on any approved project from its page, with a reason: an `AuditEvent`
(`admin_set_funding_hold`, `admin_clear_funding_hold`) and a post in the project's channel. Clearing it releases the
held budget at once if Weave clears the team, and otherwise leaves it on the usual verification hold. An admin can't
clear the hold on their own project, since that would fund it; another admin has to.

## OSPool grants

Once OSPool approves Patchwork's projects, a few small grants can run on the OSPool instead of on Krater's dollars
(`krater.services.ospool_grants`; how-to in [guides/ospool-grants.md](guides/ospool-grants.md)). Maintainer decisions
(Nov 7, 2026): one registered OSPool project name per grant (`PatchworkLabs_Ganymede01`, say), with an adult Patchwork
staff member as its PI; the team runs with its own OSG accounts; Krater only reports, with no cap and no alerts, and
values the usage at what renting the GPU would have cost.

- **Recording.** An admin records the grant on an approved project, from its page: the OSPool project name, the day
  usage counts from (UTC), the GPU to value it as, and optionally a price per GPU-hour with where it comes from (a
  neocloud's posted price). It writes an `AuditEvent` (`admin_record_ospool_grant`) and a post in the project's channel.
  Refused unless every team member is a verified US resident (asked fresh; Weave down refuses), the project holds no
  Krater budget (reclaim it first), and the name isn't another grant's. The project's pending budget hold is cancelled
  and its funding hold cleared, so no dollars reach the ledger or Quilt: OSPool capacity is free, and every ledger
  entry would become cash through Quilt. An admin can't record one on their own project. A project has one grant.
- **No Krater budget, ever after.** Once a project has a grant, nothing adds to its ledger (`grants.partner_funded`,
  checked in `grants.grant`): an approved amendment moves the approved answers but grants nothing, the team can't ask
  for a top-up, an admin increase is refused, and a held grant left on it is cancelled, never released. Maintainer
  decision (Dec 17, 2026).
- **Usage.** A daily worker task (`ospool_usage_import`, `KRATER_OSPOOL_USAGE_IMPORT_CRON`) reads each grant's usage
  per UTC day from OSG's public accounting (GRACC, `krater.ospool.accounting`): GPU-hours, core-hours and jobs of the
  user's jobs (`ResourceType: Payload`, never the pilots that ran them), from the summary index only, which names no
  person. OSG corrects recent days, so each import reads the last 35 again and replaces their hours. Two failed days
  in a row open an admin alert. Krater sends OSG nothing.
- **Value.** Each day is valued at the grant's price, else Krater's own on-demand price for the GPU (its Vast samples,
  else the catalog). A day keeps the price it was first valued at; a day without a price gets one when Krater has
  one. An admin changes the GPU or price from the project page (`admin_change_ospool_valuation`), for later days only.
  OSG doesn't record which GPU a job used, so the value is an estimate, shown as one. Core-hours of jobs that used no
  GPU (the summary records with no GPU-hours) are valued the same way at Krater's CPU price per core-hour
  (`/admin/compute`), each day keeping its first CPU price too; a GPU job's cores come with its GPU's price, so they
  aren't counted twice. Days imported before Krater read the CPU-only part are read again from the start, once.
- **Display.** To its team, reviewers and admins the project shows *Approved · OSPool*, and its page has an *OSPool grant* card
  (totals, worth, the last 30 days with usage, when it was last read). See the next point.
- **Named only on a granted project.** On a project with a recorded grant, its team (and people invited to it),
  reviewers and admins read "OSPool": the badge ("Approved · OSPool"), the grant card, the residency line and the
  posts in the project's Slack channels. `ospool_grants.names_ospool` decides, in one place. Everywhere else it says
  "partner", or nothing: other projects (the residency line names the OSPool to admins only), the review queue's
  residency filter, and the public Help guides. Admin pages, the audit log, the funder packet and the two OSPool
  guides on Help (listed and served to admins only) keep the name. `/admin` lists every grant. The funder
  packet's *OSPool usage* field (ticked at first) adds the hours to date (never their dollar worth) for a project with a grant.

## Admin overrides

At any point an admin can:
- approve or reject at either review stage, bypassing `ApprovalPolicy`;
- adjust an approved project's budget up or down, or reclaim unspent funds;
- set a project's own hourly cap per rented machine, or put it back to the default;
- change the GPU, GPU count, cores or hours a team's compute estimates ask for (see below; its answers are changed
  as "Reviewer edits" says);
- set, change or clear a project's funding hold (see "Funding holds");
- record an OSPool grant, or change what its usage is valued at (see "OSPool grants");
- change Krater Compute's policy numbers, globally or for one project (`/admin/compute`);
- cancel a team's job, change its limits or its place in the queue, move it to another machine while it runs, and stop, resume,
  move or end its box;
- start a changed copy of a team's queued, failed or cancelled job (see "Admin copies of a job");
- withdraw a project.

The exception is the admin's own project (they lead it, are on its team or are invited to it): they
can't decide it, add to its budget or raise its hourly cap, so an admin can never fund their own work without someone
else signing off. Another
admin, or the normal review, has to do it. The one budget nobody else signs off is the small fixed one of an admin's
test project (see "Admin test runs"). Cutting or reclaiming its budget and withdrawing it are still allowed.

No override clears a team member (see "Verification before funding"): the budget an admin approval or increase
grants is held, and the compute waits, until Weave clears the team.

Every override writes an `AuditEvent` with who, what, when and a required reason. Budget changes also write a
`BudgetEntry`. Overrides are posted in the project's channel so reviewers can see them. A decision is
also listed under its revision on the project page, with its reason, and the team reads why an application came back at the
top of that page.

### Admin copies of a job

A team's job can be stuck in a way that its own settings cause: it asks for 12 machines and 10 fit. An admin can queue
a copy with another number of machines, disk, max runtime or command (`krater.services.job_copies`), on the project's budget and
with its secrets. Decided 2026-12-26:

- **No conflict of interest.** The admin doesn't join the team, so their review of the project still counts. An admin on the
  team or invited to it can't use this.
- **The command may change too.** Admins can read a project's files and log in to its boxes anyway.
- **The team is told, not asked:** in the history of both jobs, and in the channel, with the reason. It can cancel the copy.
- **Nothing else is skipped.** Budget, caps, holds, verification, file approval and provider permissions hold as for the
  team's own job.

If the old job still waits, it is cancelled in the same transaction, and the copy gets its place in the queue (not a
job that its max wait would cancel: the wait is counted from there, so it starts anew). The copy
belongs to whoever queued the old job, so notices about it reach the team.

### Admin changes to the compute asked for

A partner such as OSPool can ask a team for other hours or another GPU. Once the team agrees, an admin makes the
change on the project page, so the team needn't resubmit. (A clearer answer is a reviewer edit: see "Reviewer
edits".) The change goes to the revision the funder packet sends: the approved one, else the newest one (a draft too,
as the packet sends drafts). A project in any status can be changed, as the packet can send any project. Not on the
admin's own project, and never without a reason.

- **What** (`krater.services.compute_requests`): the machine (a GPU and how many, or CPU only with each instance's
  cores and RAM and how many instances) and the hours, for the proof of concept and the finished product. The change
  is stored beside the team's estimate, which keeps its prices and dollar totals; the budget doesn't change (that is
  Adjust budget). An admin can make a GPU estimate CPU only (the cores are then required), or a CPU-only one a GPU,
  such as for a team that picked "another card" for CPU work. A blank field, or the team's own value, keeps the
  team's.
- **Later revisions.** The next revision (an amendment, or the draft a rejection reopens) keeps the change to each
  estimate until the team changes that estimate's machine or hours; a change made after the next revision opened goes
  to the same estimate in it too. Never across: an amendment's "what you need now" starts as a copy of the team's
  finished-product estimate, without the admin's change, and a later change to the finished product stays on the
  finished product. Maintainer decision (Dec 17, 2026), after one change showed on both of an amendment's estimates.
- **Change log.** Each change writes an `admin_adjust_compute` `AuditEvent` with the old and new asks and the reason
  (at most 1,000 characters, so the Slack notice holds it), and is posted in the project's channel. The project
  page's **Compute changes** card lists them, newest first, to the team, reviewers and admins. The audit log is its
  only store.

### Admin console and access

**Admin console.** The navigation bar shows an Admin link to anyone whose cached roles include `ganymede:admin`.
That check is for display only: every `/admin` page still checks Weave fresh. Read-only views:
- `/admin` has search (by title or the lead's Patchwork ID) and a status filter on the project table, and the latest
  audit events.
- `/admin/activity` lists every `AuditEvent`, newest first and paged. With `?project=`, it shows that project's
  events and its `BudgetEntry` ledger, linked from the project page's Admin card.
- `/admin/live` lists the jobs and boxes queued or holding a machine on every project, each linked to its job page.
- `/admin/stats` has Krater's totals over 7, 30 or 90 days, 12 months, all time or chosen dates ("Statistics" below).

**Statistics** (`krater.services.stats`; added Jan 1, 2027). Counted from Krater's own records each time the page opens,
in whole UTC days, and compared with as many days before when Krater has records of all of them. Admins' test projects
are in no figure.
- **Accelerator hours** are the time machines ran times the GPUs their job had, plus the GPU-hours of OSPool grants. A
  machine's time comes from its events, because `run_seconds` starts again at 0 when a stopped box is resumed. Jobs with
  no GPU have core-hours, shown apart.
- **Granted** is the budget ledger without its reclaims, which are shown apart, as is budget on hold.
- **Spent** is cash only, as Quilt is told it. What credits, partner machines and the OSPool gave is a figure of its own,
  at the prices Krater values them at.
- A cluster counts as one job. Projects from before Krater count only as completed projects.
- **Public.** `GET /api/v1/stats/accelerator-hours` needs no sign-in and answers with the accelerator hours of all time
  (`accelerator_hours`, to a tenth) and when they were counted (`as_of`), for other websites to show
  (`Access-Control-Allow-Origin: *`). Each web process counts at most every 5 minutes. Everything else, such as projects,
  partner sites, providers and any shorter period, is for admins only.

**Container images.** `/admin/images` lists every image members have named, with the digest each machine got, and
inspects one from its registry: its config and build history. With image scans on, it also lists what the scans found.
A private key blocks an image for everyone. A high or critical vulnerability only warns, with the fixed version if there
is one. A setting makes those with a fix block too, and then an admin who isn't on the team can allow the image, with a
reason (`docs/compute/images.md`).

**Uploaded SIFs.** For compute that runs only SIF files, a team can upload a finished SIF of up to 20 GB and name it in
a job in place of an image. An admin who isn't on the team allows this for each project, with a reason and an audit
event. It is off by default. While image scans are off it is off everywhere, unless a setting of its own lets uploads
run without a scan: then the project's page marks each such file "Not scanned". The worker computes the file's sha256
and checks that it is an amd64 SIF. With scans on, the scan must pass before a job starts. A file belongs to its project
alone, and counts in its storage quota (`docs/compute/sif-uploads.md`).

**Admin SSH access to boxes.** Every Krater admin's SSH keys are on every box, next to the owner's, with nothing to
request (Adam, 2026-11-08). Who is an admin comes from Weave: the worker copies Weave's admin list every five minutes,
and a box picks up a change within a heartbeat. If Weave can't be reached for an hour, no admin's keys are sent.
Changes to the list write an `AuditEvent`. The new-box form and the job page tell the team, and the job page names
the admins (`docs/compute/runner.md` "Admin access").

**A shell in a running job.** Partner machines have no boxes, so a member can open a terminal in their own running job
there, to debug it. Any job of any project can have one, once an admin turned shells on for the provider, the partner agreed
and the machine passed its test for them. An admin can stop shells for a project. Only the member who queued the job and admins can open one. An admin gives a reason,
which the team reads. There is no root and no `sudo`, and sessions are limited in time and data. Krater keeps who, when
and how long, never what was typed (`docs/compute/shell.md`).

### Admin test runs

On `/admin/compute/tests` an admin queues short tests of Krater's own compute, one kind or all at once, and sees how
the last test of each went (`krater.services.admin_tests`).

- **What can be tested** follows from the enabled providers and what each can do: a GPU job at each kind of price, a
  CPU-only job, and a box. A provider added later shows up by itself, and one that is off until an admin turns it on for
  a project can be tested without that. A provider with no GPUs gets only the CPU-only job, and every test runs on one
  machine.
- **Limits.** A test takes the best value at or under $1.00/h unless the admin sets another price, never above the
  hourly cap. Partner compute has one fixed price, which a test pays when the admin sets none. It is cancelled after 30 minutes without an offer. A job shows the hardware, saves one file and runs as a
  smoke test; a box is stopped after at most 30 minutes and destroyed an hour later. Each stops once it has cost $1.00,
  or the admin's own amount up to $10.
- **Whose budget.** Each admin has one test project, made at their first test, with no proposal, team or Slack channel.
  It gets `KRATER_COMPUTE_TEST_BUDGET_CENTS` ($20 by default) once. That is the only budget an admin gets without
  someone else signing off, so it is never refilled: another admin adds more from the project's page.
- **The rules stay.** ID verification, the caps, the stop switch and the image checks hold as for any job. The project
  can't be withdrawn, and only its admin launches on it, while they are one.
- **Where it shows.** Its spend and machines are in the compute overview and on `/admin/live`, not in the lists of
  members' projects, the funder packet or the reviewers' pages. Quilt hears only of submitted projects, so it doesn't
  hear what tests cost.

## Deployment architecture

Everything runs in Docker and is defined in one Compose file, so it can run on any host. The existing host (alastor) is
arm64; the images build for both, and the runner Krater sends to rented machines is a separate amd64 binary.

| Service | What it is |
| --- | --- |
| `portal` | FastAPI web app: UI, OIDC, Slack endpoints, public gallery, the runner API rented machines call |
| `worker` | Same image, runs background jobs: the compute scheduler and spend loop (the only holder of the Vast key), Slack work, reviewer-channel sync, events to Quilt |
| `db` | Postgres |
| `storage` | Temporary self-hosted S3-compatible storage (SeaweedFS) for the gallery's images and job images and, unless they have a service of their own ([dev/r2.md](dev/r2.md)), the compute files |

Networking:
- Slack must reach `portal` over public HTTPS.
- Rented machines must reach the portal's runner API (`/runner/v1/`) and the storage host over public HTTPS.

**Stack:** Python + FastAPI + Postgres; the runner on rented machines is a small Go binary.

## Open questions

1. **Screenshot storage provider.** Temporarily a self-hosted SeaweedFS container (`storage` in docker-compose).
   MinIO was ruled out because its community edition stopped publishing images in 2025. Still to pick a long-term
   provider (e.g. R2/B2/S3, or keep SeaweedFS with backups). A reminder is set to circle back.
2. **How members run compute:** decided 2026-10-11. Krater Compute instead of SkyPilot: jobs and SSH boxes submitted on
   the project page, rented by Krater. See [compute/README.md](compute/README.md) for what still needs a paid check.
3. **What happens at the ceiling:** decided 2026-10-22 (patchworklabsorg/krater#2). Warn at 80%, warn a final time at
   95%, and stop every machine one minute before 100%, with no grace period. Members checkpoint before the stop.
   Revisit a grace margin only if the staging run shows a large drift from the Vast bill.
4. **Weave changes:** resolved. Krater needs the Weave stack patchworklabsorg/weave#156 to #161, plus app roles
   (patchworklabsorg/weave#165) and the directory API (patchworklabsorg/weave#166), tracked in
   patchworklabsorg/weave#163. All of it was merged to Weave `main` on 2026-10-07. Each deployment still needs Krater's
   roles and the `directory` scope set up on its Weave app. See [weave-integration.md](weave-integration.md).

## Parked / future work

Designed for, not built now:

- **In-progress project visibility:** letting members see active projects, to avoid duplicate work.
- **Multi-approval policy, and reviewer tiers by budget size:** `ApprovalPolicy` rows support both (`min_approvals`,
  `min_budget_cents`, `required_group`). There is no decision to use them yet, and no page to edit them ([FUTURE.md](FUTURE.md)).
- **Comment mirroring from Slack,** if the channel link turns out not to be enough.
