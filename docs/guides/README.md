# Krater guides

These guides are also Krater's **Help** pages: open **Help** in Krater's top bar, or go to `/help`. Krater renders
these same files, so edit them here.

For members:

- [Using Krater](using-krater.md): applying, your team, review, budgets, progress updates and top-ups, amendments,
  the final write-up and the gallery.
- [Your first job](first-job.md): start here for compute. Get the [starter](../../examples/starter/) with
  `krater init`, try it free, run it on a GPU for a few cents, get the results.
- [Running jobs and boxes](compute-jobs.md): preparing an image, submitting a job, choosing a price, results, boxes,
  secrets and the `krater` command.
- [Running on partner compute](partner-compute.md): a partner's idle machines, step by step: access, your software, a first
  test, models and data, long runs, several machines.
- [Run only when compute is cheap](run-when-cheap.md): make a job wait for a GPU price you choose.

For reviewers and admins (Krater lists and shows these only to them, and the two about OSPool only to admins):

- [Reviewing and running Krater](reviewing-and-admin.md): reviewing proposals and top-ups, granting less or more, funding holds, overrides,
  compute settings and alerts.
- [Record and report an OSPool grant](ospool-grants.md)
- [Share proposals with OSPool](share-with-ospool.md)
- [Compute runbook](compute-runbook.md): the stop switch, and what to do about each compute alert.

To add a guide to Help, list it in `GUIDES` in `krater/web/help_docs.py`. Link between guides by file name
(`compute-jobs.md#secrets`); Krater turns those into Help links, and links to other docs here into GitHub links.
`tests/web/test_help.py` checks every link and heading anchor.
