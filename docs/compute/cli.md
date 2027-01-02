# The `krater` command

Krater Compute from a terminal: submit jobs and boxes, watch them, SSH into a box, manage a project's secrets. It's a
small separate package in `cli/` (Python 3.10+, httpx only) that talks to Krater's API (`/api/v1/`,
`krater.web.routers.api`) and signs in with Weave. The website does the same without a terminal, and what a new command or
option needs there is in [web-and-cli.md](web-and-cli.md).

## For members

Install it from GitHub (it is not on PyPI), with uv or pip:

```bash
uv tool install "git+https://github.com/patchworklabsorg/krater#subdirectory=cli"
```

Sign in, then work:

```bash
krater login --url https://krater.patchworklabs.org
krater projects                        # your projects (--all adds withdrawn and completed ones)
krater prices --gpu 4090               # what an hour costs now (--all adds models nobody offers)
krater init my-job --project <project>  # a starter job to copy: train.py and job.toml
krater submit <project> --name train --image ghcr.io/me/train:v3 --command "python train.py" --gpu "RTX 4090" --limit 0.35 --max-runtime 240
krater submit <project> --name train --code . --command "python train.py" --gpu "RTX 4090" --limit 0.35   # no image to build
krater jobs <project> [--active] [-n N]
krater show <job>
krater logs <job>                      # what the command printed (the end of it)
krater logs <job> -f                   # keep printing until the job is finished (--interval 5)
krater wait <job>                      # block until it's finished; handy in scripts
krater cancel <job>
krater submit <project> --name prep --image python:3.12 --command "python prep.py" --cpu-only --cores 8 --memory 32 --limit 0.05
krater submit <project> --name notebook --image ubuntu:24.04 --box --gpu "RTX 3060" --limit 0.08
krater ssh <job> -- -L 8888:localhost:8888
krater ssh <job>                       # a terminal in your own running job; --machine 2 for another one of several
krater download <job> results/         # outputs, checkpoints and logs, under results/<kind>/ (--skip-existing)
krater delete-files <job>              # delete a finished job's stored files for good (--only checkpoints)
krater delete-files <job> checkpoints/step-100/ outputs/tmp/   # or only some files and folders
krater open <job|project>              # the web page, in your browser
krater secrets set <project> HF_TOKEN
krater models fetch <project> Qwen/Qwen3-8B   # before a job needs it; `models list` shows how far it is
```

`krater login` prints a Weave link (and opens it). Sign in there, and Weave shows a code: paste it into the terminal.
That works over SSH too. The CLI keeps its sign-in in `credentials.json` under `%APPDATA%\krater` on Windows or
`~/.config/krater` elsewhere, readable by you only, and refreshes it as needed. `krater logout` asks Weave to revoke
the tokens (best effort: it says so if Weave couldn't be reached) and deletes the file either way.
`krater secrets set` reads the value from standard input or asks for it without echoing, so it never lands in your
shell history (with input redirected, such as `< file` or `< NUL`, it reads that instead of waiting at a prompt).
Every command takes `--json`, which prints Krater's answer unchanged (full ids, every row).

`--cpu-only --cores N` asks for a machine with no GPU (`num_gpus: 0` and `cpu_cores`), on a provider that has them;
the CLI refuses it with `--gpu`, `--min-vram` or `--gpus`. `--memory GB` asks for at least that much memory. On a GPU
job, `--cores` and `--memory` are minimums. A job file takes them as `cpu-only = true`, `cores = 8`, `memory = 32`.
Without a price, `--cpu-only` explains the price options without the GPU price table.

### Naming projects and jobs

You don't type UUIDs. The `projects` and `jobs` tables show the first 8 characters of each id, and anywhere a
command takes one:

- a `<project>` is its full id, the first characters of it (4 or more), or any part of its title in any case
  (`krater jobs vision`; an exact title wins over longer titles that contain it);
- a `<job>` is its full id, the first 4 or more characters of it, or its name in any case (`krater logs
  train-v3`). Names can repeat, so a name means the job of that name that is still queued, running, paused or
  stopped; if none is, and several have ended, the CLI lists them.

If that fits more than one, the CLI lists the candidates (short id and name) and stops. A short id, a name or a
title is looked up in the projects you're on (`GET /projects`, then each project's `/jobs`), all in the CLI. A **full** id
goes straight to the API without listing anything, so an admin can act on a job of a project they aren't on. For
the full ids, use `--json`.

