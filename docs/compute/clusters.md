# Cluster jobs

A cluster job runs one command on several machines at the same time. The machines start together, reach each other over
encrypted links, and end together. When one is lost, Krater puts another machine in its place and starts the command
again from the newest checkpoint that every machine has or can get.

Only a provider with `ProviderInfo.clusters` can run them, which is partner compute ([partner.md](partner.md)), and only
after an admin sets *Most machines of one job* in its settings on `/admin/compute`. Until then the form doesn't ask for
machines and every job runs on one.

## What a member sees

- **The form** asks for *Machines*, and lets some of them run another command. The API takes `machines` and
  `machine_commands` (`{"1": "bash main.sh"}`), the CLI `--machines` and `--command-for 1 "bash main.sh"`.
- **Lists** show a cluster as one job. Its page has a table of its machines. Each machine has its own log, files,
  history and use.
- **Cancelling, limits, a priority and "Mark as final run"** count for all its machines. A spend cap is for all of them
  together; the max runtime is each machine's. Krater stops all machines a little before either limit, by the longest
  of their estimates (`save_seconds`), so that each saves its files in time.
- **A stop gives each command 2 minutes** after its SIGTERM, not 30 seconds (`runner_api.CLUSTER_STOP_GRACE_SECONDS`,
  `stop_grace_seconds` in `start`): a cancel, a limit, or the partner using a machine. The machines can only stop a
  step under way together, after what is in flight between them, and then write a last step. A machine that must be
  clear sooner (`stop-by`) gets the usual 30 seconds ([runner](runner.md)).
- **The price** is the provider's price of a machine, times the machines.
- **The project's channel** hears when a machine is lost, when the job runs again, and when it ends.

