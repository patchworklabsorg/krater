# Reviewing and running Krater

For Ganymede **reviewers**, who decide proposals, and **admins**, who look after budgets, holds and compute. Roles
come from Weave: Krater's `reviewer` and `admin` roles on your Patchwork account. Krater has no role settings of its
own, so to give someone a role, change it in Weave. Krater checks Weave again for every action that changes
something, so a removed role stops working at once.

Members' side of all this: [Using Krater](using-krater.md) and [Running jobs and boxes](compute-jobs.md).

- [Reviewing](#reviewing)
- [Choosing where its jobs run](#choosing-where-its-jobs-run)
- [Approving for less, or more](#approving-for-less-or-more)
- [Funding holds](#funding-holds)
- [Verification before funding](#verification-before-funding)
- [The admin page](#the-admin-page)
- [Admin overrides](#admin-overrides)
- [Compute settings](#compute-settings)
- [Allow partner compute](#allow-partner-compute)
- [Build a definition file](#build-a-definition-file)
- [Allow uploaded SIFs](#allow-uploaded-sifs)
- [Shells in running jobs](#shells-in-running-jobs)
- [Watching compute](#watching-compute)
- [Funders](#funders)
- [Alerts](#alerts)

## Reviewing

### Where to review

- **Slack.** Each submitted project has two private channels:
  - `ganymede-<project>-…`, with its team and every reviewer: talk with the team here. It shows when a revision is in
    review, and then the decision.
  - `ganymede-rev-<project>-…`, reviewers only, never anyone on the team: talk among yourselves here. The review
    message is posted here: the stage, the amount asked for, the one-sentence summary, and **Approve** and **Reject**
    buttons. Reject asks for a reason in a dialog. Krater posts the decision in both channels, however it was made. If you join or are invited to the team, you're taken out of it.

  Accounts an admin lists in `KRATER_SLACK_EXTRA_MEMBER_IDS` (a bot, a shared account) are in both, with no say in
  reviews.

  Projects submitted before reviewer channels came in keep their review message in the team channel until their next
  submission.
- **The web.** The **Review queue** (`/reviews`) lists every submission waiting for your decision. A project's page
  has the whole application, the estimates (flagged when the amount asked for differs a lot from the estimate), the
  Stash archives of its links, the team's verification and US residency, the revision history with every review, and
  the **Your decision** card, with **Approve** and **Reject**.

Use the web form when you want to [approve for less or more](#approving-for-less-or-more) or with a
[funding hold](#funding-holds): the Slack button always approves the full amount, with no hold. **Approve proposals on
the web if you can:** the form also asks [where the project's jobs may run](#choosing-where-its-jobs-run). Slack can't ask that.

### What you're deciding

There are three kinds of review, each under the same approval policy:

| Stage | What it asks for | Approval |
| --- | --- | --- |
| **Proposal** | The proof of concept's budget | Grants that budget (or another amount), and the project becomes approved. You also [choose where its jobs run](#choosing-where-its-jobs-run) |
| **Amendment** | A new total budget for an approved project | Adds the difference (or cuts, if the new total is lower). Rejecting changes nothing |
| **Completion** | The final write-up for the gallery | Completes the project: publishes it, reclaims unspent budget, destroys its machines |

A reason is required to reject, and the team sees it. A rejected proposal or completion reopens as a draft for the
team to revise; a rejected amendment just leaves the budget as it was.

### Top-up requests

A **top-up request** is the quick way an approved team asks for more budget without changing its application. It is
an amendment, decided like one: the same approval policy, the same **Approve** form, and on approval the amount you
enter is the **new total** (see [Approving for less, or more](#approving-for-less-or-more)). Rejecting it changes
nothing. What's different is what you read:

- The Slack review message says **Top-up request**, with how much more they ask for, the new total that makes, and
  how much of the budget they had spent when they asked.
- The project page shows **Top-up request (in review)** above the application: the amount, what it's for, and their
  progress so far. The application below it is the approved one, unchanged.

Judge it on the progress and the reason: what the first money bought, and what the next will. Teams also post plain
**progress updates** under **Progress updates** on the project page (and in the project's channel). Each one notes
the spend and the jobs and boxes run since the previous update, so the history is there when a top-up arrives. A
project has one amendment or top-up in review at a time.

### Reviewer notes

The **Reviewer notes** box on a project's page holds two notes that any reviewer or admin can edit, and that the team
never sees:

- **Internal notes:** anything reviewers should know. They never leave Krater.
- **Notes for partners:** what you'd tell a funding partner about the project. An admin can include them when
  sharing the project with a partner.

Each save is recorded in the activity log, with the new text. As with reviewing, you can't see or edit the notes of a
project you lead, are on the team of, or are invited to.

### Editing an application

A team can change its own proposal while it's in review, and nothing else it submitted. You can change any of it:
**Edit application** on the project page changes the submitted answers in place, at any point (in review, approved,
waiting on a funder). Use it for a typo, a clearer answer, or what a funding partner needs to read.

- It edits the revision in review, or else the approved one: what the funder packet and the gallery show.
- You can change the title, the repo link and the answers. The budget, the estimates and the amount asked for aren't
  here: they change through a review or an admin's budget action.
- Say why: the team reads it on the project page, and the project's channel is told what changed. The activity log
  keeps the old and new text.
- If the team has a draft open, it takes your change wherever they haven't changed that answer themselves.
- Approvals already given still count, so mention a bigger change in the channel.

As with notes, you can't edit a project you lead, are on the team of, or are invited to.

### Definition files

When definition files are on, the **Review queue** also lists the Apptainer files that teams submitted for their jobs.
Krater marks lines to look at, but it knows only common patterns: read the whole file. `%post` runs with internet access
on the machine that builds it, and the result runs in the team's jobs. Ask yourself:

- Does it start from an image you trust, named by digest?
- What does it download, from where, and is it pinned to a version, a commit or a checksum?
- Is there anything you can't explain, such as encoded text or a script run straight from a web address?
- Is there a secret in it? Refuse it, and tell the team to replace that secret.

Approve or refuse with a reason that the team sees. You can't decide on your own project's file. An approval covers
that text only. **Revoke** takes it back: queued jobs fail, and the page lists jobs that still run so that an admin can
cancel them. Such a job fails if it loses its machine.

### Rules

- **No self-review.** You can't review a project you lead, are on the team of, or are invited to. An approval from a
  reviewer who later joins the team stops counting.
- **One decision each** per revision. Only decisions on the current revision count; a resubmission starts again.
- **The approval policy** decides how many approvals a decision needs, by stage and budget size. With none set, every
  stage needs one approval from any reviewer. `/admin` shows the policy in force.
- **Approval doesn't wait for verification.** You can approve a project whose team isn't verified yet. Its budget is
  held until they are (see below).

## Choosing where its jobs run

**A new project can't run any job until a reviewer or admin chooses where.** That's part of approving its proposal: the
**Approve** form asks **Where may its jobs run?**, and so does an admin's **Decide without waiting for reviewers**. Tick at
least one place. With more than one, the team chooses for each job.

- **Approved with Slack's button:** the approval counts, but nobody has chosen yet. Choose on the project's page, at the top.
  Any reviewer or admin who isn't on its team can.
- **Waiting projects** are listed under **Nowhere to run jobs**, on the **Review queue** and on `/admin`. The decision in Slack
  says it too.
- **With several approvals**, the last one's choice counts.
- **To change it later**, an admin uses [the project's compute settings](#each-projects-providers). Approving an amendment
  doesn't ask, and changes nothing about it.

What the application asks for under **Where it runs** in its estimate is what the team would like. The places differ in
price, in what traffic and disk cost, and in the software they run: [all of them compared](compute-jobs.md#where-your-jobs-run).
For partner compute there is [more to set](#allow-partner-compute).

## Approving for less, or more

A team may ask for more than you want to fund at first, or less than the work needs. On the web **Approve** form (or
the admin's **Decide without waiting for reviewers**), change **Amount to grant (USD)** from the requested amount to
what you want to give, and say why in **Why another amount**. On the **Approve** form both are under **Grant another
amount**. The team sees the amount and your reason.

- It must be above zero. It can be less or more than they asked for.
- For an amendment, it's the **new total**, and must stay above the project's current budget. To add nothing, reject
  the amendment instead. An amendment that cuts the budget is approved as asked.
- With an approval policy that needs several approvals, the **lowest** amount any approving reviewer chose is
  granted, and an approval with no amount (Slack's **Approve** button) chose the request. So more than the request is
  granted only when every approval chose more. An admin override's own amount wins.
- An amount above the request counts toward the approval policy's budget sizes: granting $5,000 on a $100 request
  needs the approvals a $5,000 request would.
- The project page, the revision history and the Slack decision say "Approved for $50.00 of the $180.00 asked for"
  (or "Approved for $250.00, more than the $180.00 asked for"). The ledger and Quilt only ever see the amount granted.

When you grant less, the team asks for the rest later with a top-up or an amendment.

## Funding holds

Approve a project before Patchwork can pay for it with **Fund it now?** on the web approve form, under **Hold the
funding** or **Grant another amount, or hold**:

- **Yes:** the budget is added once the team is verified (the usual case);
- **No, awaiting funding**: the money isn't there yet;
- **No, awaiting 3rd party review**: a funder has to review it first.

While a hold is set, the project is approved and reads *Approved · awaiting funding* (or *· awaiting 3rd party
review*). Every grant is held, nothing reaches the ledger or Quilt, and no compute starts. Machines already running
aren't stopped.

The team can still **amend** the project (or ask for a top-up) while it waits. Review it as usual: its new total
counts the budget that's held, and approving it replaces the held amount with the new total, still held. An
amendment that only changes the answers keeps the amount, and the funder packet shows the new answers.

An **admin** sets, changes or clears a hold on any approved project from its page, with a reason. Clearing it
releases the held budget at once if the team is verified, and otherwise leaves it waiting for verification. An admin
can't clear the hold on their own project.

## Verification before funding

Krater grants no budget and starts no compute until Weave has cleared **every** team member:

- ID verification (`verified` in Weave). For a member under 18, Weave passes it only with a parent or guardian's
  consent on file and the guardian on the call, so nothing else is needed.

Until then an approval's budget is **held**. The project reads *Approved · awaiting verification*, its page lists who
it's waiting on and why, and each of them gets a Slack DM with a link to Weave's verification page. Krater checks
every five minutes and releases the budget, credited to the approver, once everyone is cleared. `/admin` lists
every held grant.

This is a safety rule: **no admin can override it** in Krater. Verification is done in Weave. While a grant is held,
nothing else may change the project's budget: no amendment, adjustment or reclaim.

## The admin page

`/admin` (the **Admin** link in the top bar) has:

| Section | What it shows |
| --- | --- |
| Status counts | How many projects are in each status |
| **Nowhere to run jobs** | Approved projects for which nobody has chosen [where their jobs run](#choosing-where-its-jobs-run). Only there when there are any |
| **Budget held** | Every held grant: the amount, and who or what it's waiting on |
| **Partner grants** | Every project a partner funds outside Krater's budget |
| **All projects** | Search by title or the lead's Patchwork ID, filter by status; ceiling, spend and remaining for each |
| **Recent activity** | The latest audit events. **All activity** (`/admin/activity`) has the full log, and per project the budget ledger |
| **Approval policy** | The policy in force |
| **Public gallery** | How the gallery names members under 18: full name, first name only (the default), or not named. How many projects from before Krater wait for you |
| **Delivery to Quilt** | Whether budget and submission events have reached Quilt, Patchwork's finance system, with retry and dismiss for any it refused |

Its other pages: **Statistics** (`/admin/stats`, accelerator hours, dollars granted and spent, projects and jobs over
the time frame you choose, with how each is counted at the bottom; the accelerator hours of all time are also public, as
one number at `/api/v1/stats/accelerator-hours`), **Drafts** (`/admin/drafts`, every proposal and amendment a team hasn't submitted, with what would
stop a submit now: missing answers, Slack, demographics, a repository Krater can't read; and the weekly Slack reminder
to those teams, off until you turn it on there), **Live compute** (`/admin/live`, every queued and running job and box),
**Images** (`/admin/images`), **Past projects** (below), the funder page (a button at the top of `/admin`) and
**Compute settings** (`/admin/compute`).

**Images** lists every image members used, except definition files and uploaded SIFs, and can inspect
one. Above that list are the **Imports**: the Apptainer files that Krater builds from job images, each with its state, its error and the jobs that
wait for it. You can show one state only. **Try again** builds a failed import again, and is audited. The button is there
only while imports are on and the project can run jobs. Jobs that failed with the import stay failed, so their team must
submit them again.

### Projects from before Krater

**Past projects** (`/admin/gallery`) puts projects people finished before Krater in the public gallery.

- **Add one yourself** when nobody who built it will: start with its name, then write it up, credit people and add
  pictures. **Preview** shows it as the public will see it, and **Save and publish** puts it in the gallery.
- **Invite a past participant** by Patchwork ID to write their own. Only people you invite can. The alerts channel says
  when they submit one: open it, change what you like, then **Save and publish**, or **Send it back** with a note.
- **Who built it**: use Patchwork IDs for people with an account, so the gallery follows its rule for members under
  18. Type a name only for someone without one, and only once they agreed to be named (with a parent's or guardian's
  agreement for anyone under 18).
- Saving a published entry changes the gallery at once. **Take it out of the gallery** makes it a draft again.

## Admin overrides


Each project's page has an **Admin** card. Every action needs a reason, writes an audit event, and is posted in the
project's Slack channel so reviewers see it.

| Action | What it does |
| --- | --- |
| **Decide without waiting for reviewers** | Approve or reject the current revision, bypassing the approval policy. Can grant less or more, or approve with a funding hold |
| **Adjust budget** | Add to or cut an approved project's budget by a signed amount (`500.00` or `-500.00`). An increase is held until the team is verified. A cut can't go below what's been spent |
| **Reclaim budget** | Take back unspent budget, such as from a stalled project |
| **Funding hold** | Set, change or clear the project's hold |
| **Hourly cap** | The most any one machine of the project may cost per hour, or back to the default ($5) |
| **Compute requested** | Change the machine (a GPU and how many, or CPU only with the cores and RAM per instance and how many instances) or the hours in the team's proof-of-concept or finished-product estimate, such as when a partner asks and the team agrees. On an estimate for partner compute, also how many machines at once. **Machine** can turn a GPU estimate into CPU only, for a team that picked another card for CPU work. Partners see the change. The team's estimate and the budget don't change |
| **Withdraw project (admin)** | Close it: unspent budget reclaimed, machines destroyed, channels archived a week later |
| **Record a partner grant** | For a project a partner funds instead of Krater's budget. Admins: see the grant guide on Help |

Every change to the compute shows in the project page's **Compute changes** card, with its reason, to the team,
reviewers and admins. To change the team's answers, use **Edit application** (see "Editing an application").

**A team's stuck job.** On the page of a queued, failed or cancelled job, **Start a changed copy** queues it again with
another number of machines, disk, max runtime or command. Use it when a job waits for more than there is, such as 12 machines
where 10 fit. You don't join the team, so you can still review the project.

- If the old job is still queued, it's cancelled at the same time and the copy takes its place in the queue. If Krater
  refuses the copy, the old job stays. A job that is to be cancelled after its max wait starts at the end of the queue instead, so
  that its wait starts anew.
- The copy runs on the project's budget and gets its secrets. Everything that stops the team's own jobs stops it too: budget,
  spending caps, funding holds, verification, file approval and the providers the project may use.
- The copy starts from the beginning, and the page says so if the old job ran before. Only a job on one machine that has ended can go on
  from its checkpoints.
- Your reason is in both jobs' history and in the project's Slack channel. Don't name machines or partners in it.
- It's for jobs, not boxes, and not for a project whose team you're on or invited to: run the job as a member then.
- In a terminal: `krater copy <job> --machines 10 --reason "Only 10 machines fit"`.

**Other changes to a team's job.** On its page you can also cancel it, change its limits, and stop, resume, move or end a
box. Its place in the queue is on **Queue and priorities**. Each of these needs a reason, which the team reads in the job's
history and in Slack. In a terminal, add `--reason "..."`; that needs `krater` 0.10.0 or newer. If you're on the team, you act
as a member and need no reason.

**Your own project** (you lead it, are on its team or are invited): you can't decide it, add to its budget, raise its
hourly cap or clear its funding hold. Another admin, or the normal review, has to. You can still cut, reclaim or
withdraw it.

**No size limit.** Krater has no absolute cap on a grant: a reviewer can approve any amount, even more than was asked
for. The approval policy can require more approvals above a budget size, and the per-machine hourly cap limits how fast a budget is
spent.

## Compute settings

`/admin/compute` holds Krater Compute's policy: global defaults, with per-project overrides (linked from each
project's Admin card, **Compute settings for this project**). Each change needs a reason and is audited.

| Setting | Default | What it does |
| --- | --- | --- |
| Reliability floor | 0.95 | Krater only rents hosts Vast rates at least this reliable |
| Bid margin | 10% | Krater bids an offer's minimum bid plus this, never above the job's max |
| Pause grace | 5 minutes | How long an outbid job waits before Krater raises its bid |
| Move after | 30 minutes | How long a job may stay paused before Krater moves it (target-and-max orders) |
| Box idle | 30 minutes | A box with no GPU or CPU use and no open session is stopped after this |
| Destroy stopped box after | 24 hours | Then its machine and disk are destroyed; its workspace stays in storage |
| Data transfer price cap | $20 per TB | Krater rents no host above it, each way |
| Data transfer warning | 10% | Members confirm, and the channel is warned, at this share of the budget |
| Runner start deadline | 10 minutes | A running machine whose runner hasn't reported is destroyed and its job tried on another machine; after 3 machines the job fails |
| Heartbeat timeout | 30 minutes | A machine whose runner goes silent is destroyed and its job failed |
| Self-stop without Krater | 3 hours | A machine on Vast that can't reach Krater stops itself. Machines elsewhere don't |
| Box sync deadline | 10 minutes | How long a box (or a job, on **Stop and save**) may take to save before its machine is stopped anyway |
| Box resume timeout | 10 minutes | After this, Krater says that a stopped box's GPU is taken, and offers to start it elsewhere |
| Reconciliation alert | 10% | Admins are alerted when Vast's hourly charges differ from Krater's estimate by more than this |
| Storage quota | 50 GB | Checkpoints and outputs per project |
| Machines at once | 4 | The most machines one project may have running, starting or outbid; a stopped box doesn't count |
| Idle GPU warning | 30 minutes | A batch job whose GPU stays under 5% this long while its command runs gets one warning in its channel, however many machines it has (0 = off) |

Under **Providers**, each provider also has its **longest max runtime** (30 days on partner compute, 7 days elsewhere),
and partner compute its **price of a machine** ($0.15 an hour). A new price counts for queued jobs; running ones keep
theirs.

Partner compute can also run one job on several machines. **Most machines of one job** turns that on (2 to 64; blank is
off), and three ticks say what Krater may do for such a job: keep machines free for it when it is next in line, stop
smaller jobs to replace a machine it lost, and stop smaller jobs so that it can start (off by default). Krater never stops
a job with a higher priority. **Queue and priorities** shows what is kept free and for which job. A machine that such jobs lost twice
in 6 hours gets no more of them: `/admin/compute/partner` shows it, with the button **Use this machine again**. "Machines at once" doesn't count
their machines. How it works: `docs/compute/clusters.md` in the repository.

**Share of jobs per relay server** is for a relay that runs on more than one server; leave it blank otherwise. How it
works: `docs/compute/partner.md`, "More than one server for the relay".

Below the defaults are the **organization limits**, one value for all of Krater:

| Limit | Default | What it does |
| --- | --- | --- |
| Daily spending cap | Off | Compute spend across every project in a UTC day. At the cap Krater stops everything, as the stop switch does, until midnight UTC or until an admin raises it |
| Monthly spending cap | Off | The same for the calendar month (UTC) |
| Low credit alert | Off | The alerts channel hears when the Vast account's credit falls under this |
| Credit reserve | Off | Krater rents nothing new while the credit wouldn't cover this many hours of every machine it holds plus the new one; jobs wait, saying why |
| Message the submitter when a job ends | 0 (never) | 1: Krater's Slack app messages whoever queued a job when it fails; 2: whenever one ends. On top of the notice in the project's channel |
| CPU price per core-hour | $0.05 | What the application form prices a CPU-only estimate at (cores × instances × hours × this; RAM isn't priced), and what partner grants' CPU-only core-hours are worth. 0 means Krater's default, $0.05 |
| Delete finished projects' files after | 30 days | A completed or withdrawn project's checkpoints and outputs are deleted this long after it finishes. The date is fixed then and posted in its channel; 0 keeps them. With the result archive on, a completed project's results are kept at `/admin/archives` |

The spending caps use Krater's own estimate, which trails Vast's charges by up to an hour, so leave a margin.

At the top is the **stop switch**, with a reason: **Stop and save** or **Emergency stop**. Within a minute Krater
starts nothing and searches for nothing. It destroys every batch job's machine (the jobs go back in the queue and carry
on from their last checkpoint later) and stops every running box. **Stop and save** first has each job upload its
checkpoints and each box its /workspace, for up to the box sync deadline; **Emergency stop** doesn't wait. **Turn compute back on** undoes it; queued
jobs get the stopped time back on their max wait. See the [compute runbook](compute-runbook.md) for when to use it.

Under **Providers**, each provider has its own stop switch and two settings, each saved with a reason:

- **Price multiplier.** What the provider's prices count at against project budgets. At 0.2 a machine the provider
  charges $1.00/h costs a budget $0.20/h, for credits Krater got free, so teams use them. New rentals use it; a
  running machine keeps the multiplier it was rented at. Vast stays at 1, because its bids are in its own dollars.
  The organization's spending caps and the credit reserve still count the provider's own prices.
- **Data transfer price cap.** Replaces the global cap for that provider; blank uses the global one.

`/admin/compute` also shows Vast's daily search quota and any hourly spend check that didn't match Vast's charges.

### Each project's providers

You choose where a project's jobs run [when you approve it](#choosing-where-its-jobs-run). To change that, or to choose for a
project that has nowhere yet, open **Compute settings for this project** on its Admin card, and go to **Providers**. Jobs already
queued or running keep theirs.

Projects approved before this choice was part of the approval may still be on **Every enabled provider**: everything that is on, except partner
compute. Choose **Only these** to limit one.

## Allow partner compute

Each project needs a reviewer's or admin's yes for partner compute. What the team does is in
[Running on partner compute](partner-compute.md).

1. Tick **Partner compute** when you [approve the project](#choosing-where-its-jobs-run). Tick **Vast.ai** or **Lambda** too only if the
   team should also be able to rent there. For a project that is approved already, an admin opens **Compute settings for this project** on its
   Admin card, goes to **Providers**, chooses **Only these** and ticks them there, with a reason.
2. As an admin, in the project's compute settings, set what the team asked for: **Machines at once** (4 by default; the machines of a job on several don't
   count) and the **Storage quota** (50 GB by default, for the checkpoints, outputs and inputs of all its jobs).
3. [Review its definition file](#definition-files), and [have it built](#build-a-definition-file) once the project is approved and
   its team verified. Before that, the team can't queue a job there.
4. Check the budget. A running job holds the price of its machines for its whole max runtime.

For a job on several machines, **Most machines of one job** under **Providers** on `/admin/compute` must be on too.

## Build a definition file

Where Krater builds them itself, approving a [definition file](compute-jobs.md#definition-files) as an admin also builds
it, on a machine that Krater rents and deletes. After another reviewer's approval, press **Start a build** on the version's
page. An admin on the project's team can't. The page shows the step it is at, or why it waits: Krater starts it by itself
once that is over. If the build fails, the page says at which step, but not what Apptainer printed: the team has to build
the file on its own computer to see that.

If the page shows a command and a ticket when you press **Start a build**, you make the machine. For an approved file of an
approved project with a verified team:

1. Create a new amd64 Ubuntu 24.04 VM with 4 cores, 8 GB of memory and at least 80 GB of disk. It costs money, so get
   the spend approved first. It must have no cloud role, no private network and no other use.
2. Press **Start a build** on the version's page. An admin on the project's team can't, and nobody can while the project
   uses all of its storage quota. Krater shows a command and a ticket, once.
3. Connect with `ssh -a`, so that your SSH agent stays at home. Start `tmux`, so that a lost connection doesn't
   end the build. Paste the command. Paste the ticket when the script asks. It then uploads a test part, and stops
   before the build if Krater's storage doesn't take it. Never paste the ticket at a line that starts with `[build]`:
   that is the file's own output.
4. When the build ends, it asks for the ticket again and uploads the file. Paste it only if the prompt starts with the
   word that the script printed before the build. Within minutes the page shows the file's
   sha256, or what is wrong with it.
5. **Delete the VM**, also after a failure.

If the script says the network rules changed, it uploaded nothing. Delete the VM, revoke the approval and tell the
other admins. Never build on your own computer, on Krater's server or on partner compute: the file's author decides what
runs. The reasons are in [definition-files.md](../compute/definition-files.md).

## Allow uploaded SIFs

A team can ask to run a [SIF file that it built itself](compute-jobs.md#uploaded-sifs). Nobody reviews that file, unlike a
definition file. Krater checks its format and, with image scans on, scans it for private keys and known
vulnerabilities. The job runs in the same sandbox as every other job. It is off for every project until an admin allows
it.

**Don't allow it for any project until the proxy in front of the storage for images is set up for it.** The steps and a
check are in [storage.md](../dev/storage.md#the-store-for-job-images).

1. Open **Compute settings for this project** on the project's Admin card, and go to **Uploaded SIFs**. If it says that
   no uploaded SIF can run, that holds whatever you choose. It can also say that Krater runs these files without a scan.
   Then nobody looks in them for a key or a known vulnerability, so allow it only for a team you trust.
2. Ask yourself if you trust this team to run software that nobody read, and if a definition file would do.
3. Give a reason and press **Allow uploaded SIFs**. It is audited. An admin on the project's team can't allow it.

**Stop uploaded SIFs** takes it back, also with a reason; an admin on the team can do that. Queued jobs on such a file
fail, except those that wait for a funding hold or for the team's verification: they fail when that wait is over.
Running jobs go on: cancel them on their pages if they must end. The files stay until the team deletes them, or go with
the finished project's other files. The rules are in [sif-uploads.md](../compute/sif-uploads.md).

## Shells in running jobs

A member can open a terminal in [their own running job](compute-jobs.md#a-shell-in-a-running-job) on partner compute, to
debug it. It has the job's own rights and stays in its sandbox: no root, no `sudo`, no network that the job doesn't have.

Every project may use it, once it is turned on for the provider on `/admin/compute` and the machines are ready for it. To
stop it for one project:

1. Open **Compute settings for this project** on the project's Admin card, and go to **Shells in running jobs**.
2. Give a reason and press **Stop shells**. It is audited. Open ones end within a minute, and the jobs go on.

**Allow shells** turns it on again, for jobs that start from then on. An admin on the project's team can stop shells but
not allow them.

**You can open one in any team's job**, with a reason: `krater ssh --reason "It hangs after loading" <job>`. The team reads
the reason on the job's page and in their channel, so don't name machines or partners. You can read the project's secrets
there, as the job can.

## Watching compute

- **Test runs** (`/admin/compute/tests`) rents a real machine of any kind Krater can and runs a short job or a box on it,
  one kind or all at once, and shows how the last test of each went. Use it after a deploy or when a provider was down.
  Tests spend your own small test budget, which only another admin can add to.
- **Queue and priorities** (`/admin/compute/queue`) lists the queued jobs in the order they'll start. Give a job a
  priority there, or give all of a project's jobs one on the project's compute settings page. The highest starts first,
  then the one that has waited longest. A priority never stops a running job.
- **Partner machines** (`/admin/compute/partner`): after a job fails to start on a machine, Krater keeps new jobs off it
  for 6 hours. The page says so. If the machine is fine again, press **Use this machine again** there and give a reason. That also
  lets jobs on several machines use one that they lost too often. A machine with too little free disk still gets no job.
  A machine that is "Not polling" shows since when, and whether a job ran on it. The [alerts](#alerts) tell you too.
- **Live compute** (`/admin/live`) lists every queued job and every machine Krater holds, on every project.
- **Spend and storage** (`/admin/compute/overview`) shows, for the last 7 or 30 days, this month or all time, what
  each project spent, its budget left, its machines and queue, its storage against its quota, and its last check
  against Vast's charges; and across Krater, the spending caps, the Vast account's credit and how full storage is.
- **A job's page** is open to admins, with its output and files, so you can help a member debug.
- **Boxes:** every admin's SSH keys are on every box, next to the owner's (add yours under **SSH keys**). The box's
  page names the admins whose keys are on it. Logging in lets you read the project's secrets, and your open session
  keeps the box from stopping for being idle, so log out when you're done.
- **Budgets:** the project's channel is warned at 80% and 95% of the ceiling, and Krater stops the project's
  machines just before 100%.

## Funders

- The **funder page** (admins) lists every project and proposal, newest first, each saying whether its whole team
  are verified US residents. Tick the projects and the fields to include, and download a PDF to send. It never
  includes emails, Patchwork IDs, demographics or secrets, asks Weave again on each download, and is audited.
  **Members under 18 are named in full** unless you choose otherwise on that page: the gallery's setting doesn't count there.
- **Partner grants** let a partner fund a project's compute instead of Krater's budget. On a project with one, its
  team and reviewers see the partner named on the project's page and in its Slack channels. Signed in as an admin,
  Help lists the guides for both.

## Alerts

When something behind Krater keeps failing, the worker posts in the admin alerts Slack channel, again every 6 hours
while it lasts, and when it clears, saying how long it lasted. Each alert quotes the last failure: what failed and its
root cause (a DNS lookup, a connection refused or timed out ...). The Problems card on `/admin/compute` lists every
failure of the last 24 hours, kept for 14 days. It covers:

- a background task that keeps failing: the compute scheduler, spend reconciliation, cleaning up unfinished uploads,
  recording Vast's prices, releasing held grants, syncing admins' SSH keys to boxes, importing partner-grant usage, delivery
  to Quilt, archiving in Stash, Slack tasks, and draft reminders;
- Quilt's outbox backing up;
- Stash archive requests backing up;
- prices not refreshed;
- background jobs ending in errors, cut off by a worker that died, or stuck waiting behind a lock (worker tasks, not
  members' compute jobs);
- compute stopped, by an admin's stop switch or a spending cap;
- Vast charging for machines labelled as Krater's that Krater never rented;
- the Vast account's credit under the low credit alert, or out (always on);
- storage 80% full (when the server knows the store's size);
- a partner's machine that hasn't polled for 15 minutes, and a note once it has polled again for 15 minutes. Machines
  that stop together are one message, repeated once a day while they stay silent. It says since when, and whether a job
  was on them. You hear nothing of a machine that the partner paused or uses, that is outside its site's hours, or whose
  token you cancelled. One that comes and goes is announced at most three times a day, then only once it has polled for
  6 hours without a break. Change the 15 minutes under **Providers** on `/admin/compute`: "Alert when a machine hasn't
  polled for". Krater can't tell a machine that somebody switched off from one that broke: if it stays away on purpose,
  cancel its token.
- alastor's every-minute ping no longer reaching Krater: runners likely can't either, so Krater holds actions on
  silent machines until it's back. Only where `KRATER_EDGE_PING_EXPECTED` is on.

What to do about each is in the [compute runbook](compute-runbook.md).

A dead worker can't post, so an outside uptime check watches `/healthz/worker`, which fails once the worker has been
silent for 5 minutes.
