# Definition files

A team can bring its software as an Apptainer definition file instead of a Docker image. Patchwork reviews the file,
builds a SIF from it, and the project's jobs run that SIF (issue #132). It is for providers that run only SIF files
(`ProviderInfo.runs_sif`).

Off by default: `KRATER_COMPUTE_DEFINITION_FILES=true` turns it on. While it is off, its pages, API and build routes
answer 404, and a queued job that names a definition file fails. It doesn't depend on `KRATER_COMPUTE_IMAGE_IMPORTS`.

## The flow

1. A team member submits the file on the project's page, or with `krater definitions submit`. Krater stores the text and
   its sha256 as the next version. A version never changes: a correction is a new version, and leaves an approved one
   alone. This works from the moment the proposal is submitted.
2. Krater refuses what can never be allowed, and lists lines a reviewer must look at
   (`krater/compute/definition_text.py`).
3. A reviewer or admin approves or refuses the version, with a reason. Not somebody on the team. Each decision is an
   `AuditEvent`.
4. An admin who isn't on the team starts a build: whoever holds the ticket decides what is uploaded. The project must be
   approved and its team cleared (`require_team_cleared`). With [automatic builds](#automatic-builds), that admin's own
   approval of the file already starts it, and Krater does step 5 by itself.
5. A throwaway machine builds the SIF and uploads it. The worker reads the stored object, checks that it is an amd64
   SIF, and computes its sha256 and size (`krater/compute/definition_build.py`).
6. A job names the version. It must be the job's own project's, approved and built. `krater.compute.sif.for_job` gives
   the runner the file, by the same route as an imported image. Any number of jobs use one SIF at the same time.

## Refused at submit

- More than 64 KB, a line of more than 1,000 characters, control characters, and characters that show nothing or make a
  line read as something else.
- A `Bootstrap` that isn't `docker`, a registry that isn't a public host name, and a second `Bootstrap` or `From` in a
  stage.
- An image name with a tag and a digest. Apptainer 1.6.1 can't read one. Krater's message shows the form to use:
  `From: name@sha256:...`, with the tag in a comment.
- `%setup` and `%pre`, which run outside the container, `%arguments` and `{{ ... }}`, which can hide text from the
  check, and `%files` without `from <stage>`, which copies files of the build machine. With
  `from <stage>`, one or two plain absolute paths on a line.
- Every section and header the check doesn't know.
- A private key in the text, as everywhere in Krater (`krater.services.private_keys`).

The hints (a base without a digest, a script piped into a shell, a download, setuid bits and more) are common patterns
only. The approval is a person's reading of the text. Krater looks for each pattern on each line, and then in commands
that go over more lines. It does this once, at submit, and stores the hints. It stops after 1 second of processor time
or 200 hints, and then says that the file is too complex to check and must be read with care from that line on.

Right-to-left letters and digits are allowed. A browser would move the signs around them, so the page shows every
character in its stored order and marks each line that has them.

A rule can be newer than a stored version. Nobody can approve or build a version that today's rules refuse. A reviewer
can still refuse it, or revoke its approval.

## What an approval covers

The exact text of one version, not one SIF. When `%post` downloads something that changes later, the same text gives
another SIF. So each build is its own row, with its own key, sha256, size, date and admin, and a rebuild never replaces
an earlier one. A job takes the newest ready build when it is queued, and keeps it for all its attempts.

**Revoking.** Any reviewer or admin can revoke an approval. That ends open builds, and queued jobs fail. A job goes on
only while it keeps its machine. If it loses the machine, it fails, and doesn't move to another. The version's page
lists those jobs, each with the usual **Cancel job** button.

## The build ticket

A build has one ticket: 256 random bits, stored only as a sha256 and shown once. It works for 6 hours, as a Bearer
header on four routes under `/build/v1/`, and opens nothing else in Krater:

| Route | What it does |
| --- | --- |
| `GET definition` | The approved text and its sha256 |
| `POST upload` | With the size: URLs for one multipart upload to `images/<hash of the project id>/definitions/<build id>.sif` in the store for job images |
| `POST complete` | With the ETags. The ticket ends here |
| `POST progress` | Only for a machine that Krater rented: which step it is at, or which one failed, as one of a few fixed words |

An unknown, ended or expired ticket always gets the same 403. A size over 20 GB or over the project's quota gets 422 and
stores nothing. A `complete` that is sent again for the same build, because its answer got lost, gets the same answer.

**Quota.** SIFs built from definition files, and [uploaded SIFs](sif-uploads.md), count against the project's storage
quota when somebody chooses to store more: a new build, an uploaded SIF, or a member's upload of an input. No build starts while the quota is used up. They never stop a
running job from saving its checkpoints, outputs or workspace. SIFs that Krater converted from a job's Docker image,
and its private copies of those images, count in no quota, because the team doesn't choose them. The Files page shows
both.

**Room.** Images may not fill the storage that running jobs save to ([images.md](images.md), "Room for images"). So
Krater must know the size of its storage (`KRATER_COMPUTE_STORE_CAPACITY_GB`, or `KRATER_COMPUTE_IMAGE_STORE_CAPACITY_GB`
for a service of its own). Without it, or when the storage is too full, no build starts. A SIF that doesn't fit gets 422
at `upload`.

**Scans.** With `KRATER_COMPUTE_IMAGE_SCANS` on, a job waits until its SIF was scanned for private keys and known
vulnerabilities. It fails if that blocks the file, as a private key does ([images.md](images.md#scanning)). With signing
on, Krater then signs the SIF, and the page shows the sha256 of both files ([images.md](images.md#signing)).

**A lost SIF.** Before it rents a machine, Krater checks that the job's SIF is still in the storage. Krater can't build it
again by itself, so the job fails and says that an admin must build the version again.

So an active project can store up to its quota in SIFs, and its quota again in its jobs' files.

**Deletion.** A project's SIFs go with its other files, on the date it got when it finished
([images.md](images.md#deleting-images)). An unfinished job keeps its SIF until it ends. A build that is still open ends.
What a failed build left goes within the hour.

In a project that goes on, two kinds of ready SIF go too, within the hour: each one of a revoked version, and each one
with a newer ready build of the same version. No new job can run them, and they would count against the quota. One that
an unfinished job runs stays until that job ends. The build then shows as failed, with the reason, and keeps its sha256.

The upload is always multipart. Its URLs stop working when it completes, so nobody can change the file after Krater
computed its sha256.

## The build machine

`%post` runs any code its author wrote, with internet access. The approval is one protection, and the machine is the
other: a new VM that holds nothing, and is deleted after one build. `krater/compute/build_machine.py` is the script that
runs on it. As root it:

1. installs Apptainer 1.6.1 from its GitHub release, checked against a sha256 in the script;
2. sets public DNS servers, and loads firewall rules (nftables) that refuse all traffic to private, link-local, carrier
   NAT, reserved, multicast and cloud metadata addresses, over IPv4 and IPv6;
3. asks for the ticket, fetches the text and uploads a test part of 64 MB to the image store. If the store's public
   address doesn't take it, no build starts: it says what the store answered, and asks for the ticket to try again;
4. runs `apptainer build` as a user without rights, in a process namespace of its own, without a terminal, for at most
   3 hours. Each line of its output starts with `[build]`, has at most 60 characters after it and no control
   characters, so it can't pass for the script's own words. Before the build the script prints a random word. Paste the
   ticket only at the prompt that starts with that word: `%post` can't know it;
5. checks that the firewall rules are still exactly those of step 2. If not, it uploads nothing, and says to delete the
   VM and report it;
6. asks for the ticket again and uploads. It asks again after a mistyped ticket or an outage, with the check of step 5
   before each try. When the ticket ended, a new build of the same version gives another one: the script checks that
   it is for the text that was built. When the last answer got lost, the script says to look at the version's page
   first: Krater may have the file already.

The ticket isn't on the machine during the build. It isn't in the command, the shell history or a process's arguments.
On a machine that Krater rented, it stays in the memory of the script, which runs as root. The script deletes every copy
on the disk before it does anything else.

**What stays possible.** The check in step 5 catches careless cases only. A `%post` that breaks out of Apptainer and
becomes root can put the rules back, or lie to the script. It could also read the ticket at the second prompt. With it,
it can only upload another SIF for the same build, and it already decides what is in that SIF. So the VM must have
nothing to take: no cloud role, no private network, no other key, no other use.

Krater makes the machine itself ("Automatic builds"), or an admin does ("Building by hand"). Either way it is a disposable
cloud VM that can reach nothing else of Krater's: by hand, in an account that holds nothing else; on Azure, in a
subscription of its own or in the jobs' one, in a resource group and network of its own with no identity
([azure.md](azure.md#one-subscription)). A VM on Krater's own host sits next to production. A hosted CI runner has a small disk, and shows its log to everybody in a public
repository. Partner compute is never a build machine: the file's author must not run code there outside the job sandbox.

## Automatic builds

`KRATER_COMPUTE_DEFINITION_BUILDER=azure`, on the portal and the worker ([azure.md](azure.md#definition-builds) has the
setup). It is `by_hand` by default. Builds can run in the jobs' subscription with
`KRATER_AZURE_BUILDS_SHARE_JOBS_SUBSCRIPTION=true`, and staging's and production's in the same one: each Krater deletes
only the machines labelled with its own prefix ([azure.md](azure.md#one-subscription)). The code is `krater/compute/auto_build.py`.

**What starts one.** The approval of an admin who may start a build of that version. After any other reviewer's approval,
an admin presses **Start a build**. Either only writes down that a build is wanted, and by whom: the portal holds no key.
The worker's task `definition_build_machines` runs each minute and does the rest.

**When it can't start yet**, the page says why, and Krater asks again every 5 minutes: the proposal isn't approved, a
funding hold, a team member who isn't verified, no room in the storage, the project's quota, other builds
(`KRATER_COMPUTE_BUILD_MAX_OPEN`, 2) or the month's limit (`KRATER_COMPUTE_BUILD_MONTHLY_LIMIT_CENTS`, $20). It checks
with Weave each time that the admin who wanted it still may. If not, or if the project ended, it stops asking and says so.
**Don't build it** takes a waiting build back.

**The machine** has 8 cores, 16 GB of memory and 128 GB of disk. It runs the script above without a person. The first one
is one that the provider may take back, since it costs a fifth. An offer without a machine is left out for an hour, and
the next is tried. With none, the build waits, and the page says so.

**A lost machine** is one that was taken back, went silent (each step has a time limit), shut itself down, or couldn't
install Apptainer, reach Krater or upload. Krater deletes it, and the build starts again on one that stays, with a new
ticket. After three lost machines the build fails. A failure of the file itself ends the build at once.

**No machine stays behind.** Krater stores a machine's name before it asks for the machine. Each pass starts from the list
of machines at the provider, and deletes each one that isn't the current machine of an open build: after a success, a
failure, a timeout, a cancel, a revoked approval, an interruption, or a worker that stopped in the middle. While it can't
read that list, it rents nothing. While the worker is down, nothing deletes them: see the bill in
[azure.md](azure.md#what-azure-doesnt-tell-krater).

**What the page shows.** The step, since when, and which machine it is. A failure is one of Krater's own sentences: the
text of a build could say anything, so Krater keeps none of it. **So nobody sees Apptainer's output.** To find out why a
file doesn't build, build it on another computer.

**Money.** Krater counts each machine's price by the minute, and the provider's price for the bytes of each upload, on the
build's row (`cost_microusd`). A machine is rented only if the month's total, and what every running machine could still
cost, stay under the limit: the rest of its 6 hours and an upload of the biggest SIF. It is an estimate, and no project
pays for it. **It doesn't count what `%post` itself sends to the internet**, which Krater can't see. A budget alert at the
provider is what catches that.

**Alerts.** Admins hear when Krater can't list, rent or delete machines three times in 30 minutes (also because its
credentials are gone while one may still run), and at once when a build
changed its machine's firewall: that `%post` got root there. Revoke that file's approval.

## Building by hand

**Not approved yet:** turning the setting on, the spend, and creating the VM each need a yes from Jasper or Adam.

| Step | Who |
| --- | --- |
| 1. Turn on `KRATER_COMPUTE_DEFINITION_FILES` (staging first), and tell Krater the size of its storage ("Room", above). The worker's `images` queue must run. The public address of the store for images must take `PUT` with bodies of any size ([images.md](images.md#room-for-images)): the build machine uploads there | Jasper (**not approved yet**) |
| 2. Read and approve the team's file | A reviewer who isn't on the team |
| 3. Create the VM: an empty project at the cloud provider, Ubuntu 24.04 on amd64, 4 cores, 8 GB of memory, 80 GB of disk or more, no role, no private network, no user data, one new SSH key | Jasper or Adam (**not approved yet**) |
| 4. Press **Start a build** on the version's page. It shows the ticket and the command once | An admin who isn't on the team |
| 5. Connect with `ssh -a` (no agent), start `tmux`, so that a lost connection doesn't end the build, paste the command, then the ticket at its prompt | The same admin |
| 6. When the build ends, paste the ticket again | The same admin |
| 7. Delete the VM, whatever the result. The page shows the sha256 when the worker has checked the file | The same admin |

**Cost.** A Hetzner CPX32 (4 vCPU, 8 GB, 160 GB) is €0.0489 an hour without VAT, with an IPv4 address, in Helsinki
([price page](https://www.hetzner.com/cloud/regular-performance/), read on 2026-12-21, which also showed plans as
unavailable at that moment). The US type of that size is €0.1009 an hour. The longest build costs less than €1. A VM is
billed until it is deleted, also when it is off.

Never on a laptop, on Krater's own server or on partner compute.

**Measured once.** A smaller form of the sample file in the member guide (llama.cpp with CUDA, one GPU generation, only
`llama-bench`, one compile job at a time) took 90 minutes and used up to 21 GB of disk under `/var/lib/krater-build`. It
ran in an emulated amd64 container with 3 CPUs on a busy Mac, on 2026-12-21, so it doesn't show the time on a real
amd64 machine.
Not measured: the full sample, which compiles for every GPU generation, the size of the SIF, and any build on a VM.

## A finished SIF

A SIF from a team's own computer has no text to review. It has rules of its own: [sif-uploads.md](sif-uploads.md).