What the command gets, besides what [every job does](runner.md#what-a-members-job-sees):

| Variable | |
| --- | --- |
| `KRATER_MACHINE` | this machine's number, from 1. A machine that takes a lost one's place gets its number |
| `KRATER_NODE_COUNT` | how many machines there are |
| `KRATER_NODE_RANK` | the number from 0, as `torchrun --node-rank` wants it |
| `KRATER_MASTER_ADDR`, `KRATER_MASTER_PORT` | machine 1's address, and a port for the command to use |
| `KRATER_RESUMED` | `1` when the command ran before |
| `KRATER_RESUME_STEP` | the step that all go on from: the newest one of which every machine has, or can get, its finished checkpoint. Unset when there is none |
| `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME` | `krater1`, the link to the other machines, unless the job sets its own |
| `PET_NNODES`, `PET_NODE_RANK`, `PET_NPROC_PER_NODE` (`auto`), `PET_MASTER_ADDR`, `PET_MASTER_PORT` | the defaults of `torchrun`'s options, so `torchrun train.py` works with none, unless the job sets its own |
| `MASTER_ADDR`, `MASTER_PORT` | the same address and port for programs that `torchrun` doesn't start, unless the job sets its own |

The machines also have names: `machine-1`, `machine-2` and so on.

**Checkpoints.** The job writes each one into a folder `step-<number>` in `$KRATER_CHECKPOINT_DIR`, and a file `DONE` in
it last. The runner stores `DONE` after the rest of the folder, so a step that has it is whole. Write the number without
zeros in front: `step-007` is stored, but not copied to another machine, and the runner says so once in the job's log. Each machine has its own checkpoint folder. A machine that replaces another one gets the lost machine's step from a
[copy on another machine](#copies-on-another-machine), or from Krater's storage. A file that is only in
`/krater-shared` isn't on the new machine.

- **A run that was given up leaves no step behind.** Before the command starts in a round, the runner removes the folder
  of every step after `KRATER_RESUME_STEP` on the machine, takes `DONE` from those steps in storage, and removes the
  copies of them that it keeps (`clusterTeam.rewind`). Otherwise one machine's old step 8 and another's new one would
  count as the same checkpoint, or files of the old one as part of the new one. Without a step to go on from, only `DONE`
  goes from the folders on the machine too: when not every machine writes one, there is never a common step, and the
  files may be all that the job has. A copy also names the round in which it was
  taken, so an old one on a machine that was away doesn't count.
- **`DONE` in storage speaks for one save.** Just before it goes up, the runner looks at the folder again
  (`Syncer.allStored`): each file must be stored as it is here, and stored files that aren't here any more go. Else the
  upload counts as failed and is tried again. When a stored step is written again, its old `DONE` goes first. A folder
  without `DONE` changes nothing of a step that storage has whole.
- **Deleting an old step frees its stored copy.** A job on one machine has rules of its own
  ([runner.md](runner.md#checkpoints-that-the-job-deleted)). A cluster's job makes a folder for each step. So when it deletes the folder of a step and a
  later one is stored, the runner deletes it from storage too, but only a step before the newest one that **every**
  machine has in storage (`stored` in the answer to a heartbeat): another machine may have no later one there. So a whole
  step stays in storage, whatever machines are lost. When the project's storage is full, steps before the
  newest one that is safe without any one machine (`safe`) go too. Once the cluster is over, or when there is no
  such step because only one machine saves, all before the machine's own newest go then. Without room for two steps of all machines and without copies, storage stays on an older step
  until then. This is why a cluster's machine may delete files,
  but only `step-<number>/` in its own checkpoints (`runner_api.delete_files`).

## In the database

`ComputeCluster` is the job that people see. It has one `ComputeJob` for each machine, with its `cluster_number`. The
scheduler rents, watches and bills each of these rows as any other job's; only the cluster's code starts, ends or
requeues them. `ComputeJob.whole` is what to show as the job, and `one_row_each()` filters lists and counts.
`ComputeClusterLink` has what a machine said: its public key, its addresses, its finished steps, those in storage, and
the copies that it keeps.

| Module | |
| --- | --- |
| `krater/compute/clusters.py` | rounds, losses, crashes and the end |
| `krater/compute/cluster_schedule.py` | the scheduler's part: starting, holding machines, making room |
| `krater/compute/cluster_plan.py` | which machines, as a pure function |
| `krater/compute/cluster_copies.py` | which step to go on from, copy and keep, as pure functions |
| `runner/cluster.go`, `cluster_linux.go` | the runner's part: joining, and the links |
| `runner/copies.go`, `copynet.go` | the copies on a machine, and how the runners send them |
| `runner/peernet.go`, `peernet_linux.go` | the runners' port |
| `runner/ahead.go` | the agent's download of an image in advance |

## Rounds

1. Each runner restores its files, but no step folder yet: it only notes which are in storage. It makes a new WireGuard
   key, and sends Krater its public key, its addresses, and which finished steps it has: in its folder, in storage and
   as copies (`POST /runner/v1/cluster/join`).
2. When all have joined, each gets the others' keys and addresses, the step that all go on from, and who gets it from
   whom (`fetch`). It makes the links, waits until it hears every other machine, gets its step if it hasn't it, waits
   until the others that must get theirs have them, and starts the command.
3. When a machine is lost, a link stays down or a runner starts again, the next round begins: every runner stops its
   command, keeps its files, and joins again with a new key.

**Lost.** A runner of a cluster reports every 10 seconds. A machine is lost when Krater hasn't heard it for 45 seconds
*and* the other machines don't hear it either. While they hear it, it runs on, so a deploy of the portal loses nothing.
Machines that are lost together are replaced together. When most of a cluster's machines go quiet, Krater or the site's
network was away: those that it gave up meanwhile count neither as losses of the cluster nor against the machines. The
same goes for machines that left because an admin stopped compute, when it is started again before all have left.
While the machines wait for each other to start again, no links are up and none can say that it still hears another.
Then a machine is lost when it stays silent for 45 seconds more after Krater first saw it silent for 45, with most of
the others there both times.

**A link that is down.** Machines that report but don't hear each other for 60 seconds start again together. If that
happens again within an hour, the machine that most of them don't hear is replaced. A machine that has no address in a
network with others when a round begins, for example because its cable or the switch is away, waits 2 minutes for one.
After that it gives its place to another machine, and gets no jobs for a while. In a cluster that never ran, it ends the
cluster with that reason.

**A crash** ends the cluster, and its reason names the machine. The commands on the other machines crash too when a
machine is lost, so Krater waits up to 90 seconds before it decides which of the two it was.

**The end.** It succeeds when every command ended with code 0. Once machine 1's has, the others have 5 minutes to end
too, and are then stopped. Each machine stores its files before it is given back.

**Limits.** After an hour without a replacement, the other machines store their files and are given back, and the
cluster goes first in the queue. While it is short of several machines, it waits for all of them, and those that are
there meanwhile are kept for it. Five losses within an hour end it; machines lost within 3 minutes of each other, as in a
power cut, are one loss. A machine that clusters lost twice within 6 hours gets no more of
their work until an admin presses **Use this machine again** on `/admin/compute/partner`; other jobs still run on it.

## Copies on another machine

Storage gets a checkpoint only at the next upload, and a large one takes long to come back. So the machines also copy
finished steps to each other, over the links. The job does nothing for this. Uploads to storage go on as before.

**Who copies what to whom.** Each machine sends its own part of a step, the files in its own checkpoint folder, to one
other machine: the next number that keeps copies, and after the last number the first. A machine keeps copies when it
is a partner's machine with a [current agent](partner.md#the-machine-agent) and has room. Nothing is copied while some
number has no other machine that could keep its copy.

**When.** Krater names one step at a time, the same for all machines: the newest one that every machine has finished,
unless it is on two machines for every number already. Else machines that save often would each copy other steps, and no
step would ever be whole. Krater turns to a newer step when this one is copied, when a machine no longer has it in its
folder, or after 3 hours when there is a newer one. The runners get the order in the answer to a heartbeat, and copy
beside the command at a quarter of the speed of the slowest network that they have to others (as 1 Gb/s when no card's
speed is known). `DONE` goes last. A step that the job changes or deletes meanwhile never counts as copied. A copy that
fails is tried again after a minute, and the files that arrived are not sent again.

**Which steps stay.** The two newest steps that are on two machines for every number, and all that are newer. Older
copies go once there are two such steps. A job should keep at least its last two step folders, and better three when it
saves often, so that the step that is being copied stays long enough.

**After a loss.** Of machines that would do as well, for a replacement or for a cluster that starts again from the
queue, Krater takes one that has the cluster's copies, else one that has the image. Each number goes back to the machine
that had it, if it can. The step that all go on from is the newest one of which each number has its part somewhere. Each
machine takes it from its own folder; else from a copy, its own first; else from storage. A copy from another machine
comes at full speed, and the others wait for it.

**After a closed window**, or whenever a runner ends while its cluster isn't over, it moves its 3 newest finished steps
from the job's folder to the cluster's folder, on the same disk, so this takes no time. When the cluster goes on there
from one of them, that step moves back. A machine that lost its power or its runner does not get to do this; the
copy on another machine is what is left.

**A full disk.** A machine that can't write the step that it must get says so (`full` in the same call as below), and
Krater counts it as lost and looks for another one. The copy isn't blamed, and the cluster doesn't go back to an older
step for it.

**When a copy can't be had.** That is also when files of a step that a machine kept itself are gone or shorter than they
were, as after a power failure. The runner tells Krater (`POST /runner/v1/cluster/fetch-failed`), and all machines start
again. After 3 failures for one number from one machine, Krater goes on without that copy: with another, with storage,
or from an older step. When the only other choice is to start from the beginning, Krater **ends the cluster** as
failed, and keeps what is in storage.

**Disk.** A cluster's folder on a machine may hold as much as the job's own disk, or less when the machine has less to
spare after what it must still have free for a next job. With less than 1 GB, the machine keeps no copies. The runner
also adds no copy that would leave less free disk than twice the machine's `reserve_disk_gb`. When there is no room,
steps go first, other than the one that comes in, those two, and the newest one that is safe without any one machine.
From the start of a round until Krater names them, the step that the round goes on from stays. Then the copy is refused.
A step that came back from a copy keeps its files' times, so that this copy still counts and isn't made anew.

**When copies are deleted.** Old ones as above; those after the step that a round goes on from; one that moves back to
the job's folder; the whole folder once the cluster is over (Krater says so in the answer to the agent's poll) and no
job of it runs on the machine; and a folder that no job used for 14 days.

**An older runner.** When Krater was deployed between the starts of two machines, one may have a runner from before
copies. Then the others download all their steps from storage before the round starts, whoever joined first, and the
cluster goes on without copies. Each round asks again, so copying begins once no such runner is left.

The job's page says what losing a machine would cost now: the step that it would go on from, or that nothing is
protected yet.

## The queue

A cluster starts on all its machines at once, at one site, or not at all. Each machine is a whole one: no other job is on
it. A project runs one cluster at a time. The order is that of every job ([scheduler.md](scheduler.md#priorities)), with
two additions: a cluster that lost a machine comes first of all, and a job that was stopped for a cluster comes first
among those of its priority.

An admin decides what Krater may do for a cluster, in the provider's settings:

| Setting | Default | |
| --- | --- | --- |
| Keep machines free | on | When it is next in line and can't start yet, machines that finish are kept for it. A job of up to an hour may still use one, if it is sure to end before the cluster can start |
| Stop smaller jobs to replace a lost machine | on | |
| Stop smaller jobs to start | off | Only a job that ran for an hour, and at most twice in a day |
| Stop its runtime and its cost while it waits | off | While it waits to replace a lost machine, until its command runs again, the machines that it still has cost its budget nothing and use up none of its max runtime. A provider's report doesn't count that time either |

Krater never stops a job with a higher priority than the cluster's, nor a machine of another cluster, and stops none
unless that gives the cluster all it needs. A job that is stopped stores its files first and goes back in the queue. Its
history says why. Its max wait doesn't end it then, since it already had a machine. The same goes for a cluster that gave
its machines back.

**When an admin changes the settings.** A cluster in the queue doesn't start while jobs on several machines are turned
off, while fewer machines are allowed than it needs, or while its project may not use the provider. Its page says so, and
its max wait stands still. One that runs already goes on, also when it loses a machine.

Nothing is kept free or stopped for a cluster whose project can't pay an hour of the machines that it is short of. A
machine that still has an ended job after half an hour isn't waited for: something on it doesn't stop. While a cluster
gives its machines back, those that are free already are kept for it, as for the first in line.

`/admin/compute/queue` shows how many machines are kept free, for which cluster, and when it starts at the latest.

**A spare.** Nothing is reserved. With one machine more than the cluster needs, that one runs small jobs until a machine
is lost, and then takes its place.

## The network

Each machine has one WireGuard interface, `krater1`, with a peer for each other machine of the same cluster. The
addresses are `198.19.0.<number>`. All of the cluster's traffic is encrypted, also on a private network. There is no link
between two clusters, nor to machines that aren't in one.

The link is made as the one to the relay ([runner.md](runner.md#the-network-of-a-sandboxed-job)) and weakens nothing in
the sandbox. The job's network has no way to the machine's own network. The runner passes only WireGuard's encrypted
packets between the two, through one socket for each peer that is bound to that peer's address and port. The job can't
open such a socket or choose where it goes.

| | |
| --- | --- |
| Ports on the machines' network | UDP `21000 + n` for machine `n`, up to 21064. Both ends are fixed |
| Which addresses | Private ones (10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16) if two machines share such a network, else public ones if both are in the same public network, as at sites where every machine has one. Of several, the fastest. Never from one public network to another: that way may be the internet. The runner leaves out virtual ones, and says how fast each card is. A cluster whose machines have no network in common fails and says so; a new machine without one is replaced. While a cluster runs, its page tells admins whether its links use private or public addresses |
| Speed | One link carries as much as one or two CPU cores can encrypt and copy. The runner copies packets in rows (`UDP_SEGMENT`, `UDP_GRO`) where the kernel has that |

**For a site.** The machines must be able to send each other UDP on ports 21001 to 21064. With links faster than
1 Gb/s, set `net.core.rmem_max` and `net.core.wmem_max` to at least 8 MB (`8388608`): the default limits what the
sockets can hold, and packets are then lost and sent again.

**Private.** A machine's addresses are details of the site. They go to the runners of the same cluster and nowhere else:
no log, event, page or API answer has them, and Krater deletes them when the cluster ends.

## The runners' port

The runners of a cluster's machines talk to each other over `krater1`: TCP port 21100 of each machine's cluster
address. This needs nothing more of a site, since it is inside the encrypted link. A runner asks another one if it has
its step, and sends and gets copies. The caller's number is the last part of the address that its connection comes from,
and a link takes only that machine's own address from it. So a machine only ever reaches the copies of its own number.

**Why no job can reach it.**

- **The namespace.** The port is not on the machine's own network. The sockets are made in the job's network namespace
  before the job's first program is there, and are then handed to the runner, which is outside it: one that listens
  and 8 to connect with. A socket stays in the namespace where it was made. No new one can be made later, so the runner
  uses these again.
- **The socket mark.** Each of these sockets has a mark (`SO_MARK`). Setting one needs rights over the network
  namespace, which the job doesn't have.
- **The firewall rule.** The first rule for outgoing packets drops TCP to port 21100 without the mark, also on
  loopback. Every machine of the cluster has it, so a job reaches neither its own runner nor another one. A job can't
  use this port for itself.

**Tested** by `TestSandboxTheRunnersOfAClusterHaveAPortThatNoJobReaches` (`runner/cluster_linux_test.go`, part of
`runner/test-sandbox.sh`): of two linked sandboxes, first one runner opens many more connections to the other than there
are sockets, some broken off. Then a job tries its own machine, the other one, loopback and a socket with the mark. All
are closed to it, and the two jobs still reach each other.

## How fast the links are

Each heartbeat has the bytes per second that went over each link since the one before, by the other machine's number
(`links`). Admins see them on the job's page: in and out for each machine, and the slowest link. It is the job's own
traffic with the runners' copies, not the most that a link can do. Members don't see it, and it is gone when the round
ends.

## The image in advance

*Queued jobs.* While a partner job waits, one machine downloads its image in advance, also for a job on one machine
(`krater.partner.images_ahead`). Images are large, and all machines share one way to the storage, so not every machine
that could run the job gets it.

- **Which machine** (`krater.partner.ahead`, the same rule as for [models](models.md#while-a-job-waits)): the one that has
  enough free GPUs first, if its jobs run as long as they may. A job's image and its model go to the same machine, also
  when one of them is ready later or is there already. Jobs with the same image share the download.
- **None** gets it when a machine that could run the job says that it has the image, or gets it for a job there.
- **Another** gets it when the chosen one goes away, is lent, is closed, or can't run the job any more. Else the choice
  stays, also when another machine is free sooner.
- **The scheduler prefers** a machine that has the image, then the chosen one, after those with the job's model or inputs.
  The job never waits for it.
- **A job on several machines** counts as one: its image goes to one machine, which is then preferred for a place. The
  others get the image when the job starts, from each other where the site's machines pass files on
  ([models.md](models.md#images)). For all of them in advance Krater's storage would send the image as many
  times, for a job that may start elsewhere.
- A machine looks at the images of the first two jobs in the queue that have different ones and that it could run, after
  those that a running cluster may need.

What a job downloads itself can't come in advance: Krater doesn't know of it before the job runs.

*Replacements.* A replacement must first download the job's image, which can take long. So after each full pass (not one for clusters
only) the scheduler names, for each cluster that is starting or running, up to two machines that it would choose if it
lost a machine, by the same search as for a replacement (`cluster_schedule.name_spares`). Nothing is reserved or stopped
for them, and any job may run there.

Their agents learn of the image in the answer to a poll ([partner.md](partner.md#the-jobs-image)) while the site's
window is open, and download it. An agent downloads one such image at a time, and none while the partner uses the
machine or a job gets ready there, which needs the network and the room. A download that stopped goes on later from
where it was. After a failure, or with no room for the image, it waits 10 minutes. It makes room only by removing images
that no job needs, and the new one goes like any of these. The file is checked against its sha256, and again before a
job runs it. If naming the machines fails, the rest of the pass goes on.

## Testing

- `tests/compute/test_clusters.py` runs whole clusters on a simulated site (`tests/compute/fleet.py`), with machines that
  lose power, lose Krater or don't hear each other. `test_cluster_plan.py` tries thousands of random sites.
- `test_cluster_schedule.py` has what is held and stopped for clusters when things go wrong. `test_cluster_simulation.py`
  plays a site where everything goes wrong by chance, from a seed; `cluster_sim.py` says how to run more seeds.
- `runner/cluster_test.go` runs the rounds without a sandbox. `copies_test.go` and `agentcopies_test.go` cover the
  copies and the agent's folders for them, `ahead_test.go` the download in advance.
- `tests/compute/test_cluster_copies.py` tries the choice of steps.
- `runner/test-sandbox.sh` includes two real sandboxes that are linked: it tries to leave through the links and to reach
  the runners' port, and copies a step and gets it back.
- `cluster_speed_linux_test.go` measures the links. It needs root in a network of its own:
  `KRATER_TEST_LINKS=1 unshare -n ./runner.test -test.run SpeedOf -test.v`
