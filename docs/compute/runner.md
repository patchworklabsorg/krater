# Krater Compute runner

The runner (`runner/`, Go, standard library only) is the only Krater code on a rented machine. The Dockerfile's
`runner` stage builds it as a static linux/amd64 binary, and the portal serves it at `/runner/v1/krater-runner`.

## How a job starts

Krater creates the instance in Vast's `args` mode with `onstart: "sh"` (Vast's entrypoint override) and a bootstrap
script as `args` (`krater/compute/launch.py`). The bootstrap:

1. downloads the runner from `$KRATER_RUNNER_URL` with curl, wget or Python, whichever the image has;
2. checks its sha256 (when the image has `sha256sum`) and refuses to run a mismatch;
3. runs it;
4. waits forever afterwards. Vast restarts a container whose main process exits and keeps billing, so only Krater
   ends a machine, by destroying it (or the runner stops it, below).

A provider that frees the machine when the job's process ends (`ProviderInfo.ends_on_exit`, a batch system's slot)
gets a bootstrap without the wait (`bootstrap_script(..., wait=False)`): the shell `exec`s the runner, so the job ends
with the runner's exit code, and a runner that couldn't be fetched ends it with 1. See
[When the job is done](#when-the-job-is-done).

Checked locally on 2026-10-11 with alpine (busybox wget), python:3.12-slim (Python only) and debian:bookworm-slim
(none: it prints why and waits; Krater's runner start deadline then tries other machines, and fails the job after
three).

The runner then:

1. calls `POST /runner/v1/start` with its token and gets the command and whether this is a resume;
2. restores the job's checkpoints into `$KRATER_CHECKPOINT_DIR` (default `/krater/checkpoints`), and when `start`
   says `inputs`, copies the project inputs the job asked for into `$KRATER_INPUT_DIR` (default `/krater/inputs`)
   from `files/inputs/list`. A storage error is tried again (checkpoints for up to 30 minutes, inputs for 10). If the
   inputs still can't be copied, or a **resumed** job's checkpoints can't, it reports exit code 125 with the reason
   (`setup_error`) and runs nothing: a job without its data would bill for nothing, and one that started from zero
   would write over its good checkpoints. A first run has no checkpoints to lose, so it goes on. Krater answers that list with only the job's own inputs, refuses it (422) when one was deleted
   since the job was queued, and refuses a machine's upload to `inputs` (403);
3. runs the command with `sh -c`. The job ends when that shell ends, with its exit code. A process it left running in
   the background (`nohup python train.py &` as the last line) doesn't keep the job going: the runner writes a line
   about it to the job's log, saves the files as they are then, and reports the exit, after which Krater destroys the
   machine. Before this, such a job was reported as failed, with exit code -1, when that process held the output open;
4. sends a heartbeat every minute, with the mean GPU use from `nvidia-smi` sampled every 15 s, and stops the
   command (SIGTERM, then SIGKILL after 30 s) when Krater answers `stop`. For a smoke test `start` says
   `smoke_seconds` (`krater/services/smoke.py`): the command gets `KRATER_SMOKE=1` and is stopped the same way once it
   has run that long, and step 7 reports the exit with `"smoke_stopped": true`, which Krater counts as a pass (only for
   a smoke job: an ordinary job's runner saying so changes nothing);
5. uploads changed checkpoints once as the command starts and then every 10 minutes (`checkpoint_sync_seconds` from
   `start`: the job's own interval when it set one, `compute_jobs.checkpoint_upload_minutes`), and checkpoints and
   outputs (`$KRATER_OUTPUT_DIR`, default `/krater/outputs`) when the command exits, retrying a storage error for up to
   5 minutes (see [Restarts on the same machine](#restarts-on-the-same-machine) for why the first upload is at once);
6. saves the command's stdout and stderr, with its own lines, to the job's log (`logs/attempt-<n>.log`, up to
   16 MB; the rest still reaches Vast's container log) and uploads it every minute and at exit. After a restart on
   the same machine (same attempt) it appends to the log already on disk, after a line marking the restart, and what
   is already there counts toward the 16 MB (`runner/logfile.go`);
7. reports the exit code. The scheduler destroys the machine on its next pass. If the final upload still failed
   after its retries, the exit is reported anyway (the machine mustn't bill forever) and the runner logs which of
   checkpoints and outputs were not saved, before the final log upload so the line reaches the job's log. `/exit`
   carries only the code (with `smoke_stopped`, or `setup_error` when the command never ran, which the job's page then
   shows), so the job still shows as finished.

### On a provider that runs SIF files

Not built yet (#132). The plan: on a provider with `ProviderInfo.runs_sif` the runner runs on the host as the
provider's user, stages inputs and checkpoints into a folder for the job, binds only that folder into the container, and
starts the command with `apptainer exec` and a fixed set of flags members can't change. Jobs get internet access, with
private, link-local and metadata addresses blocked; the runner work sets the exact flags and network rule. The OSPool
differs (the runner is the HTCondor job's executable): check [ospool.md](ospool.md) first.

## Files a job can tamper with

On a rented machine the runner and the command share one container, so a link in the checkpoint folder can only name
the job's own files. On a provider that runs SIF files the runner is outside the sandbox, and the job can write to the
folder the runner syncs. There every file call goes through a `jailTree` (`runner/tree.go`): it holds the job's folder
open and reaches each file relative to it (Go's `os.Root`), so a link, a `..` path or a swap while the runner looks
never leads outside. It opens regular files only (no link at all), and never waits on a FIFO. It looks at no more than
200,000 files and folders, 48 MB of names, 64 folders deep and names of 1,024 bytes; what is past that isn't saved, and
the job's log says so.

## When the job is done

`/start` carries `lifecycle: {"on_exit": "wait" | "exit"}`, from the provider's `ends_on_exit`:

- `wait` (Vast, and any provider without `ends_on_exit`): after reporting the exit the runner stays up (`select {}`)
  until Krater destroys the machine, with the dead-man switch running.
- `exit`: after the final upload and the exit report, the runner returns the job's exit code (`runAndFinish` in
  `runner/main.go`), and the provider frees the machine. The self-stop switch is off whatever
  `self_stop_after_seconds` says: the provider's own limits end work that runs too long.

A runner that gets no `lifecycle` (an older Krater) or an `on_exit` it doesn't know waits, as before. A runner from
before this field ignores it, and only ever runs under a waiting bootstrap. Until `/start` answers, the runner doesn't
know which: one whose `/start` never gets through waits.

## Restarts on the same machine

Vast pauses an outbid interruptible machine with its disk kept, and restarts the container when the machine comes back
(also after a self-stop or a host reboot). The runner then starts again with `KRATER_RESUMED=1`, and
`$KRATER_CHECKPOINT_DIR` still holds what the last run wrote, some of it newer than storage or never uploaded. So
(`runner/files.go`):

- **The runner records what it uploaded.** After each upload and each restore it writes `checkpoints-uploaded.json` in
  its state folder (beside `selfstop.json`; a restart keeps it): every file storage holds as this machine uploaded or
  restored it, with its size and modification time in nanoseconds, written under a `.krater-partial` name and
  renamed. Not in the checkpoint folder, which the member's code reads (an emptiness check, the newest file to load).
- **A restore keeps the newer local file.** A file already here is downloaded only when it is exactly as recorded
  (same size and time) and storage now holds a different size. Anything else here (changed since its upload, or not
  recorded at all) was written by the command on this machine: it's kept, and goes up with the next upload. Before,
  a restore downloaded any stored file whose size differed from the local one, so a growing metrics log was rolled
  back to its stored copy, and counted a same-size file as uploaded, so an overwritten `latest.pt` never went up again.
  Only one machine runs a job at a time, so storage changes only through the job's own machines; without a record (the
  first restart after this runner was deployed) the cost is one extra upload.
- **The first checkpoint upload is at the start, not after a full interval.** It runs beside the command, so a large
  upload doesn't hold it up, and with nothing new it uploads nothing. Seen on staging (2026-11-19, job 8aeddf70):
  Vast outbid the machine 3 times in 15 minutes and restarted the container each time; every run's first upload was
  10 minutes away, none lasted that long, so nothing was ever stored, and when Krater moved the job after 30 minutes
  paused it started again from step 0 though the old disk held newer checkpoints. Now each restart uploads what the
  run before it wrote. A checkpoint too big to upload within one run still doesn't get there.

Without a state folder the runner keeps no record and restores by size as before. Outputs, logs and a box's
workspace keep no record (a workspace restore has its own rule, by the manifest's times;
see [How /workspace is saved](#how-workspace-is-saved)).

## Network use

Every heartbeat (jobs and boxes) carries `net_in_bytes` and `net_out_bytes`: what the container has received and
sent since its job's first start on this machine (`runner/netcount.go`). The runner sums the receive and transmit
bytes of the container's `ethN` interfaces in `/proc/net/dev`, which count everything the container moves, the member's
own downloads and uploads included, but not the image pull (the host does that before the container exists; Krater
prices it from the image's size). Vast restarts the container after an outbid, a self-stop or a box resume, and the
kernel's counters start again in the new network namespace, so the runner keeps its last reading and the namespace
(`/proc/self/ns/net`) in `net.json` beside `selfstop.json`; a new namespace, or a counter that went down, adds the last
reading to a base. If `/proc/net/dev` shows a host interface (`docker*`, `veth*`, `br-*` ...), or no `ethN`, the
container may be on the host's network and would count other renters' traffic, so it reports nothing.

Krater keeps a report only if it raises the count, and by no more than the host's link could carry since the last
report ([scheduler.md](scheduler.md#data-transfer)): the member's code runs as root beside the runner and could send
anything.

## Machine use (metrics)

Beside the heartbeat, every runner (jobs and boxes, Dec 2026 on) records what the machine is using and uploads it to
`POST /runner/v1/metrics` (`runner/metrics.go`, `krater/compute/metrics.py`). Its team and admins read it on the
job's page ("Machine use": the newest figures and charts of the last 24 hours) and download every minute as CSV.

**What it measures.** Every 15 s it samples the machine; each minute becomes one record that keeps the **mean and
the peak** of every figure (a GPU's power limit, the memory limit and disk size are kept as they are):

| Figure | From |
|---|---|
| CPU: cores busy, of the cores the container may use, and seconds held back by the CPU limit | the cgroup's `cpu.stat` `usage_usec` and `throttled_usec` (v1: `cpuacct.usage`, `cpu.stat` `throttled_time`), limit from `cpu.max` (v1: `cfs_quota_us`) or the cpuset |
| Memory: working set (use less inactive file cache, as `docker stats` counts it) and limit | `memory.current`, `memory.stat`, `memory.max` (v1: `memory.usage_in_bytes` ...); with no limit, `MemTotal` |
| Out-of-memory kills in the container (a running total) | `memory.events` `oom_kill` (v1: `memory.oom_control`) |
| Disk: used and total of `/` | `statfs` |
| Network: bytes in and out, and the rate | `netcount.go`, as the heartbeat reports them |
| The runner's own restores and saves: bytes in and out, and the rate, by area (`inputs`, `checkpoints`, `outputs`, `workspace`, `logs`) | `transfers.go`: every storage download and upload body, counted as it is read |
| Each GPU: name, use, memory used and total, temperature, power and power limit | below |

A rate (CPU, network) has its mean over the whole minute and its peak over the busiest 15 s; a level (memory, disk,
GPU figures) has the mean and the highest of its samples.

GPUs, by vendor; a machine has whichever it has, and a CPU-only machine reports everything but GPUs:

- **NVIDIA**: one `nvidia-smi --query-gpu` call (10 s timeout).
- **AMD**: the `amdgpu` driver's sysfs files (`/sys/class/drm/cardN/device/gpu_busy_percent`, `mem_info_vram_*`,
  `hwmon` temperature and power). Sysfs shows every card in the host, so the runner counts only a card whose render
  node (`/dev/dri/renderD*`) is in the container.
- **Intel**: `xpu-smi dump` (Data Center GPUs), read by its column headers. Without `xpu-smi` an Intel GPU reports
  nothing, and the runner says so once in its log.

A tool that isn't installed is tried once, not every 15 s. The heartbeat's `gpu_util`, which the idle check reads,
still comes only from `nvidia-smi`: a machine without NVIDIA GPUs sends none, so the idle check leaves it alone, as
before.

The restores and saves are a part of the network figures: what is left is the job's own traffic (datasets, pip,
SSH). They count request bodies only, a retried part each time it went out, but not headers or TLS, so their share
of the network reads a little low. A minute in which an area moved nothing leaves that area out.

CPU and memory come only from the container's own cgroup: in a Vast container `/proc/stat` and `/proc/meminfo`
describe the whole host, other renters included, so without a readable cgroup the runner leaves them out (the one
exception is `MemTotal` as the memory limit when the cgroup sets none: then the machine's memory is the ceiling).
When the container sees only the host's root cgroup, nothing from it counts.

When a job's command exits, the runner records the last part-minute and sends what it has (25 s at most) before it
reports the exit, so a short job keeps its figures.

**When Krater is down.** A minute's samples become one record, numbered (`seq`) within the runner's run (`boot`, a
random id). Records wait in memory, up to a day of them (then the oldest go, with one log line). Every minute the
runner sends the backlog oldest first, up to 120 records a request, and drops records only after Krater answers 2xx.
A failure (a refused connection, a proxy's 502 page while Krater restarts, a timeout) keeps everything and waits
longer each time, 1, 2, 4 ... up to 10 minutes, give or take a fifth so machines don't all come back at once, with one
log line when it starts failing and one when it works again. A 404 (a Krater older than this endpoint) waits 30
minutes. A 403 (the job ended, the machine is being destroyed) ends the uploads. None of this touches the heartbeat,
which decides stops, saves and SSH keys. A runner restart loses the minutes it hadn't sent (at most the outage).

**What Krater keeps.** Each record carries its age, not the machine's clock: Krater dates it `now - age_seconds`.
`(instance_id, boot, seq)` is unique, so a batch the runner resends after a lost answer is stored once. The runner
runs the member's code as root, so every figure is a claim: Krater drops a figure out of range (a percentage over
100, more cores than the limit, a negative size), skips records without a usable `seq` or age, older than 26 hours or
from before the machine was rented, and stores at most two rows a minute per machine over 26 hours. Metrics are for
people only: nothing bills, caps or stops on them (the idle check still reads the heartbeat's `gpu_util`). Rows older
than `KRATER_COMPUTE_METRICS_RETENTION_DAYS` (30) are deleted daily by the worker's `compute_metrics_cleanup`.

A machine keeps the runner it was rented with, so only machines rented after a deploy with this send figures; the
page says "No figures yet" for the others. The page shows each figure's latest mean with its peak, and each chart
draws the mean as a line and a band up to the peak. The CSV has one line per minute and GPU (`gpu_vendor`, `gpu_index`
...), every mean and peak in its own column (`sync_<area>_<figure>` for the restores and saves). The
network chart shades the part the runner's restores and saves used, and a "Restores and saves" tile adds up each
area's bytes over the 24 hours, with their share of the network.

## When Krater is gone: the machine stops itself

Krater ends machines only while it is up. On staging (2026-10-14) Krater went down with a box running, and the box
billed for four hours with nobody watching. So the runner keeps a dead-man switch (`runner/selfstop.go`): every
answer from Krater, a refusal included, resets it. Only Krater's own answers count: a 2xx, or a 4xx whose body is
a JSON object. A 5xx, an HTML page from a proxy in front of it (a WAF challenge on 403 or 429, Funnel) or no
connection doesn't, and only a 403 with a JSON `error` is taken for Krater refusing the token. After
`self_stop_after_seconds` without one (the `runner_self_stop_minutes` policy, 3 hours by default, sent with `/start`;
3 hours too when `/start` itself never got through), the runner:

1. stops a job's command (SIGTERM, up to 45 s to save a checkpoint) and doesn't report its exit, which Krater would
   take for the job's own end;
2. stops its machine through Vast's API (`PUT /api/v0/instances/{id}/`, `{"state": "stopped"}`) with the key Vast
   puts in every container for its own instance (`CONTAINER_API_KEY`, read from `/proc/1/environ` when the runner's
   environment lacks it), retrying every minute until Vast takes it.

It stops rather than destroys: GPU billing ends, and the disk keeps whatever the job or the member did while Krater
was away, since nothing reaches storage without Krater. The runner stays up after `Run` returns, so the switch also
covers a machine whose exit Krater never came to collect. Back up, Krater tells a self-stop from an outbid machine
(Vast shows both as `intended_status: stopped`) by the silence: a self-stopped runner has been quiet for at least the
self-stop time. It starts a job's machine again (the runner resumes with the checkpoints still on its disk; if the GPU
is taken, the pause rules move the job as for an outbid machine) and shows a box as stopped, for its member to resume.

A `self_stop_after_seconds` of -1 turns the switch off, for a provider whose machines can't stop themselves
(`Capabilities.self_stop`, [providers.md](providers.md)).

**How the machine stops is the provider's to say.** `/start` carries a `self_stop` descriptor, built from the active
provider's `self_stop_method` (never from its name):

| `self_stop` | The runner |
|---|---|
| `{"method": "vast_api", "url", "instance_id"}` | `PUT`s the stop to Vast's API as above; `instance_id` is a string of digits (anything else disables the stop call) |
| `{"method": "shutdown"}` | runs `shutdown -h now`, falling back to `poweroff`, then `halt`, retrying every minute until one runs (a cloud VM whose shutdown behaviour is stop) |
| `{"method": "flag_file", "path"}` | writes a short file at `path` (Krater sends `/krater/selfstop/stop`, a host directory mounted into the container) once, retrying every minute until it's written; a helper on the host watches for it and ends the machine (an Azure VM deallocates itself). The runner carries on meanwhile: a box keeps heartbeating, so a Krater that comes back first still hears from it. A path that isn't absolute disables the stop call |
| `null` | has no stop call; Krater then also sends `self_stop_after_seconds: -1` |
| any other `method` | logs once, when it fires, "Krater named a self-stop method this runner doesn't know: X"; it still stops the command first and leaves the machine running |

The descriptor wins over the legacy fields. On a Vast machine Krater still sends `vast_instance_id` (an integer) and
`vast_api_url` next to it, for runners already on machines: they ignore the unknown `self_stop` key and keep stopping
through Vast as before. Another provider's machine gets neither field. A runner that gets no descriptor (an older
Krater) falls back to those two fields.
`self_stop_after_seconds` keeps its meaning whatever the method: above 0 the silence in seconds, below 0 off, 0 the
3-hour default.

Checked with Go tests against a fake Vast, the scheduler's tests, and a rehearsal on staging (2026-10-14): the real
runner in a local container, a 30-minute project override, the portal stopped. It fired after 31 minutes, stopped
the command, sent one stop to a fake Vast with the container key, and reported no exit; Krater, shown the machine
stopped, paused the job and started the machine again.

**Checked on a rented machine** (staging, 2026-10-14, an on-demand RTX 3060, $0.04 for the whole test): with a
30-minute override and the portal and worker stopped right after a heartbeat, the runner fired at 31 minutes, stopped
the command, and Vast took the stop from the container key (`intended_status: stopped`, the instance kept, not
destroyed). Krater, back, recorded `self_stopped`, paused the job, started the machine again (Vast answered 200), and
the runner was reporting again within seconds. Two earlier tries on interruptible machines were taken back by Vast
within minutes of renting, before the switch could fire; Krater read both as outbid, correctly, since their runners
had reported moments before.

**A restart while Krater is down.** A machine's container can restart on the same machine (an outbid machine Vast
resumes, a host reboot), and its runner then can't fetch `/start`. So the runner keeps what `/start` last said about
self-stopping (the silence, the method, the instance and a flag file's path) in `$KRATER_STATE_DIR/selfstop.json`
(default `/krater/state`, or for a user who can't create it `$_CONDOR_SCRATCH_DIR/krater/state` under HTCondor, then
`/tmp/krater/state`), on the container's disk, which a restart
keeps. A restarted runner stops on the project's setting, not the 3-hour default, and by the method Krater named; its
silence counts from its own start, like a new runner's. Seen on staging (2026-10-15): a Titan Xp's container
restarted at 7 minutes and its runner came back on the default. A runner whose `/start` never got through at all
still uses the default. A re-run on a fresh slot (an HTCondor job evicted and started elsewhere) has no state from the
last run: the runner restores its checkpoints from storage, as a later attempt on another machine does.

The scheduler doesn't count Krater's own downtime against a runner either: a live instance it hasn't looked at for
5 minutes or more restarts its runner deadlines (`watch_resumed_at`), so the first pass after an outage doesn't fail
every job whose heartbeats couldn't get through.

The job's team reads the log, outputs and checkpoints on the job page (Output and Files; downloads are redirects to
URLs signed for 15 minutes) or with `krater logs` and `krater download`. Reviewers see the job but not its files.

## Boxes

A box launches in Vast's SSH mode (`runtype: ssh_direct`): Vast's own init runs sshd and is the main process, and the
bootstrap runs as its startup script, starting the runner in the background. The runner then:

1. writes the box's SSH keys (from `/start`) as the whole of `~/.ssh/authorized_keys` (0600, `.ssh` 0700, replaced
   in one rename): the owner's, and those of any admin with access now (see "Admin access" below);
2. restores `/workspace` (`$KRATER_WORKSPACE_DIR`) from the box's workspace (below);
3. sends a heartbeat every minute with GPU use, the number of established connections to port 22, read from
   `/proc/net/tcp` and `tcp6`, and `key_updates: true`. Krater's reply carries the box's whole key list as
   `ssh_keys`, and the runner rewrites authorized_keys whenever it differs from what it last wrote. A reply without
   the field (an older Krater) leaves the file alone; an empty list empties it;
4. saves `/workspace` every 10 minutes, and when a heartbeat reply says `sync` (Krater is about to stop the box),
   then confirms with `POST /runner/v1/synced`, but only once the save succeeded (retried for up to a minute).
   After a failed save it stays silent: Krater keeps asking on each heartbeat until its sync deadline, and records
   the box as not saved. Saves run beside the heartbeats, one at a time (2026-12-12 on): before, a save that took
   longer than the heartbeat timeout (a multi-GB virtual environment at a few MB/s) silenced the runner, and Krater
   stopped the box as lost. A `sync` that arrives during a timed save waits for it, then saves again, so what
   changed meanwhile is stored before the confirmation;
5. reports every save, timed or asked for (2026-11-17 on): `POST /runner/v1/workspace/saved {"scan_seconds",
   "files", "bytes"}` when it stored everything, or `POST /runner/v1/workspace/save-failed {"error"}` (500 characters
   at most) when it didn't. Krater records the save as of when the scan began (`now - scan_seconds`, clamped to 6
   hours), so a file changed during a long upload isn't counted as saved; clears the failures on a good save; and
   counts failures in a row on the instance (`last_save_error`, `save_failures`). The job page shows the error; the
   third failure in a row writes a `compute_box_save_failing` audit event, posted once in the project's channel. This
   is separate from `synced`: a timed save never confirms a stop. A Krater that answers 404 (older) turns reporting
   off for the box's life;
6. writes its own log lines to `logs/attempt-<n>.log` every minute, like a job's output: restores, saves, and why one
   failed. A box runs no command, so that log is only the runner's.

### Workspaces

Where a box's `/workspace` is saved is its **workspace** (`ComputeWorkspace`, `krater.services.workspaces`), not the
box: a row with the project, a name, and a storage prefix, kept after the box ends. A new box starts a workspace (its
prefix is the box's own `projects/<project>/jobs/<job>/workspace/`) or continues one, and the runner's `start` reply,
uploads, deletes and restores all use the workspace's prefix. Boxes queued before 2026-11-17 were each given one at
that path by the migration, so their saves were kept.

One box at a time holds a workspace: any box using it that isn't finished. Continuing locks the workspace's row
(`SELECT ... FOR UPDATE`) and refuses one held by a box that isn't stopped; a stopped holder can be ended in the same
step (`end_holder`). Two boxes on one prefix would each delete what the other's manifest doesn't name. The runner
API refuses workspace writes once the box is finished, so a late save from a box being destroyed can't land on a
workspace someone else now holds.

**End box** (`compute_jobs.end_box`, `krater end`) sets `end_requested_at`; the scheduler then asks the runner to
save (`stop_requested_at`, as a stop does), and once the save is confirmed or the sync deadline passes, cancels the
box and destroys its machine. A box that can't save (not running, or its runner never started) ends at once, as do
all boxes during an emergency stop without a save. Cancel (**End now**) skips the save.

The team browses and downloads a workspace on the project's **Stored files** page (`/projects/<id>/files`) or with
`krater workspaces download`, which rebuilds folders, modes, times and symlinks from the manifest (symlinks last, and
no file is written through one). A workspace is deleted by its team (its files go, the row stays with
`deleted_at`, and an audit event is written), or with the rest of the project's files after it finishes.

### How /workspace is saved

Checkpoints and outputs are plain file copies. A workspace is more: a virtual environment in `/workspace/venv` needs
its executable bits and symlinks, and files deleted on the machine mustn't come back. So each save of a box's
workspace (`runner/workspace.go`) also stores a manifest, `.krater-workspace.json`: every path under `/workspace`
with its type (file, folder or symlink), permission bits (with setuid, setgid and sticky), size, modification time
in nanoseconds and a symlink's target. Owners aren't kept: a box runs as root.

- **Saving** walks `/workspace` without following symlinks, uploads files whose size or modification time changed,
  and stores the manifest when it changed. The manifest names only what storage holds: a file whose upload failed
  keeps its last stored entry. A file gone by the time its upload opens it (deleted or renamed since the walk, as
  pip does with its temporary `.name.so.XXXXXX` files) doesn't fail the save: it keeps its stored entry, if it
  has one, and goes up under its new name with the next save, which then drops the old one. Only a save that uploaded everything, over a complete restore, then deletes from
  storage the files the manifest no longer names, with `POST /runner/v1/files/workspace/delete {"names": [...]}` in
  batches of 500. Krater allows that endpoint only for a box's workspace; a failed delete only leaves files in
  storage, where a restore ignores them.
- **A long save keeps its progress.** Every 30 seconds while files are still going up, the save also stores the
  manifest as it stands: each changed file already sent by its new entry, the others by their last stored one (a
  new file not sent yet isn't named). A box stopped halfway through a save (outbid, or its machine lost) then
  resumes from what that save had sent, instead of sending it all again. These manifests never delete anything from
  storage, and a save that couldn't read the stored manifest stores none of them either.
- **Names:** a path Krater's stored-name rule refuses (letters, digits, spaces and `. _ - = + , @ ~`), or a top-level
  path starting `.krater-`, is stored as `.krater-files/<40 hex characters of its sha256>`. The manifest maps it back.
- **Restoring** makes the folders, then each file that's missing or older here than in the manifest, with its
  permissions and time, then the symlinks that are missing, then the folders' permissions, deepest first. A newer
  file already on the machine wins, so a box resumed on its own machine after an emergency stop keeps its work. A
  path under a folder that is a symlink here is skipped, so a restore can't write outside `/workspace`.
- **Nothing is removed after an incomplete restore.** If the list, the manifest or any file couldn't be fetched, the
  next save first tries the restore again (only files that are missing). If that still fails, the save uploads
  changed files and stores a manifest that keeps every stored entry next to them (what isn't back yet isn't
  deleted), removes nothing, and reports the save as failed, so Krater doesn't confirm it. If the stored manifest
  couldn't be read at all, the save stores no manifest.
- A workspace saved before the manifest (runner before 2026-11-12) restores as plain files; the first save then
  writes a manifest.
- **Many files.** Uploads of any area begin 250 at a time with `POST /runner/v1/files/{area}/upload-batch
  {"files": [{"name", "size"}, ...]}` (up to 500): one quota check for the batch, and a file Krater refuses (a bad
  name, the quota) comes back as `{"name", "error"}` without stopping the others. Files then go up, and restores come
  down, 16 at a time. A PUT answered 429 or 5xx, or whose connection broke or stalled, is tried 4 times; the
  part is sent anew each time, and Go's HTTP/2 client may resend it itself (`GetBody`) when storage's proxy resets
  the stream. A transfer that moves no bytes for 2 minutes is abandoned (an upload is then tried again; a download
  fails): the storage client has no overall timeout, so a stalled connection used to hang a save forever. Before this (2026-11-12), each file was its own
  call, each listing the project's whole storage, and a virtual environment of 2,357 files didn't save within the
  10 minutes a stop waits. While restoring, the runner sends a heartbeat every minute (`phase: restoring`), so a long
  restore isn't taken for a lost runner. Each save and restore logs its file count, bytes, seconds and calls.

Checked on staging (2026-10-11), plain `ubuntu:24.04` in SSH mode: Vast installs and runs sshd itself, runs the
startup script, and the runner starts within a minute of the rental. `authorized_keys` held only the member's key
(the account had no SSH keys, and Vast's `SSH_PUBLIC_KEY` was empty). 22/tcp is mapped to a public port
(`VAST_TCP_PORT_22`), which is what the job page shows; Vast's own SSH proxy (`sshN.vast.ai`) works too. Krater
refuses to start boxes while the Vast account has any SSH keys, since Vast may install them in every instance.

A host can map the direct port and still refuse every connection to it. On production (2026-11-22), Vast machine
153597 mapped 22/tcp to port 20056, sshd listened on 22 in the container, and Vast said the box was running. The
port refused connections from everywhere, but the proxy reached the same sshd. So the worker tests a running box's
direct port with one TCP connection (`krater.compute.ssh_reach`), only while the box's runner reports from the
current container and Krater's own network is up. A refusal moves the box to the proxy address, and the job page,
`krater ssh` and `krater show` give that address; the box's events say so once (`ssh_proxy`). A timeout decides
nothing. (A host that drops connections, not refuses them, keeps its direct address.) While the port can't be tested (a paused box, a quiet runner), a box moved to the proxy stays there. The
worker tests a working port once per process and a refused one again after 30 minutes, at most 5 new tests a pass.
It never connects to an address that isn't public. The test runs from the worker, so a member whose own network
blocks Vast's direct ports still gets the direct address.

What a member can read inside their box: the container's environment (`/proc/1/environ`) has `KRATER_JOB_TOKEN`
(this instance's runner token: it can only report for this box), Vast's `CONTAINER_API_KEY` (it can stop or destroy
this one instance; Krater treats that like any unexpected stop) and a `JUPYTER_TOKEN` Vast generates. Boxes are
SSH-only in v1 (Adam, 2026-10-11): members run Jupyter themselves through an SSH tunnel.

### Admin access

Every Krater admin's SSH keys are on every box, next to the owner's (`krater.services.box_access`, `BoxAdmin`).
Nothing is requested: since 2026-11-08 this replaces the 2-hour grant with a reason (`AdminBoxAccess` rows stay as
history). The worker's `box_admins_sync` task copies Weave's admin list (active accounts with Krater's `admin` role,
who have signed in to Krater) into `box_admins` every five minutes, and the start reply and every heartbeat reply
carry the owner's keys plus those admins'. The heartbeat reads only that table, so it never waits on Weave. If the
sync can't reach Weave, the last list counts for an hour (`ROSTER_STALE`), then no admin's keys are sent; three
failed syncs in 30 minutes open an admin alert. Each change to the list writes a `box_admins_changed` `AuditEvent`.
The new-box form says admins can log in, and the job page names them. Know what it doesn't do:

- it doesn't end an open SSH session: sshd checks keys only at login, so a removed admin's open session stays open;
- an open session counts as a session, so the box doesn't stop for being idle while an admin is logged in, and it
  keeps spending the project's budget;
- a shell on the box can read the project's secrets, as the owner's can;
- Krater doesn't record when an admin logs in: the runner reports only how many sessions are open.

A runner that says `key_updates` (runners from Nov 7, 2026 on) applies the list from each heartbeat, so a change
reaches a running box within about six minutes. An older runner reads its keys only at start, with the admins listed
then. There's no access to batch jobs, which have no sshd: an admin reads their logs and files on the job
page instead.

## What a member's job sees

| Variable | Meaning |
| --- | --- |
| `KRATER_RESUMED` | `1` when this is a resume (a later attempt, or a restart after a pause): load the latest checkpoint |
| `KRATER_CHECKPOINT_DIR` | Save checkpoints here. Restored before the command starts (a file the last run on this machine changed is kept) |
| `KRATER_OUTPUT_DIR` | Put results here. Uploaded when the command exits |
| `KRATER_INPUT_DIR` | The project inputs the job asked for, copied in before the command |
| `KRATER_JOB_ID`, `KRATER_ATTEMPT` | For logs |
| `KRATER_SMOKE` | `1` in a smoke test (`krater submit --smoke`): the command is stopped after its minutes, so take few steps |
| the project's secrets | Such as `HF_TOKEN`, set on the project's Compute page |

The runner also sets `PYTHONUNBUFFERED=1` unless the image's environment or a project secret sets it, so a
Python job's prints reach the log as they happen rather than when a buffer fills.

Write a checkpoint under a temporary name ending in `.tmp` or `.partial` and rename it when it's complete: the
runner skips those names, so it never uploads a half-written file. The image needs a POSIX `sh` and one of curl, wget
or Python; its own ENTRYPOINT is not run, so put any setup in the command. An image whose `USER` isn't root can't
create `/krater/...`, so the runner uses `/tmp/krater/checkpoints` and `/tmp/krater/outputs` instead (the variables
say which), or the same names under `$_CONDOR_SCRATCH_DIR` when HTCondor sets it, before `/tmp`. The job's log
(`krater-logs`) goes there too. If it can't make its directories at all it reports exit code 125.

## Project secrets

A project's team sets secrets on its Compute page (`krater.services.project_secrets`): write-only, encrypted with
the keys in `KRATER_PROJECT_SECRETS_KEY_FILE` (Fernet, one per line, newest first), which only the portal reads. The
runner gets them in its `start` reply and puts them in the command's environment; for a box it writes
`/etc/profile.d/krater-secrets.sh` (mode 0600, outside `/workspace`, so never synced), which login shells read. It
logs how many, never a value. Names are capital letters, digits and underscores; `KRATER_`, `VAST_`, `CONTAINER_`,
`LD_`, `PYTHON*`, `PATH`, `HOME` and the like are refused.

What this protects and what it doesn't: values never go into Vast's create request, so they don't sit in Vast's
instance records. But the runner fetches them with `KRATER_JOB_TOKEN`, which is in that request's environment, so
anyone holding the organization's Vast key could read the token while the machine runs and fetch them too. And the
machine's host can read anything on the machine. Members should use tokens they can scope and revoke.

## Security

The runner holds one secret, `KRATER_JOB_TOKEN`. Where a provider can't put it in the machine's environment, it
delivers a file and sets `KRATER_JOB_TOKEN_FILE`: the file then wins over the variable, and a missing or empty file
stops the runner with a message naming `KRATER_JOB_TOKEN_FILE` (exit code 125) rather than falling back. It works for
this instance only and only while it is live (Krater
stores its sha256). Storage is reached through presigned URLs for this job's own keys
(`projects/<project>/jobs/<job>/checkpoints|outputs|logs/`, and its workspace's prefix), single PUTs up to 64 MB and multipart parts above that, so no
request body passes Cloudflare's cap in front of the storage host. Each URL is signed for its exact size, so a
machine can't upload more than it asked for, and Krater refuses URLs past the project's storage quota (an admin
setting, 50 GB by default; replacing a file counts only the difference). The check reuses its listing of the
project's files for up to 10 minutes (`krater/compute/stored_usage.py`): uploads since are counted by their
reservations, so a project can't go over, and files deleted elsewhere stay counted until the next listing. Checked against SeaweedFS 4.47 on
2026-10-11: a body of the signed size gets 200, a bigger or smaller one 403, for single PUTs and parts alike.
Unfinished multipart uploads are aborted hourly once their job has ended (SeaweedFS lists no start time, so age
alone can't decide). A machine can delete stored files only from its own box's workspace, while the box isn't finished, never
checkpoints, outputs, logs or the project's inputs. The organization's Vast key never reaches a machine.

## Tests

```bash
docker run --rm -v "$PWD/runner:/src" -w /src golang:1.25 go test -race ./...
```
