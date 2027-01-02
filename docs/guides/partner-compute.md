# Running on partner compute

Partner compute is GPU machines that a partner of Patchwork lets Ganymede projects use while they are idle. It is one of the
places where Krater runs jobs, and **Krater's admins decide which places each project uses**
([all of them compared](compute-jobs.md#where-your-jobs-run)). Partner machines cost your budget little, and one job can use
several of them. You queue, watch and download jobs as anywhere else on Krater, but
**getting access, bringing your software and the way to the internet are different**. This guide covers those parts, from
asking for access to a long run.

**[Short-term and long-term storage](#your-files-short-term-and-long-term) is the part to read twice.** A partner machine can go
away at any time, and what is only on its disk goes with it.

Everything that works the same everywhere is in [Running jobs and boxes](compute-jobs.md). If you have never run a job on
Krater, read [Your first job](first-job.md) too: its script is the one used below.

## Is it right for your job?

| | Partner compute | Rented machines: Vast, Lambda |
| --- | --- | --- |
| **Who can use it** | Projects that an admin chose it for | Projects that an admin chose it for. Having one doesn't mean having the other |
| **Your software** | A [definition file](#2-get-your-software-approved) that a reviewer approved. A Docker image or a folder of code doesn't work by itself | Any public Docker image, or a folder of code |
| **Price of an hour** | One fixed price for a machine, shown on the job form | Vast: the market's. Lambda: fixed for each kind of machine |
| **Internet traffic** | Free | Vast bills each GB. Lambda doesn't |
| **The machine's disk** | Free | Vast bills it. Lambda includes it |
| **When it runs** | When a machine is free and its partner isn't using it | When a machine is free at your price |
| **Internet** | Through a line that all jobs share ([more](#what-is-different-while-it-runs)) | The machine's own |
| **Boxes** | None | On Vast |
| **Several machines for one job** | Yes, where an admin turned it on | No |
| **CPU-only jobs** | No | On Lambda, which has a few such machines, and on Azure. Not on Vast |
| **Longest run** | 30 days, unless an admin changed it | 7 days, unless an admin changed it |

It suits long training runs, many runs of the same software, answering many questions with a model (batch inference), and models
that [need several machines](compute-jobs.md#answers-from-a-model-that-is-too-big-for-one-machine). It doesn't suit work
that you do by hand in a box, or a job that can't stop and go on later: **a partner can take a machine back at any time.**

## 1. Ask for access

An admin chooses where your project's jobs run when they approve it. **If you want partner compute from the start, say so in your
application**, and choose it under **Where it runs** in your estimate. If your project is approved already, ask in its Slack
channel, and an admin turns it on. Say:

- what you will run, and for how long;
- how many machines you need at once: a project gets 4 unless an admin changes it;
- how much [long-term storage](#your-files-short-term-and-long-term) your checkpoints, results and inputs need: a project gets
  50 GB unless an admin changes it;
- if one job should run on [several machines](#6-use-several-machines), and on how many. This is a limit of its own: with "4
  machines at once" alone you can't run one job on 4.

Your project must be approved, with a budget, and everyone on the team verified, as for
[any job](compute-jobs.md#before-your-first-job). You can send in your definition file before that.

**It's on when** the job form offers **Partner compute** under **Where it runs**. If it's the only place your project can
use, the form doesn't ask, and shows its fixed price.

## 2. Get your software approved

Partner machines run Apptainer, not Docker. So you write a **definition file**: a short text that says which public image to
start from and what to install. **Do this first. A person has to read it, and then Patchwork has to build it.**

This one is plain PyTorch, and is enough for the steps below. Save it as `image.def`:

```singularity
Bootstrap: docker
# pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime
From: pytorch/pytorch@sha256:c16f4c749e2d9e96878875cdf6cc45cddda1d1a36fddd371dd6f2360f1b6e2a2
```

To install packages, add a `%post` section. Give versions, so that you know what you get:

```singularity
%post
    pip install --no-cache-dir transformers==4.53.0 datasets==3.6.0
```

Send it in on your project's page, under **Definition files**, or from a terminal. The `krater` command needs
[installing and a sign-in](compute-jobs.md#install-and-sign-in) once. `vision` is your project's name:

```bash
krater definitions submit vision image.def
krater definitions list vision                  # is it approved and built yet?
```

A review typically takes up to 48 hours, and often less. Building comes after it. If you have a deadline, say so in your project's
Slack channel.

- **Build for CUDA 12.8**, as the image above does. It works on every partner machine: their NVIDIA drivers are version 580 or
  newer.
- **Put in everything that your program needs.** The software is read-only while the job runs, and you aren't root: `apt-get`
  doesn't work there.
- **Leave out your own code, if it still changes.** Each change of the file is a new version, which a reviewer has to read.
  Upload the code as an input instead, as in step 3.
- **Leave out models, data and secrets.** [Step 4](#4-bring-your-model-and-data) is for models and data, and
  [project secrets](compute-jobs.md#secrets) for tokens.
- **You may start from a project's own public image**, such as `vllm/vllm-openai`, by its digest. It's less to read for the
  reviewer than installing everything yourself. The built file can have up to 20 GB.
- **Try it first if you can.** On Linux with Apptainer, `apptainer build image.sif image.def` shows errors before a reviewer
  spends time on it.

All rules, and a longer example that compiles a program: [Definition files](compute-jobs.md#definition-files).

**Did you build a SIF file yourself?** Some projects may [upload it](compute-jobs.md#uploaded-sifs) instead. An admin has to
allow that for your project, and it isn't possible on every Krater.

## 3. Run a small test

This runs the script of the [starter job](first-job.md) for a few minutes. Get the script, try it on your own computer, and
upload it:

```bash
krater init my-job --project vision
krater run -f my-job/job.toml --smoke           # free; needs Docker
krater inputs upload vision my-job/train.py --as my-job/train-v1.py
```

Then queue it:

```bash
krater submit vision --name partner-test --provider partner --definition 1 \
  --gpu "RTX 3090" --input my-job/train-v1.py --checkpoint-upload 5 --max-runtime 45m --smoke \
  --command 'python $KRATER_INPUT_DIR/my-job/train-v1.py --minutes 20'

krater logs partner-test -f
```

- `--definition 1` is the version number from `krater definitions list vision`.
- `--gpu` is the GPU you want. The job form shows which there are.
- `--provider partner` says where it runs. You need it only if your project can use other places too.
- Leave out `--limit` and all other prices: there is one price.
- `--code` doesn't go together with `--definition`. That's why the script is an input. **Give it a new name each time you
  change it** (`train-v2.py`): Krater skips a file that is already there with the same size.
- On Windows PowerShell, type the command on one line, without the `\` at the line ends.

**On the web:** choose **Partner compute** under **Where it runs**, then your version under **Your own definition file**. Put
the script's name under **Inputs from this project**, and tick **Smoke test first**.

**See what the machine is like**, before you build on a guess. Put this in front of your command in the first test:

```bash
nvidia-smi; nproc; head -n 1 /proc/meminfo; df -h /krater /dev/shm; python your-program.py
```

It prints the GPUs, the driver and the newest CUDA version that it can run, and then the whole machine's processor cores, memory
and disk. Your job gets its share of these, by its number of GPUs, and the disk that you asked for. Machines can differ, so leave
some room.

**A smoke test passes if nothing failed in 5 minutes, also when your program only hangs.** Read its output. If your program
needs longer to load, use `--smoke-minutes 20` (30 at most).

The first start takes longer, because the machine has to download your software. When the test passed, run the whole job, under
a name of its own. Download its results once it has finished:

```bash
krater rerun partner-test --no-smoke --name partner-run
krater logs partner-run -f
krater download partner-run results/ --only outputs
```

## 4. Bring your model and data

**Bring no data that an outsider may not see:** a machine's owner can see what is on it ([why](#what-is-different-while-it-runs)).

What a program downloads by itself goes through the line that all jobs share, so a large download can take hours. What you
give to Krater comes straight from Krater's storage. It is checked, and the machine keeps large files for your next job.

| What you need | How to bring it |
| --- | --- |
| A public model on Hugging Face | `--model Qwen/Qwen3-8B`, or **Model** on the form. Your program finds it in `$KRATER_MODEL_DIR` ([Models](compute-jobs.md#models)) |
| A model with a licence to accept, or your own | Upload its folder as an input, and name that: `--model llama/` |
| A dataset, a tokenizer, your scripts | `krater inputs upload vision data/`, then `--input data/` ([Inputs](compute-jobs.md#inputs)) |
| Results of an earlier job | `--input job:<its id>/outputs/`, without downloading them ([how](compute-jobs.md#files-of-another-job)) |
| A large file that must come from elsewhere | Download it in your command into `$KRATER_SHARED_DIR`, if that is set, and only if it isn't there yet. Your project's next job on that machine finds it |

[The rules of `$KRATER_SHARED_DIR`](compute-jobs.md#definition-files), and an example that two jobs can use at the same time, are
with the definition files.

**A large model that many jobs need:** fetch it before you queue them, with `krater models fetch vision Qwen/Qwen3-8B`. Then
no job waits for that part. It also tells you at once if the model is too large for Krater to store.

### Your files: short-term and long-term

| | **The machine's disk** (short-term) | **Project storage** (long-term) |
| --- | --- | --- |
| **Lasts** | **Until your job ends or moves. Then it's gone** | After the job, until you delete it or [the project ends](compute-jobs.md#how-long-files-are-kept) |
| **Size** | `--disk`, 32 GB by default, for each job and machine | 50 GB for the whole project, unless an admin set another |
| **Holds** | The model, copies of your inputs, `/tmp`, and all that your program writes | What you upload as inputs, and what Krater uploads from your jobs |

**Krater uploads only two folders from the disk to project storage** (and the log of what your program prints):

- `$KRATER_CHECKPOINT_DIR`: every 10 minutes while your job runs, and when it ends. `--checkpoint-upload 5` makes it every 5.
- `$KRATER_OUTPUT_DIR`: **only when your command ends.** If the machine goes away before that, it's lost.

**How much to ask for:**

- **Disk:** the model + your inputs + the checkpoints that you keep at one time + your results + temporary files. The software
  doesn't count. It costs nothing here, but more machines can run a job that asks for less.
- **Project storage:** your inputs + the checkpoints and results of all your jobs. A model that you name with `--model
  owner/name` doesn't count. One that you upload yourself does. Of a job on several machines, **each machine** stores its own
  checkpoints. Your built software counts only when you upload inputs or build again.

`$KRATER_SHARED_DIR` **is a third thing: a cache** on some machines. It's still there for your next job, if that gets the same
machine and Krater hasn't emptied it. Never keep the only copy of something in it.

## 5. Save your work, because the machine can go away

A partner can need a machine back at any time, and its hours for Krater can end. **This doesn't happen often, and more by day than
at night.** When we know of downtime in advance, we try to tell you, but don't count on a warning. When a machine goes back:

1. Every process of your job gets SIGTERM, and 30 seconds to end.
2. Krater uploads the last checkpoints, for about 2 minutes at most.
3. The job goes back to **queued**, and starts again on another machine. Your command begins from its first line, with the
   uploaded checkpoints in `$KRATER_CHECKPOINT_DIR` and `KRATER_RESUMED=1`.

A machine that loses its power or network gives no warning at all. Then you lose everything since the last **upload**, which
is every 10 minutes unless you change it (`--checkpoint-upload 5`). So for a job of more than a few minutes:

- **Save a checkpoint every few minutes**, under a temporary name, and then rename it.
- **Load the newest one at the start** when `KRATER_RESUMED` is `1`.
- **Keep results in the checkpoint folder until the end**, and then write them to `$KRATER_OUTPUT_DIR`. A job that moves loses
  everything in the output folder.
- **Write each checkpoint over the last one** (`latest.pt`). Krater keeps every checkpoint file that it uploaded, also when your
  program deletes its own copy. They fill your project's long-term storage, and when that is full, uploads fail. Only in a job on
  several machines does deleting an old `step-<number>` folder free its stored copy.

The starter does this already. [A PyTorch example](compute-jobs.md#checkpoints-why-they-matter) has the code to copy. **Test
it before a long run:** start the job, wait for a checkpoint, and choose **Move to another machine** on its page
(`krater move <job>`). It should go on from where it was ([how moving works](compute-jobs.md#moving-a-job-to-another-machine)).

## 6. Use several machines

Where an admin turned it on, the form has a field **Machines**, and `krater submit` takes `--machines 2`. Your command then
runs on all of them at the same time, and they reach each other over a private, encrypted network.

Don't start with this. Get your job right on one machine with all its GPUs first, because that is faster to debug and often
fast enough. **The network between the machines is 1 gigabit**, far slower than between two GPUs of one machine, so a program that
sends a lot between machines can be slower on two than on one. Then follow [Several machines](compute-jobs.md#several-machines), which has a complete script for training. For a
model that only answers, read [Answers from a model that is too big for one
machine](compute-jobs.md#answers-from-a-model-that-is-too-big-for-one-machine).

**Saving works differently there.** What step 5 says about checkpoints is for one machine. On several, each machine writes a folder
`step-300` with a file `DONE`, and your program loads the step that `$KRATER_RESUME_STEP` names, not the newest one
([the rules](compute-jobs.md#when-a-machine-is-lost)). You can't test that with **Move to another machine** either, which is for jobs
on one machine.

- A project runs one such job at a time, and it waits until enough machines are free at the same moment. Unless an admin turned
  that off, Krater keeps machines free for it once it's next in the queue, so smaller jobs don't keep it waiting for ever.
- When a machine is lost, the others wait for a new one, and usually cost money meanwhile
  ([what happens then](compute-jobs.md#when-a-machine-is-lost)).
- `krater submit ... --estimate` says how many machines can run it, and what keeps the others out
  ([what the words mean](compute-jobs.md#can-enough-machines-run-it)).
- On a stop, its commands get 2 minutes instead of 30 seconds, unless a machine must be free sooner.
- To try different settings, queue separate jobs instead: a [sweep](compute-jobs.md#a-hyperparameter-sweep).

## What it costs

The price is for a **machine**, not for a GPU: $0.15 an hour unless an admin changed it. The job form shows it. Disk, data and
the time before your command starts cost nothing.

| Job | Cost at $0.15 an hour |
| --- | --- |
| 1 machine for 10 hours | $1.50 |
| The same job with only one of the machine's GPUs | $1.50 |
| 8 machines for 10 hours | $12.00 |

**Before you have a project**, the application form works this out: choose **Partner compute** under **Where it runs**, and give
the cards in each machine, the **Machines at once** and the hours. **For a job**, **Estimate the cost** on the form and `krater
submit ... --estimate` do. They multiply by `--machines` too.

- **Use all GPUs of the machine** if your program can (`--gpus 2` on a machine with two). You pay the same. A job also gets
  its share of the machine's memory and processor by its number of GPUs.
- **A job waits in the queue as long as it takes**, unless you gave it `--expires`. Waiting costs nothing.
- **A running job holds the cost of its whole max runtime**, times its machines, or what is left of your budget. So a max runtime of 30 days for a
  job of one day keeps your other jobs waiting.
- `--max-spend 5` stops a job once it has cost $5.

## What is different while it runs

**The internet.** A job's connections go out through a server of Patchwork's. All jobs on partner compute share it.

- Web addresses (HTTP and HTTPS), `git` and DNS work.
- Mail, common database ports, remote desktops, IPv6, and UDP other than DNS don't. Programs that try QUIC (HTTP/3) fall back
  by themselves.
- Nobody can connect to your job from outside. Programs inside the job reach each other on `localhost`.
- If that server is away for a while, your job goes on without internet, and its log says so. Let downloads and uploads try
  again.

**What you can write to.** `/krater` (checkpoints, outputs, inputs), `/tmp`, and `$KRATER_SHARED_DIR` where there is one. All
the rest of the disk is read-only. `/dev/shm`, which programs with several GPUs need, works as usual, and counts as memory of
your job. If a program wants to write somewhere else, point it at `/tmp`: for Hugging Face, `export
HF_HOME=/tmp/hf`.

**Looking inside.** There are no boxes. Where an admin turned it on, `krater ssh <job>` opens a
[terminal in your running job](compute-jobs.md#a-shell-in-a-running-job).

**Whose machines they are.** They belong to the partner, and a machine's owner can see what is on it. So use tokens that you
can limit and revoke, as [everywhere on Krater](compute-jobs.md#secrets), and bring no data that an outsider may not see.
Krater doesn't name the partner to teams.

## When something goes wrong

| What you see | What to do |
| --- | --- |
| The form doesn't offer **Partner compute** | Your project isn't allowed to use it yet. Ask in your project's channel |
| "Partner compute runs only Apptainer images, and Krater doesn't build them here" | The job names a Docker image, or uses `--code`. Give `--definition` instead |
| "... the project has none ready yet" on the form | Your definition file isn't approved and built yet. Its page says how far it is |
| "Choose where the job runs: ..." | Your project can use more than one place. Add `--provider partner` |
| "Leave the price out" | You gave a `--limit` or `--max` under the fixed price |
| Queued, "Waiting for a free machine" | Other jobs or the partner use the machines. Jobs start by the priority that admins set, then by the longest wait |
| Queued, "... too little free disk" | Ask for less disk, if the job can do with less |
| **starting** for a long time | The machine downloads your software. It has up to 3 hours, and that time costs nothing |
| It went from **running** back to **queued** | The machine went back to its partner, or was lost. **What happened** on the job's page says which. It starts again by itself |
| It started from the beginning after that | Your program didn't load its checkpoint. See [step 5](#5-save-your-work-because-the-machine-can-go-away) |
| "Read-only file system", or `apt-get` fails | Install it in the definition file, or write to `/tmp` |
| "its files take ... GB, and it asked for ... GB of disk" | The [machine's disk](#your-files-short-term-and-long-term) was too small for what your job wrote. Ask for more with `--disk`, or delete temporary files and old checkpoints |
| A download is very slow or breaks off | Let Krater bring the file: [step 4](#4-bring-your-model-and-data) |
| A package is missing | Add it to the definition file and submit a new version. Your old version keeps working |

More in [Troubleshooting](compute-jobs.md#troubleshooting). If you're stuck, ask in your project's Slack channel.
