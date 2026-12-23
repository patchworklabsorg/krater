# Cluster jobs

A cluster job runs one command on several machines at the same time. The machines start together, reach each other over
encrypted links, and end together. When one is lost, Krater puts another machine in its place and starts the command
again from the newest checkpoint that all machines have.

Only a provider with `ProviderInfo.clusters` can run them, which is partner compute ([partner.md](partner.md)), and only
after an admin sets *Most machines of one job* in its settings on `/admin/compute`. Until then the form doesn't ask for
machines and every job runs on one.

## What a member sees

- **The form** asks for *Machines*, and lets some of them run another command. The API takes `machines` and
  `machine_commands` (`{"1": "bash main.sh"}`), the CLI `--machines` and `--command-for 1 "bash main.sh"`.
- **Lists** show a cluster as one job. Its page has a table of its machines. Each machine has its own log, files,
  history and use.
- **Cancelling, limits, a priority and "Mark as final run"** count for all its machines. A spend cap is for all of them
  together; the max runtime is each machine's.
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
| `KRATER_RESUME_STEP` | the newest step that every machine has a finished checkpoint of. Unset when there is none |
| `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME` | `krater1`, the link to the other machines, unless the job sets its own |

The machines also have names: `machine-1`, `machine-2` and so on.

**Checkpoints.** The job writes each one into a folder `step-<number>` in `$KRATER_CHECKPOINT_DIR`, and a file `DONE` in
it last. The runner stores `DONE` after the rest of the folder, so a step that has it is whole. Each machine has its own
checkpoint folder. A machine that replaces another one restores the lost machine's from Krater's storage, so only what
was stored there counts. A file that is only in `/krater-shared` isn't on the new machine.

- **A run that was given up leaves no step behind.** Before the command starts in a round, the runner takes `DONE` from
  every step after `KRATER_RESUME_STEP`, on the machine and in storage (`clusterTeam.rewind`). Otherwise one machine's
  old step 8 and another's new one would count as the same checkpoint.
- **Deleting an old step frees its stored copy.** A single job's stored checkpoints stay when it deletes them, because it
  can write over `latest.pt`. A folder for each step is never written over. So when a job deletes the folder of a step
  and a later one is stored, the runner deletes it from storage too. This is why a cluster's machine may delete files,
  but only `step-<number>/` in its own checkpoints (`runner_api.delete_files`).

## In the database

`ComputeCluster` is the job that people see. It has one `ComputeJob` for each machine, with its `cluster_number`. The
scheduler rents, watches and bills each of these rows as any other job's; only the cluster's code starts, ends or
requeues them. `ComputeJob.whole` is what to show as the job, and `one_row_each()` filters lists and counts.
`ComputeClusterLink` has what a machine joined with: its public key, its addresses, its finished steps.

| Module | |
| --- | --- |
| `krater/compute/clusters.py` | rounds, losses, crashes and the end |
| `krater/compute/cluster_schedule.py` | the scheduler's part: starting, holding machines, making room |
| `krater/compute/cluster_plan.py` | which machines, as a pure function |
| `runner/cluster.go`, `cluster_linux.go` | the runner's part: joining, and the links |

## Rounds

1. Each runner restores its files, makes a new WireGuard key, and sends Krater its public key, its addresses and its
   finished steps (`POST /runner/v1/cluster/join`).
2. When all have joined, each gets the others' keys and addresses. It makes the links, waits until it hears every other
   machine, and starts the command.
3. When a machine is lost, a link stays down or a runner starts again, the next round begins: every runner stops its
   command, keeps its files, and joins again with a new key.

**Lost.** A runner of a cluster reports every 10 seconds. A machine is lost when Krater hasn't heard it for 45 seconds
*and* the other machines don't hear it either. While they hear it, it runs on, so a deploy of the portal loses nothing.

**A link that is down.** Machines that report but don't hear each other for 60 seconds start again together. If that
happens again within an hour, the machine that most of them don't hear is replaced.

**A crash** ends the cluster, and its reason names the machine. The commands on the other machines crash too when a
machine is lost, so Krater waits up to 90 seconds before it decides which of the two it was.

**The end.** It succeeds when every command ended with code 0. Once machine 1's has, the others have 5 minutes to end
too, and are then stopped. Each machine stores its files before it is given back.

**Limits.** After an hour without a replacement, the other machines store their files and are given back, and the
cluster goes first in the queue. Five losses within an hour end it. A machine that clusters lost twice within 6 hours gets no more of
their work until an admin allows it again on `/admin/compute/partner`; other jobs still run on it.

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

Krater never stops a job with a higher priority than the cluster's, nor a machine of another cluster, and stops none
unless that gives the cluster all it needs. A job that is stopped stores its files first and goes back in the queue. Its
history says why.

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
| Which addresses | The runner leaves out loopback, link-local and virtual ones, and says how fast each card is. Krater picks the fastest pair in one network |
| Speed | One link carries as much as one or two CPU cores can encrypt and copy. The runner copies packets in rows (`UDP_SEGMENT`, `UDP_GRO`) where the kernel has that |

**For a site.** The machines must be able to send each other UDP on ports 21001 to 21064. With links faster than
1 Gb/s, set `net.core.rmem_max` and `net.core.wmem_max` to at least 8 MB (`8388608`): the default limits what the
sockets can hold, and packets are then lost and sent again.

**Private.** A machine's addresses are details of the site. They go to the runners of the same cluster and nowhere else:
no log, event, page or API answer has them, and Krater deletes them when the cluster ends.

## Testing

- `tests/compute/test_clusters.py` runs whole clusters on a simulated site (`tests/compute/fleet.py`), with machines that
  lose power, lose Krater or don't hear each other. `test_cluster_plan.py` tries thousands of random sites.
- `runner/cluster_test.go` runs the rounds without a sandbox.
- `runner/test-sandbox.sh` includes two real sandboxes that are linked, and tries to leave through the links.
- `cluster_speed_linux_test.go` measures the links. It needs root in a network of its own:
  `KRATER_TEST_LINKS=1 unshare -n ./runner.test -test.run SpeedOf -test.v`
