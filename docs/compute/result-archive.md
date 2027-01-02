# Result archive

Krater deletes a finished project's compute files on a set date. The result archive keeps the results of a **completed**
project after that date, for Krater's admins only (patchworklabsorg/krater#152). Code: `krater.services.result_archive`,
pages: `/admin/archives`.

```mermaid
flowchart TD
  C[Completion approved] --> R[result_archives row: pending]
  R --> D{Deletion date}
  D --> Q{Over the size cap?}
  Q -->|yes| W[needs_decision: nothing moves, nothing is deleted]
  W -->|admin decides| M
  Q -->|no| M[Move each file: copy, check, commit its row, delete the original]
  M --> A[Write manifest.json, archived]
  A --> X[compute_storage_cleanup deletes the rest]
```

## What is kept

- Outputs, checkpoints and logs of every batch job that is not a smoke test, however it ended. A job that the budget
  stopped may hold the only model.
- The checkpoints of the jobs that those started from (`checkpoint_sources` in the manifest), also of a smoke test or a
  run that isn't marked: a job stores only the checkpoint files that it wrote itself.
- The `code/<hash>/` inputs those jobs ran. While the archive is on, the cleanup of old code folders leaves these alone. They
  count against the project's quota.
- `manifest.json`: each job's command, image, digest, GPU, cost and final-run mark, the SHA-256 of the SIF it ran (if
  it ran one), and each file's size and SHA-256.

Not kept: box workspaces, other inputs, secret values, and anything of a withdrawn project. A job's own files can still
hold a secret that the job printed or wrote.

Marking a final run is a label. It decides what is kept only when an admin chooses "only the runs marked final" for a
project over the cap. The marks can't change after that choice, or after the results have moved.

## Where it is

In the compute bucket, under `archive/<project id>/`. Members and rented machines get URLs only under `projects/`.

The files are moved on the deletion date, not copied at completion, so at most one file is stored twice. On the
main storage (SeaweedFS), a deleted file's space is free only once a volume is compacted, so disk use can still rise by the project's size for a
while. Each copy is read back and compared by SHA-256 before the original is deleted. The archive
is in the **same store** as the originals, with no backup: it protects against deletion, not against losing the store. It
only grows, so set `KRATER_COMPUTE_S3_CAPACITY_GB` (or `KRATER_COMPUTE_STORE_CAPACITY_GB`, on the main storage) for the "storage nearly full" alert.

## Who can open it

Admins (`ganymede:admin`), checked in Weave on each request. Not reviewers and not the team. Each download, decision and
removal writes an `AuditEvent`. The team is told that the archive exists, in the finish message, on the Stored files
page and in the member guide. Keep it that way: members are otherwise told that their files are deleted.

## The record in Stash

Staff look for a project in Stash (docs/stash-integration.md), so Stash holds a record of each archive: the project and
its team, the file list with sizes and SHA-256, and the link to `/admin/archives/<id>`. Only Stash's admins see it. The
files stay here, the link opens only for a Krater admin, and Stash never gets a presigned URL.

The `stash_archive` task sends it (`krater.stash.results`), never the task that archives. It compares the archive's state
with `result_archives.stash_record`, so an archive made before this gets its record on the next run, and a removed one
loses it. While Stash is down the record waits, and the archive is made and removed all the same. Stash takes at most
20,000 files in one record and refuses a longer list for good: `stash_record` is then `refused`, the reason is in
`stash_last_error`, admins get one alert, and the archive itself is not affected. To send it again, set `stash_record` to
null in the database.

## Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `KRATER_RESULT_ARCHIVE_ENABLED` | `false` | Archive projects completed from now on. Turning it off later does not cancel archives already promised |
| `KRATER_RESULT_ARCHIVE_MAX_GB` | `20` | A project with more results waits for an admin |

A project completed while `finished_files_days` is 0 has no deletion date. Its files stay where they are, and it gets no
archive.

## Reminders

With the archive on, a team that submits its completion with no final run marked gets a reminder in its channel, and
another in the finish message. `/admin/archives` lists the projects to remind.

## When it fails

The worker task `result_archive` runs three times an hour and starts no new file after 10 minutes. A storage error keeps
the project's files, shows on the archive's page, and is tried again. Repeated failures open the `result_archive` alert.
A project over the cap opens `result_archive_waiting`. The same task deletes the files of an archive that an admin removed.
