# Share proposals with OSPool

How an admin sends OSPool the Ganymede projects they choose. OSPool approves every user and every project after
Patchwork's own review, and only US residents may use its capacity, so each project on the page says whether its
whole team is verified US residents in Weave. The rules are in [SPEC.md](../SPEC.md) "Funder packet".

## Make the PDF

1. Open **Admin**, then **Share with OSPool** (`/admin/funders/ospool`).
2. The page lists every project and proposal, newest first, with its status, the amounts requested and granted, and
   its team's US residency. Nothing is ticked.
3. Tick the projects to send. **Open** shows a project's full page.
4. Under **What to include about each project**, tick the fields to send (see below).
5. Choose **Download PDF**.
6. Send the file to OSPool yourself. Krater doesn't send it, and OSPool needs no Krater account.

In the PDF, each project starts with its title and a table of the short facts you ticked (status, proof-of-concept compute,
team, residency, repo), followed by the team's answers in full, with their headings, lists and links formatted.
Proposals can't hold images, so an image a team linked from another site shows as a link to it.
Emoji are left out.

Each download asks Weave again for the teams' names and residency (when those fields are ticked). If Weave can't be
reached, Krater makes no file and says so; try again in a minute. Each download is recorded in the audit log with your
Patchwork ID, the projects and the fields in it.

## What is in it

For each ticked project, its title and the fields you tick. Ticked when the page opens: the one-sentence summary,
how the team will use the compute, where its training data comes from, its status (with *awaiting funding* or
*awaiting 3rd party review* when it's held), the proof-of-concept compute as hardware and hours (no dollar amounts),
the team's names and size, whether every team member is a verified US resident, and, for a project with an OSPool
grant, its OSPool usage to date (see [ospool-grants.md](ospool-grants.md)), and the reviewers' **Notes for partners**
when a project has them.

Reviewers and admins write those notes in the **Reviewer notes** box on the project's page. It holds two notes:
**Internal notes**, which never leave Krater, and **Notes for partners**, which go in the PDF. The team never sees
either. The project page says "partners": OSPool is named there only once the project has an OSPool grant.

Unticked until you tick them, since they're the team's own answers: the write-up, the experience answer, the contest
or professor, whether anything would stop them open-sourcing it, the repo link, and the finished-project compute.

Team members under 18 are named in full unless you choose otherwise under **Team members under 18** (first name
only, or not named). That choice is for the file only: the public gallery keeps its own setting. Someone Weave doesn't
return (a closed account, say) is counted but not named.

Never in it, whatever you tick: emails, Patchwork IDs, demographics answers (Weave keeps those sealed), project secrets
or compute logs. Weave doesn't give Krater a member's country, so the PDF says
only whether every member is a verified US resident.

## OSPool asks for changes

When OSPool asks a team for other hours, another GPU or a clearer answer, and the team agrees, make the change
yourself: the team needn't resubmit. In the project page's **Admin** card, **Compute requested** changes the GPU and how
many, or for CPU only the cores and RAM per instance and how many instances, and the hours. A team that picked
"another card" for CPU work can be made **CPU only** there, so the PDF counts core-hours, not GPU-hours. **Edit application**, under the application on the project page, changes the
answers. Each needs a reason. The PDF then sends the change: export it again if you sent one already. The team's
channel gets your reason, and the team sees it on the project page, so leave OSPool's name out of it unless the project has an OSPool grant.

## A team isn't OSPool-ready

The project page tells reviewers and admins who on the team isn't a verified US resident (the "Not all US residents"
line). Each member does the residency check on Weave's verification page. You can still send the project; the PDF
says its team isn't all verified US residents.