### Prices

Prices are dollars per hour including the disk; a leading `$` is fine (`--limit '$0.07'`). There are two ways to
price a job:

- **A limit order**, `--limit 0.07`: it starts once a machine can be had at or under the limit, never pays more, and
  when it's outbid it keeps its machine (and what's on its disk) while Krater raises the bid up to the limit, moving
  to another machine only once one is free under the limit. Interruptible machines pay their bid, so Krater bids
  just enough to win, not the limit itself. It waits to start for as long as it takes, or `--expires 12h` cancels it
  if it hasn't started by then.
- **A target and a max**, `--target 0.07 --max 0.10`: it starts at or under the target; outbid, the bid rises up to
  the max, and after a while (the project's "move after", 30 minutes by default) it moves elsewhere and resumes from
  its last stored checkpoint. `--max-wait` and `--on-max-wait` say what happens if nothing is free at the target.
  `--on-outbid hold` keeps the machine instead, as a limit order does.

`--on-demand` rents a machine nobody can take, with either form: `--limit` is then the most it pays per hour.

Where the price is fixed (partner compute), leave it out: `krater submit` asks
`GET /api/v1/projects/{id}/providers`, and when the job's provider (`--provider`, or the only one the project may use)
has a fixed price, it queues the job without one. `krater rerun` sends no price there either, so the job pays today's. An older Krater has no such answer (404) and wants a price.

Elsewhere, leave the price out and `krater submit` shows the cheapest and median price now for the GPU models you named (every
model with offers if you named none; on demand with `--on-demand`, otherwise interruptible), explains the options,
and exits with 2 without queueing anything. `krater prices` is the whole list, cheapest first, with only the models that have offers now unless
you pass `--all`, and `--gpu 4090` narrows it to names containing that.

### What it may cost

`krater submit ... --estimate` checks the options like a real submit and prints what the job may cost: its max price
for its max runtime, plus its data estimate at the transfer price cap, and recent prices for the GPU models named. It
queues nothing. It then waits up to 30 seconds for Krater's live check of Vast for the job's shape and prints the
cheapest offer that fits right now (`live` in the API's answer, polled at its `poll` path while `status` is
`checking`; `krater/services/live_prices.py`). A queued job prints the same line, and `krater show <job>` splits the spend into GPU, disk and data,
with Vast's figure for each where it has one. `POST /api/v1/projects/{id}/jobs/estimate` takes the same body as a
submit, and `"jobs"`, how many such jobs a sweep has.

On partner compute the answer also has `fit`: how many machines can run the job, and what keeps the others out
([partner.md](partner.md#before-a-job-is-queued)). `--estimate` prints its text, and so does `krater show` for a job that
waits for its model or image. A submit queues the job in any case, and from 0.13.0 `krater` prints a warning when too few
machines can run it (`can_start` is false). It asks nothing, so that scripts go on.

### Job files, sweeps and reruns

- `krater submit -f job.toml` reads `project` and any option, by its long name (`max-runtime = 120` or
  `max_runtime`), from a TOML file, plus a `[sweep]` table. An option typed on the command line wins over the file,
  so `submit`'s defaults are applied only after the file is read. Python 3.10 reads TOML with `tomli`, 3.11+ with
  the standard library.
- `--sweep NAME=V1,V2` (repeatable) and `--count N` expand on the member's side into up to 100 ordinary jobs, named
  `<name>-<index>`, each command prefixed with `export KRATER_SWEEP_INDEX=<index> NAME=<value>;` (values shell-quoted).
  Krater sees separate jobs; there is no sweep object. If Krater refuses one part-way, the CLI says which were queued.
- `krater inputs upload <project> PATH...` asks `POST /api/v1/projects/{id}/inputs/upload` for presigned URLs (one
  PUT up to 64 MB, else 64 MB parts finished with `/inputs/complete`), the same quota check a machine's uploads get,
  and skips files already stored at the same size, unless `--replace`. `list` and `rm` (a folder ends in /) complete it; `submit --input`
  names them.
- `submit --input job:ID/outputs/` names another job's files, and `--checkpoints-from ID` starts from its checkpoints.
  Krater looks the ids up. An older Krater refuses the first, and ignores the second, so the CLI then cancels the job.
  `krater run` finds the first in `jobs/ID/outputs/` of `--input-dir`.
- `--code FOLDER` (`krater_cli.code`) uploads the folder as the input `code/<hash>/` (the first 16 hex of a SHA-256
  over each file's path and bytes, so a same-size edit is a new folder) through the same upload calls, skipping it
  when every file is already stored, and then submits an ordinary job: `inputs` gets the folder, `command` becomes
  `cd "$KRATER_INPUT_DIR/code/<hash>" [&& pip install -r requirements.txt] || exit; <command>`, and `image` defaults to
  `code.DEFAULT_IMAGE` (keep it equal to `compute_jobs.DEFAULT_IMAGE`). Krater needs no change for it. It skips VCS,
  cache, virtualenv and Krater folders and refuses more than 100 MB or 5,000 files. It leaves out `.env` and `.envrc` files,
  which hold secrets, and says so. In a job file the folder is
  relative to the file. `krater run --code` mounts it read-only at the same path instead of uploading.
- Before `--code` or `krater inputs upload` sends anything, `krater_cli.private_keys` reads each file of up to 1 MB and
  refuses the upload if one holds a private key (`--allow-private-keys` sends it anyway). Files go straight to storage,
  so the server can't check them. Its scan is the same as `krater.services.private_keys`, which refuses keys in the
  text members write; a test compares the two.
- `krater init [FOLDER]` (`krater_cli.init`) writes the starter job from the package's `starter/` folder, a copy of
  `examples/starter` (dot files stored without the dot); `tests/test_cli.py` fails if the two differ. It works
  without signing in, refuses to overwrite files unless `--force`, and puts `--project` into `job.toml`.
- `--provider NAME` (or `provider` in a job file) says where the job runs, when the project may use more than one
  provider. Left out, Krater picks the only one the project may use, or refuses and lists them. A project for which no
  admin has chosen one yet can't submit. A Krater from before
  providers per job ignores it: the CLI sees the job come back on another provider and cancels it before it starts.
- `--machines N` and `--command-for NUMBER COMMAND` (`machines` and a table `[command-for]` in a job file) queue one job
  on several machines ([clusters.md](clusters.md)). A sweep's variables go in front of every machine's command. A Krater
  from before cluster jobs ignores both: the CLI sees no `machines` in the answer and cancels the job before it starts.
  `krater logs` and `krater download` take `--machine N` (`krater logs --machine all` shows the end of each); `krater show` lists the machines. The API reports such a job as
  finished only once every machine has stored its files, so `wait` and `--follow` download whole results.
- A job whose last files weren't saved keeps its state, and `krater jobs`, `show`, `wait` and `download` warn beside it
  (`unsaved` in the API: `message`, `certain`, `areas`; [runner.md](runner.md#when-files-werent-saved)). The exit codes stay
  the same: they tell what the command did. Released versions show the sentence too, at the end of the job's reason.
- `krater rerun <job>` posts the job's `spec` from `GET /api/v1/jobs/{id}` (the submit body it was queued with) to
  the submit endpoint, so the budget, verification and transfer checks run again. `--no-smoke` drops a smoke test
  (the full run), `--smoke` makes it one.

### Trying a job before paying for it

- **`krater run`** runs a job on this computer in Docker, free. It takes `submit`'s options and job files (price
  and GPU options are ignored) and sets the container up as a Krater machine does (`krater_cli/local.py`):
  `--entrypoint sh` and `sh -c <command>` in the image's working directory, `--platform linux/amd64`, the same
  `KRATER_*` variables plus `KRATER_LOCAL=1`, and `krater-local/<name>/outputs` and `checkpoints` mounted at
  `/krater/outputs` and `/krater/checkpoints` (`--dir` moves them). Project inputs can't be downloaded, so
  `--input-dir FOLDER` gives a local folder as `$KRATER_INPUT_DIR` (read-only). With `--code` too, `krater run` makes
  the empty folder `code/<hash>` in FOLDER if it isn't there: Docker mounts the code on it. Secret values can't be read back, so
  given a project it passes each secret that is set in this shell under the same name (`-e NAME`, never the value in
  argv) and says how many aren't set (a count: code scanning treats the names as secret). A sweep runs one job (`--index N`, default 0); `--resumed` sets
  `KRATER_RESUMED=1`; `--local-gpu` adds `--gpus all`; `--docker podman` uses Podman. It needs no sign-in unless
  given a project, and exits with the command's exit code, explaining 125, 126, 127 and 137.
- **`krater submit --smoke`** (`--smoke-minutes N`, 1 to 30, default 5; the job form's "Smoke test first") queues
  the job on the machine it asks for as a smoke test (`krater/services/smoke.py`): the runner sets `KRATER_SMOKE=1`,
  stops the command after N minutes of it running, and the job **succeeds** ("Smoke test passed") if the command
  hadn't failed by then. A command that fails sooner fails the job as usual. The timer starts with the command,
  after the image pull and restores. The scheduler ends the machine itself at N + 10 minutes of running (the backstop),
  and the budget hold and estimate are for that, not the max runtime, which the job keeps for `rerun --no-smoke`.
  Nothing else about the job changes (its wait, price and max runtime are the full run's), so `rerun --no-smoke`
  queues exactly the full run. A sweep's smoke test queues only its first job, and says to run the same `submit`
  without `--smoke` for the whole sweep. Against a Krater from before smoke tests (which would ignore
  the field and run the whole job) the CLI cancels the job at once and says so. `krater jobs` and `krater show` mark
  a smoke test, and `show` gives the `rerun --no-smoke` line once it has passed. `krater run --smoke` does the same
  stop on this computer.

### Data transfer

Vast bills data into and out of the machine per GB on top of the hourly price. `--data-in 400 --data-out 100` (GB)
tells Krater roughly how much the job moves, so it prefers hosts where that is cheap. If that much data at the
transfer price cap would cost a large share of the project's budget, Krater asks before queueing: `krater submit`
shows the cost and asks `Queue it anyway? [y/N]`, and without a terminal the answer is no. `--confirm-transfer-cost`
queues it without asking.

`--checkpoint-upload MINUTES` (1 to 60; the job form's "Upload checkpoints every") sets how often the runner uploads
the changed files in `$KRATER_CHECKPOINT_DIR`; 10 when not given. A job that moves to another machine resumes from
the last upload, so a shorter interval loses less work, and costs more data out: each upload sends every changed file
whole. Jobs only (a box saves `/workspace` every 10 minutes). `show` prints the interval; against a Krater that doesn't
take it yet, `submit` says the job uploads every 10 minutes.

### Downloading

`krater download <job> results/` fetches every file again each time: the file list has no modified time or checksum, and
a checkpoint that is uploaded again keeps its size, so a same-size file on disk can't be told from the current one.
`--skip-existing` leaves alone any local file whose size matches, which is what you want to carry on after an
interruption (or for `logs`, which only grow) but not for checkpoints you may have overwritten. Download links last
15 minutes; when one runs out partway the CLI asks Krater for fresh ones and carries on. A file name with an empty,
`.` or `..` part is skipped with a message, and a file that can't be written is reported and skipped (the exit code
is 1 at the end).

### Following and waiting

`krater logs -f` prints the end of the log and then whatever is added, checking every `--interval` seconds (5). A
retry prints `--- attempt 2 ---` and starts over; more than 1 MB of new output between checks prints
`[... skipped N bytes ...]`. It stops when the job is finished, printing its final state. `krater wait` does the
same polling without the log and exits with the job's outcome: 0 if it succeeded, the command's own exit code if it
failed with one, 1 otherwise (cancelled, or no code). `--timeout <minutes>` gives up with exit code 124 and
leaves the job running. Ctrl-C ends either one quietly with 130.

A 5xx or 429 from Krater, a timeout or a dropped connection doesn't end either one: it waits (the interval, doubling to at
most 60 s) and tries again, so a blip can't look like a failed job. Any other
error (a 4xx, an expired sign-in) still ends it with exit code 1. With `--timeout`, an outage that lasts past it
ends the wait with 124.

Every command also waits out a deploy (`krater_cli.api`): a read or an estimate that gets a 502, 503 or 504 from
Krater's proxy, and any request that couldn't connect at all, is tried again after 1, 2, 4 and 8 s. A submit or
another change that gets a 502 is never sent again, because Krater may already have done it: check with
`krater jobs` before submitting again.

`krater submit ... --follow` is `submit`, then `logs -f`, then `download --only outputs` into the current folder
if the job succeeded, with `wait`'s exit code. It's for one job: not a box, a sweep, `--estimate` or `--json`.
Ctrl-C stops following and leaves the job running. `krater logs` (without `--attempt`) reads `latest_attempt` from
the logs API and says when that attempt has no output yet and an earlier one's is shown.

`krater compare <job>...` reads each job's `outputs/metrics.json` (a JSON object; nested objects become dotted keys
such as `eval.acc`) and prints one column per job, under rows for its state, cost (`spend_cents`), runtime
(started to ended, or now) and GPU. `--sweep NAME --project P` adds every job in the project named `NAME-<index>`,
oldest first. `--json` prints them as read. Exit code 1 when none had metrics.

`krater limits <job> --max-runtime 8h --max-spend DOLLARS` posts to `POST /api/v1/jobs/{id}/limits` (either
or both; `--max-spend none` removes the cap) and prints what changed. The server refuses a cap at or below what the
job has cost, a runtime above the longest its provider allows, and a smoke test's runtime (`compute_jobs.change_limits`).

An admin who isn't on the project's team gives `--reason` with `limits`, `cancel`, `end`, `stop`, `resume` and `move`, and the
API's body takes it as `reason`: without it the answer is a 422 (`compute_jobs.override_reason`). A `krater` older than 0.10.0 can't
send one, so an admin has to update it. A team's own actions need none.

`krater move <job>` moves a running job to another machine once its checkpoints are saved
([scheduler.md](scheduler.md#moving-a-job-by-hand)); for a stopped box it does what it always did. It posts to
`POST /api/v1/jobs/{id}/move` with `wait` (`--wait`: once a machine is free), `machine` (`--machine`, admins only) and
`confirm_loss`. When work could be lost, the API answers 409 with `confirm` set to `confirm_loss`; the CLI shows why and asks,
and `--yes` says yes. The answer means that the move was asked for: `krater show` has its events. `krater move <job> --stop`
posts to `/stay`, which stops the move while the job hasn't left its machine. A `krater` older than 0.12.0 can ask for a
move without these options, but can't confirm a loss.

`krater copy <job> --reason "..."` is for admins: it posts to `POST /api/v1/jobs/{id}/copy`, which queues a copy of a
team's queued, failed or cancelled job with other `--machines`, `--disk`, `--max-runtime` or commands, and cancels the old
job if it still waits (`krater.services.job_copies`). `--command-for NUMBER COMMAND` replaces all of the old job's own
commands of single machines. The API answers 409 with `confirm` set to `confirm_restart` when the old job ran before and
the copy would start over, or to `confirm_transfer_cost` as for a submit; the CLI asks, and `--yes` says yes to both.
Reviewers and members get a 403.

`submit` and `--estimate` print the image warnings Krater returns (`warnings`, `docs/compute/images.md`).
`--code` adds its own when the folder builds CUDA code (`code.builds_cuda`: `load_inline`, `cpp_extension`, `.cu`
files, or flash-attn, deepspeed and friends in requirements.txt) and the image isn't a `-devel` one. Its command
starts with a check that `python` exists (exit 127 with a message otherwise) and installs requirements with
`PIP_BREAK_SYSTEM_PACKAGES=1`, which a venv or conda Python ignores.

Every API answer carries `X-Krater-CLI-Latest`, the version in `cli/src/krater_cli/__init__.py` of the deployed
code. When it's newer than the CLI's own, `krater_cli.newer` prints how to update, to stderr and at most once a day
(`update-notice.json` in the config folder). `KRATER_NO_UPDATE_NOTICE=1` turns it off. Bump the version in
`__init__.py`, `pyproject.toml` and `uv.lock` together when the CLI changes.

`--max-spend DOLLARS` (job files: `max-spend = 25`) sends `max_spend_cents`: the scheduler fails the job (or stops
the box) once its spend reaches it (`docs/compute/scheduler.md`).

`krater run` reads the project's secret names when it can. Signed out or offline, it says why in one line and runs
without them.

Output is printed with terminal control characters and escape sequences removed (a job's output can come from
any teammate who can launch on the project); `krater logs --raw` prints it as it is.

### SSH

`krater ssh` connects only to a box whose state is `running`; a box that's still starting (its machine can have an
address already) or stopped gets a message pointing at `krater show`. On Windows it runs `ssh` as a child process
and exits with its exit code (replacing the process would detach it from the console).

On a job, `krater ssh` opens a shell in it ([shell.md](shell.md)), where its machine can have one. If not, it says why,
for example that the machine's agent is too old. Only the member who queued the job can open one, or an admin with
`--reason`, which the team sees. `--machine 2` opens it on another machine of a job on several; without it, it is
machine 1. The CLI asks Krater for a session, then runs your own `ssh` with a ProxyCommand that carries its bytes over a
WebSocket. `ssh` checks the job's host key, which Krater names, and uses the key that you added to your account. `krater
ssh <job> -- nvidia-smi` runs one command. Port forwarding, `scp` and agent forwarding don't work there. The CLI says
when the session ends and, after it, why.

For a box, `krater show` also says when `/workspace` was last saved, and for a stopped one what it costs while
stopped (only its disk: the API's `machine.usd_per_hour_now`) and when Krater destroys it (`box.destroy_at`). Against
a Krater without those fields it prints the old machine line. It names the box's workspace and, when saves are
failing, says why (`box.save_trouble`). `krater cancel` ends a box at once without a save; `krater end` saves first.
Either way the workspace stays, and `show` on an ended box says how to download or continue it.

### Definition files

`krater definitions submit <project> FILE [--note TEXT]` posts the file's text to `POST /projects/{id}/definitions`, and
`krater definitions list <project>` prints its versions with their state. `krater submit --definition 2` sends
`"definition": 2` and no `image`; the API takes a version number or an id. A job's `spec` has the id, so `krater rerun`
runs the same version. `krater run` refuses it: it uses Docker. See [definition-files.md](definition-files.md).

### Uploaded SIFs

`krater sifs upload <project> FILE [--as NAME]` sends a SIF in parts, each tried up to four times, and with them the
sha256 of what it read. It stops if the file changes meanwhile. Then it waits until Krater has checked the file, and ends
with an error if Krater refuses it. An upload that fails on the way is deleted, unless Krater has the whole file already
or can't be asked: the command then names the upload that it left. `krater sifs list <project>` prints the files with
their state, and `krater sifs rm <project> <name|id>` deletes one that no job uses.

`krater submit --sif <name|id>` sends `"sif"` and no `image`, also from a job file (`sif = "lab.sif"`). A name must be
that of exactly one ready file. A job's `spec` has the id, so `krater rerun` runs the same file. `krater run` refuses it,
as for a definition file. See [sif-uploads.md](sif-uploads.md).

### Workspaces and stored files

`krater submit --box --workspace <name|id>` continues a workspace (`--end-holder` ends the stopped box holding it),
and `--new-workspace <name>` names a new one; the API takes `workspace` (an id, 8+ characters of one, or a name),
`workspace_name` and `end_holder`. `krater rerun` on a box continues its workspace (the spec carries `workspace`).

`krater files <project>` prints `GET /projects/{id}/files`: the quota, inputs, each workspace and each job's
outputs, checkpoints and logs. `krater workspaces list|download|rm <project> ...` use `GET /projects/{id}/workspaces`,
`GET /projects/{id}/workspaces/{ws}/files` (every entry of the manifest, each file with a URL signed for 15 minutes)
and `DELETE /projects/{id}/workspaces/{ws}`. `download` makes folders, then files (with mode and modification time,
fetching fresh URLs when they run out), then symlinks, and gives folders their modes last. A path with `..`, an
absolute one, or one that would land outside the folder through an existing symlink is skipped. Where a symlink
can't be made (Windows without developer mode) it writes `NAME.symlink` saying where it pointed.

`krater delete-files <job> [PATH ...]` lists the job's files (`GET /jobs/{id}/files`), says how many of each kind go
and asks (`--yes` doesn't), then calls `POST /jobs/{id}/files/delete`: `{"areas": [...]}` for whole kinds (the
`--only` ones, all three by default), or `{"paths": [...]}` with each file that the PATHs matched. A PATH is laid out as
`krater download` writes them: `outputs/model.bin`, a folder ending in / (`checkpoints/step-100/`), or a shell-style
pattern in quotes, matched on the terminal, whose `*` matches anything, across folders too (`'checkpoints/step-1*/'`
takes `step-1000/` as well as `step-100/`, so it lists what it matched before asking). One that matches nothing stops
it before anything is deleted. The server takes up to 10,000 paths, each a file or a folder ending in /, and answers
422 for one that names nothing. `--machine N` picks one machine of a job on several. Krater answers 409 while the job hasn't
finished or its machine hasn't been given back, while a job still to finish reads the kinds asked for
(`--checkpoints-from`, a `job:ID/...` input), and once the project has finished
(`krater.services.compute_files.delete_files`). An admin's `--reason` (`"reason"` in the body) sets those rules aside
and goes in the audit log; `krater workspaces rm --reason` and `krater sifs rm --reason` do the same for a workspace a
box uses and a SIF a job uses (`?reason=`). For a job on several machines, it deletes one machine's files: machine
1's without `--machine`, and it says so.

### Progress updates

`krater update <project> -m TEXT` (or `-f FILE`, `-` for standard input) posts a progress update with
`POST /projects/{id}/updates {"body": ...}`, with `"links": [...]` for each `--link URL` (published work); `krater updates <project>` lists them from `GET /projects/{id}/updates`
(newest first, each with the budget when it was posted and any top-up's outcome). A top-up request is made on the web
(`topup_url` in the listing): it submits an amendment, which asks for the Submission Criteria box and passes the same
Slack and demographics checks as a submission.

The CLI waits up to 60 seconds for an answer: a change checks you with Weave first, up to four calls of 10 s each
when Weave is slow. If `cancel`, `stop`, `resume` or the `move` of a box still times out, the CLI doesn't send it again (it may
have been done). It reads the job, says the action went through if the job shows it (the state it leads to, or its
event as the newest), and otherwise says to try again.

## How sign-in works

The CLI is a public OAuth client of Weave (it can't keep a secret), so it uses the authorization code flow with PKCE
(S256), which Weave requires of public clients:

1. `GET /api/v1/cli-config` tells the CLI Weave's issuer, the CLI app's client id, the scopes (`openid profile`) and
   the redirect: Doorkeeper's out-of-band `urn:ietf:wg:oauth:2.0:oob`, for which Weave shows the code.
2. The member signs in at Weave's authorize page; the CLI swaps the code (plus its PKCE verifier) for an access token
   (two hours) and a refresh token.
3. Each API request carries `Authorization: Bearer <access token>`. Krater checks it with Weave using the token
   itself: `GET /oauth/token/info` must name the CLI app (`KRATER_WEAVE_CLI_CLIENT_ID`), and `GET /oauth/userinfo`
   gives the member's `sub` and applies Weave's app-access rules. (Doorkeeper doesn't let a token introspect itself,
   so introspection isn't used.) The answer is cached for a minute. Then Krater authorizes the member through Weave's
   directory exactly as for a page: roles are re-checked live for anything that changes state.
4. A token for any other Weave app is refused, and the API never accepts the browser's session cookie, so it needs
   no CSRF protection and a web page can't call it on a member's behalf.

A member who has never signed in to Krater in a browser is asked to do that once: Krater creates its user record
from Weave's id_token at that first sign-in.

## Setting it up (admins)

In Weave, create an OAuth application **Krater CLI**:

- **Confidential:** no (a public client; the CLI holds no secret).
- **Redirect URI:** `urn:ietf:wg:oauth:2.0:oob`.
- **Scopes:** `openid profile`.
- **Who may use it:** the same app-access restriction as Krater's own app, so only Ganymede members can sign in.

Then set `KRATER_WEAVE_CLI_CLIENT_ID` to its client id in Krater's environment. The API exists only with that set and
Krater Compute on (`KRATER_COMPUTE_PROVIDERS`).

**A nicer sign-in, later:** with a loopback redirect the browser hands the code straight back to the CLI. Doorkeeper
already matches `http://127.0.0.1/callback` on any port, but Weave in production refuses plain-http redirect URIs
(`force_ssl_in_redirect_uri`). A one-line Weave change allows loopback addresses:

```ruby
force_ssl_in_redirect_uri { |uri| !IPAddr.new(uri.host).loopback? rescue true }
```

After that, add `http://127.0.0.1/callback` to the app's redirect URIs and set `KRATER_WEAVE_CLI_LOOPBACK=true`.

## Developing it

```bash
cd cli
uv run --group dev pytest
```

The tests run the CLI against a fake Krater and Weave (`httpx.MockTransport`). The API's own tests are in
`tests/web/test_api.py`, and the Weave token check's in `tests/weave/test_live_client.py`.
