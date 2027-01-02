# Running jobs and boxes

How to run your project's compute on Krater: preparing an image, submitting a job, choosing a price, watching it,
getting your results back, and working interactively in a box. Everything here works from the web and from the
`krater` command in a terminal.

> **Is compute open?** If your project page says *Launching machines from Krater isn't open yet*, an admin hasn't
> switched Krater Compute on for this site. Everything below applies once it is.

**New to Krater compute?** Do [Your first job](first-job.md) first: it runs a ready-made job end to end in about
40 minutes, for a few cents. This guide is the reference for everything after that.

**Is your project on partner compute?** Start with [Running on partner compute](partner-compute.md): access, software and
prices work differently there. This guide has the rest.

**Basics:** [The short version](#the-short-version) · [How it works](#how-it-works) ·
[Where your jobs run](#where-your-jobs-run) ·
[Before your first job](#before-your-first-job) · [Preparing your image](#preparing-your-image) ·
[What your command sees](#what-your-command-sees) · [Short-term and long-term storage](#short-term-and-long-term-storage)

**Running a job:** [On the web](#submitting-a-job-on-the-web) · [Choosing a price](#choosing-a-price) ·
[Models](#models) · [Inputs](#inputs) · [Data transfer](#data-transfer) · [After you queue it](#after-you-queue-it) ·
[Getting your results](#getting-your-results)

**Working interactively:** [Boxes](#boxes-working-interactively) · [Secrets](#secrets)

**From a terminal:** [The `krater` command](#from-a-terminal-the-krater-command) · [Recipes](#recipes)

**When you need it:** [Your budget and compute](#your-budget-and-compute) · [Troubleshooting](#troubleshooting) ·
[Limits and defaults](#limits-and-defaults)

## The short version

1. Get your project approved, with a budget, and every team member verified in Weave. With the approval, the reviewer chooses
   [where your jobs run](#where-your-jobs-run).
2. Send your code (on partner compute, this step is [different](partner-compute.md#2-get-your-software-approved)): either a folder of it, chosen on the form or with `krater submit --code .` (it runs on a stock PyTorch image, nothing
   to build), or your own container image on a public registry (Docker Hub, GitHub Container Registry). See
   [Preparing your image](#preparing-your-image).
3. Make your program save checkpoints to `$KRATER_CHECKPOINT_DIR`, resume from them when `$KRATER_RESUMED` is `1`, and
   write its results to `$KRATER_OUTPUT_DIR`. The [starter](first-job.md) does all three: copy it.
4. On your project's page, open **Compute**, then **New job or box**. Fill in the image, the command, the GPU, and a
   price, and choose **Queue it**.
5. Watch the job's page. When it finishes, download your results from **Files**, or run `krater download <job>`.

## How it works

You say what to run and on which GPU. Krater finds a machine, runs your software on it, keeps your results, and gives the
machine back when your job is done. It costs your project's budget. You never need an account or a card anywhere.

### Where your jobs run

Krater has machines from more than one place. **Whoever approves your project decides which of them it may use**, one or
several. An admin can change that later.
Don't count on a certain one: the job form shows yours, and not every place below is always
turned on. If there is only one, it doesn't ask. If there are several, choose
under **Where it runs**, or with `--provider` in a terminal.

| | Vast (`vast`) | Lambda (`lambda`) | Partner compute (`partner`) |
| --- | --- | --- | --- |
| **What it is** | A marketplace: many hosts, each with its own price | A cloud with large GPUs | A partner's own machines, while they are idle |
| **Price of an hour** | You choose the most you'll pay | Fixed for each kind of machine. You choose the most you'll pay | One price for any machine. Nothing to choose |
| **Internet traffic** | **Billed for each GB**, in and out | **Free** | **Free** |
| **The machine's disk** | Billed by its size | Included | Included |
| **Can the machine be taken away?** | Interruptible ones yes, on-demand ones no | No, only on demand | Yes, at any time |
| **Your software** | A Docker image or a folder of code | A Docker image or a folder of code | A [definition file](#definition-files) |
| **Boxes** | Yes | No | No |
| **One job on several machines** | No | No | Yes, where an admin turned it on |

A project can also get **Azure** (`azure`), for jobs that need no GPU. Traffic into its machines is free there, and traffic
out is billed.

- **What this guide says about bids and being outbid is about Vast.** The other places have no bids.
- **For partner compute**, start with [its own guide](partner-compute.md).
- **On Lambda**, a job runs only on demand: `krater submit ... --provider lambda --on-demand --limit 1.50` takes a machine that
  costs $1.50 an hour or less.
- **Need another place?** Ask in your project's Slack channel, and say what your job needs.

There are two kinds of work:

| | **Job** | **Box** |
| --- | --- | --- |
| What it is | Runs one command, then the machine is destroyed | A workspace you SSH into |
| Good for | Training runs, batch inference, data processing, sweeps | Exploring, debugging, notebooks, building your image |
| Ends when | The command exits, you cancel it, or it hits its max runtime | You end it, or it stays stopped for 24 hours. It stops itself when idle and can be resumed |
| What's kept | Checkpoints, outputs and the log, in Krater's storage | `/workspace`, in Krater's storage, as a workspace that stays after the box ends: a new box can continue it |

Machines are either **interruptible** or **on demand**:

- **Interruptible** machines are cheaper, but can be taken from you while your job runs. On Vast you rent them by bidding, and
  someone who bids more **pauses** your machine. Krater then raises your bid, waits, or moves your job to another machine,
  depending on how you priced it. Partner machines are always interruptible: the partner can need one back.
- **On demand** machines cost more, but nobody can take them from you.

A machine is one host with 1 to 8 GPUs. A job runs on one, unless Krater allows [several](#several-machines).

## Before your first job

Check these, in order. Each one stops a job from starting.

1. **Your project is approved and has a budget.** The project page shows a ceiling above $0. Jobs can run while the
   project is *approved*, *pending completion review* or *completion changes requested*.
2. **No funding hold.** A project approved as *awaiting funding* or *awaiting 3rd party review* can't start compute
   until an admin clears the hold.
3. **A reviewer or admin has chosen where your jobs run.** That's part of the approval. If it's still missing, the project page says so,
   and the job form says that your project has nowhere to run jobs yet.
4. **Everyone on the team is verified in Weave.** That's ID verification for every member; anyone under 18 also
   needs a parent or guardian's consent in Weave, and the guardian joins the verification call. Until then the
   budget is held and nothing starts. The project page and the new-job page list the team, who is verified and who
   isn't yet and why, with a link to Weave's verification page.
5. **You're on the team.** Only the lead and members who accepted their invitation can queue jobs. Reviewers can see
   your jobs, but not their files or output.
6. **For a box: an SSH key.** Add your public key under **SSH keys** (in the menu under your name, `/account/ssh-keys`). It's the
   contents of a `.pub` file, such as `~/.ssh/id_ed25519.pub`. Never paste a private key: Krater refuses it,
   and you should replace a key you've pasted anywhere.

## Preparing your image

### No image: send a folder of code

Send a folder of code with the job instead, so there's nothing to build or publish. On the form, choose it under
**A folder of code to run it in**. From a terminal:

```bash
krater submit vision --name train --code . --command "python train.py" --gpu "RTX 3090" --limit 0.25
```

- The folder is uploaded as a project [input](#inputs) named `code/<hash>/`. The hash is of its contents, so an
  unchanged folder isn't sent again, and each job page shows exactly which version ran.
- The command runs inside it (`cd "$KRATER_INPUT_DIR/code/<hash>" || exit; ...`), on
  `pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime` unless you give `--image`. So does a machine's own command
  (`--command-for`).
- A `requirements.txt` at the top of the folder is installed first (`pip install -r requirements.txt`), on every
  start of the job.
- It leaves out `.git`, virtual environments, caches, `checkpoints/`, `outputs/` and `krater-local/`. A folder over
  100 MB is refused: that's data, which you upload once as an input instead.
- In a job file, `code = "."` is relative to the file. `krater run` mounts the folder in the same place, so a local
  try runs the same command. `krater init` writes a starter job set up this way.
- `.env` and `.envrc` files stay on your computer, because everyone on the team could read them. Set the values that the job needs as
  [project secrets](#secrets): the job gets them as environment variables. A template such as `.env.example` is sent.
- A folder that holds a private key (an SSH key, a `.pem` file) isn't sent, because everyone on the team could download
  it. Move the key out of the folder, and use [project secrets](#secrets) if the job needs one. For a key that only your
  tests use, tick the box that then appears, or add `--allow-private-keys`.
- It's for jobs; a box keeps its own `/workspace`.

Old versions stay in the project's inputs for a while and count toward its storage quota. Krater deletes a
`code/<hash>/` folder once it's a week old and no unfinished job uses it; `krater inputs rm <project> code/` clears
them all sooner.

Build your own image when installing your packages takes long enough to matter on every start, or needs more than
`pip`.

### Your own image

Krater runs your code inside a container image you build. Any image works if it has:

- **a POSIX shell** (`sh`), and
- **one of curl, wget or Python**, which Krater uses to fetch its small helper program (the *runner*) onto the
  machine.

Most images already do: `python:3.12-slim`, `pytorch/pytorch`, `alpine`. Plain `ubuntu` and `debian` have none of the three, so
Krater refuses a job on them (a box can use them). Use `python:3.12-slim`, or install one of the three in an image of your own.

Things to know:

- **Your image's own `ENTRYPOINT` and `CMD` aren't run.** Krater runs your command with `sh -c` instead. Put any setup
  (activating an environment, `cd` into your code) in the command itself.
- **The image must be public, or on a registry that lets anyone pull it without a login.** Machines pull it from the
  internet, or, when Patchwork has image imports on, Krater makes a private copy first and machines pull that: the
  first job with an image waits for its copy. Don't bake secrets into it: use [project secrets](#secrets) instead.
  Krater can scan images: then no job starts on one with a private key in any layer. The job page says what was found. It
  also warns about packages with known high or critical vulnerabilities, and names the version that fixes each one, if
  there is one: update those when you build the image again. Patchwork can later decide that they stop jobs too.
- **Pin a version.** Use a tag such as `ghcr.io/you/train:v3`, not `latest`. The job page shows the exact digest each
  machine ran, so you can tell later which build a result came from.
- **Big images cost time, and on Vast money.** Every new machine pulls the whole image, and Vast bills data into the machine
  (see [Data transfer](#data-transfer)). A 15 GB image pulled on every move adds up.
- **Non-root images work.** If your image's user can't create `/krater/...`, Krater uses `/tmp/krater/...` instead,
  and the environment variables point there.
- **Use a CUDA build that matches your framework.** Hosts provide recent NVIDIA drivers. Newer GPUs (the RTX 50
  series) need CUDA 12.8 or later, so `pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime` is a safe start: it runs on
  every GPU Krater rents (Krater's own tests ran it on an RTX 5060 Ti). Older CUDA builds fail on those cards with
  *no kernel image is available*. Krater reads your image's CUDA version and only rents hosts whose driver supports
  it.
- **Build it for `linux/amd64`.** Rented machines are x86. An image built on an Apple Silicon Mac is `linux/arm64`
  unless you say otherwise, and Krater refuses it: `docker buildx build --platform linux/amd64 ...`.

When you queue a job (or estimate it), Krater looks at the image and warns you, on the form and in `krater submit`,
about things that usually make a job fail: an RTX 50-series GPU with a CUDA build older than 12.8, an image too big
for the disk you asked for (refused if it can't fit at all), a very big image (every new machine downloads it, so
starts are slow), `pip install` into a system Python that refuses it (add `PIP_BREAK_SYSTEM_PACKAGES=1` or use a
venv), building CUDA code (flash-attn, `load_inline`) on a `-runtime` image with no compiler (use a `-devel` image),
no Python in the image, and `apt-get` in an image that doesn't run as root. Warnings don't stop the job.

A minimal training image (the [starter](first-job.md) is a complete one to copy):

```dockerfile
FROM pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
```

Build, then push it somewhere public:

```bash
docker build -t ghcr.io/you/train:v1 .
docker push ghcr.io/you/train:v1
```

The command for a job on that image would be `cd /app && python train.py`.

**Try it locally first.** Krater can't debug your code for you, and a job that fails in its first minute still costs
the machine's startup. Run the same command in the same image on your own computer before you rent a GPU:
`docker run --rm ghcr.io/you/train:v1 sh -c "cd /app && python train.py --steps 10"`.

### Definition files

[Partner compute](partner-compute.md) runs Apptainer, not Docker. For it, your team brings an Apptainer definition file: a
text file that says which public image to start from and what to install. When Krater offers this, the project's page has a
**Definition files** button.

1. **Submit it** there, or with `krater definitions submit <project> image.def`. You can do that as soon as your proposal
   is submitted.
2. **A reviewer reads it** and approves or refuses it, with a reason. An approval is for exactly that text. To change
   anything, submit a new version; an approved one keeps working.
3. **Patchwork builds it**, once your project is approved and your team is verified.
4. **Queue jobs with it:** choose it on the job form, or use `krater submit --definition 2`. All your jobs can use the
   same built file at the same time, so 15 jobs need one version and one build.

Rules for the file:

- Every stage starts with `Bootstrap: docker` and a public image. Name the image by digest (`From:
  ubuntu@sha256:...`), so that you get the same one each time. Apptainer can't read a tag and a digest together: put the
  tag in a comment.
- Only `%files from <stage>` can copy files, with one or two plain absolute paths on a line. Get your code in `%post`, for example with `git` at a fixed commit.
- `%setup`, `%pre`, `%arguments` and `{{ ... }}` aren't allowed, nor lines of more than 1,000 characters.
- **No secrets.** Reviewers read the text. Use [project secrets](#secrets).
- **No model in the image.** It makes every start slower. [Name it](#models) when you queue the job. Other large files you
  can download when the job runs, into `$KRATER_SHARED_DIR` (`/krater-shared`) on machines that have shared storage. The
  next job on that machine can then find them there. **That folder is a cache.** Krater may empty it at any time between your project's jobs, for example when it is
  full, and a file that is only there is lost. So always check for the file, keep results in `$KRATER_OUTPUT_DIR`, and
  save progress in `$KRATER_CHECKPOINT_DIR`. `$KRATER_SHARED_GB` says how many GB fit in it, for all jobs of your project
  on that machine and the models that Krater keeps there. When it's over that, Krater stops the job and starts it on
  another machine from its checkpoints. The third time in a row, the job fails. Put large temporary files in the job's
  own folders, which `--disk` covers.
- The built file can have up to 20 GB. It counts towards your project's [storage](#short-term-and-long-term-storage) when you upload
  inputs or build another one. It never stops the uploads of a running job.
- The image is read-only when the job runs. `%runscript` and `%startscript` aren't run: your command is.
- `%environment` runs before Krater sets the job's own variables, such as `$KRATER_OUTPUT_DIR`. Use those in your
  command.

**A file to start from: llama.cpp with CUDA 12.8.** CUDA 12.8 works on every GPU Krater rents, the RTX 50 series too.

```singularity
# llama.cpp with CUDA 12.8. The model isn't in the image: a job downloads it to /krater-shared when it runs.
Bootstrap: docker
From: nvidia/cuda@sha256:520292dbb4f755fd360766059e62956e9379485d9e073bbd2f6e3c20c270ed66
Stage: build
# nvidia/cuda:12.8.1-devel-ubuntu24.04

%post
    set -eu
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y --no-install-recommends build-essential ca-certificates cmake git libssl-dev ninja-build

    commit=7b923e60af99239b876f33c192b736623ab573cf # v1.2.0
    git init -q /opt/llama.cpp
    cd /opt/llama.cpp
    git remote add origin https://github.com/ggml-org/llama.cpp
    git fetch -q --depth 1 origin "$commit"
    git checkout -q "$commit"

    # GGML_NATIVE=OFF: the build machine has no GPU and another CPU than the machines that run the job.
    cmake -B build -G Ninja \
        -DCMAKE_BUILD_TYPE=Release \
        -DCMAKE_INSTALL_PREFIX=/opt/llama \
        -DBUILD_SHARED_LIBS=OFF \
        -DGGML_CUDA=ON \
        -DGGML_NATIVE=OFF \
        -DLLAMA_BUILD_TESTS=OFF
    cmake --build build --config Release -j "$(nproc)"
    cmake --install build

Bootstrap: docker
From: nvidia/cuda@sha256:ebef3c171eeef0298e4eb2e4be843105edf3b8b0ac45e0b43acee358e8046867
Stage: run
# nvidia/cuda:12.8.1-runtime-ubuntu24.04

%files from build
    /opt/llama /opt/llama

%post
    set -eu
    apt-get update
    apt-get install -y --no-install-recommends ca-certificates curl libgomp1 libssl3t64 python3
    rm -rf /var/lib/apt/lists/*
    chmod -R a+rX /opt/llama

%environment
    export LC_ALL=C.UTF-8
    export PATH=/opt/llama/bin:$PATH
    export MODEL_DIR="${MODEL_DIR:-/krater-shared}"
    export MODEL_FILE="${MODEL_FILE:-model.gguf}"

%test
    test -x /opt/llama/bin/llama-server

%labels
    org.opencontainers.image.title llama.cpp-cuda12.8

%help
    Set MODEL_DIR and MODEL_FILE to use another model.
```

Keep `-DGGML_NATIVE=OFF`. Without it, llama.cpp builds for the processor and the GPU of the machine that builds it. That
machine has no GPU and another processor than the one your job gets, so the program could crash there with *illegal
instruction*.

A job with it on both GPUs of one machine, which downloads the model once (`MODEL_URL` and `MODEL_SHA256` are project
secrets here):

```bash
#!/bin/sh
# job.sh
set -eu
mkdir -p "$MODEL_DIR"
model="$MODEL_DIR/$MODEL_FILE"
if [ ! -e "$model" ]; then
  # Another job can do the same now. A rename is atomic, so nobody reads half a file.
  part=$(mktemp "$MODEL_DIR/.model.XXXXXX")
  curl -fL --retry 5 -o "$part" "$MODEL_URL"
  echo "$MODEL_SHA256  $part" | sha256sum -c
  mv "$part" "$model"
fi
llama-bench -m "$model" -ngl 99 -o json > "$KRATER_OUTPUT_DIR/bench-$KRATER_SWEEP_INDEX.json"
```

```bash
krater submit vision --name bench --provider partner --definition 2 --gpus 2 --gpu "RTX 3090" --count 15 \
  --command "$(cat job.sh)"
```

The price is fixed there, so the command gives none. Of the 15 jobs, as many run at once as your project may have machines
(4 unless an admin changed it), and the others wait.

llama.cpp sees every GPU of the job and splits the model by layer across them. That is its default; `--split-mode layer`
says so explicitly.

### Uploaded SIFs

For [partner compute](partner-compute.md), your team can also upload a finished SIF file that it built itself. Nobody at Patchwork
reviews it, so an admin has to allow it for your project first: ask one. Then the project's **Compute** page has an
**Uploaded SIFs** button.

1. **Upload the file** there, or on the job form. It starts when you choose the file. Keep the page open until Krater
   says that it is uploaded. An upload has 6 hours. For a big file, use `krater sifs upload <project> lab.sif`: it also
   compares the file that arrived with yours.
2. **Krater checks it**, which can take several minutes. It must be a SIF for `linux/amd64` with one squashfs file
   system and no overlay, of up to 20 GB. If Krater refuses the file, the page says why.
3. **Queue jobs with it:** choose it under **Or your own SIF** on the job form, or use `krater submit --sif lab.sif`.
   Choose where the job runs too: a machine that runs only Docker images can't run a SIF. The container image on the
   form is then not used. If Krater scans images, the first job waits until it has scanned the file, and fails if the
   scan finds a private key. If it doesn't, the file is marked "Not scanned": look for keys and passwords in it yourself.
   Known vulnerabilities that a scan finds give a warning on the job's page: Patchwork can later decide that those with a
   fix stop jobs too.

Good to know:

- **No secrets in the file.** A machine that runs it can read all of it. Use [project secrets](#secrets).
- It counts in your project's storage quota from the start of the upload. Your project can have 3 uploads that aren't
  checked yet.
- Krater can't make the checks that read an image from its registry. So it doesn't warn about a CUDA version, a missing
  tool or a user that doesn't suit the job.
- It is for jobs, not boxes. Only your project can use it.
- If two of your ready files have the same name, give `--sif` the id that `krater sifs list <project>` shows.
- You can delete a file that no unfinished job uses, on the page or with `krater sifs rm`. Its space is free again a few
  minutes later. A new version is a new upload.
- If an admin stops uploads for your project, queued jobs on such a file fail, and running ones go on.

## What your command sees

Krater sets these environment variables for your command:

| Variable | What it's for |
| --- | --- |
| `KRATER_CHECKPOINT_DIR` | Save checkpoints here. Krater restores the latest ones here before your command starts, and uploads changed files every 10 minutes (or the job's own **Upload checkpoints every**) and when the command exits |
| `KRATER_RESUMED` | `1` when this run is a resume: a later attempt after a move, a restart after a pause, or a job that [starts from another job's checkpoints](#starting-from-another-jobs-checkpoints). Load your latest checkpoint |
| `KRATER_OUTPUT_DIR` | Put your results here. Uploaded when the command exits, or is stopped at a limit |
| `KRATER_INPUT_DIR` | The project [inputs](#inputs) the job asked for, copied in before your command starts (`/krater/inputs`) |
| `KRATER_MODEL_DIR`, `KRATER_MODEL` | The [model](#models) the job named: the folder with its files (`/krater/model`), and its name. Not set when it named none |
| `KRATER_SHARED_DIR`, `KRATER_SHARED_GB` | Only on machines that keep files between jobs: a folder that your project's jobs on that machine share, and how many GB fit in it. Krater may empty it, so [keep nothing there that you can't lose](#definition-files) |
| `KRATER_JOB_ID`, `KRATER_ATTEMPT` | The job's id and which attempt this is (1, 2, ...), for your own logs |
| `KRATER_SMOKE` | `1` in a [smoke test](#trying-it-before-paying): the command is stopped after a few minutes, so take a few steps only |
| `KRATER_LOCAL` | `1` when the job runs on your own computer with [`krater run`](#trying-it-before-paying) |
| Your project's secrets | Such as `HF_TOKEN`, set on the project's Compute page |

By default the directories are `/krater/checkpoints` and `/krater/outputs` (or `/tmp/krater/...` for a non-root
image). Always read the variables rather than hard-coding a path.

### Short-term and long-term storage

There are two kinds of storage. **Mix them up, and you can lose your work.**

| | **The machine's disk** (short-term) | **Project storage** (long-term) |
| --- | --- | --- |
| **Where** | In the machine that runs your job | In Krater |
| **How long** | **Until the job ends or moves to another machine. Then it's gone** | Until you delete it, or [30 days after the project ends](#how-long-files-are-kept) |
| **How much** | What you ask for with `--disk`: 32 GB by default, for each job | 50 GB for all your project's jobs together, unless an admin set another |
| **What's there** | Everything your program reads and writes: `/krater`, `/tmp`, and the copies of your model and inputs | [Inputs](#inputs), uploaded checkpoints, uploaded outputs, logs, and workspaces of boxes |
| **Who sees it** | Only your job | Your team, on the web and with `krater download` |

Your program never writes to project storage itself. It writes to the disk, and **Krater uploads two folders** from there,
and the log of what your program prints:

| Folder on the disk | When Krater uploads it | If the machine is lost before that |
| --- | --- | --- |
| `$KRATER_CHECKPOINT_DIR` | Every 10 minutes, or as often as you set, and when your command ends | You lose what is newer than the last upload |
| `$KRATER_OUTPUT_DIR` | **Only when your command ends**, or is stopped at a limit | **You lose all of it** |
| Anywhere else, such as `/tmp` | Never | You lose it. You also lose it when all goes well |

So:

- **Results that take hours to make** go into the checkpoint folder as they are made, and into the output folder at the end.
- **Ask for enough disk.** `--disk` must hold your model, your inputs, your checkpoints, your outputs and your temporary files
  at the same time. On Vast and Lambda it must hold the Docker image too.
- **Keep project storage free.** When it's full, uploads fail. **Write each checkpoint over the last one** (`latest.pt`), or
  number them and [delete old ones in your program](#deleting-old-checkpoints). Delete finished jobs' files
  [on their pages](#deleting-a-jobs-files).

**`$KRATER_SHARED_DIR` is neither.** Some machines have this folder, and it stays there after your job. But it's a cache:
Krater may empty it, and your next job may get a machine that doesn't have it. Use it only for files that you can download
again.

### Checkpoints: why they matter

Your command can stop part-way through, for reasons that aren't its fault:

- an interruptible machine is outbid and Krater moves the job to another machine;
- a host fails, and Krater starts the job again elsewhere;
- on [partner compute](partner-compute.md#5-save-your-work-because-the-machine-can-go-away), the partner takes the machine back, or
  its hours for Krater end;
- Krater loses touch with the machine for a long time, and the machine stops itself to stop billing.

Each time, the job starts again from the beginning of your command, with the latest uploaded checkpoints restored
and `KRATER_RESUMED=1`. A program that saves checkpoints carries on where it left off. One that doesn't starts over
and pays for the same work twice.

An outbid interruptible machine is often paused rather than lost: Vast keeps its disk, and when it comes back your
command starts again on the same machine, still with `KRATER_RESUMED=1`. Your checkpoint folder is then as your last
run left it. Files it wrote since they were last uploaded are kept (not replaced by the older stored copy), and Krater
uploads them as soon as the command starts again, so a machine that keeps getting outbid still gets your checkpoints
into storage. If the machine stays paused for 30 minutes, Krater moves the job, which resumes from what was uploaded. A job with
only a limit moves once another machine is free under that limit, and waits until then.

Rules for checkpoints:

- **Write each checkpoint under a temporary name, then rename it.** Krater skips files ending in `.tmp` or
  `.partial`, so it never uploads a half-written one. A rename is atomic, so the finished file appears all at once.
- **Keep only what you need.** Uploaded checkpoints fill your project's [long-term storage](#short-term-and-long-term-storage),
  which has a quota (50 GB unless an admin set another) for all its jobs' checkpoints and outputs. Overwrite `latest.pt` rather than keeping every step.
- **Save often; upload as often as the work is worth.** Saving into the folder is free, and an outbid machine keeps
  its disk: if it comes back, your command starts again with the newest files you saved. Only a move to another
  machine loses work, back to the last *upload*. Uploads happen every 10 minutes unless you set **Upload checkpoints
  every** (1 to 60 minutes; `--checkpoint-upload` in the CLI). Each upload sends every changed file whole. On Vast it is billed
  as data out, so a 1 GB checkpoint every 2 minutes is 30 GB an hour: at a typical host's few dollars per TB that's
  cents, at the $20 per TB Krater allows it's $0.60 an hour. Save every few minutes, and upload more often only when
  your checkpoints are small or your GPU time is dear.

A PyTorch example:

```python
import os
import torch

ckpt_dir = os.environ.get("KRATER_CHECKPOINT_DIR", "checkpoints")
out_dir = os.environ.get("KRATER_OUTPUT_DIR", "outputs")
os.makedirs(ckpt_dir, exist_ok=True)
os.makedirs(out_dir, exist_ok=True)
latest = os.path.join(ckpt_dir, "latest.pt")

start_step = 0
if os.environ.get("KRATER_RESUMED") == "1" and os.path.exists(latest):
    state = torch.load(latest, map_location="cuda")
    model.load_state_dict(state["model"])
    optimizer.load_state_dict(state["optimizer"])
    start_step = state["step"] + 1
    print(f"resuming from step {start_step}")

for step in range(start_step, total_steps):
    train_one_step(model, optimizer)
    if step % 500 == 0:
        torch.save({"model": model.state_dict(), "optimizer": optimizer.state_dict(), "step": step}, latest + ".tmp")
        os.replace(latest + ".tmp", latest)  # appears all at once

torch.save(model.state_dict(), os.path.join(out_dir, "model.pt"))
```

With Hugging Face `Trainer`, point `output_dir` at `$KRATER_CHECKPOINT_DIR`, set `save_total_limit=1` or `2`, and
pass `resume_from_checkpoint=True` when `KRATER_RESUMED` is `1`. Save the final model to `$KRATER_OUTPUT_DIR`.

#### Deleting old checkpoints

When your program deletes a numbered checkpoint, such as `checkpoint-100/` or `ckpt_100.pt`, Krater deletes its stored copy too.
That's what `save_total_limit` and similar settings of other libraries do. The stored copy is your only backup, so Krater is
careful:

- A newer checkpoint with the same name but another number must be stored completely, such as `checkpoint-300/`.
- It takes up to two uploads (20 minutes by default) after the newer one is stored. So leave room for two or three checkpoints
  more than you keep.
- A checkpoint that you delete just before the job ends can stay in storage.
- Files with no number in their name stay stored, such as `best.pt`, and so does everything if you empty the whole folder.

If a running job on an interruptible machine hasn't stored a checkpoint for two upload intervals (plus five minutes
before the first one), Krater posts once per attempt in the project's Slack channel, mentioning whoever submitted
it: a move would start it over.

### Output and logs

Everything your command prints (stdout and stderr) goes to the job's log, which Krater uploads every minute and
shows on the job page. It keeps up to 16 MB per attempt. Print progress lines (`step 1200/50000, loss 0.84`) so you can
see the job is alive. The command's exit code decides the outcome: `0` is *succeeded*, anything else *failed*.

Python's output reaches the log as it's printed: Krater sets `PYTHONUNBUFFERED=1` unless your image
sets it.

When an outbid machine comes back and your command starts again on it, the log carries on in the same attempt: a
line `[krater: the runner started again on this machine at …]` marks where, and the lines above it are from before
the pause. A move to another machine is a new attempt with its own log (`krater logs <job> --attempt N` shows an
earlier one).

## Trying it before paying

Most failed jobs fail in their first minute: a typo in the command, a package missing from the image, a wrong path.
Two ways to find that out cheaply:

- **On your computer, free:** `krater run` takes the same options as `krater submit` (or `-f job.toml`) and runs the
  job in Docker, set up as a Krater machine sets it up: the same image, `sh -c` command and `KRATER_*` folders, with
  `outputs/` and `checkpoints/` under `krater-local/<name>/` for you to look at. Give your inputs as a folder with
  `--input-dir` (an input `data/x.csv` is read from `<folder>/data/x.csv`). Project secrets reach the job only if
  they are set in your shell under the same name. It has no GPU unless your computer has an NVIDIA GPU and you add
  `--local-gpu`. You need Docker Desktop (or Podman, with `--docker podman`).
- **On the real machine, for a few cents:** tick **Smoke test first** on the form, or `krater submit --smoke`
  (`--smoke-minutes N`, up to 30; 5 by default). The job runs on the GPU you asked for, with `KRATER_SMOKE=1` set,
  and its command is stopped after 5 minutes of running. If it hadn't failed by then, the job **succeeds** ("Smoke
  test passed") and you've paid for minutes, not hours. Then run it for real: `krater rerun <job> --no-smoke`, or
  **Run again** on the job page without the tick. The minutes count from when your command starts, after the image
  pull. In your script, `KRATER_SMOKE=1` is a good moment to do a few steps and save one checkpoint, so the test
  covers saving too.

## Submitting a job on the web

On your project's page, open **Compute**, then **New job or box**. The page shows current prices beside the form.
The form takes you through what to run, the machine and the price, then sums it up before you queue it. To see every
field at once, choose **Show the whole form**; Krater remembers that.

**Try the starter job** (a link at the top of the form) fills the form in with the [starter job](first-job.md): a
small PyTorch training run of about 20 minutes on a cheap GPU, as a smoke test first. Krater puts its script in the
project's inputs as `starter/train.py`. Queue it as it is to see the whole flow, or change it.

The form shows only the fields that count for where the job runs. If your project can use more than one place, **Where it
runs** is the first question.

### What to run

| Field | What to enter |
| --- | --- |
| **Where it runs** | Only shown when your project has a choice. It decides the rest of the form: the GPUs on offer, whether you can have a box, and how the price works |
| **Name** | Something you'll recognise later, such as `train-v3-lr3e-4`. Up to 200 characters. Names can repeat. Left blank, a job is named after the program that it runs: `train` for `python train.py`. A box gets a number, such as `box-1` |
| **Kind** | **Job** runs a command and ends. **Box** is an SSH workspace (see [Boxes](#boxes-working-interactively)) |
| **Container image** | The image's name as `docker pull` takes it, not a web link. The form starts with `pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime` (PyTorch with CUDA 12.8, which every GPU Krater rents can run); `python:3.12-slim` is much smaller, and `ubuntu:24.04` too, but only for a box: a job needs curl, wget or Python in its image; or your own, such as `ghcr.io/owner/image:tag`. The machine provides the GPU driver. Krater asks the registry before queueing, so a name or tag that doesn't exist, or a private image, is refused on the form |
| **Or your own SIF** | Only for a project that may [upload SIFs](#uploaded-sifs). The file you choose runs in place of the container image |
| **Command** | What the job runs, through `sh -c`, such as `cd /app && python train.py --epochs 3`. Up to 2,000 characters: put longer scripts in the image. A box has no command |
| **Model** | Optional. A public model on Hugging Face, such as `Qwen/Qwen3-8B` (its web address works too), or a folder of your inputs ending in `/`. Krater downloads it before your command starts ([Models](#models)) |

### Machine

| Field | What to enter |
| --- | --- |
| **GPU models** | Tick every model you'd accept. With several, Krater picks the best performance per dollar among the offers at your price |
| **Or any GPU with at least (GB of memory)** | Instead of models: any GPU with that much memory (1 to 256 GB). Useful when memory is what matters, such as "anything with 24 GB" |
| **GPUs** | 1 to 8, all on one machine. Your code must use them itself (for example with `torchrun --nproc_per_node=N`) |
| **CPU only** (under **Machine**) | Only where your project can use Lambda or Azure: a machine with no GPU. Give the **CPU cores** it needs. **Memory** is optional |
| **Machines** (under *What to run*) | Only where a job may have several: [how that works](#several-machines) |
| **Disk (GB)** | 8 to 2,000; 32 by default. This is the [short-term disk](#short-term-and-long-term-storage): it has to hold the model, your data, checkpoints, outputs and temporary files, and on Vast and Lambda the image. Vast bills it by the hour, and more machines can run a job that asks for less |

For a GPU job, choose GPU models or a minimum memory: one of the two is required.

Open **Inputs, checkpoints and data transfer** for these. All are optional:

| Field | What to enter |
| --- | --- |
| **Upload checkpoints every** | In minutes. A job that moves to another machine loses at most this much work |
| **Start from the checkpoints of** | A finished job's id, to [go on where it stopped](#starting-from-another-jobs-checkpoints). For a job on one machine |
| **Inputs from this project** | One per line: your [inputs](#inputs), or [another job's files](#files-of-another-job), such as `job:<its id>/outputs/` |

### Price

**Partner compute** has a fixed price for each hour of a machine, shown on the form. There is no price to choose and
nothing else to pay, and the price is the same whether the job uses one of the machine's GPUs or all of them. It counts
against your budget like any other.

**Lambda** has a fixed price for each kind of machine, with its disk and all data in it. There is no bidding: untick
**Interruptible**, and give the most you'll pay for an hour.

For Vast, see [Choosing a price](#choosing-a-price). In short, choose an order type and fill in:

| Field | What it does |
| --- | --- |
| **Order** | **One price** (a limit order) or **Target and max** (two prices) |
| **Limit** | For a limit order: the most you'll pay per hour, all in |
| **Start at or under** / **Never pay more than** | For a target-and-max order |
| **Interruptible** | Ticked: bid for a cheaper machine that can pause. Unticked: rent on demand, which never pauses |
| **Wait at most (minutes)** | How long to wait for a machine at your price. 720 (12 hours) by default, up to 7 days |
| **Then** | What happens after that wait: keep waiting, accept offers up to your max price, rent on demand up to your max price, or cancel the job |
| **Stop after (minutes of running)** | The max runtime. Krater stops the command a little before it, saves the outputs and checkpoints, and the job ends as failed: see [When a job reaches a limit](#when-a-job-reaches-a-limit). 480 (8 hours) by default. The form shows the most you can ask for: 30 days on partner compute and 7 days elsewhere, unless an admin changed it |
| **Stop once it has cost ($)** | Optional. A spend cap for this job: once its machine and data together have cost this much, the job ends as failed with "Stopped at its spend cap" (a box is stopped instead, keeping its disk). Krater stops the command [a little before it](#when-a-job-reaches-a-limit), to save its files. It can go a few cents over. `--max-spend 25` from a terminal |

Both limits can be changed while the job is queued or running: **Change limits** on the job page, or `krater limits
<job> --max-runtime 720 --max-spend 40` (`--max-spend none` removes the cap). A higher cap holds more of the
project's budget, so it can't be raised past what the project has free. A box stopped at its spend cap can't be
resumed or moved until you raise its cap.

### When a job reaches a limit

Krater stops your command **a little before** its max runtime or its spend cap, so that its outputs and checkpoints are
saved right at the limit. How much sooner depends on how much isn't uploaded yet and how fast the machine uploads:
about 15 seconds with little to save, a few minutes with many gigabytes, and never more than 10 minutes or a quarter of
the max runtime. It is an estimate, so a save can also end a little after the limit. After 10 minutes more, Krater
destroys the machine all the same.

- **Your command gets SIGTERM, then 30 seconds.** A program that catches it can write a last checkpoint, which is saved
  too. One that doesn't just ends.
- **The job shows as failed**, with "Stopped at its max runtime" or "Stopped at its spend cap" and whether its files
  were saved. To go on, raise the limit and start a new job from its checkpoints (`--checkpoints-from`).
- **If your program needs its last minutes** to write its results, give it a longer max runtime than you think it takes.

Prices are the **full hourly cost**: the GPU plus your disk. No price can be above your project's hourly cap, shown
at the top of the form ($5 an hour unless an admin set another).

Choose **Queue it**. The job starts when a machine at or under your price is free.

To see the price first, choose **Estimate the cost**: the form comes back filled in, with what the job may cost and
nothing queued. It shows:

- **Up to**: your max price for the max runtime, the most the machine can cost. Most jobs finish sooner and cost less.
- **Data**, where it is billed: your data estimate at the transfer price cap, the most that data can cost. Lambda and partner
  compute bill none.
- **Recent prices**, on Vast, for the GPUs you named (not for "any GPU with this much memory"): the cheapest and typical full
  hourly price over the last day. If even the cheapest is above your max price, expect the job to wait.
- **Right now on Vast**: Krater searches Vast for this exact job (its GPUs, count, disk, and interruptible or on
  demand) and shows the cheapest offer that fits, at what Krater would pay, a few seconds after the page loads. It's
  still a moment's price: the job rents what's cheapest when it starts. With several GPU models allowed, Krater rents
  the best performance per dollar, which may cost more than the cheapest. `krater submit ... --estimate` prints the
  same. If Krater is saving Vast searches for starting jobs, it says so and shows the hourly prices only.
- **Machines**, on partner compute: how many machines can run this job, and what keeps the others out. See
  [Can enough machines run it?](#can-enough-machines-run-it)

### Can enough machines run it?

On partner compute Krater knows every machine, so it can tell you before you queue the job. **Estimate the cost** and
`krater submit ... --estimate` say, for example:

> 10 machines can take this job now, but it needs 12. 2 more have too little free disk for 64 GB. 1 is offline. As it is,
> at most 10 machines can run it, so it can't start. With 48 GB of disk, 12 could.

| Words | What they mean |
| --- | --- |
| "can take this job now" | They fit and are free. Jobs ahead of yours in the queue still go first |
| "busy now", "not open to jobs right now" | They can take it later, once other jobs there end or their hours begin. You only have to wait |
| "too little free disk", "offline", "don't have the GPUs" | They can't run the job as it is. Waiting may not help |
| "With 48 GB of disk, 12 could" | A smaller disk helps, and it still holds the model and your inputs. Krater doesn't know how much your job writes: choose it only if that fits too |

- **More machines than can run it.** The form warns you and asks for a tick before it queues the job. You may queue it all
  the same: it waits until machines come back. `krater submit` queues it and prints the warning, so your scripts go on.
- **A sweep.** Krater also says how many of its jobs can run at once now, within your project's limit.
- **While the model comes.** The page of a job that waits for its model or its image shows the same, and so does
  `krater show`. You don't have to wait for the download to find out.

## Choosing a price

This is for Vast, where prices move all the time. Partner compute has one price, and Lambda one for each kind of machine
([where your jobs run](#where-your-jobs-run)).

### Look at the market first

- The **Prices at ...** table on the form shows, for each GPU, the cheapest 1-GPU offer and the range of the cheaper
  offers (10th to 50th percentile), for interruptible and on-demand machines, as of Krater's last hourly check of
  Vast. It isn't live: prices move between checks, and for a GPU with only a few offers the cheapest can be rented by
  someone else within minutes. When your job starts, Krater searches Vast again and rents the cheapest offer that fits
  it at that moment.
- **Cheapest now**, next to it, is Krater searching Vast again when you open the form: each row fills in within about a
  minute, with the time it was checked. It's searched again at most every 5 minutes, and only a set number of times a
  day; when Krater is saving its Vast searches for starting jobs, the column says "not checked" and why. For the price
  of your exact job (more GPUs, more disk, a box), choose **Estimate the cost**.
- [GPU price history](/pricing/history) shows each GPU's cheapest price and typical range over the last day, week or
  month. Pick a price from it, not from a guess.
- `krater prices --gpu 4090` shows the same from a terminal, with the time of the check.

Prices there are for one GPU with 32 GB of disk. For 4 GPUs, expect roughly 4 times the price; more disk adds a little.

### Limit order (the default, and usually the best choice)

One price. The job:

- starts when a machine is free at or under the limit;
- never pays more than the limit. Krater bids just enough to win the machine, often well under your limit;
- when outbid, **keeps its machine**, and what's on its disk, while Krater raises the bid up to your limit. It moves
  to another machine only when one is free under the limit. Nothing on the machine is lost while it waits.

Use it when you know what an hour is worth to you and can wait. With *Interruptible* unticked it rents **on demand**:
nobody can take the machine, and the limit is the most you'll pay per hour.

### Target and max

Two prices. The job:

- starts at or under the **target**;
- when outbid, waits a few minutes (5 by default), then raises its bid step by step up to the **max**;
- if it's still paused after a while (30 minutes by default), Krater destroys that machine and starts the job on
  another one, from its last uploaded checkpoint.

Use it when you'd rather move than wait on a paused machine.

### When nothing is free at your price

After **Wait at most**, the job does what you chose under **Then**:

| Choice | What happens |
| --- | --- |
| Keep waiting | It waits as long as it takes (until you cancel it) |
| Accept offers up to my max price | It starts on anything up to the max, not just the target |
| Rent on demand, up to my max price | It switches to an on-demand machine, up to the max |
| Cancel the job | It gives up. Nothing is charged |

### Rules of thumb

- **A target near the cheapest price** waits for the dips. Fine for long jobs that checkpoint, overnight.
- **A target inside the typical range** starts within minutes most of the time.
- **Max a little above target** lets a bid raise keep your machine through a short price spike.
- **Work that can't checkpoint** (a long evaluation with no saved state, a demo you're running live): use on demand.
- **Several GPU models** give the scheduler more offers to choose from, so jobs start sooner.

## Data transfer

What data costs depends on where your job runs:

| Where | Data into the machine | Data out of it |
| --- | --- | --- |
| Lambda | Free | Free |
| Partner compute | Free, but all jobs there share one line to the internet: [bring large files through Krater](partner-compute.md#4-bring-your-model-and-data) | Free |
| Azure | Free | Billed |
| Vast | **Billed** | **Billed** |

**The rest of this section is about Vast.** It bills each GB at the host's own price, **on top of** the hourly price. Data in
includes the image pull and the checkpoints Krater restores, again on every move. Data out includes checkpoints,
outputs and anything your code uploads elsewhere.

Krater protects your budget in these ways:

- **A price cap.** Krater never rents a host that charges more than $20 per TB each way (an admin can change this).
- **It counts as it goes.** Your machine reports what it has downloaded and uploaded every minute, and Krater adds
  that to your spend at the host's prices straight away, along with the image pull (from the image's size, each
  time a machine pulls it). Vast's own charges replace the estimate every hour.
- **Your estimate.** Fill in **Data into the machine** and **Data out of the machine** (in GB) on the form, or pass
  `--data-in` and `--data-out` to `krater submit`. Leave out the image: Krater knows its size. Krater then prefers
  hosts where your data is cheap, and holds its cost in your budget with the job's hours. A job needs enough budget
  for its first hour plus the pull and your data in before it starts.
- **Fast hosts for big images.** With a big image, Krater prefers a host that downloads it quickly: a slow link can
  keep a job waiting for its image for most of an hour.
- **A warning.** If your estimate, at the cap, could cost 10% or more of the project's budget, or more than is left,
  Krater asks you to confirm before queueing. A running job whose transfer passes that share posts a warning to the
  project's Slack channel, mentioning you.

Download big datasets once per machine, not once per step. Keep checkpoints small.

## Models

Name a model, and its files are on the machine before your command starts:

```bash
krater submit vision --name ask --image ghcr.io/you/ask:v1 --gpu "RTX 3090" --limit 0.25 \
  --model Qwen/Qwen3-8B --command "python ask.py"
```

```python
# ask.py
import os
from transformers import AutoModelForCausalLM, AutoTokenizer

folder = os.environ["KRATER_MODEL_DIR"]
tokenizer = AutoTokenizer.from_pretrained(folder)
model = AutoModelForCausalLM.from_pretrained(folder, torch_dtype="auto", device_map="auto")
```

On the form it is the field **Model**, and in a job file `model = "Qwen/Qwen3-8B"`. `$KRATER_MODEL_DIR` has the same
files, with the same names, as the model has on Hugging Face, so any program that loads a model from a folder can use it.

**Why not download it in the command?** Because it's slower and can fail. Krater fetches a model from Hugging Face once
and keeps it for everyone. It checks that every file is right, and goes on where it was when a download breaks off.
Partner machines also keep the model for your project's next job there, which then starts without a download.

| What to write | What you get |
| --- | --- |
| `Qwen/Qwen3-8B` | A public model on Hugging Face, or its web address, copied from your browser |
| `Qwen/Qwen3-8B@<version>` | One version: a branch, a tag or a commit. Without it, the newest one when you queue the job |
| `owner/name-GGUF:name-Q4_K_M.gguf` | One file of it, with the small files beside it. For models in other formats than `.safetensors` |
| `owner/name-GGUF:name-Q4_K_M.gguf,mmproj-F16.gguf` | Several files of it, with commas between: such as the part of a model that sees, or all parts of a model in several files |
| `my-model/` | Your own: a folder of the project's [inputs](#inputs) |

**A model that asks you to accept a licence** (Llama, Gemma) can't be named, because Krater can't accept it for you.
Accept it on Hugging Face, download the model, upload the folder, and name that:

```bash
hf download meta-llama/Llama-3.1-8B-Instruct --local-dir llama
krater inputs upload vision llama/
krater submit vision ... --model llama/
```

The first job with a model waits until Krater has it. The job's page says how far that is. Models are for jobs: in a
box, download what you need into `/workspace`.

**Fetch a large model before you need it**, on your project's **Compute** page under **Models**, or with

```bash
krater models fetch vision Qwen/Qwen3-8B
krater models list vision                   # how far it is
```

Then no job waits for that part. It costs nothing, and a machine still downloads the model from Krater when the job starts.
Write the name exactly as your job will, with the same files after the colon. Models that jobs already wait for come first.

- **Disk.** `--disk` is for everything, the model included. When it isn't at least 10 GB more than the model, Krater asks for the
  model's size plus your number instead.
- **It's read-only** on some machines. A program that changes the model writes the new one to `$KRATER_OUTPUT_DIR`.
- **Size.** Krater refuses a model that is too large to store, and says how large it may be. `krater models fetch` tells you at
  once, before you plan with it. Models that no job used for
  the longest time make room for new ones, and come again when a job needs them.
- **Data transfer.** On Vast the model counts as data into the machine, as inputs do. It doesn't count towards your project's
  storage quota, unless it's in your inputs.

For one model over several machines, see [Several machines](#several-machines).

## Inputs

Inputs are files the team uploads to the project once, for any job to copy in: a dataset, a tokenizer, starting
weights. Upload them on the project's **Inputs** page (from **Compute**), whole folders too, or from a terminal. A folder
keeps its own name without the path before it, unless you give another with `--as`. Files already there at the same size are skipped, so doing it again finishes an interrupted upload.
If you changed a file and its size stayed the same, tick the box to send it again, or add `--replace` in a terminal.
As with a folder of code, a file that holds a private key stops the upload:

```bash
krater inputs upload vision data/          # data/train.csv, data/val.csv, ...
krater inputs upload vision weights.pt --as base/weights.pt
krater inputs list vision
krater inputs rm vision data/              # a folder ends in /
```

A job names the ones it wants: `--input data/ --input base/weights.pt` (or **Inputs from this project** on the form,
one per line). The runner copies them into `$KRATER_INPUT_DIR` before your command starts, on every attempt, so
`$KRATER_INPUT_DIR/data/train.csv` is there from the first line. If they can't be copied (deleted since you queued
it, say) the job fails to start instead of running without them. A name that doesn't exist is refused when you queue.

Inputs are in [long-term storage](#short-term-and-long-term-storage) and count toward the project's quota. Each job gets a copy
on its machine's disk. On Vast, their size also counts as data into the machine: in the estimate, when
choosing a host, and in the budget hold, without adding it to `--data-in`. They come from Krater's storage, so the
download is as fast as the host's link allows. Partner machines keep files of 64 MB and more for your project's next job
there. The job gets a copy, so it can change its inputs.

### Files of another job

A finished job's files can be inputs of the next one, without downloading and uploading them again:

```bash
krater submit vision --input job:0f8fad5b/outputs/ --command 'python eval.py' ...
```

`job:`, the job's id (or its first 8 characters or more), and `/outputs/` or `/checkpoints/`: all of them, a folder in
there ending in /, or one file, such as `job:0f8fad5b/outputs/model.gguf`. The job's page shows the names. On the
machine they are in `$KRATER_INPUT_DIR/jobs/<the whole id>/outputs/`. The other job must be of the same project and have
finished, also failed or cancelled, so queue the steps of a pipeline one after another. A machine of a job on
[several machines](#several-machines) has files of its own, under its own id. Such files take no room of the
project's quota a second time, and their size counts as data into the machine like any input's.

### Starting from another job's checkpoints

To go on where a finished job stopped, with another command, more time or another image, choose **Go on from its
checkpoints** on its page, or give the new job its id:

```bash
krater submit vision --checkpoints-from 0f8fad5b --command 'python train.py --lr 1e-5' ...
```

The stored checkpoints of that job are in `$KRATER_CHECKPOINT_DIR` when your command starts, and `KRATER_RESUMED` is `1`,
so code that resumes after a move needs no change. The new job saves its own checkpoints; the other job's stay as they
are. If they can't be brought to the machine, the job fails to start instead of beginning from nothing. It works for
jobs on one machine, and again from a job that itself started this way.

A job's page, `krater download` and `job:<id>/checkpoints/` have only the files that this job wrote. Checkpoint files
that it got from the other job and didn't change are still with that one.

## After you queue it

### States

A job goes **queued → starting → running**, and ends **succeeded**, **failed** or **cancelled**. An interruptible
job that's outbid goes **running → paused**, then back to **running** when its bid wins again, or back to **queued**
when Krater moves it to another machine.

| State | Meaning |
| --- | --- |
| **queued** | Waiting for a machine at your price, for budget, for the team's verification, for a free place under the project's machine limit, or while an admin has stopped compute. The reason shows under the name |
| **starting** | A machine is rented and pulling your image. The disk bills from now; the GPU from when it runs |
| **running** | Your command is running |
| **paused** | The machine stopped without Krater stopping it. An interruptible one was outbid: see [Choosing a price](#choosing-a-price) for what happens next. An on-demand one can't be outbid: Vast stopped it (its host went down, say), and Krater moves it if it doesn't come back. If Vast stopped it because Patchwork's Vast account ran out of credit, the reason says so, and Krater keeps it, with its disk, until credit is added |
| **replacing** | A job on [several machines](#several-machines) lost one. The others keep their files and wait for another machine |
| **stopped** | A box that was stopped (idle, or you stopped it). Its disk is kept, and only the disk bills, until it's resumed or destroyed (after 24 hours by default) |
| **succeeded** | The command exited with 0. The machine is destroyed within a minute or so |
| **failed** | The command exited with another code, ran past its max runtime, or the machine never got going. The reason is on the page |
| **cancelled** | You (or an admin) cancelled it, or it gave up waiting |

### The job page

Open the job from your project's **Compute** page. It shows:

- **Job**: the image (and the exact digest it ran), the command, GPU, price, what it **may cost** (the same estimate
  as the form's, until it is over), what it has spent so far, and its exit code once it has one;
- **Output**: the end of what the command printed, scrolled to the last line and updated every minute,
  with a link to the whole log;
- **Files**: checkpoints, outputs and logs, to download;
- **What it cost**: the spend split into GPU, disk, data in (with the image pull) and data out, Krater's own estimate
  next to what Vast charged for each part at its last hourly check. Vast's figures are the ones the bill uses. Jobs
  from before 12 November 2026 show only the total;
- **Last checkpoint stored** (a running job): when a checkpoint last reached Krater's storage, which is how much
  work a move to another machine would lose, and about how often your job has saved so far. It's marked **overdue**
  when nothing has arrived for twice the upload interval plus that usual gap, counted from your command's start: check
  that your code writes to `$KRATER_CHECKPOINT_DIR`;
- **What happened**: every step, with times: queued, rented, started, outbid, bid raised, moved, finished;
- **Machine**: the GPU and price it was rented at, and for a box, how to connect, when `/workspace` was last saved,
  and, once it's stopped, what it costs while stopped and when it will be destroyed;
- **Actions**: **Run again** (the form, filled in from this job), **Move to another machine**, **Cancel** (and for a box: **Stop**, **Resume**,
  **Start it elsewhere**, **End box**, **End now**).

If your job is stuck, an admin can start a changed copy of it for you, for example on fewer machines. It runs on your
project's budget. **What happened** says what they changed and why, and Slack says so too. The old job is cancelled if it was still
queued. You can cancel the copy like any other job.

**Cancel** destroys the machine within a minute or so. Anything not yet uploaded is lost, so let a job finish if you
want its last outputs. For a box, see [Ending a box](#ending-a-box).

### Moving a job to another machine

If a running job's machine is slow or misbehaves, you can move the job: **Move to another machine** under **Actions**, or
`krater move <job>`. So far this works for jobs on one machine of partner compute.

1. Krater finds another machine that fits and holds it for your job.
2. It asks your job's machine to upload the checkpoints. Your command runs on meanwhile.
3. Once they are stored, the old machine stops, and your command starts again on the new one with the checkpoints in
   `$KRATER_CHECKPOINT_DIR`.

If no machine is free, or the upload isn't confirmed within 20 minutes, **your job stays where it is** and **What happened**
says why. Tick **If none is free now, move it when one is** (`--wait`) to have Krater keep looking. You can stop a move until
your job has left its machine (`krater move <job> --stop`).

- **What you lose:** what your command did after its last checkpoint, and everything in `$KRATER_OUTPUT_DIR`, which is stored
  only when a command ends. Krater warns you first if your job has no checkpoint, or only an old one.
- **What you keep:** the job's place, budget, spend cap, inputs, model and history. **Stop after** counts from the start again
  on the new machine.
- For 6 hours the job isn't started again on the machine that it left.

### What Krater does on its own

- **Finished machines are destroyed** within a minute or two, so nothing keeps billing.
- **An image the registry refuses** (it doesn't exist, the tag is wrong, or it's private) is refused when you queue
  the job: Krater asks the registry first. If the registry couldn't be asked then, and the machine's pull is refused,
  the job fails within a minute or two, quoting the registry's answer, such as `manifest unknown` or `denied`. No
  other machine is tried: each would get the same answer.
- **A machine that never starts** (the image has no shell, or the host is broken) is destroyed, and
  the job is tried on another host. After three bad hosts in a row, or 30 minutes without starting, the job fails:
  by then the image is the likelier cause. On partner compute a machine has up to 3 hours to download your software and
  start, and the job fails after four attempts in a row that ended before its start.
- **A runner that stops reporting** (the machine crashed or lost its network) for 30 minutes fails the job. On partner
  compute, a machine that Krater hears nothing from for 5 minutes counts as lost, and the job goes on elsewhere. In a job on
  [several machines](#when-a-machine-is-lost) that takes about a minute.
- **If Krater itself is down** for a long time (3 hours by default), your machine on Vast stops itself, keeping its disk, so
  nothing bills unwatched. When Krater is back it starts the machine again and your job carries on from the
  checkpoints on its disk. Machines elsewhere don't stop themselves this way.
- **When a job ends**, Krater posts in your project's Slack channel: finished, failed (with why), or stopped by Krater
  or an admin, with what it cost, mentioning whoever submitted it. Your own cancels aren't posted.
- **A GPU that sits idle** (under 5% use for 30 minutes by default) gets one warning in the channel. The job keeps
  running and billing: often the code isn't using the GPU, or it's stuck waiting for something. Check its output. The
  time counts from your command's start, not while the job still gets its model and files. A job on several machines
  gets one warning, which says how many of them are idle, and says so if later all of them are.
- **Notices about several jobs share a message.** What Krater says about the jobs of a sweep, or about several of your
  jobs within an hour, is one message that it edits when there is more, and you're mentioned once. A new kind of warning
  also mentions you in that message's thread. A job that fails is always a new message in the channel, except when
  others of its sweep failed for the same reason within the last hour: then it's added to theirs.
- **Machines at once.** A project can have 4 machines running, starting or outbid at once by default (an admin can
  change it for your project). More jobs wait in the queue until one ends. A stopped box doesn't count, but resuming
  one needs a free place.
- **If an admin stops all compute** (something looks wrong with spend or with Vast), your job's machine is
  destroyed and the job goes back in the queue, saying why. It carries on from its last checkpoint in storage once
  compute is back on, and the time it was stopped doesn't count against its max wait. A running box stops, and
  saves /workspace first unless it's an emergency stop. Its disk still has everything; resume it later.

## Getting your results

- **On the web:** the job's **Files** section lists outputs, checkpoints and logs. A download link works for 15
  minutes after you click it. **Download as a ZIP file** gets all of them, or one kind, in one file: Chrome and Edge on a
  computer write it straight to your disk at any size, and other browsers can do up to 2 GB at once. **Stored files** on the project's Compute page shows everything the project keeps:
  inputs, workspaces and every job's files, with how much of the storage quota they use.
- **From a terminal:** `krater download <job> results/` puts them under `results/outputs/`, `results/checkpoints/` and
  `results/logs/`. `--only outputs` fetches just one kind, and `--skip-existing` leaves alone files you already have
  (handy for logs, which only grow). `krater submit ... --follow` queues the job, prints its output as it runs, and
  downloads its outputs into the current folder if it succeeds.

Who can see them: everyone on the team, and admins. Reviewers see the job but not its files or output.

### When files weren't saved

When your command ends, its last files still have to reach Krater's storage. If storage can't be reached, the machine
keeps trying for up to an hour, then gives up. The job keeps your command's own result, with a warning beside it:

- **Files not saved**: for example "Succeeded, but 2 output files (1.5 GB) weren't saved". The machine said so. Those files
  can't be fetched any more once the machine is gone.
- **Files may be missing**: the machine went silent before it said whether everything was saved. Look at **Files** to see
  what is there.

The warning is on the job's page, in the job list, in `krater jobs` and `krater show`, and in the Slack message. What
you can still do: download what is stored, or run the job again from its last stored checkpoint. A job that wrote no
files gets no warning, and neither does one you cancelled. Jobs from before this warning existed don't have one,
even if files are missing.

### Comparing jobs

If your job writes a JSON object to `$KRATER_OUTPUT_DIR/metrics.json` (such as `{"loss": 0.41, "eval": {"acc": 0.88}}`),
**Compare jobs** on the project's Compute page, or `krater compare <job> <job> ...`, shows each job's metrics side by side,
with what it cost and how long it ran.

### How long files are kept

Files stay in Krater's storage and count against the project's storage quota (`krater files <project>` shows it).
Krater keeps no backup of them, so download what you need to keep. When the quota is full, saves of `/workspace` and
jobs' uploads fail: delete workspaces, inputs and finished jobs' files you no longer need. Files built from your
definition files count for new builds and for inputs you upload, and never stop a running job's uploads.

#### Deleting a job's files

Once a job has finished, its team can delete its outputs, checkpoints and logs. They are
gone for good, and the project's storage is free at once.

- **Whole kinds:** **Delete files** on the job's page, or `krater delete-files <job>` (`--only checkpoints` for just
  those; give `--only` again for another kind).
- **Some files or folders**, such as all but the newest checkpoints: open **its files page** from the job's page. Open
  folders to see what is in them, tick files and folders (the box at the top ticks the whole folder, and shift-click
  ticks every box between two), then **Delete selected**. From a terminal, name them as `krater download` lays them
  out, a folder ending in `/`, or a pattern in quotes:

```bash
krater delete-files <job> outputs/tmp/ checkpoints/step-100/ checkpoints/step-200/
```

A pattern needs quotes, and its `*` matches anything: `'checkpoints/step-1*/'` takes `step-1000/` as well as
`step-100/`. `krater delete-files` lists what it matched before it asks, so read the list first.

Krater refuses, and deletes nothing of what you chose:

- while the job is queued, running or stopped: it still uploads them, or needs them to go on. Also for a few minutes
  after it ends, until its machine is given back;
- while a job still to finish reads any of them, through `--checkpoints-from` or an input such as `job:ID/outputs/`.
  The files page greys those out and names the job. Delete them once that job has ended, or leave them out;
- once the project has finished: its files stay as they are until the date its **Stored files** page gives, if it
  gives one.

Krater's admins can delete any project's files whatever these rules say, with a reason that goes in Krater's audit
log: a job's files, inputs, workspaces (even one a box uses, which then can't save it) and uploaded SIFs (even one a
job uses). A job that reads what they delete fails, and a running job may lose its progress.

A job that started from another one's checkpoints stored only what it changed. So if you delete the first job's
checkpoints, a job that later starts from the second one gets only the second one's part. The job's page says when
that is so. While a job runs, [deleting an old checkpoint in your program](#deleting-old-checkpoints) frees its stored
copy.

#### After the project ends

When a project is completed or withdrawn, its inputs, checkpoints, outputs, logs, workspaces and uploaded SIFs are deleted 30 days
later by default, and so are the images Krater built for its jobs. The exact date is posted in the project's channel
when it finishes. Download everything you want to keep before then: `krater download <job> results/` for each job, and
`krater workspaces download <project> <name>` for each workspace.

#### The result archive

When the project's **Stored files** page and the finish message say so, Krater's admins keep a
private copy of a *completed* project's results after that date: the outputs, checkpoints and logs of every job except
smoke tests, the `--code` folders they ran, and each job's command, image and cost. Only admins can open it, so download
your own copy too. Workspaces and other inputs are not in it: a result that is only in a box's `/workspace` is deleted.
A withdrawn project is not archived. To have your project's copy removed, ask an admin in the project's channel.

**Mark your final run.** On the page of the job that made your final results, press **Mark as final run**. It tells
admins which job matters; you can mark several. The other jobs' results are kept too.

## A shell in a running job

Partner compute has no boxes. To look inside a job there while it runs, open a terminal in it. This is new, and not every
machine can do it yet: the job's page shows the command when it works, and else says why it doesn't. You don't have to ask
for it when you queue the job.

```bash
krater ssh train              # once it runs; --machine 2 for another machine of a job on several
krater ssh train -- nvidia-smi   # or only one command
```

- You need your public key under **SSH keys** first, as for a box.
- Only you, who queued the job, can open one, one at a time. A Krater admin can too, with a reason that you'll see on the
  job's page.
- You have what your job has: its files, its secrets, its GPUs and its limits. There is no `sudo`. What you start counts
  against the job's memory. It ends with your session unless you detach it (`nohup`), and at the latest with the job.
- It opens within about a minute. A session lasts up to 60 minutes, and ends after 10 without typing, unless an admin set
  other limits: `krater ssh` says yours. Your job goes on when it ends.
- There is no port forwarding and no `scp`. Put files in `$KRATER_OUTPUT_DIR` to get them.
- Your team sees who opened a shell, when and for how long, on the job's page. Nothing that you type is recorded.

## Boxes: working interactively

A box is a GPU machine you SSH into. Use it to explore data, debug, run a notebook, or try a command before you turn
it into a job.

### Starting one

1. Add your SSH public key under **SSH keys** if you haven't.
2. **New job or box**, choose **Box**, an image (plain `ubuntu:24.04` works, or your own), the GPU and a price.
   There's no command.
3. When it's **running**, the job page shows how to connect:

   ```bash
   ssh -p <port> root@<host>
   ```

   or `krater ssh <box>`. You log in as `root`.

### Your workspace

- **Keep your work in `/workspace`.** Krater saves it to storage every 10 minutes and before it stops the box, and
  restores it when the box starts on a new machine. The job page shows when it was last saved. Files whose names end
  in `.tmp` or `.partial` are left out, since they are usually half-written. Anything outside
  `/workspace` (installed packages, files in `/root`) is lost when the box moves or is destroyed. Install into
  `/workspace` (for example a virtual environment at `/workspace/venv`) or put it in your image.
- **The saved copy is a workspace, and it stays.** Every box saves into a workspace, named after the box unless you
  name it. When the box ends (you end it, or it stayed stopped for 24 hours) its machine and disk go, but its
  workspace keeps the last save. The job page and the Compute page's **Stored files** link to it.
- **If saves fail**, the job page says so in a red box with the reason, and Krater posts in the project's channel
  after three failures in a row. Work since the last good save is then only on the machine's disk. A full storage
  quota is the usual cause. The box's log on its job page has the runner's own lines (restores, saves, why one failed).
- **What's kept:** files with their permissions (so scripts stay executable) and modification times, symlinks, empty
  folders, and any file name. A file you delete is deleted from the saved copy too, at the next save. A virtual
  environment works after a move as long as the new machine's image has the same Python at the same path (its
  `python` is a symlink to the image's).
- **Secrets** are in your login shell's environment (from `/etc/profile.d/krater-secrets.sh`).

### Continuing a workspace

A new box can start with an empty `/workspace` or continue a workspace: in **New job or box**, choose **Box**, then
under **Workspace** pick one of the project's workspaces (each shows when it was last saved and its size). The box
starts with that workspace's last save in `/workspace` and saves back into it. **Run again** on a box continues its
workspace. From a terminal: `krater submit --box --workspace <name>`, or `--new-workspace <name>` to name a new one.

- **One box at a time** can use a workspace: two saving into it would overwrite each other's work. A workspace in use
  by a running box can't be continued until that box is stopped or ended. One in use by a stopped box can, if you
  tick **end that box** (`--end-holder`): the stopped box is ended and its machine destroyed. If that box stopped
  without a confirmed save (an admin's emergency stop, or Krater lost touch with it), the form warns you that its disk
  may hold newer work: resume it to save first, or continue anyway.
- **Everyone on the project's team** can browse, download, continue and delete any of its workspaces. Keep tokens and
  keys in the project's **Secrets**, not in `/workspace`.

### Browsing and downloading a workspace

**Stored files** (on the project's Compute page) lists the workspaces. Open one to browse its folders and download a
file (each link works for 15 minutes). To download all of it, with its folders, permissions, modification times and
symlinks:

```bash
krater workspaces list <project>
krater workspaces download <project> <name> my-workspace/
```

On Windows, a symlink that can't be made is written as a small `NAME.symlink` file saying where it pointed.

**Deleting a workspace** (its page, or `krater workspaces rm <project> <name>`) removes its files for good and frees
the project's storage. A workspace in use by a box can't be deleted: end the box first.

### Idle stop

A box with no GPU or CPU use and no open SSH session for 30 minutes (by default) is **stopped**: Krater saves
`/workspace`, then stops the machine. The GPU stops billing; the disk still does, at the disk part of the box's
price: about $0.20 a day for 32 GB, more for a bigger disk. The job page and `krater show` give the exact figure
while it's stopped, and that cost counts against your project's budget like any other.

- **Resume box** starts it again on the same machine, with everything on its disk. This only works if that machine's
  GPU is still free.
- **Start it elsewhere from the saved workspace** rents a new machine and restores `/workspace`. Use it when resume
  can't get the GPU back.
- **End box** destroys it now, which ends the disk charge. Its workspace keeps the save from when it stopped.
- A box that stays stopped for 24 hours (by default) is **destroyed**: its machine and disk go, and its workspace
  stays. The job page and `krater show` say when.

Krater posts in the project's Slack channel, mentioning you, when it stops your box for being idle (with what it
costs while stopped and when it will be destroyed) and an hour before it destroys a stopped one. When that second
notice is late, the box stays until an hour after it. A stop you asked for posts nothing.

### Ending a box

- **End box** (`krater end <box>`), on a running box, saves `/workspace` first, then destroys the machine. It takes
  a minute or so (up to 10 for a big workspace); the job page says **Ending** meanwhile.
- **End now** (`krater cancel <box>`) destroys it at once, without a save: work since the last save (the job page says
  when) is lost.
- On a stopped box, **End box** destroys it at once: its stop already saved `/workspace`.

Either way the workspace stays, so a new box can continue it. If an admin stops all compute in an emergency, boxes are
stopped without a save.

A long-running process that keeps the GPU or CPU busy counts as use, so a training run in a box keeps it up. An open
SSH session counts too, so close your session when you're done, or the box keeps spending.

### Jupyter

Boxes are SSH only. Start Jupyter inside the box and tunnel to it:

```bash
# in the box
pip install jupyterlab
jupyter lab --no-browser --port 8888 --notebook-dir /workspace
```

```bash
# on your computer
ssh -L 8888:localhost:8888 -p <port> root@<host>
# or: krater ssh <box> -- -L 8888:localhost:8888
```

Then open `http://localhost:8888` and paste the token Jupyter printed.

### Admin access

Krater admins' SSH keys go on every box, next to yours, so they can help you or check on a box. The box's page names
them. An admin who logs in can read the project's secrets, as you can, and their open session counts as use.

## Secrets

When your code needs a token (Hugging Face, Weights & Biases, an API key), add it as a project secret rather than
putting it in your image or command:

- **On the web:** the project's **Compute** page, **Secrets**. Give it a name in capital letters, digits and
  underscores (`HF_TOKEN`) and a value. Saving the same name again replaces the value.
- **From a terminal:** `krater secrets set <project> HF_TOKEN`. It reads the value without echoing it, so it never
  lands in your shell history.

A **private key** (an SSH deploy key, say) is a value of several lines: open **A value of several lines** and load it
from its file, or use `krater secrets set <project> DEPLOY_KEY < deploy_key`. In the job, write it back to a file with its last line break:
`printf '%s\n' "$DEPLOY_KEY" > /tmp/deploy_key && chmod 600 /tmp/deploy_key`. Make a key for this project alone, with
read-only access. Krater refuses a private key in a job's command, a proposal or an update.

Every job and box of the project gets every secret as an environment variable. Up to 20 per project, 8 KB each.
Names starting with `KRATER_`, `VAST_`, `CONTAINER_`, `LD_`, `PYTHON`, `NVIDIA_` or `CUDA_`, and system names such as `PATH` and
`HOME`, are refused.

Nobody can read a value back in Krater, but **the machine's host can see anything on the machine**, and so can
anyone with a shell on your box. Use tokens you can limit and revoke (a fine-grained, read-only Hugging Face token,
say), never your account password.

## From a terminal: the `krater` command

Everything above works from a terminal too, which is handy for scripts and sweeps.

### Install and sign in

It needs Python 3.10 or newer. With [uv](https://docs.astral.sh/uv/):

```bash
uv tool install "git+https://github.com/patchworklabsorg/krater#subdirectory=cli"
```

or with pip (in a virtual environment, or with `pipx install` in place of `pip install`):

```bash
pip install "git+https://github.com/patchworklabsorg/krater#subdirectory=cli"
```

Then sign in:

```bash
krater login
```

It signs in to `https://krater.patchworklabs.org`; for another Krater, add `--url` or set `KRATER_URL`. To update later, run the same install command again (with uv, add `--force`).

`krater login` prints a Weave link (and opens it). Sign in there, and Weave shows a code: paste it into the
terminal. It works over SSH too. You need to have signed in to Krater in a browser once before.

### A whole job, start to finish

```bash
krater projects                         # your projects, with short ids
krater prices --gpu 4090                # what an hour costs now

krater submit vision \
  --name train-v1 \
  --image ghcr.io/you/train:v1 \
  --command "cd /app && python train.py --epochs 3" \
  --gpu "RTX 4090" --gpu "RTX 3090" \
  --limit 0.35 \
  --max-runtime 240 \
  --data-in 20 --data-out 5

krater jobs vision                      # the project's jobs, newest first
krater logs train-v1 -f                 # follow the output until it finishes
krater download train-v1 results/       # outputs, checkpoints and logs
```

You don't type ids: a project is any part of its title (`vision`) or the first 4 or more characters of its id, and a
job is its name or the start of its id. If that matches more than one, the CLI lists them and stops.

### `krater submit` options

| Option | Meaning |
| --- | --- |
| `--name`, `--image` | Required (`--image` not with `--code`, `--definition` or `--sif`) |
| `--provider NAME` | Where it runs, if your project can use [more than one place](#where-your-jobs-run): `vast`, `lambda`, `azure` or `partner` |
| `--definition VERSION` | On partner compute: run the project's own [definition file](#definition-files) instead of an image |
| `--sif NAME` | On partner compute: run a [SIF file that your team uploaded](#uploaded-sifs) instead of an image |
| `--code FOLDER` | Send this folder of code and run the command inside it, on Krater's PyTorch image ([how](#no-image-send-a-folder-of-code)) |
| `--command` | What a job runs (not for a box) |
| `--box` | A box instead of a job |
| `--gpu MODEL` | A GPU model you accept; repeat it for several |
| `--min-vram GB` | Or any GPU with at least this much memory |
| `--cpu-only` | A machine with no GPU, where your project can use one. Needs `--cores` |
| `--cores N`, `--memory GB` | At least this many CPU cores and this much memory |
| `--gpus N` | GPUs on the machine (1 by default) |
| `--machines N` | Run it on this many machines at the same time, where that is allowed ([how](#several-machines)) |
| `--command-for N COMMAND` | With `--machines`: what machine N runs instead; repeatable |
| `--disk GB` | 32 by default |
| `--limit $/h` | A limit order |
| `--expires 12h` | Cancel a limit order that hasn't started within this long (`90m`, `12h`, `2d`) |
| `--target $/h --max $/h` | A target-and-max order |
| `--on-demand` | Rent on demand: nobody can take the machine |
| `--max-wait 12h`, `--on-max-wait` | How long to wait (`90m`, `12h`, `2d`, or minutes), then `keep_waiting`, `raise_bid`, `on_demand` or `cancel` |
| `--on-outbid move\|hold` | When outbid for a while: move, or hold the machine (limit orders hold) |
| `--max-runtime 8h` | Stop it after running this long (`90m`, `8h`, `2d`, or minutes); 8 hours by default |
| `--max-spend 5` | Stop it once it has cost this many dollars, all its machines together |
| `--checkpoint-upload 5` | Upload [checkpoints](#checkpoints-why-they-matter) every 5 minutes, instead of every 10 |
| `--smoke`, `--smoke-minutes N` | A [short test](#trying-it-before-paying) first: 5 minutes, or N (30 at most) |
| `--follow` | Show the output until the job has finished, and then download its outputs |
| `--data-in GB`, `--data-out GB` | Your data transfer estimate |
| `--confirm-transfer-cost` | Queue without asking, even if transfer could cost a large share of the budget |
| `--estimate` | Say what the job may cost and queue nothing |
| `--input NAME` | Copy a project [input](#inputs) (a folder ends in /), or [another job's files](#files-of-another-job) (`job:ID/outputs/`), into `$KRATER_INPUT_DIR` first; repeatable |
| `--checkpoints-from JOB` | Start from the stored checkpoints of a finished job ([how](#starting-from-another-jobs-checkpoints)) |
| `--model NAME` | Download a [model](#models) first: `Qwen/Qwen3-8B`, some of its files (`owner/name:a.gguf,b.gguf`), or a folder of the inputs ending in / |
| `--split-model` | With `--model` and `--machines`: each machine gets only [its own layers](#several-machines) |
| `-f job.toml` | Read the options from a file; the project and options typed here win ([how](#keep-a-jobs-options-in-a-file)) |
| `--sweep NAME=V1,V2`, `--count N` | Queue one job per value (and N of each), with `$NAME` and `$KRATER_SWEEP_INDEX` set ([how](#a-hyperparameter-sweep)) |

Where the price is fixed, leave the price out. Elsewhere, leave it out and `krater submit` shows current prices for the GPUs you named, explains the options, and
queues nothing.

### Other commands

| Command | What it does |
| --- | --- |
| `krater show <job>` | State, machine and recent events. `krater --json show <job>` also has the id of each machine of a job on several |
| `krater projects` | Your projects |
| `krater run` | Tries a job in Docker [on your own computer](#trying-it-before-paying). It can't run a definition file: give the same Docker image with `--image` |
| `krater models list\|fetch\|cancel <project> [NAME]` | The [models](#models) that Krater has or fetches for you |
| `krater limits <job>` | Changes the max runtime or the spend cap of a job |
| `krater delete-files <job>` | Deletes [stored files](#how-long-files-are-kept) of a finished job. `--only checkpoints` keeps the rest |
| `krater update`, `krater updates <project>` | Posts a [progress update](using-krater.md#progress-updates-and-top-ups), and lists them |
| `krater rerun <job>` | Queues it again with the same settings (`--name` for a new name) |
| `krater init [FOLDER]` | Writes the [starter job](first-job.md) into a folder (`--project` fills in `job.toml`) |
| `krater inputs list\|upload\|rm <project>` | The project's [inputs](#inputs) |
| `krater definitions list\|submit <project> [FILE]` | The project's [definition files](#definition-files); `--note` for the reviewer |
| `krater sifs list\|upload\|rm <project> [FILE or NAME]` | The project's [uploaded SIFs](#uploaded-sifs); `--as` gives an upload another name |
| `krater logs <job>` | The end of the output. `-f` follows it; `--machine 2` or `--machine all` is for a job on several machines; `--attempt 1` shows an earlier attempt. When the newest attempt hasn't printed anything yet, it says so and shows the one before |
| `krater compare <job> <job> ...` | Each job's `outputs/metrics.json`, side by side |
| `krater wait <job>` | Blocks until the job is finished. Exits 0 if it succeeded, the command's own code if it failed with one, 124 on `--timeout` |
| `krater cancel <job>` | Cancels it; the machine is destroyed (a box: at once, without a last save) |
| `krater end <box>` | Saves a running box's `/workspace`, then destroys its machine; the workspace stays |
| `krater move <job>` | [Moves a running job to another machine](#moving-a-job-to-another-machine) after a save. `--wait`, `--stop` |
| `krater stop`, `resume`, `move <box>` | Stop a box, resume it on the same machine, or start it on another from its saved workspace |
| `krater files <project>` | Everything the project stores (inputs, workspaces, jobs' files) and its quota |
| `krater workspaces list`, `download`, `rm <project> ...` | A project's workspaces: list them, download one as it was, delete one |
| `krater ssh <box>` | SSH into a running box. Anything after `--` goes to `ssh`. Also [a shell in a running job](#a-shell-in-a-running-job), where that is turned on |
| `krater download <job> [folder]` | Outputs, checkpoints and logs |
| `krater open <job or project>` | The web page, in your browser |
| `krater secrets list\|set\|rm <project> [NAME]` | Project secrets |
| `krater whoami`, `krater logout` | Who you're signed in as; sign out |

Every command takes `--json` for scripts, before its name: `krater --json jobs vision`. More detail is in [compute/cli.md](../compute/cli.md).

## Recipes

### A hyperparameter sweep

`--sweep NAME=V1,V2` queues one job per value, and the command sees the value as `$NAME`. Give `--sweep` more than
once for every combination; `--count N` queues N copies of each (for seeds). Every job also gets
`$KRATER_SWEEP_INDEX` (0, 1, ...) and a name ending in `-<index>`. The form has the same under **Several jobs at once**,
with a line for each name, such as `lr = 1e-4, 3e-4`. For values that hold a comma, write a list: `mix = ["a,b", "c"]`.

```bash
krater submit vision --name sweep --image ghcr.io/you/train:v1 \
  --command 'cd /app && python train.py --lr $lr --seed $KRATER_SWEEP_INDEX' \
  --gpu "RTX 4090" --limit 0.35 --max-runtime 120 --sweep lr=1e-4,3e-4,1e-3
krater jobs vision
```

Use single quotes around the command so your own shell leaves `$lr` alone. Each job's command starts with
`export KRATER_SWEEP_INDEX=0 lr=1e-4;`, so its page shows exactly what it ran with. One submit queues at most 100
jobs, a sweep asks about a costly data transfer once for all of them, and `--estimate` shows the total. Each job holds
its expected cost while it runs (see below), so a big sweep can wait for budget. Start small.

### Keep a job's options in a file

`krater submit -f job.toml` reads the options from a TOML file, under their long names. The form reads one too (**Start
from a job file**), and a job's page has **Save as a job file**. Anything you also type on the
command line wins, so one file can serve several runs:

```toml
project = "vision"
name = "train"
image = "ghcr.io/you/train:v1"
command = "cd /app && python train.py --lr $lr"
gpu = ["RTX 4090", "RTX 3090"]
limit = 0.35
max-runtime = 120
data-out = 20

[sweep]
lr = [1e-4, 3e-4]
```

```bash
krater submit -f job.toml --max-runtime 30 --name smoke-test
```

### Run a job again

**Run again** on a job's page opens the form filled in from it, to queue as it is or change first.
`krater rerun <job>` queues it again with the same settings straight away; `--name` gives the new one another name.

### Run a script and act on the result

```bash
krater submit vision --name eval --image ghcr.io/you/train:v1 \
  --command "cd /app && python eval.py" --gpu "RTX 4090" --limit 0.35 --max-runtime 60
if krater wait eval --timeout 90; then
  krater download eval results/ --only outputs
else
  krater logs eval
fi
```

### Multi-GPU training on one machine

```bash
krater submit vision --name train-4x --image ghcr.io/you/train:v1 --gpus 4 --gpu "RTX 4090" --limit 1.40 \
  --command "cd /app && torchrun --nproc_per_node=4 train.py"
```

Only rank 0 should write checkpoints and outputs.

### Several machines

One job can use several computers at the same time, where Krater allows it. Each computer works on a different part of the
data. After every small step they compare notes, so that they all learn the same thing. A group of computers that works
like this is often called a **cluster**.

**Do you need this?** Probably not. Try these first, in this order:

1. **One GPU.** Enough for most projects, and by far the easiest.
2. **One machine with more GPUs** ([how](#multi-gpu-training-on-one-machine)). The GPUs inside one machine talk to each
   other much faster than machines do.
3. **Several separate jobs**, when you want to try different settings: that's a [sweep](#a-hyperparameter-sweep).

Use several machines when training on one would take far too long, or when a model is too big for one. If your job form
has no **Machines** field, your project can't use this yet: ask an admin.

**Is your model too big for one machine, and do you only want answers from it?** Read
[Answers from a model that is too big for one machine](#answers-from-a-model-that-is-too-big-for-one-machine), and the rules in
[When a machine is lost](#when-a-machine-is-lost).

**Words you'll meet**

| Word | What it means |
| --- | --- |
| **`torchrun`** | A program that comes with PyTorch. It starts one copy of your script for each GPU and connects them |
| **Copy** (or *process*) | One running copy of your script. It uses one GPU |
| **Rank** | A copy's number, from 0. With 2 machines of 2 GPUs, the ranks are 0 and 1 on machine 1, and 2 and 3 on machine 2 |
| **Checkpoint** | A saved game for your training: you can carry on from it |

The steps below go from your own computer to a real run. Do them in order: each one finds problems that cost more to find
in the next.

#### Step 1: Try it on your own computer

Make a folder `cluster`, and save this in it as `train.py`. It's complete: it trains a tiny model on made-up data. (It's
also [on GitHub](https://github.com/patchworklabsorg/krater/tree/main/examples/several-machines).)

```python
"""Train one small model on several machines at once, and carry on after a machine is lost.

Start it with torchrun, which runs one copy of this file for each GPU:

    torchrun --nproc_per_node=2 train.py     two copies on your own computer (it needs no GPU)
    torchrun train.py                        in a Krater job, which fills in the rest

To make it yours, replace the model and `get_batch`. Keep the parts marked KEEP.
"""

import os
import shutil

import torch
import torch.distributed as dist
from torch import nn
from torch.nn.parallel import DistributedDataParallel

TOTAL_STEPS = 200 if os.environ.get("KRATER_SMOKE") == "1" else 2000
SAVE_EVERY = 100  # in steps, not minutes: all machines have to save the same steps
CHECKPOINTS = os.environ.get("KRATER_CHECKPOINT_DIR", "checkpoints")
OUTPUTS = os.environ.get("KRATER_OUTPUT_DIR", "outputs")

# KEEP: torchrun tells each copy who it is.
rank = int(os.environ["RANK"])  # this copy's number, from 0, over all machines
local_rank = int(os.environ["LOCAL_RANK"])  # its number on this machine, from 0: also which GPU it uses
copies = int(os.environ["WORLD_SIZE"])  # how many copies there are in total
machine = os.environ.get("KRATER_MACHINE", "1")


def get_batch(step, device):
    """Made-up data: 64 points, and the answer the model should learn. Each copy gets different ones."""
    random = torch.Generator().manual_seed(step * copies + rank)
    x = torch.rand(64, 2, generator=random) * 2 - 1
    y = torch.sin(3 * x[:, :1]) * x[:, 1:]
    return x.to(device), y.to(device)


def save(step, model, optimizer):
    """KEEP: one copy on each machine saves. All copies have the same model, so one file is enough."""
    if local_rank != 0:
        return
    folder = f"{CHECKPOINTS}/step-{step}"
    shutil.rmtree(folder, ignore_errors=True)  # half a checkpoint, from before a restart
    os.makedirs(folder)
    torch.save({"model": model.module.state_dict(), "optimizer": optimizer.state_dict()}, f"{folder}/state.pt")
    open(f"{folder}/DONE", "w").close()  # last: it tells Krater that this checkpoint is complete
    shutil.rmtree(f"{CHECKPOINTS}/step-{step - 3 * SAVE_EVERY}", ignore_errors=True)  # keep the newest three


def main():
    if torch.cuda.is_available():
        device = torch.device("cuda", local_rank)
        torch.cuda.set_device(device)
        dist.init_process_group("nccl")
    else:
        device = torch.device("cpu")
        dist.init_process_group("gloo")
    print(f"copy {rank + 1} of {copies} is ready on machine {machine} ({device})", flush=True)

    torch.manual_seed(0)  # the same random start on every copy, and each time you run it
    model = nn.Sequential(nn.Linear(2, 64), nn.Tanh(), nn.Linear(64, 64), nn.Tanh(), nn.Linear(64, 1)).to(device)
    model = DistributedDataParallel(model)  # KEEP: after each step, the copies average what they learned
    optimizer = torch.optim.Adam(model.parameters(), lr=1e-3)

    # KEEP: go on from the checkpoint that Krater names. There is none on the first start.
    step = int(os.environ.get("KRATER_RESUME_STEP", 0))
    if step:
        state = torch.load(f"{CHECKPOINTS}/step-{step}/state.pt", map_location=device)
        model.module.load_state_dict(state["model"])
        optimizer.load_state_dict(state["optimizer"])
        if rank == 0:
            print(f"going on from step {step}", flush=True)

    while step < TOTAL_STEPS:
        x, y = get_batch(step, device)
        loss = nn.functional.mse_loss(model(x), y)
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
        step += 1
        if step % SAVE_EVERY == 0:
            save(step, model, optimizer)
            if rank == 0:
                print(f"step {step} of {TOTAL_STEPS}, loss {loss.item():.5f}, saved", flush=True)

    if rank == 0:  # one copy writes the result: it's on machine 1
        os.makedirs(OUTPUTS, exist_ok=True)
        torch.save(model.module.state_dict(), f"{OUTPUTS}/model.pt")
        print("done", flush=True)
    dist.destroy_process_group()


if __name__ == "__main__":
    main()
```

Run two copies of it in Docker. This is free and needs no GPU:

```bash
cd cluster
krater run --code . --smoke --command "torchrun --nproc_per_node=2 train.py"
```

The first time, Docker downloads the PyTorch image (about 3 GB). `torchrun` prints a warning about `OMP_NUM_THREADS`, which
you can ignore. Then you should see this (the numbers can differ a little):

```text
copy 1 of 2 is ready on machine 1 (cpu)
copy 2 of 2 is ready on machine 1 (cpu)
step 100 of 200, loss 0.04460, saved
step 200 of 200, loss 0.02981, saved
done
```

The **loss** says how wrong the model is, so it should go down.

#### Step 2: Get the software and your script ready

The machines that work together run Apptainer, not Docker, so they need a [definition file](#definition-files): a short
text file that says which software to use. A reviewer has to approve it, so do this well before you need it. Save this as
`image.def`. It's just PyTorch:

```singularity
Bootstrap: docker
# pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime
From: pytorch/pytorch@sha256:c16f4c749e2d9e96878875cdf6cc45cddda1d1a36fddd371dd6f2360f1b6e2a2
```

```bash
krater definitions submit vision image.def      # vision: your project's name
krater definitions list vision                  # is it approved and built yet?
```

Then upload your script. A job copies it onto every machine:

```bash
krater inputs upload vision train.py --as cluster/train-v1.py
```

**Give it a new name each time you change it** (`train-v2.py`, `train-v3.py`). Krater skips a file that is already there
with the same size, so a small change under the old name might never arrive.

#### Step 3: Try two machines for a few minutes

```bash
krater submit vision --name two-test --smoke \
  --definition 1 --input cluster/train-v1.py \
  --machines 2 --gpu "RTX 3090" --max-runtime 30m \
  --command 'torchrun $KRATER_INPUT_DIR/cluster/train-v1.py'

krater logs two-test --machine all
```

- **On Windows PowerShell**, type the command on one line, without the `\` at the line ends.
- `--definition 1` is the version number from `krater definitions list`.
- `--gpu` is the GPU you want. The job form shows which there are.
- `torchrun` needs no options here: Krater tells it about the other machines and their GPUs.
- Your job gets every machine whole. `--gpus 2` means machines with **at least** 2 GPUs: give it if your program needs that.
- **A smoke test passes if nothing failed in its 5 minutes, also when your program only hangs.** So read the output. For a
  program that takes longer to load, use `--smoke-minutes 20` (30 at most).
- If Krater asks where the job should run, add `--provider` with one of the names that it lists.

You should see one `copy ... is ready` line for each GPU of both machines, and then the loss going down. **Check the number
of copies.** Two machines with 2 GPUs each must say `of 4`. If it says `of 2`, the machines aren't working together.

On the web it's the same: fill in **Machines** on the job form, and choose your definition file.

#### Step 4: Make it bigger

1. **Put in your own model and data.** Change the model and `get_batch`, and keep the parts marked `KEEP`. Do step 1 again.
2. **Choose how often to save.** Change `SAVE_EVERY` so that a save happens every few minutes. The example's steps are so
   short that it saves far too often for real training.
3. **Compare the speed.** Run the same few hundred steps on one machine and on two. If two aren't clearly faster, more
   machines won't help: the copies spend their time waiting for each other. Give each copy more data in each step, or stay
   with one machine.
4. **Start the real run:** more `--machines`, a longer `--max-runtime`, and no `--smoke`.

**What it costs:** the price of one machine, times the number of machines. Eight machines for an hour cost as much as one
machine for eight hours. `--max-spend 20` stops the job once all of them together have cost $20.

#### When a machine is lost

With many machines, sooner or later one breaks. Then your command stops on **every** machine, Krater finds another machine,
and your command starts again everywhere. If you save checkpoints, you lose a few minutes. **If you don't, you lose
everything.** The example already does this right. If you write your own, these are the rules. They replace what the guides say
about checkpoints for one machine:

1. **Save into a folder named after the step**, such as `step-300`, in `$KRATER_CHECKPOINT_DIR`. No zeros in front:
   `step-300`, not `step-0300`.
2. **Every machine saves, at the same steps.** So save every 100 steps, not every 5 minutes: clocks differ, steps don't.
3. **Only one copy on each machine saves.** The copies on a machine share a folder. If all of them save there, they get in
   each other's way and the job crashes.
4. **Write an empty file `DONE` last.** It tells Krater that the checkpoint is complete.
5. **Keep the newest three, delete older ones.** Checkpoints fill your project's [long-term
   storage](#short-term-and-long-term-storage), and every machine stores its own: 3 steps of 2 GB on 8 machines are 48 GB. But one
   that you delete too early can't help you.
6. **At the start, load `step-$KRATER_RESUME_STEP`** if that is set. Its folder is there on every machine before your command
   starts. Don't look for the newest folder yourself: another machine may not have that one. Count on this step only, so each
   step must hold all that you need to go on.

**What happens, step by step**

1. **Krater notices within about a minute.** Your command on the other machines may crash before that, because the lost one
   doesn't answer. **That doesn't fail the job:** after a crash Krater waits 90 seconds to see if a machine was lost. So your
   program may simply end with an error.
2. **The job is *replacing*.** The machines that are left keep their files and wait. **They still cost money, and the max runtime
   goes on,** unless an admin turned that off. Use `--max-spend` as a limit.
3. **A new machine takes the lost one's number**, with that number's files. Your command starts again on all of them, with
   `KRATER_RESUMED=1`.
4. **If no machine is free for an hour**, the others are given back too. The job goes to the front of the queue, and starts again
   from its checkpoint when there are enough machines.

Five losses within an hour end the job.

**You can't try this out on a job over several machines yet:** *Move to another machine* works only for a job on one. What you can
test is the restart. Let a small job save a step and end. Then start another one that gets this step
[as an input](#several-machines-the-details), and see if it goes on from there.

Don't keep checkpoints only in `$KRATER_SHARED_DIR`: a new machine doesn't have those files.

When the job is cancelled or reaches a limit, each machine's command gets SIGTERM and then **2 minutes** to finish the
step under way and write a last checkpoint, before it is killed. One that needs longer loses the work since its last
saved step. A machine that its partner needs back at short notice gives only 30 seconds, so save often anyway.

#### When something goes wrong

| What you see | What to do |
| --- | --- |
| The job stays queued | It waits until enough machines are free at the same moment. Ask for fewer machines, or wait. A project runs one such job at a time |
| Fewer copies than GPUs | Start your script with `torchrun`, not `python`, and without `--nnodes 1` or `--standalone` |
| `FileExistsError`, or files missing from a checkpoint | More than one copy on a machine is saving. See rule 3 |
| It starts from step 0 after a restart | A checkpoint counts only when every machine has it, with `DONE` in it. See rules 2 and 4 |
| It failed, and the first error makes no sense | When one machine's command fails and no machine was lost, the whole job fails, and the others print errors too. The job's page names the machine: read that one's output, for example `krater logs two-test --machine 2` |
| It's slow | See *Compare the speed* in step 4 |

The job's page has a table of its machines. Choose one to see its output, use and files, or open
the end of each machine's output on one page. The example's result is on machine
1: `krater download two-test results/ --only outputs`. When the whole job has ended, your next job can also use the result
without a download: `--input job:<its id>/outputs/` ([more about this](#files-of-another-job)). **The id that `krater submit` prints
is machine 1's**, so a script can use it. The other machines have ids of their own: see their pages, or `krater --json
show <job>` under `cluster`.

`krater logs`, `krater download` and `krater delete-files` are about machine 1 too, unless you add `--machine 2`.

#### Several machines: the details

You don't need this part for ordinary training.

**When it starts and ends.** It starts on all machines at once. It succeeds when the command ended with code 0 on every
machine. Five minutes after machine 1's did, Krater stops those that still run, and the job has succeeded all the same. So
a server that never ends by itself is fine on any machine but the first.

**The network between the machines.** It's private and encrypted. PyTorch finds it by itself. For other programs:

- **Names:** `machine-1`, `machine-2` and so on work as host names. A program that asks for its **own** address gets it from
  `getent hosts machine-$KRATER_MACHINE`, or by looking up its own host name.
- **The network card** is called `krater1`. `NCCL_SOCKET_IFNAME` and `GLOO_SOCKET_IFNAME` are set to it already.
- **Ports:** all TCP and UDP ports are open between the machines of a job, but for TCP 21100, which Krater uses. Nothing outside the job can
  reach them. `KRATER_MASTER_PORT` is only a suggestion.
- **Speed:** 1 gigabit per second on partner compute, so about 110 MB a second at best: 10 GB takes at least a minute and a half.
  That is far slower than between two GPUs of one machine. If your program sends a lot, measure it in your test on two machines.

**What Krater sets.** Besides what [every job gets](#what-your-command-sees):

| Variable | Meaning |
| --- | --- |
| `KRATER_MACHINE` | This machine's number, from 1. The machines are also called `machine-1`, `machine-2` and so on |
| `KRATER_NODE_COUNT`, `KRATER_NODE_RANK` | How many machines there are, and this one's number from 0 |
| `KRATER_MASTER_ADDR`, `KRATER_MASTER_PORT` | Machine 1's address, and a port to use there. Also as `MASTER_ADDR` and `MASTER_PORT` |
| `KRATER_RESUME_STEP` | The newest step of which every machine has, or can get, its finished checkpoint. Not set when there is none |

For `torchrun` it also sets `PET_NNODES`, `PET_NODE_RANK`, `PET_NPROC_PER_NODE`, `PET_MASTER_ADDR` and `PET_MASTER_PORT`.
`PET_NPROC_PER_NODE` is the word `auto`, not a number. A program that needs the number of GPUs must count them, for example with
`torch.cuda.device_count()`.
An option that you give, or a variable that your job sets, comes first. If each machine should run a `torchrun` of its own
that doesn't know the others, give it `--nnodes 1`.

**Where checkpoints go.** The machines copy finished steps to each other, and upload them to storage every 10 minutes
unless you change that. What all machines store counts towards the project's storage quota. When you delete a step's
folder, Krater deletes its stored copy too, once a later step is stored. A step that you delete before it is copied never
counts as copied.

**When each copy has a different part of the model** (FSDP, for example), every copy has to save its own part. Let one copy
on each machine make the folder and write `DONE`, and let the others wait for it:

```python
folder = f"{CHECKPOINTS}/step-{step}"
if local_rank == 0:
    shutil.rmtree(folder, ignore_errors=True)
    os.makedirs(folder)
dist.barrier()  # wait until every machine has its folder
torch.save(part, f"{folder}/rank-{rank}.pt")
dist.barrier()  # wait until every copy has saved its part
if local_rank == 0:
    open(f"{folder}/DONE", "w").close()
```

**Going on from an earlier job.** `--checkpoints-from` works only from a one-machine job to a one-machine job. With
several machines on either side, name the checkpoint as an input, and load it when `KRATER_RESUME_STEP` isn't set. Each
machine's files are under that machine's own id, which its page shows. In the example every machine saves the same file, so
machine 1's is enough: `--input job:<its id>/checkpoints/step-2000/` puts it in
`$KRATER_INPUT_DIR/jobs/<its id>/checkpoints/step-2000/` on every machine. If each copy saved its own part, name the
checkpoint of every machine.

**Another command on some machines.** For example a server on machine 1 and workers on the others: on the form, open
*Connecting the machines*. In the CLI, add `--command-for 1 "bash server.sh"`; in a job file, add a table:

```toml
machines = 8
command = "bash worker.sh"

[command-for]
1 = "bash server.sh"
```

**Models and large inputs.** Name them with [`--model`](#models) and [`--input`](#inputs), and don't download them in the
command. All jobs share one line to the internet, so Krater downloads each file once and the machines
pass it on to each other. With a model, the command starts when all of them have it. A machine that replaces a lost one
gets its files from the others.

**One model split over the machines.** When each machine runs only some of the model's layers, add `--split-model` (on the
form, the tick box under **Model**). Each machine then downloads only its own layers:

```bash
krater submit vision --name big --definition 2 --gpu "RTX 3090" --machines 4 --max-runtime 2h \
  --model Qwen/Qwen3-32B --split-model --command "python serve.py"
```

| Variable | Meaning |
| --- | --- |
| `KRATER_MODEL_LAYERS` | This machine's first and last layer, from 0, such as `16-31` |
| `KRATER_MODEL_PARTITION` | How many layers each machine has, such as `16,16,16,16` |

How Krater shares out the layers:

- **In order of rank.** Each machine gets one unbroken block of layers. The machine with `KRATER_NODE_RANK=0` has the
  first block, rank 1 the next one, and so on.
- **As evenly as they go.** Of *L* layers over *N* machines, rank *r* gets the layers from ⌊*L*·*r*/*N*⌋ up to just
  before ⌊*L*·(*r*+1)/*N*⌋. So 52 layers over 12 machines give `4,4,5,4,4,5,4,4,5,4,4,5`. You can't choose another
  split: read `KRATER_MODEL_LAYERS` and `KRATER_MODEL_PARTITION` instead of working it out yourself.
- **Which layers.** A layer is a group of tensors whose name has a number, such as `model.layers.12.` or
  `transformer.h.3.`. When a model has two stacks of layers, such as a language model with a vision tower, only the
  larger one is split. The smaller one counts as outside the layers.
- **Everything else.** The first and the last machine also get all that is outside the split layers: the embeddings,
  the output, the last norm, and any smaller stack. All machines get the configuration and the tokenizer. Only
  `.safetensors` weights are split; other files go to every machine.
- **Disk.** Krater makes room for the largest machine's share, usually the first or the last one's, not for the whole model.
  **[Fetch the model](#models) before you queue the job:** until Krater has it, it doesn't know the layers, and asks for more disk to be
  safe. Fewer machines may have that much.
- **After a restart.** A job prefers free machines that had the same model in the last 14 days, and each of them gets
  the layers that it had, so it often still has them.

The weights are ordinary `.safetensors` files, with an index:

```python
import glob, os
from safetensors.torch import load_file

weights = {}
for file in glob.glob(f"{os.environ['KRATER_MODEL_DIR']}/*.safetensors"):
    weights |= load_file(file)  # model.layers.16..., model.layers.17...
```

Leave `--split-model` out when each machine needs the whole model, as in most training. Then every machine gets all files.
When Krater can't split a model by layers, every machine gets all of it too, and the job's log says so.

`KRATER_MODEL_LAYERS` and `KRATER_MODEL_PARTITION` are set only when the model was split.

#### Answers from a model that is too big for one machine

Here the model is trained already, and you want answers from it (**inference**). Each machine holds some of its layers, and every
question passes through all machines.

**Will it fit?** Each machine needs GPU memory for its share of the weights **and** for the conversations that it works on. Take one
machine more than the weights alone need, or the model can answer only a few questions at once.

1. **See if Krater can store the model:** `krater models fetch vision <model>`. It costs nothing, and says at once if the model is too
   large and how large one may be. Do this before you design anything.
2. **Split it with `--split-model`, and tell your program about the split.** Programs have a split of their own, and it's often not
   Krater's. Then a machine looks for layers that it doesn't have, and some programs **don't notice, and answer nonsense.** For vLLM:

   ```bash
   export VLLM_PP_LAYER_PARTITION="$KRATER_MODEL_PARTITION"
   ```

   Ask a question whose answer you know before you start the real work.
3. **Save the answers as you go.** They are on machine 1 only, but a checkpoint counts only when **every** machine has it. So
   the others need a `step-N` with the same number and a `DONE` in it too. The simplest way: machine 1 writes the answers so far
   into `step-500` after 500 answers, and the others copy that folder from it over the network, and write `DONE` last. Then it
   doesn't matter which machine is lost.
4. **At the start, machine 1 reads `step-$KRATER_RESUME_STEP`** and asks only what has no answer yet.
5. **At the end, machine 1 writes all answers to `$KRATER_OUTPUT_DIR`,** and every command ends with code 0.

**Measure before the long run.** Let the real model answer a few hundred questions on the real number of machines. Its speed tells
you how many hours the whole takes, and what it costs. Keep those answers: the long job can go on from them, if it gets that
checkpoint [as an input](#several-machines-the-details).

Can your questions wait, and does the model fit on one machine? Then several separate jobs, each with a part of the questions, are
simpler, and a lost machine stops only one of them.

### Develop in a box, then run as a job

1. Start a box on a cheap GPU, clone your code into `/workspace`, and get it working.
2. Turn what you ran into a Dockerfile and push the image.
3. **End the box** (`krater end <box>`), which saves `/workspace` first, and queue the real run as a job on the GPU it needs.

## Your budget and compute

- **Spend** is what Krater's machines have cost so far. On Vast that is the GPU while it runs, the disk from the moment it's
  rented, the image pull, and data transfer as the machine reports it, estimated live and corrected every hour from
  Vast's own charges. On Lambda and partner compute it is the hours of the machine and nothing else. The project page shows
  spend and what's left.
- **A job needs at least an hour of budget to start**, and then holds the cost of its max runtime (or whatever is
  left) while it runs, so two jobs can't spend the same dollars. A short max runtime holds less.
- **Warnings** go to the project's Slack channel at 80% of the budget and again at 95%: save your work then.
- **The hard stop.** Just before spend would pass the budget, Krater stops and destroys every machine of the project.
  There's no grace period, so checkpoint before you get close.
- **Need more?** Start an **amendment** from the project page and ask for a new total. See
  [Using Krater](using-krater.md#asking-for-more-budget-amendments).

## Troubleshooting

| What you see | Why, and what to do |
| --- | --- |
| No **New job or box** button | You're not on the team, the project isn't approved, it has a funding hold, or compute isn't open yet. The project page says which |
| Queued, "Waiting until every team member is verified in Weave" | A team member isn't verified in Weave yet. The page lists who |
| Queued for a long time | Nothing is free at your price. Check [price history](/pricing/history), accept more GPU models, raise the limit, or choose "accept offers up to my max price" |
| "Partner compute runs only Apptainer images ..." | The job names a Docker image or uses `--code`. Give a [definition file](#definition-files): [how](partner-compute.md#2-get-your-software-approved) |
| Queued, "Waiting for a free machine" | Every machine that fits is busy. Jobs start by the priority that Krater's admins set, then by the longest wait |
| "Too few machines can run it" | The job asks for more machines than there are for it now or later. The text says why: [Can enough machines run it?](#can-enough-machines-run-it) |
| Queued, "... too little free disk" | Those machines would fit otherwise. Ask for less disk if the job can do with less, or wait until other jobs end |
| Queued, "Waiting for budget" | Not enough budget left for an hour at your price, or other running jobs hold it. Lower the max runtime, wait for them, or ask for more |
| Queued, "Waiting: the project is awaiting funding" | A funding hold. An admin clears it |
| Queued, a search quota message | Krater limits how often it searches Vast. It tries again automatically |
| "... can't be pulled" on the form, or failed: "The image ... couldn't be pulled" | The registry refused it. Check the name and tag character by character (a stray full stop counts), and that it's public: `docker logout ghcr.io && docker pull <image>` should work |
| Queued, "Krater fetches the model" | Krater downloads the job's [model](#models) for the first time, and says how far it is. The job starts by itself. If the download stalls, the page says so and Krater tries again; after five failed tries the job fails |
| "Hugging Face has no public model ..." on the form | Check the name: it is `owner/name`, as in the model's web address. A private model has to go in your [inputs](#models) |
| "No such file or directory" for files in `$KRATER_MODEL_DIR` | With `--split-model` a machine has only its own layers. Leave it out if your program needs the whole model |
| Failed in `starting` | On partner compute, **What happened** on the job's page says why each attempt ended. Elsewhere: the image couldn't be pulled (wrong name, private registry), or it has no `sh` and none of curl, wget or Python. Try `docker run --rm <image> sh -c "for t in curl wget python3; do command -v $t; done"`: it prints each one that the image has |
| Failed, exit code 125 | The runner couldn't create its directories. Check that the image's user can write to `/tmp` |
| Failed with your program's exit code | Your command failed. Read **Output**. Run the same command locally in the image |
| Failed, max runtime | It got to the end of **Stop after**. Krater stopped it a little early and saved its outputs and checkpoints ([how](#when-a-job-reaches-a-limit)). Raise the limit, and start the new job from those checkpoints (`--checkpoints-from`) |
| "Files not saved" or "Files may be missing" | The last files didn't reach storage, or nobody knows. See [When files weren't saved](#when-files-werent-saved) |
| Paused for a long time | Outbid. A limit order holds its machine until it wins again or another is free under the limit. Raise the limit or switch to target-and-max to move sooner |
| Paused: "the account ran out of credit" | Patchwork's Vast account needs topping up; the admins are alerted. Nothing is lost: the machine and its disk are kept and start again once there's credit |
| Restarted from the beginning after a move | Your program didn't load its checkpoint. Check `KRATER_RESUMED` and the path you load from |
| Checkpoint missing after a move | It was written after the last upload (every 10 minutes), or under a name ending in `.tmp`. Save more often, then rename |
| Box won't resume | Its old machine's GPU is taken. Use **Start it elsewhere from the saved workspace** |
| `ssh: Permission denied (publickey)` | Your key isn't on the box. Add it under **SSH keys**: a running box picks up key changes within a few minutes. Check you're connecting as `root` with the matching private key |
| A result is gone after the job ended | It was only on the machine's disk. Write it to `$KRATER_OUTPUT_DIR`, or to `$KRATER_CHECKPOINT_DIR` while the job runs: [the two kinds of storage](#short-term-and-long-term-storage) |
| Stopped: "its files take ... GB, and it asked for ... GB of disk" | The machine's disk was too small for what the job wrote. Ask for more with `--disk`, or delete temporary files and old checkpoints as you go |
| Packages gone after a box restart | Only `/workspace` is kept. Install into `/workspace` or into your image |
| A stopped box is still spending | Its disk bills until it's resumed or destroyed. End it to stop that now (its workspace stays), or let Krater destroy it after 24 hours |
| My old box's files are gone | Its workspace keeps them: continue it in a new box (**Workspace** on the form, or `--workspace`), or download it from **Stored files**. A box that ended before 18 November 2026 kept its last save too |
| "Workspace isn't saving" on the job page | Saves are failing; the box keeps running. Usually the storage quota is full: delete old workspaces under **Stored files**, or finished jobs' files on their pages. The box's log says why |
| Can't continue a workspace: "in use by" | Another box uses it. Stop or end that box first (both save), or tick **end that box** if it's stopped |
| A warning about data transfer | Your estimate could cost a big share of your budget. Check the numbers before you confirm |
| All machines stopped at once | The budget ran out. Ask for more with an amendment |

If you're stuck, ask in your project's Slack channel: reviewers and admins are in it.

## Limits and defaults

Admins can change the defaults per project.

| What | Limit or default |
| --- | --- |
| GPUs per machine | 1 to 8 |
| Machines per job | 1. On partner compute, as many as an admin allows ([several machines](#several-machines)) |
| Disk of a machine ([short-term](#short-term-and-long-term-storage)) | 8 to 2,000 GB; 32 by default |
| GPU memory filter | 1 to 256 GB |
| Command | Up to 2,000 characters |
| Wait for a price | Up to 7 days; 12 hours by default |
| Max runtime | Up to 30 days on partner compute, 7 days elsewhere; 8 hours by default |
| Hourly cap per machine | $5 by default |
| Data transfer price cap, where data is billed | $20 per TB each way by default |
| Data transfer warning | 10% of the budget by default |
| Outbid: raise the bid after | 5 minutes by default |
| Outbid: move after (target and max) | 30 minutes by default |
| Box idle stop | 30 minutes by default |
| Stopped box destroyed after | 24 hours by default |
| Machine never starts | Failed after 30 minutes, or 3 bad hosts. On partner compute: 3 hours for the download, then one more try, or 4 attempts in a row |
| Runner silent | Failed after 30 minutes by default. A partner machine that is silent for 5 minutes is lost, and the job moves |
| Machine stops itself without Krater | After 3 hours by default. Only on Vast |
| Project storage ([long-term](#short-term-and-long-term-storage)) | 50 GB per project by default, for inputs, checkpoints, outputs, logs and workspaces |
| Log kept per attempt | 16 MB |
| Checkpoint upload | Every 10 minutes and at exit |
| Download links | 15 minutes |
| Secrets | 20 per project, 8 KB each |
