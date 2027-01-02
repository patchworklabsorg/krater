# Models and large inputs on the machines

A job can name a model (`--model Qwen/Qwen3-8B`). Its files are then on the machine, in `$KRATER_MODEL_DIR`, before the
command starts. For members: [Models](../guides/compute-jobs.md#models). This page says how it works.

Two things make this worth it. A machine's way to the internet is slow compared to a model, and all jobs of a partner's
site share it. And many jobs in a row use the same model.

## The path of a model

1. **Someone queues a job.** `krater/services/job_models.py` asks Hugging Face what the model has, and refuses a wrong name,
   a model behind a licence, or one that is too large, at once. The `stored_models` row is for that commit, so all jobs
   with the same version share it. With files named (`owner/name:a.gguf,b.gguf`) it is for those files, in any order.
2. **The worker fetches it** (`krater/compute/model_fetch.py`, the task `model_fetch` on the `images` queue; any worker
   may run it, because nothing of a model is run). Files go straight into the storage, the small ones first, under
   `models/<id>/files/`, and the large ones in parts (below). Each is checked against the SHA-256 that Hugging Face publishes. A download that breaks off goes on where it was. One
   that brings less than 16 MB in 5 minutes has failed: the job's page says so, and Krater tries again after 1, 5, 20
   and 60 minutes, after the last part that is stored. The page shows that error until the next try begins. It ends when no job
   waits for the model any more; whole files stay. One model comes at a time, and other work on the queue gets its turn
   between two files after 8 minutes, unless machines wait for the rest. A worker that serves the queue does one job more at a time than `--concurrency`
   says, so a model never holds up the scheduler.
3. **The job waits** as `queued`, with a reason that says how far it is. Its max wait begins once the model is there.
   Its machines start a little before that (below).
4. **The machine gets it** (`runner/weights.go`). The runner asks `POST /runner/v1/model` for the manifest and for
   addresses that last an hour, and checks every file's sum.

**Before any job.** A team can ask for a model ahead of time, on its Compute page or with `krater models fetch`
(`krater/services/model_requests.py`, `model_requests`). The worker then fetches it as if a job waited for it, but after
those that jobs do wait for, and one that has begun isn't interrupted. A wish counts for 3 days, and a project can have 3
on their way. It keeps no model in the storage: that goes by the last use, and asking counts as one.

A folder of the project's inputs is a model too. Its files stay where they are. Krater doesn't know their sums, so the
first machine that gets one notes the sum, and later uses are checked against that.

No account and no token of Patchwork is used, and Krater never loads a model: it reads only the headers of `.safetensors`
files, which are JSON.

### In parts

A file of 8 MB and more is stored in parts of 32 MB (`krater/compute/model_parts.py`), each an object of its own under
`models/<id>/parts/<file id>/`. The manifest gives such a file `part_bytes`, and `stored_model_parts` has a row for each
part that is stored, with the SHA-256 of its 8 MB blocks. A machine asks `POST /runner/v1/model/parts` for the parts from a
number on (`/partner/v1/parts` for a download in advance). The answer has up to 32 of them, and says if more are coming.
Then the machine waits for the next one, up to an hour (`runner/parts.go`). It checks the sum of the whole file before the
command starts, as always.

So a fetch that ends, because Hugging Face breaks off or the worker restarts, loses at most the part that was on its way.
A sum of the whole file can't go on in another run. Such a file is read once more from the storage when all of it is there,
to check it and to make the sums of its pieces. A file that turns out wrong is deleted, and comes again.

The parts are never put together, which would write the whole model a second time. Files that an older Krater stored whole
stay as they are.

### Machines start before all of it came

A job's machines start when the rest of its model should take at most 15 minutes (`model_fetch.START_AHEAD`). They begin
with the parts that are stored, share them as always, and wait for the others. **They cost budget meanwhile.** Krater
measures the speed over the last 5 minutes (`stored_models.expected_at`) and says nothing in the first minute. No machine
starts for a download that has an error or hasn't moved for 2 minutes. A job that splits its model by layers waits for all
of it, since only the last header tells which layers there are.

A machine that hasn't got all of the model 30 minutes after its runner started, because the rest still isn't stored, is
given back (`Scheduler._model_never_came`), and a cluster gives back all of its machines. That counts as no failed try. The
job keeps its place in line, and starts again only once the whole model is stored. If Krater gives up on the model, the job
fails and its machines stop.

**Going back to a Krater from before this:** it takes such a model for whole files, and its jobs' machines find nothing.
Run this first, and the models are fetched again when a job names them:

```sql
UPDATE stored_models SET state = 'removed', done = '{}', fetched_bytes = 0, finished_at = NULL
WHERE jsonb_path_exists(files, '$[*].part_bytes');
```

Downloading such a model in advance needs an agent from 1.6.0. Older ones are told of other models only.

## What a machine keeps

Files of a **public** model go into the machine's own store ("Stored once" below). For a project's own models and its
inputs: where the job has its project's shared folder ([partner.md](partner.md#shared-files)), files of 8 MB and more are kept in
`.krater/files/<id>` there (`runner/keep_linux.go`), and inputs from 64 MB on. The model's folder has links to them; inputs
are copied, because jobs may change their inputs.

- The id is made of the content's sum, so the same file is kept once, whatever model it is of.
- Jobs of the same project can write there, so **a kept file is read and its sum checked on each use**. A damaged one is
  removed and comes again.
- **Projects can't see each other's files**, because only the project's own folder is in its sandbox.
- Two jobs that start at once wait for one download. When it gets no further for a minute, the other gets its own.
- With no room, the file goes to the job's own folder.

A job starts on a free machine that had the same model or the same large inputs for its project in the last 14 days, if
there is one (`job_models.machines_that_kept`). A split model's machines get the numbers that they had. Nobody waits for
such a machine.

### Stored once

With agents from 1.5.0 a public model is stored once on a machine, and once at a site while no job uses it.

- **On a machine** the store is `/var/lib/krater-agent/models` (`runner/modelstore.go`), for all projects. It is in no
  sandbox. The runner gives its job a folder with hard links to the files that the job uses, at `/.krater/models`,
  mounted read-only. So a job sees no other model, and can't change one that another project's job reads. The files take
  nothing from the project's shared folder, but count as part of the disk that the job asked for, as on a rented machine.
  All together may take 4 times `shared_gb`.
- **At a site**, while machines pass models on ("Between the machines of a site"), each agent says in its polls which files
  no job uses. Krater answers with those that enough other machines have (`forget_files`,
  `krater/partner/model_sharing.py`), and the agent deletes them. "Copies of an unused model per site" on
  `/admin/compute` says how many stay; blank is one. Only copies on machines that can pass them on now count.
- **While jobs run**, each of their machines has a copy: a job reads its model from its own disk. A model also stays on
  its machines while a job that needs it waits, and for 10 minutes after one ended.
- The last copy goes when a job that doesn't use it needs the room, or after `shared_keep_days` without a job. Then, or when its machine is
  away, the next job gets the model from Krater's storage again.
- A job prefers a machine that says it has the model, whatever project brought it there.
- Pieces of a split model are kept in the store too. Other machines have other pieces, so those mostly stay until they are old.
- Copies that older agents kept in projects' folders go as before, after `shared_keep_days`.

### While a job waits

While a job waits for a partner machine, one machine downloads its model in advance (`krater/partner/models_ahead.py`,
`runner/ahead.go`, agents from 1.3.0): the one that has enough free GPUs first, if its jobs run as long as they may, or
the one that gets the job's image ([clusters.md](clusters.md#the-image-in-advance), `krater/partner/ahead.py`). The
scheduler prefers that machine, but the job takes another one that is free earlier. Nothing is downloaded when a machine
that could run the job probably has the model, nor for a split model, since a machine's layers aren't known before the
cluster has its machines. The agent leaves the disk that running jobs may still need, and stops while a job gets ready.

On rented machines nothing outlives the job. A job that goes on after a pause finds its files, and they are checked again.

## Between the machines of a site

The machines of a partner's site pass public models on to each other, whatever job or project they are for, and also
machines without a job. So a model leaves Krater's storage about once for each site. It is off until an admin sets a port
at the provider on `/admin/compute`, and it needs agents from 1.5.0 and a network that allows this TCP port between the
machines.

- **Who gets it where.** An agent's poll says which files its machine has and how to reach it. A machine that needs a file
  asks Krater (`POST /runner/v1/model/source`, or `/partner/v1/source` for a download in advance), and
  `krater/partner/model_sharing.py` names a machine that has it, or else one that began earlier and is still getting it.
  The machines so form a line, and each passes on what it has so far: the last one is done soon after the first. Only the
  first asks storage.
- **When a machine goes away** or takes too long, the next in line asks Krater again and goes on from the byte where it was,
  in the end from storage. After two machines without a connection a job stops asking: a cluster then uses its own links
  (below), another job storage.
- **Nothing unchecked is used.** When Krater fetches a model it notes the SHA-256 of each 8 MB of a file, and tells the
  machines. A machine writes a block only after its sum is right, and checks the whole file at the end as always. So
  a file that a job changed on one machine never gets to another one.
- **Projects still can't see each other's files.** The agents and runners do this, outside the jobs' sandbox, and each
  project keeps a copy of its own. A project's own inputs and models are never offered.
- **Who may ask.** The agent (`runner/share.go`) listens on private addresses only, over TLS with a certificate whose sum
  Krater tells the asker. Each file needs a ticket that Krater makes with a key that the agent changes every 30 minutes. It
  gives nothing while the partner uses the machine or outside the site's hours.

### Images

With agents from 1.9.0 job images go the same way (`runner/imageshare.go`), over the same port, with the same
certificates and kind of ticket. So machines that start with one image at once, such as a cluster's, bring it from
Krater's storage about once. Machines without shared folders pass images on too.

- **Only a machine that may have the image gets a ticket.** An image can be private to a project. Krater makes a ticket
  for exactly those machines that it would send the same image from storage now (`_may_have` in
  `krater/partner/agent.py`): one with a live job that still needs it, or one that gets it in advance
  ([clusters.md](clusters.md#the-image-in-advance)). It names the machine that has the image or began earlier, else
  storage. A ticket is for one image and is none for a model's file.
- **On both sides only the agent has it.** It serves its own image cache, whole images and what has come so far. The
  files stay readable for its account only, and are in no sandbox.
- **Checked as a whole.** The receiver reads all of the file and compares its sha256 with Krater's before any use, as
  always, so stored images need no sums of blocks. A copy with a wrong sum is deleted and comes again, not from a machine
  that gave a part of it.
- **When a machine goes away,** the next one that Krater names goes on from the byte where it was, in the end storage. An
  agent that stops its own download ends what it passes on at once, so nobody waits for it.
- Older agents get their images from storage and pass none on, and so do all without a port.

A model from before this gets its sums when a job uses it (`model_fetch.add_sums`): the worker reads it once from storage,
one file at a time, no faster than `KRATER_COMPUTE_MODEL_FETCH_MBYTES_PER_SECOND`, and only while sharing is on. A split
model's pieces still go the way below. A machine that keeps no files (no shared folders) can get them, but passes none on.

## The machines of one job

They get their files after their links are up (`clusterTeam.meet`). Every file has one machine whose turn it is to get it
from storage. The others see that it's coming (`GET /kept` on the runners' port) and get it from there. When nobody brings
a file for 30 seconds, a machine that needs it gets it from storage itself. With a model, all commands start when all
machines have their files.

### Split by layers

`--split-model` gives each machine only the layers that it runs. A `.safetensors` file is a header and then the tensors, so
a stretch of it with a header of its own is a `.safetensors` file again. When Krater fetches a model it plans these
pieces, one for each stretch of a layer (`krater/compute/model_layout.py`), and computes their sums. Stored files
aren't cut by layers: a machine asks for the parts it needs, or for a range of a file that an older Krater stored whole.

Machine *i* of *N* gets the layers *L(i-1)/N* to *Li/N*, rounded down. Tensors outside the main stack of layers go to the
first and the last machine, and small files to all. A model isn't split when its layers aren't numbered from 0 without a
gap, or when it has fewer than the job has machines. Then all machines get all of it, and the job's log says so.

## Settings

| Setting | Default | What it does |
| --- | --- | --- |
| `KRATER_COMPUTE_MODEL_STORE_PERCENT` | 40 | how much of the compute store's size (`KRATER_COMPUTE_S3_CAPACITY_GB`, or `KRATER_COMPUTE_STORE_CAPACITY_GB` on the main storage) fetched models may take. 0: Krater fetches none. A single model can't be larger |
| `KRATER_COMPUTE_MODEL_FETCH_MBYTES_PER_SECOND` | 40 | how fast one comes at most |

Whether a model fits is decided by the hourly count of the storage and the models that came since. Only when that count is
older than 3 hours, or says no, does the worker list the whole storage, which takes minutes on a slow disk.

When there is no room, the models that no job used for longest are deleted, but never one that a waiting or running job
names.
