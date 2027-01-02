# Using Krater

Krater is the Project Ganymede portal from Patchwork Labs. You apply for compute there, the review happens in a
private Slack channel with your team and the reviewers, and once you're approved you spend your budget on GPU
machines that Krater rents for you. When you're done, you write up what you built, and it goes in the public
gallery.

This guide covers everything except running compute. For that, start with [Your first job](first-job.md), then
[Running jobs and boxes](compute-jobs.md).

**Start:** [The life of a project](#the-life-of-a-project) · [Before you apply](#before-you-apply) ·
[Writing your application](#writing-your-application) · [Your team](#your-team) · [Submitting](#submitting) ·
[Review](#review)

**Once approved:** [Your budget](#approved-your-budget) ·
[Progress updates and top-ups](#progress-updates-and-top-ups) ·
[Amendments](#asking-for-more-budget-amendments) · [Finishing and the gallery](#finishing-completion-and-the-gallery) ·
[Crediting Patchwork Labs](#crediting-patchwork-labs)

**Also:** [Withdrawing](#withdrawing) · [Slack](#slack) · [Search and shortcuts](#search-and-shortcuts) ·
[Questions](#questions)

## The life of a project

1. **Draft**: you write the proposal and choose **Save and submit for review**. Saving a draft doesn't send it:
   reviewers aren't asked to look at it until you submit it.
2. **Pending review**: reviewers decide. A rejection, with a reason, sends it to **Changes requested**; you edit it
   and submit again.
3. **Approved**: you have a budget and run your work, and share progress updates as you go. Need more? Ask for a
   **top-up** (or change the plan with an **amendment**); it's reviewed the same way, and the project stays approved
   meanwhile.
4. **Pending completion review**: you submit your final write-up. Reviewers approve it, or ask for changes
   (**Completion changes requested**) and you resubmit.
5. **Completed**: the project is in the public gallery.

You can withdraw a project at any point before it's completed.

| Status | What it means for you |
| --- | --- |
| **Draft** | Only your team sees it. Save as often as you like; nothing is checked until you submit |
| **Pending review** | Reviewers are looking at it. Discuss it in the project's Slack channel |
| **Changes requested** | A reviewer rejected it with a reason. Edit the draft and submit again |
| **Approved** | You have a budget and can run compute, once your team is verified and a reviewer has chosen where your jobs run |
| **Approved · awaiting verification** | Approved, but the budget waits until every team member is verified in Weave |
| **Approved · awaiting funding** or **· awaiting 3rd party review** | Approved, but Patchwork can't fund it yet. An admin releases it |
| **Approved ·** and a partner's name, or **· Partner grant** | A partner funds your compute outside Krater's budget. Krater only shows what you used |
| **Pending completion review** | You've submitted your final write-up |
| **Completion changes requested** | Reviewers asked for changes to the write-up |
| **Completed** | Done. Published in the gallery |
| **Withdrawn** | Closed by its lead or an admin |

## Before you apply

You sign in to Krater with your **Patchwork account** (Weave). Every Patchwork member can use Krater; there's nothing
extra to request. Krater gets your name and details from Weave and keeps only your Patchwork ID, which looks like
`PWL5A1B2C3D4` and is on your Weave account page.

To **submit** a proposal you also need:

- **Full membership of the Patchwork Labs Slack.** New members join Slack as guests until they accept the code of
  conduct. Krater checks this when you submit, because review happens in a Slack channel. If you're blocked, the
  page says "Join the Patchwork Labs Slack and accept the code of conduct before you can submit." (Some sponsored
  groups don't need the Patchwork Slack. Weave decides that, and you follow the review on the project page instead.)
- **Your demographic answers saved in Weave.** Funders need them. Weave keeps them sealed; Krater only learns that
  you've answered. If you haven't, the project page links to Weave's form and brings you back afterwards.

To **get funded**, every member of your team needs to be **verified in Weave**:

- **ID verification**, which Weave's identity team reviews;
- for anyone **under 18**, a **parent or guardian**: they consent by email in Weave first, then join your
  verification call.

You can write, submit and even be approved before that. What waits is the money: the budget and any compute. Start
your verification early, since it takes time.

## Writing your application

Choose **New proposal** on your home page. Nothing is required while you draft, and **Save draft** keeps your work.
A saved draft isn't sent to anyone: when it's ready, **Save and submit for review** at the bottom of the form sends it
([Submitting](#submitting)).
The form has three parts.

### You

Your name and Patchwork ID come from Weave. Then:

- **Who are you, and what's your experience in this field?** Up to 300 words. Be concrete: what you've built, what
  you've studied, links to past work.
- **Applying as a group?** Invite teammates by Patchwork ID (see [Your team](#your-team)). You can add more later.

### The project

- **Project name.**
- **What is your project, in a sentence normal people would understand?** One sentence, up to 300 characters.
  Reviewers read this first, and so does everyone in the Slack feed.
- **What is it, what does it build on or depart from, and why does it matter?** The write-up, up to 500 words.
- **Repo link** (optional). Krater asks Stash, Patchwork's archive, to keep a copy of what's there when you submit,
  so reviewers see what you sent in even if the repository changes later.
- **Are you doing this as part of a contest or with the help of a professor?** Neither, a contest, a professor, or
  both, and which.
- **Is there anything that would stop you from open-sourcing the project?** Leave it unticked if nothing would. If
  you tick it, say what would. The gallery shows open-source projects, so reviewers want to know early.

### Compute

- **How are you going to use the compute?** What you'll train or run, and roughly how.
- **Where does your training data come from?** Name your data sources. The Submission Criteria ask for this.
- **Two estimates** of what it costs:
  - the **proof of concept**: the first step, and **the amount approval funds**;
  - the **finished product**: where the project is heading. This is for reviewers' information only; you'd ask for
    it later with an amendment.

  For each, first choose **where it runs**, if the form asks. **A rented machine** is priced by its cards, at what Vast charges
  now. **Partner compute** has [one price for a whole machine](partner-compute.md#what-it-costs): give the cards in each
  machine and how many **machines at once**, for one job over several machines or for several jobs at the same time. Krater
  multiplies them. You only say what suits your project: Krater's admins decide
  [where its jobs run](compute-jobs.md#where-your-jobs-run). If they choose another place, its prices
  count, and the same budget may last less long there.

  For a rented machine, pick a **card** (a GPU model), **how many**, about how many **hours**, the **rental** type
  (interruptible is much cheaper and can pause) and a **safety margin**. Krater works out the cost as you fill these
  in and puts it in the amount to request; there's nothing to press. (Without JavaScript, an **Estimate** button does
  it instead; it doesn't save.) You can give your
  own price per card-hour (for a card Krater has no price for, say) and request a different amount from the
  estimate. If your project needs no GPU, pick **CPU only** instead of a card, then give the cores and RAM
  each instance needs and how many instances run at once (an instance is one machine or job). Krater prices it per
  core-hour, for every instance; RAM isn't priced. You can give your own price for one instance per hour instead.
  Reviewers see the estimate, Krater's price when you gave your own, and the amount you asked for, flagged
  when they differ a lot.

[GPU pricing](/pricing) shows what each card costs now, and [price history](/pricing/history) how it moves.

**Ask for what the first step really needs.** Reviewers may approve less than you asked for, to fund a smaller first
step. You can always ask for more later with an amendment once the first step works.

## Your team

A project has one **lead** (whoever created it) and any number of **team members**.

- **Inviting:** anyone on the team (or an admin) can invite a Patchwork member by **Patchwork ID**, from the
  application form or the project page, any time until the project is completed or withdrawn. Krater can't find
  people by email: ask your teammates for their Patchwork ID.
- **Accepting:** an invitation grants nothing until it's accepted (**Join**, or **Join the team**), from the
  invitee's Krater home page or the project page.
- **What members can do:** everything the lead can, except withdrawing the project or removing others. That's editing
  and submitting drafts, starting amendments and the completion, running jobs and boxes, seeing compute output and
  files, and managing project secrets.
- **Leaving and removing:** a member can leave. The lead or an admin can remove anyone, but not while that person has
  a job or box that hasn't finished.
- **Verification counts for everyone:** the budget and compute wait until every accepted member is verified. Someone
  joining a project that already has budget is checked too.
- **Conflicts of interest:** anyone on the team, or invited to it, can't review the project.

The gallery credits the whole team.

## Submitting

When the draft is complete, tick **I've read the Ganymede Submission Criteria, and my project meets them** (it links
the criteria) at the bottom of the form and choose **Save and submit for review**. It saves your edits first, then
submits. Krater checks that every answer and both estimates are there, and that you're a full Slack member with
demographics answered. If something is missing, your edits are still saved and the form marks what's missing. A
draft's project page says **Not submitted yet** until you do, and has a **Submit for review** button too.

Once it's submitted:

- the project becomes **Pending review**;
- Krater creates a **private Slack channel** for the project and invites your team and every reviewer;
- it posts there that your proposal is in review. The reviewers decide in a channel of their own, or on the website;
- a new project's first proposal gets one line in the Ganymede feed channel;
- Stash starts archiving your repo link.

Submitting isn't final. While your proposal is in review you can still change it with **Edit application** on its
project page, with a short note for reviewers. A rejection opens a new draft with your answers in it, and you can
submit again. An amendment or a completion write-up can't be changed while it's in review. Reviewers can fix a submitted answer for you (ask in the channel); the project page shows
what they changed and why.

## Review

Reviewers discuss your proposal in the project's channel. Answer their questions there: that's what the channel is
for. Decisions are made with the buttons in Slack or on the project page. Krater posts each one in the project's
channel, mentioning the project's lead.

- **Approved.** The project becomes **Approved**, and its budget is granted: the amount you asked for, or **less**,
  if a reviewer chose to fund a smaller first step, or now and then **more**, if the work needs it. In that case the
  project page, the review list and the Slack decision say "Approved for $50.00 of the $180.00 asked for" (or "...,
  more than the ... asked for") and give the reviewer's reason.
- **Rejected.** A reason is always given, in Slack and on the project page. The project becomes **Changes requested**,
  and a new draft opens with your previous answers. Edit it and submit again: it's the same project, with a new
  revision.

Some projects need more than one approval; the project page says how many more it needs.

## Approved: your budget

The project page shows three numbers:

- **Ceiling:** the total budget granted so far;
- **Estimated spend:** what your machines have cost, estimated live, and on Vast corrected hourly from its charges;
- **Remaining:** ceiling minus spend.

What can hold you back after approval:

- **Verification.** Until every team member is verified in Weave, the budget is **held**: the project reads
  *Approved · awaiting verification*, the ceiling stays at $0, and the page lists who it's waiting on and why. Each of
  them gets a Slack message with a link to Weave's verification page. Krater checks every five minutes and adds the
  budget as soon as the last check passes. Nobody can override this in Krater.
- **Nowhere to run yet.** A reviewer or admin chooses where your project's jobs run, usually with the approval. Until then you have your
  budget, but can't run a job. The project page says so, and there's nothing you need to do.
- **A funding hold.** A project approved as *awaiting funding* or *awaiting 3rd party review* keeps its budget held
  until an admin clears the hold. You can still start an amendment or ask for a top-up meanwhile, to change your
  answers or the amount: if it's approved, the new total is held in place of the old one.

Then it's yours to spend on compute: [Running jobs and boxes](compute-jobs.md). Krater warns the project's Slack
channel at 80% and 95% of the ceiling, and stops every machine just before 100%. There's no automatic expiry, but an
admin can reclaim the budget of a project that has stalled.

## Progress updates and top-ups

Once a project is approved, share what you've done with **Share progress** under **Progress updates** on its page:
results, what worked and what didn't, links to a repo or demo, in Markdown. The team, reviewers and admins see it on
the project page, and Krater posts it to the project's Slack channel. Each update notes the budget at the time (spent
of the ceiling) and how many jobs and boxes ran since the previous one, so reviewers can follow along. From a
terminal: `krater update <project> -m "..."` (or `-f notes.md`), and `krater updates <project>` lists them.

**Published a dataset, a model or a demo?** Put its link in **Published work** on the update, one per line (`--link`
in the terminal), as soon as it's online: don't wait for the completion. It stays on your own account, on Hugging Face
for example, and Patchwork keeps a private backup copy. The link must be public, with no access gate. When the work
changes, list it again in your next update, and we copy it again. If we can't copy it (a private or dead link, or a
very large repository), the project page tells you for 30 days.

When you need more budget, choose **Request a top-up**. Say what you've done so far (reviewers read that first, and
a top-up without it is hard to approve), how much more you need, and what it's for, then tick the Submission
Criteria box. That submits an amendment with your approved application unchanged and a new total of today's budget
plus the amount, so it's reviewed exactly like one (see below): your current budget keeps working while it's in
review, reviewers may approve less or more, and if it's rejected nothing changes. One top-up or amendment can be in
review at a time. To change the application itself, start a full amendment instead.

## Asking for more budget: amendments

When the first step works and you need more, the quickest way is a top-up (above). To change the application
too, choose **Start amendment** on the approved project's page. It opens
the application again with your answers, and:

- the compute estimate starts from your **finished product** estimate: the extra compute the next stage needs;
- the amount is the project's **new total**: the budget approved so far plus that estimate. You can change it, lower
  included (an amendment can also cut the budget).

Tick the Submission Criteria box and submit it. It's reviewed the same way. While it's under review **the project
stays approved and keeps its current budget**, so your jobs keep running. If it's approved, the difference is added
(reviewers can approve a lower or higher new total than you asked for). If it's rejected, nothing changes.

You can't start an amendment while an earlier grant is still held for verification. A funding hold doesn't stop
one: the budget held counts as approved, and if the amendment is approved its new total is held instead.

Started one by mistake? **Discard draft**, at the bottom of the edit page, puts the project back as it was.

## Finishing: completion and the gallery

When the project is done, choose **Start completion** on its page. It opens the completion form; fill in:

- **Final write-up**, in Markdown: headings, lists, tables, code blocks and links all work. Upload images beside the
  text box (up to 20); each one adds `![Describe the image](...)` where your cursor was. Replace the description:
  it's what screen readers and search engines read.
- **Primary image**: the picture the gallery shows on its list and at the top of your page. PNG, JPEG or WebP up to
  5 MB; wide images (about 16:9) look best.
- **Demo link**, **repo link** and **tags** (comma-separated, for browsing).

**Preview in the gallery** opens your card and page as the public will see them, without saving or publishing
anything.

Choose **Save and submit for review**, and reviewers look at it in the same channel. If they ask for changes, the
project becomes **Completion changes requested**: edit and resubmit. When it's approved:


- the project becomes **Completed** and appears in the [gallery](/gallery), with the team, the compute it used (as an
  estimate) and your write-up;
- spend is frozen, any unspent budget goes back to Patchwork, and the project's machines are destroyed;
- the Slack channels stay open for a week, then are archived (Krater posts the date). Archived channels stay
  readable and searchable.

You can keep running compute while your completion is under review.

**Names in the gallery.** The gallery names the team as Weave does, except members under 18 (or whose age Weave
doesn't know), who are shown by first name only unless an admin chose otherwise.

**A project from before Krater.** If an admin invited you, your home page has a link to add a Project Ganymede project
you finished before it ran on Krater. Write it up, credit everyone who built it, add pictures and submit it. An admin
publishes it or sends it back with a note; Krater tells you on Slack either way.

## Crediting Patchwork Labs

To credit us for your project's compute, use the badge or the line below. Both work in a "Supported by" or
"Acknowledgments" section.

**The badge**, for a README, a model card or a website. It reads well on light and dark pages.
[See the badge](../assets/compute-by-patchwork-labs.svg).

In Markdown:

```markdown
[![Compute provided by Patchwork Labs](https://raw.githubusercontent.com/patchworklabsorg/krater/main/docs/assets/compute-by-patchwork-labs.svg)](https://patchworklabs.org)
```

In HTML:

```html
<a href="https://patchworklabs.org"><img src="https://raw.githubusercontent.com/patchworklabsorg/krater/main/docs/assets/compute-by-patchwork-labs.svg" alt="Compute provided by Patchwork Labs" height="48"></a>
```

Beside other logos, change `height` to match them, but keep it at 40 or more so the small text stays readable. The width
follows. Please don't change the colors or the wording.

**One line of text**, where an image doesn't fit:

```markdown
Compute provided by [Patchwork Labs](https://patchworklabs.org).
```

**In a paper**, in the acknowledgments:

```text
Compute for this work was provided by Patchwork Labs through Project Ganymede.
```

## Withdrawing

The project's lead, or an admin, can **Withdraw project** from its page at any point before it's completed. It
can't be undone. Unspent budget is reclaimed, its machines are destroyed, Stash stops archiving its links,
and the Slack channels are archived a week later.

## Slack

| Channel | What's in it |
| --- | --- |
| Your project's private channel | Your team and every reviewer. A notice when you submit, then the decision; discussion with reviewers, budget held and released, budget warnings, box notices, data transfer warnings and admin overrides |
| The Ganymede feed | One line for each new proposal. No decisions |
| Direct messages from the Krater app | When your approved budget is waiting on your own verification, and, if the admins turned it on, a weekly reminder of a draft you haven't submitted, a few times at most |

Reviewers also have a reviewers-only channel for each project, where they decide; nobody on your team is ever in it.
New reviewers are invited to open project channels automatically. If you leave or are removed from a team, you're
taken out of its channel.

## Search and shortcuts

When you're signed in, press **Ctrl+K** (**⌘K** on a Mac) on any page, or choose **Search** in the top bar.

- **Find a project:** type at least two letters of its title. You find the projects you're on, at any status. Reviewers
  also find other teams' projects once they've been submitted, and admins find all of them. It shows the five newest that
  match.
- **Go to a page:** type part of its name, such as `pricing`, `ssh` or `help`.
- **Switch between light and dark**, or **sign out**.

Move with the arrow keys and open with **Enter** (**Ctrl+Enter** or **⌘Enter** for a new tab). **Esc** closes it. Before
you type, it lists what you opened from it lately; that list stays in your browser and goes when you sign out.

It can also show results from other Patchwork apps, which open in a new tab. If one of them doesn't answer, or you aren't
signed in there, it says so, and the other results still work.

## Questions

**Can I edit my proposal after submitting?** Yes, while it's in review: **Edit application** on the project page.
Reviewers can fix an answer for you too, or reject it so you get a new draft to edit. Once it's approved, an
amendment changes it too, even while it's awaiting funding or a 3rd party review.

**How much should I ask for?** What the proof of concept needs, with a margin. Use the estimator; reviewers compare
your amount with it.

**Do I need my own Vast account?** No. Krater rents the machines and pays from your budget.

**What happens to money I don't spend?** It's reclaimed when the project is completed or withdrawn.

**Can someone outside Patchwork join my team?** They need a Patchwork account first, then you invite them by
Patchwork ID.

**Can I use my own computer's GPU or another cloud?** No. Krater runs jobs on machines it rents and, for projects
that an admin allows, on [partner compute](partner-compute.md). It also tracks compute that a partner grant funds.

**Who sees my project?** Your team, reviewers and admins while it's in progress. The public sees it only once it's
completed, in the gallery.
