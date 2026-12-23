# Cluster jobs: one job on several machines (proposal)

> **Status: proposal of 2026-12-23. Not approved, and nothing here is built.** The design needs Jasper's approval
> ([#150](https://github.com/patchworklabsorg/krater/issues/150)). One acceptance check is still open: the measured
> bandwidth between two real machines ([The measurement](#the-measurement)).

Today a job has one machine. A cluster job has 2 to 8, and its processes reach each other over a private link that only
this job has. It is phase 2: it starts after one-machine jobs have run on partner machines ([partner.md](partner.md)).

Decided on 2026-12-21, and fixed here: a private WireGuard link for each job, between that job's machines only. A spare
replaces a lost machine. No extra storage box at a partner's site. Jobs run as an account that can't become root, and
the machine gets no kernel VPN, no new interface and no firewall change.

**The first target is one site**: all machines of a job are at one partner site, on one local network, with one GPU
model. Machines at different sites are out, because sites stay isolated from each other. Vast and Lambda are out too.
Their jobs run in Docker containers, where this link is not tested.

**What it is good for.** The machines in [#133](https://github.com/patchworklabsorg/krater/issues/133) have a 1 Gb/s
link, about 112 MB/s of data. In a ring `all_reduce`, each of N machines sends 2(N-1)/N of the data. So 2 GB of
gradients (1 billion parameters in 16 bits) on 4 machines take about 27 s for each step. Fine-tuning with small
adapters, training that synchronizes rarely, and small models fit. Full training of a large model does not. The submit
page shows this.

## The job's shape

| Field | Values | Meaning |
| --- | --- | --- |
| `machines` | 1 (default) to 8 | machines that compute. 1 is a job as today |
| `num_gpus` | as today | GPUs on **each** machine |
| `spares` | 0 to 2, default 1 | more machines that are ready to take the place of a lost one |
| `checkpoint_from` | `first` (default) or `all` | which machines write a checkpoint |

Only batch jobs on a provider with the new capability `cluster` can have more than one machine. A machine has a **slot**
from 0 to N-1. Slot 0 is `torchrun`'s node 0. Each start of all machines together is a **run**, numbered from 1. Krater
starts the same command once on each machine. A spare runs no command.

`torchrun` takes the default of each option from a `PET_` variable
([source](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/argparse_util.py)). So `torchrun train.py`
works with no option:

| Variable | Value |
| --- | --- |
| `KRATER_MACHINES`, `KRATER_MACHINE`, `KRATER_RUN` | N, this slot, this run |
| `PET_NNODES`, `PET_NPROC_PER_NODE`, `PET_NODE_RANK` | N, GPUs on each machine, this slot |
| `PET_RDZV_BACKEND` | `static` |
| `PET_MASTER_ADDR`, `PET_MASTER_PORT` | slot 0's address in the link, 29500 |
| `MASTER_ADDR`, `MASTER_PORT` | the same, for programs without `torchrun` |
| `NCCL_SOCKET_IFNAME`, `GLOO_SOCKET_IFNAME` | `=krater1` and `krater1` |
| `NCCL_IB_DISABLE`, `NCCL_SOCKET_FAMILY` | `1`, `AF_INET` |

- **Why `static`.** It has no elasticity ([source](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/run.py)), and Krater fixes who is in a run.
  `c10d` finds its host by the machine's name, and every sandbox has the name `krater`. In the prototype `c10d` hung,
  also with `PET_LOCAL_ADDR`. It worked with `PET_RDZV_CONF=is_host=1` on slot 0 (0 on the others) and `PET_LOCAL_ADDR`
  on each. `static` worked at once.
- **Why `NCCL_SOCKET_IFNAME`.** By default NCCL takes every interface except `lo` and Docker's
  ([source](https://github.com/NVIDIA/nccl/blob/v2.32.7-1/src/misc/socket.cc)), so also `krater0`, the way to the
  internet. `=` asks for an exact name ([docs](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html)).
- NCCL opens TCP ports as it needs them
  ([docs](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/troubleshooting/networking_troubleshooting.html)). A
  job may use all ports between its machines, so nothing needs a list of them.
- The sandbox has no `/sys`. NCCL's source goes on without it, with less knowledge of the machine's layout. A test on
  real GPUs must show this.

## The network path

**The issue asks how a container with `--network none` reaches its peers.** The sandbox does not use that flag. By its
[docs](https://apptainer.org/docs/user/latest/networking.html), `none` gives a loopback only, and it is the only network
that a normal user may ask for. The runner does more: it makes the job's network namespace itself, puts one link in it
(`krater0`, to the relay), and starts Apptainer inside without `--net`
([runner.md](runner.md#the-network-of-a-sandboxed-job)). Cluster jobs add a second link there, `krater1`:

```text
machine A (host)                                          machine B (host)
  peer-link process: WireGuard in user space, one UDP  <-- encrypted UDP on the site's network -->  the same
    |  a TUN device's file descriptor
  the job's namespace: lo, krater0 (relay), krater1 (198.19.255.<slot+1>, peers only)
```

1. The runner's net stage has rights over the job's own namespaces only. It opens `/dev/net/tun`, makes `krater1` there,
   sets its address, rules and MTU (1420), and passes the file descriptor to the host side. Then it gives up all rights
   and becomes Apptainer, as today. A TUN device needs `CAP_NET_ADMIN` in the namespace where it is made
   ([docs](https://www.kernel.org/doc/html/latest/networking/tuntap.html)). The stage has that there, and nobody needs
   it on the host.
2. `krater-runner peer-link`, a process of its own on the host side, runs
   [wireguard-go](https://github.com/WireGuard/wireguard-go) on that descriptor and one normal UDP socket. The machine
   itself gets no interface, no route and no rule.
3. It sends only to the addresses of this run's machines, and drops what comes from another address before WireGuard
   reads it. Each peer may use only its own address in the link (`AllowedIPs`, one address each).

**Keys.** Each machine makes a new key for each run, in memory. Only the public half leaves it. The job never has a key:
the namespace gets the device, not the key. Krater gives each runner the slots, public keys and endpoints of its own run
only.

**Endpoints.** The agent's settings get an optional `cluster` block: the site's network for this (`network`) and a limit
(`mbytes_per_second`). Without it the machine takes no cluster job. The agent finds its own address in `network`. Krater
accepts an endpoint only inside the `cluster_network` of that site in the private sites file, and each runner checks its
peers against its own `network`. So a wrong or hostile report can't point the machines at another host. Krater keeps the
endpoints on the run's rows until the run ends. They are in no event, log, API answer, page or job.

**Firewalls.** No firewall rule is needed where outgoing UDP is allowed. Both machines send first, from the port that
they listen on, so a firewall that remembers connections takes the other's packets for an answer. A keepalive every 15 s
stops the firewall from forgetting them. If a site's network blocks UDP between machines, the check before each start
fails and the site takes no cluster job. Nothing goes over the relay instead: it refuses traffic from one job to
another, and all jobs share its 50 MB/s.

**What changes on a machine.** The agent's service needs one more line, `DeviceAllow=/dev/net/tun rw`. The site's admin
runs `setup-machine.sh` again for that. The device's file must also be there in the service's own view of `/dev`, which
is not tested. A job still can't open the device: the escape test tries it now and must go on to fail.
[partner.md](partner.md) says that nothing connects into the machine. That becomes "only this job's other machines, by
UDP".

### What a job can then reach

| From inside the job | Result |
| --- | --- |
| its other machines at `198.19.255.x`, any TCP or UDP port | yes |
| a spare, or another address in the link's range | no |
| the machines' real addresses, the site's network, the host | no: the rules refuse them on both links |
| the public internet | as today, by `krater0` and the relay only |
| other protocols, IPv6, a false source address in `krater1` | no |

The addresses in the link are the same for every job, so they say nothing about the site. The range must not be used for
places at the relay. The runner's rules accept `krater1` for the run's addresses only, in and out, and then refuse
everything else on `krater1`, before the rules of today. Those accept public addresses on any interface, and a program
may choose the interface. WireGuard's `AllowedIPs` refuses the same a second time, outside the job's namespace.

A job learns that its machines are near each other, from the delay. It also puts load on the site's network, so
`mbytes_per_second` is a value that the partner agrees to.

### What another job's machine sees

Nothing. It has no key of this run, and WireGuard
["does not even respond at all to an unauthorized client"](https://www.wireguard.com/protocol/). Three cases:

- **Another job, inside its sandbox**: it has no route to the machines at all, and its own `krater1` knows only its own
  peers.
- **Another machine of the site, or a job that escaped there**: it can send UDP to the port, and gets no answer. It
  learns no more than for a closed port that a firewall drops. It can see that two machines exchange encrypted packets,
  how many and when.
- **A machine that left the job**: the next run has new keys and new sockets without it, so its old link is dead. Until
  the others hear of the new run (15 s after Krater decides, normally) it can still reach them. If Krater is away, the
  old link stays until Krater is back. That machine had the same job's data before.

### Other paths, and why not

| Path | Why not |
| --- | --- |
| The kernel's WireGuard in the job's namespaces, as `krater0` does now | works without root and without a setup change, but was slower in the prototype, less steady and used more CPU. It is the fallback if `/dev/net/tun` can't be allowed |
| The machines' addresses, with no encryption | the job would need a way into the site's network, which the sandbox exists to prevent |
| A forwarder for each port | NCCL chooses its ports itself |
| A provider's private network | partner sites have none that we control |

## All machines or none

**One step decides.** Runners and agents only write facts on their own rows. The scheduler alone decides about a group
(go, loss, end), under the job's row lock and in one commit, so a crash between two steps leaves nothing half done. The
rules of today that queue or finish a job because of one machine or one exit code do not apply to a cluster job.

**Rent.** Krater first checks all that has nothing to do with machines: the team's clearance, the image, the project's
machine limit (N plus the spares), the halt and the budget. Then the provider takes N machines in **one database
transaction** (`create_group`): it locks the machines in the order of their ids, checks the free GPUs again, and writes
all N assignments or none. The rows of `compute_instances` are committed before that, as today. So no queued job ever
holds a part of its machines, and two cluster jobs can't wait for each other. An agent's poll locks one machine only, so
it can't make a circle either. Spares are taken after the N, as many as are free: a missing spare never delays a start.

**Start.** Each machine gets the image, the inputs and the run's checkpoint, and tests its sandbox. Then its runner
reports a public key and an endpoint. When Krater has all N, it sends the list, each runner makes the link and tries
**every** peer. Krater says "go" when all N report all links. No command runs before that. The limits are 3 hours for
the image, as today, a time for the checkpoint that follows from its size, and 15 minutes for the links. A machine that
misses one is replaced like a lost one. A run that never got its "go" is one failed start of the job, however many
machines it had and also when their runners had started. After 4 in a row the job fails.

**Waiting.** Small jobs can take each machine as it comes free, so a large job could wait forever. Hence a reservation:
when a cluster job has waited 30 minutes for machines only, Krater starts no new job on that model at one site until the
cluster job has its N. There is one reservation for each site and model.

- It exists only while the machines that are available now, free or with Krater's jobs, are at least N.
- It ends when the job starts, is cancelled or fails another check, when the window has less than 60 minutes left, or
  after 6 hours. Then the other queued jobs go first once.
- A running cluster job may still replace a lost machine from it, but not take a new spare.

Submit refuses a job that is larger than its site or than the project's machine limit.

**End.** The job succeeds when all N commands end with 0. A machine whose command ended with 0 waits for the others, and
if it goes away then, that alone is no loss. If another slot is lost before its end, all slots run again, the finished
ones too, and a finished machine that is gone is replaced then.

Another exit code does not count at once: when a machine disappears, the commands on the others often fail because of
it. The job has failed only when every other machine is well: its agent's poll, made at least 30 s **after** that exit,
still says available and running, its runner was not told to stop, and its links work. If Krater can't say this after 8
minutes, it is a loss.

## When a machine is lost

A machine is lost when the agent gives it back, when the partner takes it, when it is silent for 5 minutes, or when a
link does not work for 3 minutes. For a link, the machine with more broken links goes. With 2 machines this is always a
tie: Krater replaces one, and if the next check fails too, the other. This job doesn't take a machine again that left
for a broken link, and no cluster job does for 6 hours. After an outage of Krater, nothing counts as lost until every
machine had 5 minutes to report.

`torchrun` leaves this case to the job manager: fail the whole job or replace the node
([source](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/run.py)). Krater replaces it, and all
machines start again:

1. Krater ends the lost machine's row. Its token stops working, so it can't join and gets no new link to storage. Links
   that it already has work until they expire ([Checkpoints](#checkpoints)).
2. The other runners hear "new run" at their next heartbeat (every 15 s in a cluster job). They stop the command:
   SIGTERM, then SIGKILL after 30 s. They must be told: in the prototype, the rank that was left still waited after 150
   s.
3. When all commands have stopped, Krater names **one** complete checkpoint for the run. A set that becomes complete
   later is not used. A spare takes the lost slot, also slot 0.
4. All get new keys. Each runner makes the checkpoint folder equal to that set: it keeps the files that match, gets the
   others and removes the rest. This is not today's rule, by which a newer local file stays: ranks must not start from
   two steps.
5. After "go" the command starts again, with `KRATER_RESUMED=1` and `KRATER_RUN` one higher.

**No spare left:** the others wait up to 15 minutes for a free machine, then Krater releases all of them and queues the
job again. It does that at once when the window has less than 60 minutes left, because no machine can start then. Two
jobs that each lost a machine can both wait here, but only for these 15 minutes.

**The end of a window** takes all machines of a site together, so a spare doesn't help. The job saves and is queued
again, as today.

**No endless loop:** after 3 losses in a row with no new complete checkpoint between them, the job fails and says so.

## Budget

- **One clock for the group.** It starts for all machines and spares at the first "go", and stops when Krater releases
  them. A restart with a spare is inside it. The time before the first "go" and in the queue is not. Runtime and spend
  both use this clock. For a one-machine job, both start with its runner. For a group, that would charge 8 machines for
  the slow download of one, outside the hold. The limits for a start bound the free time.
- **Runtime is the job's.** The clock's time is added up over all groups that the job had. Today `run_seconds` counts
  for each machine, so with replacements a job would get more hours than its hold covers.
- **Hold.** `(N + spares) × hourly rate × max runtime that is left`, held once, under the project's row lock, before any
  machine is taken. If less is free, Krater holds what is free, but at least one hour for all of them. The spend cap and
  "Change limits" count all machines too. When fewer spares are taken, the hold stays, so that a later spare needs no
  new budget.
- **A spare costs the same** as a working machine, because nobody else can use its GPUs. With 4 machines, one spare adds
  25 %. The submit page shows the sum with and without.
- **A lost machine** stops counting at its last report, so its slot never counts twice.
- **Stop.** The budget stop, the job's cap, a halt and a cancel end all machines and spares in one pass. An ending that
  fails is tried again in the next pass. No row of an ended job can join a new run.

## Checkpoints

Each machine has its own disk. A checkpoint is of use only when all its parts are safe, and all parts come from one
step. PyTorch's sharded checkpoints are data files from each rank and one `.metadata` file
([source](https://github.com/pytorch/pytorch/blob/v2.16.0/torch/distributed/checkpoint/filesystem.py)), which every rank
reads when it loads.

**The rule for a job:** write to a folder with another name, then rename it to `$KRATER_CHECKPOINT_DIR/step-<number>`
when all ranks are done. Each runner uploads its part to `run-<run>/step-<number>/m<slot>/`, under a new name for each
upload, and reports names, sizes and checksums. With `checkpoint_from: all`, Krater marks the set complete when all N
have reported. With `first`, slot 0 is enough. A file name that two slots wrote makes the set invalid. Krater keeps the
two newest complete sets, and the worker deletes older ones and parts, which is new. Folders with other names are not
saved, and the job's log says so.

**Restore.** Every machine gets the whole set, because any rank may read any part. So N machines get N copies over one
site link, and each disk needs room for two sets. A machine that has a part already checks it and doesn't get it again.
When a checksum is wrong, Krater names the set before for all.

**A lost machine's old links.** Today a link to storage lives for an hour, and storage asks for no token. For cluster
checkpoints it lives 10 minutes. A late upload has a name that no complete set knows, so it can't change one.

Where the sets are is still open. The options:

| Option | For | Against |
| --- | --- | --- |
| **A. Krater's storage of today**, offsite, by presigned links (recommended) | no new service or account | needs room for 3 sets of each job. Production's store has 50 GB for all projects ([partner.md](partner.md#turning-it-on)), so it must get more space first. Speed is the site's link, which all its machines share |
| B. A second offsite bucket (R2, B2 or S3) for cluster checkpoints | large sets can't fill the store of today | a new account, a price for each GB, one more place with members' data. No faster: the site's link is the same |
| C. Copies between the machines of the job, plus A less often | fast, and one loss costs little work | more code, disk and traffic on the slow link. Still needs A for the end of a window |

A first, and C later if real jobs lose too much work. The times for a 40 GB set and 4 machines:

| Site's link to the internet | Save once | Restore on all 4 |
| --- | --- | --- |
| 1 Gb/s | 6 min | 23 min |
| 100 Mb/s | 53 min | 3.6 h |

Krater asks for the last save at most 30 minutes before a window ends. So each site's link is measured first, and submit
asks for the size of a checkpoint. It refuses a job whose 3 sets don't fit the project's quota, whose save takes more
than 30 minutes, or whose restore takes more than 1 hour.

Outputs go to `outputs/m<slot>/`, and each machine has its own log for each run.

## What the prototype showed

On 2026-12-23, outside this repository: two Linux containers on **one** host (arm64, kernel 7.0), each with 5 CPUs, a
normal user and no capability. A small Go program made the namespaces, `krater1` and the rules as above, with
wireguard-go. PyTorch 2.16 ran `all_reduce` by `torchrun` with the `PET_` variables above, on the **CPU with gloo**.
Traffic shaping gave a 1 Gb/s network. The host had other work, and some runs show it.

| 1 Gb/s, `all_reduce`, MB/s of tensor: median of 4 runs (lowest to highest) | 16 MiB | 128 MiB | Link's CPU on each machine |
| --- | --- | --- | --- |
| no tunnel | 120 (120 to 120) | 119 (117 to 120) | |
| **WireGuard in user space (chosen)** | 112 (74 to 114) | 113 (111 to 114) | 0.6 to 0.9 of a core |
| the kernel's WireGuard with a copier, as `krater0` | 109 (7 to 113) | 91 (63 to 113) | about 1 core |

So the tunnel cost 5 to 7 %. Its headers alone cost 4 %. Without the 1 Gb/s limit, one TCP stream had 68 Gb/s with no
tunnel, 8.2 Gb/s in user space (2.6 to 2.9 cores) and 0.3 Gb/s with the copier.

Also seen: the job's side had no capability. It reached its peer's address in the link, and not the peer's real address,
the gateway, the internet by `krater1` or a third address. A third container with another key and the right public key
and endpoint got no packet back for its handshake or for other UDP.

**What this does not show:** bandwidth between two machines, NCCL, GPUs, Apptainer, the real runner, the agent's systemd
service, or more than two machines.

## The measurement

**Still open. The issue's acceptance check asks for `all_reduce` between two machines, compared with the plain
network.** Both tests need Jasper's yes. The same script runs NCCL `all_reduce` with 1, 16, 128 and 512 MiB, 5 times
each, plain and through the link in turn.

**Test 1: two rented machines, about $4, $6 at most.** Two Lambda `gpu_1x_a10` in one region, $1.29 an hour each
([lambda.md](lambda.md), 2026-12-19), for 1.5 hours: $3.87. No member data.

1. See in the Lambda account, before renting, that a type with one GPU is free twice in one region.
2. Start both. Stop here (about $0.50) if they have no private network between them that carries UDP.
3. Record `iperf3` for 60 s in each direction, CPU model, kernel and driver.
4. Run the script plain, then through the prototype's link, then both again with the network shaped to 1 Gb/s.
5. Record MB/s, the link's CPU, NCCL's log of the interface that it chose, and NCCL's start without `/sys`.
6. End both machines, and see in Lambda's list that they are gone.

Paid tests run on staging with a staging project. Krater can't start two linked machines yet, so this test starts them
by hand in staging's Lambda account. That is an exception to approve.

**Test 2: two partner machines, no cash, about 1 hour in a window. This one decides.** It needs the partner's yes too,
and one-machine jobs that already run there. Same script, with Patchwork's own image and no member's job. The plain run
is outside the sandbox, as the agent's account, because a sandboxed job has no plain network. It also measures the
uplink to Krater's storage, for the checkpoints. It uses about 4 GPU-hours of notional value.

**Go on with the build if** the link gives at least 85 % of the plain bandwidth at 16 MiB and more, and uses at most 1.5
cores. If not, this document changes first.

## What stays open

- **A fault in wireguard-go.** `peer-link` runs on the host and reads packets that a hostile job made. The kernel does
  this work for `krater0` today. The process gets no token and no job file, namespaces of its own with nothing but its
  two descriptors, a system call filter, and its own limits for CPU and memory. Someone who takes it over could still
  send UDP from its socket to other addresses of the site: Linux lets a program name an address for each packet.
- **A fault in the kernel** is the same risk as for each job today, with TUN as one more part of it.
- **An agent that lies.** All machines of a site share one token, so a machine that is taken over can speak for another
  of its site, also in a cluster job. This is so today, and stays inside one partner.
- **Krater hands out the keys' public halves**, so whoever controls Krater could join a link. They could also give the
  job another command.
- **The runner gets its first dependency** outside Go's standard library: wireguard-go, by WireGuard's own project
  (MIT).

## Parts, in order

Each is an issue of its own, filed after approval. Nothing starts before one-machine jobs have run on partner machines.

1. **Test 1** with the prototype, then a decision here.
2. **`peer-link`**: `krater1`, the rules, the process and its limits. New attempts in the escape test: peers' real
   addresses, a third job's keys, false source addresses, and each address by each interface. All of it in the virtual
   machine that CI uses. Needs 1.
3. **The machine**: `/dev/net/tun` in the service, the `cluster` block, and a link check between idle machines. Needs 2.
4. **Test 2** on two partner machines. A failure stops the parts below. Needs 3.
5. **Data and API**: `machines`, `spares`, slots, runs and endpoints. New columns only: each rental keeps its own
   `attempt` number, so the unique `(job_id, attempt)` stays. Behind a switch that is off. Needs 4.
6. **Scheduler**: the one deciding step, `create_group`, the start, the reservation, the hold, the clock and the stops.
   Needs 5.
7. **Checkpoints**: more space in the store, complete sets, restore, deletion. Needs 5.
8. **Loss**: new runs, spares, and the delayed exit code. Needs 6 and 7.
9. **Members**: the form, the CLI, the job page, the guide and an example. Needs 8.
10. **Acceptance**: two machines run a `torchrun` example, a third job can't connect or read their addresses, and a
    machine that leaves loses access. Then the switch goes on for one project.
