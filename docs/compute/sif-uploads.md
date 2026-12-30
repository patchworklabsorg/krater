# Uploaded SIFs

A team can upload an Apptainer SIF that it built itself, and run it in place of a Docker image (issue #147). It is for
providers that run only SIF files (`ProviderInfo.runs_sif`). Nobody at Patchwork reviews the file, so Krater checks it,
scans it unless this Krater [takes uploads without scans](#without-scans), and runs it in the same sandbox as every
other job.

A job names exactly one of: an image, a [definition file](definition-files.md), an uploaded SIF.

## What must be on

- `KRATER_COMPUTE_IMAGE_SCANS=true` (and imports, which it needs), or `KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=true`
  ([Without scans](#without-scans)). With both off, nobody can upload a SIF, and queued jobs on one fail.
- An admin's yes, for each project, with a reason. It is off by default. An admin on the project's team can only stop
  it. Each change is an `AuditEvent` (`sif_uploads_allowed`, `sif_uploads_stopped`).

Keep uploads off for every project until the proxy in front of the store for job images is set up for them
([storage.md](../dev/storage.md#the-store-for-job-images)).

When uploads are stopped, queued jobs on an uploaded SIF fail on the next pass, and the team sees why. A job that waits
for a funding hold, or for its team's verification, fails only when that wait is over. A job that has a machine goes on,
but doesn't move to another. The files stay, count in the quota, and can still be deleted.

### Without scans

`KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED=true` (off by default, the same for the portal and the workers) lets the projects
that an admin allows it run uploads while image scans are off. It needs no image imports and no import worker: the main
worker checks the files, and jobs on other providers keep pulling their images as before. With scans on it changes
nothing, and every upload is scanned.

What stays: the admin's yes for each project, the check in step 3 below, the sha256 that the machine compares, and the
sandbox. What is missing:

- Nobody hears of a private key, a token or a known vulnerability in the file. Whoever runs the machine can read a key.
- The check reads the file's header, descriptors and text, and not its file system. So a damaged or hostile file system
  is first opened by Apptainer on the machine that runs the job, and not by the scan.
- As for every image, Krater looks at no earlier scan result while scans are off. So a file that a scan blocked runs.

The project's page marks such a file "Not scanned", and the submit and the job's page say so too. When scans go on
later, a job on such a file waits for its first scan.

## The flow

1. A team member starts an upload with a name and a size. Krater checks the project (approved, not on hold), the
   limit, the quota and the room, and makes a `SifUpload` row. The answer has one presigned address for each part of
   64 MB. They work for 6 hours.
2. The client sends the parts straight to the store for job images, and then their ETags to Krater. It can send the
   file's sha256 too.
3. The worker for the `images` queue looks every minute. It reads the whole stored file and computes its sha256 and size. It fails the
   upload if the file isn't a SIF, isn't for amd64, holds anything but one squashfs partition, has more than 8 MB of
   text beside it, or doesn't have the sha256 that the client sent. The reason is on the project's page.
4. A job of the same project names the upload, by its id, or by its name if only one ready upload has it.
5. With scans on, the job waits for the first scan ([images.md](images.md#scanning)), and fails if the scan blocks the
   file. With signing on, Krater signs the file after that scan and stores the signed one in its place, which has another
   sha256 ([images.md](images.md#signing)). Then an upload with a part that belongs to no group fails, since no signature
   would cover it. The runner gets the file by the same route as every other SIF, with its sha256.

| Limit | Value |
| --- | --- |
| Size of one file (`sif.MAX_BYTES`) | 20 GB, the same as for a SIF from a definition file |
| Uploads of a project that aren't checked yet | 3 |
| Time for one upload | 6 hours |

## Sending a file

The browser does it on the project's page for uploaded SIFs and on the job form, and the command line with
`krater sifs upload` ([cli.md](cli.md#uploaded-sifs)). Only the command line sends the file's sha256: a browser would have
to read the whole file into memory. Over the API, with the project's id in `/api/v1/projects/{id}/sifs`:

| Request | What it does |
| --- | --- |
| `GET …/sifs` | `sifs`: the uploads that aren't deleted, newest first. `off`: why the project can't use any now, or null |
| `POST …/sifs` with `{"name", "size"}` | Starts one. The answer (201) has its `id`, `part_bytes` and `parts`, one address for each part |
| `POST …/sifs/{sif}/complete` with `{"etags", "sha256"}` | Every part is sent. `etags` are in the order of the parts, `sha256` is optional. Sent again after a lost answer, it changes nothing |
| `GET …/sifs/{sif}` | Its `state` (`uploading`, `uploaded`, `ready`, `failed` or `deleted`), `error`, `sha256` and `size_bytes` |
| `DELETE …/sifs/{sif}` | Deletes it. Refused while an unfinished job uses it |
| `DELETE …/sifs/{sif}?unfinished=true` | Deletes it only while its state is `uploading`. The answer is the upload as it is now |

`uploaded` means that Krater has the whole file and hasn't checked it yet. A refused request has an `error`, and for a
wrong field (422) also `fields`. A submit and an estimate take `"sif"`, an id or a name, and then no `image` and no
`definition`.

**A client that gives up uses `unfinished=true`.** It can't know whether its last `complete` still runs in Krater. Krater
looks under the project's lock, so it never deletes a file that it has whole. The client then goes on if the state is
`uploaded` or `ready`, and shows the `error` if it is `failed`. The browser and the
`krater` command do this. If Krater can't be asked, they keep the upload and name its id.

On the job form, a file is chosen from the moment the member picks it, and stays chosen when it is refused. So Krater
refuses the job, and never runs it in the default image instead.

## Rules

- **The client is not trusted.** Its sha256 can only make Krater refuse the file. What a job runs is the size and the
  sha256 that the worker computed.
- **The checked bytes are the bytes that run.** An upload is always in parts, and the address of a part stops working
  when the upload is completed, before the worker reads the file. A row has one upload, one key and no second one.
  The scan computes the sha256 again, and refuses a file that isn't the checked one. The runner compares it before it
  starts the job.
- **The file is hostile.** The check reads its header, its descriptors and what is beside the file system, such as the
  definition text and the labels, with bounds, and unpacks nothing. The scan does unpack the file system: `sqfs2tar`
  turns it into a tar for Trivy, with the limits of every scan ([images.md](images.md#scanning)). Both refuse a file
  with more than 8 MB beside its file system. The file's name keeps only letters, digits and `. _ + -`.
- **One project.** The key is `images/<hash of the project id>/uploads/<id>/image.sif`. Another project's upload gets
  the same answer as an unknown one.
- **The checks that read a registry are skipped** (`krater.services.image_checks`): the CUDA version, missing tools and
  the image's user. Krater says so when the job is submitted, and on its page.
- **A provider that runs Docker images** can't run a SIF, so such a job is refused at submit.

## Quota and room

An upload counts against the project's storage quota from its start, with its whole size, and so does a SIF from a
definition file. It asks for room in the image store as an import does ([images.md](images.md#room-for-images)). A
store with no known size takes none.

## Deletion

The rules are those of [images.md](images.md#deleting-images): the database first, then the file.

- A member of the team can delete an upload that no unfinished job uses. Its quota is free when the worker has deleted
  the file, within a minute or so.
- An upload that nobody finished within 6 hours fails, and its parts go.
- An upload that failed its checks loses its file. The row stays with the reason, until the team deletes it.
- A finished project's uploads go with its other files, but one that an unfinished job uses stays until that job ends.
- Before it rents a machine, Krater checks that the file is still there. If it isn't, the job fails and says to upload
  the SIF again.

The alert "Checking the SIFs that teams upload keeps failing" opens when the worker's task fails five times in half an
hour. A bad file opens no alert: its team sees the reason.

## Turning it off

Stop it for one project on its admin page. For all of Krater, turn image scans off, and
`KRATER_COMPUTE_SIF_UPLOADS_UNSCANNED` too.

Before a rollback to a release without uploads, follow
[production.md](../dev/production.md#turning-image-imports-off-or-rolling-back). Cancel the queued jobs on an uploaded
SIF that wait for a funding hold or for their team's verification: the scheduler's pass doesn't fail those, and the
older release would read the SIF's label as an image name.
