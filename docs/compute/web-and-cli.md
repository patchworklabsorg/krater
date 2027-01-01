# The website and the `krater` command

A project member can do everything on the website that they can do with the [`krater` command](cli.md). The few things
that stay in the terminal have a reason below.

`tests/web/test_web_and_cli.py` reads this table. It fails when the command gets a subcommand or an option that has no row
here, when a row names one that is gone, and when a page or a form field that a row names doesn't exist. So a change to
the command comes with its place on the website, or with the reason why it has none.

- **Command** has the subcommand and its options. `krater` stands for the options that every command takes. What is typed
  without `--` (a project, a job, a file) is what the page is about, or its file field.
- **On the website** names the page as `GET /path` or the button's address as `POST /path`, and the fields of the job form
  (`GET /projects/{project_id}/compute/new`) as `field=name`. Or it starts with **Terminal only**.

The rules are the same in both places, since the pages and the API call the same services. Three things exist twice,
because `krater run` and released versions of the command need them without a server: the sweeps
(`krater.services.sweeps`), the folder of code (`krater.services.code_folders`, `static/js/code-folder.js`) and the job
file (`krater.services.job_files`). Their tests run the command's own code on the same input and compare.

| Command | On the website |
| --- | --- |
| `krater --version` | Terminal only: the website has no version to install |
| `krater --json` | Terminal only: it is for scripts, which use the API |
| `login`, `login --url`, `login --no-browser` | `GET /login` |
| `logout` | `POST /logout` |
| `whoami` | The name in the header of every page, and the reviewers' and admins' pages in the menu beside it: `GET /` |
| `init`, `init --project` | **Try the starter job** fills in the form, or **Download the starter job** for the folder: `GET /projects/{project_id}/compute/starter.zip` |
| `init --force` | Terminal only: it overwrites files on the computer, and a ZIP file is a new one each time |
| `projects`, `projects --all` | `GET /` |
| `jobs`, `jobs --active` | `GET /projects/{project_id}/compute`, with **Only active** |
| `jobs --limit` | Terminal only: it shortens the text on the screen. The page lists them newest first |
| `submit` | `POST /projects/{project_id}/compute` |
| `submit --file` | **Start from a job file**: `POST /projects/{project_id}/compute/new`. **Save as a job file** on a job's page does the reverse: `GET /projects/{project_id}/compute/{job_id}/job.toml` |
| `submit --name`, `submit --command`, `submit --disk`, `submit --gpus` | `field=name`, `field=command`, `field=disk_gb`, `field=num_gpus` |
| `submit --image`, `submit --definition`, `submit --sif` | `field=image`, `field=definition`, `field=sif` |
| `submit --code` | **A folder of code to run it in**: `field=code` |
| `submit --allow-private-keys` | The tick box beside the folder, once a private key was found: `POST /projects/{project_id}/inputs/begin` |
| `submit --machines`, `submit --command-for` | `field=machines`, `field=command_machine`, `field=machine_command` |
| `submit --box` | `field=kind` |
| `submit --gpu`, `submit --min-vram` | `field=gpu`, `field=gpu_other`, `field=min_vram` |
| `submit --cpu-only`, `submit --cores`, `submit --memory` | `field=machine`, `field=cpu_cores`, `field=memory_gb` |
| `submit --limit`, `submit --target`, `submit --max`, `submit --on-demand` | `field=order`, `field=limit`, `field=target`, `field=max`, `field=interruptible` |
| `submit --expires`, `submit --max-wait`, `submit --on-max-wait` | `field=max_wait_minutes`, `field=on_max_wait` |
| `submit --on-outbid`, `submit --provider` | `field=on_outbid`, `field=provider` |
| `submit --max-runtime`, `submit --max-spend` | `field=max_runtime_minutes`, `field=max_spend` |
| `submit --data-in`, `submit --data-out`, `submit --confirm-transfer-cost` | `field=data_in_gb`, `field=data_out_gb`, `field=confirm_transfer_cost` |
| `submit --checkpoint-upload`, `submit --checkpoints-from` | `field=checkpoint_upload_minutes`, `field=checkpoints_from` |
| `submit --input`, `submit --model`, `submit --split-model` | `field=inputs`, `field=model`, `field=split_model` |
| `submit --count`, `submit --sweep` | `field=copies`, `field=sweep` |
| `submit --estimate` | **Estimate the cost**: `field=action` |
| `submit --smoke`, `submit --smoke-minutes` | `field=smoke`, `field=smoke_minutes` |
| `submit --workspace`, `submit --new-workspace`, `submit --end-holder` | `field=workspace`, `field=workspace_name`, `field=end_holder` |
| `submit --follow` | The job's page opens next, and shows new output by itself: `GET /projects/{project_id}/compute/{job_id}` |
| `run` | Terminal only: it runs the job in Docker on the member's computer, which a website can't reach. **Smoke test first** is the nearest thing on the form. This goes for all options of `run` |
| `rerun`, `rerun --name`, `rerun --confirm-transfer-cost`, `rerun --estimate`, `rerun --smoke`, `rerun --no-smoke` | **Run again** on a job's page fills in the form: `GET /projects/{project_id}/compute/new` |
| `show` | `GET /projects/{project_id}/compute/{job_id}` |
| `logs`, `logs --attempt`, `logs --bytes`, `logs --follow` | The job's page has the end of the output and a link to all of it, a link for each attempt, and shows new output by itself: `GET /projects/{project_id}/compute/{job_id}` |
| `logs --machine` | A machine's own page, or all on one: `GET /projects/{project_id}/compute/{job_id}/logs` |
| `logs --raw`, `logs --interval` | Terminal only: they are about how a terminal shows text |
| `wait`, `wait --timeout`, `wait --interval` | Terminal only: it makes a script wait. The job's page updates by itself, and Slack says when a job ends |
| `compare`, `compare --sweep`, `compare --project` | `GET /projects/{project_id}/compute/compare` |
| `limits`, `limits --max-runtime`, `limits --max-spend`, `limits --reason` | `POST /projects/{project_id}/compute/{job_id}/limits` |
| `copy`, `copy --reason`, `copy --machines`, `copy --disk`, `copy --max-runtime`, `copy --command`, `copy --command-for`, `copy --from-checkpoints`, `copy --yes` | For admins, **Start a changed copy** on a job's page: `GET /projects/{project_id}/compute/{job_id}/copy` |
| `download`, `download --only`, `download --machine` | **Download as a ZIP file** on the job's page, or on the machine's own: `GET /projects/{project_id}/compute/{job_id}/downloads` |
| `download --skip-existing` | Terminal only: a page can't look into the folder. Single files can be downloaded one by one |
| `delete-files`, `delete-files --only`, `delete-files --machine`, `delete-files --reason` | **Delete files** on the job's page, or on the machine's own: `POST /projects/{project_id}/compute/{job_id}/files/delete`. Some files or folders (`delete-files <job> PATH ...`): tick them on the job's files page (`GET /projects/{project_id}/compute/{job_id}/files`), then **Delete selected**. A pattern such as `'checkpoints/step-1*/'` is terminal only: the page ticks a whole folder, or every box between two with shift-click. An admin's `--reason` is the **Reason** field both pages show admins |
| `delete-files --yes` | Terminal only: it answers a question ahead for a script. The page has a tick box |
| `cancel`, `end`, `stop`, `resume`, `move`, `cancel --reason`, `end --reason`, `stop --reason`, `resume --reason`, `move --reason` | `POST /projects/{project_id}/compute/{job_id}/{action}` |
| `move --wait`, `move --machine`, `move --yes`, `move --stop` | **Move to another machine** and **Stop the move** on a running job's page: `POST /projects/{project_id}/compute/{job_id}/{action}` |
| `ssh` | Terminal only: a box, or a running job that can have a shell, is a place to log in to with the member's own SSH key. The page of a box shows the command to copy, which needs no `krater`. The page of a job says whether one can open, and who has one open, and can end it |
| `open` | Terminal only: it opens the website, where the member already is |
| `secrets list` | `GET /projects/{project_id}/compute` |
| `secrets set` | Several lines or a file too: `POST /projects/{project_id}/compute/secrets` |
| `secrets rm` | `POST /projects/{project_id}/compute/secrets/{name}/delete` |
| `models list` | `GET /projects/{project_id}/compute` |
| `models fetch` | `POST /projects/{project_id}/compute/models` |
| `models cancel` | `POST /projects/{project_id}/compute/models/{request_id}/cancel` |
| `definitions list` | `GET /projects/{project_id}/definitions` |
| `definitions submit`, `definitions submit --note` | `POST /projects/{project_id}/definitions` |
| `sifs list` | `GET /projects/{project_id}/sifs` |
| `sifs upload`, `sifs upload --as` | `POST /projects/{project_id}/sifs` |
| `sifs rm` | `POST /projects/{project_id}/sifs/{upload_id}/delete` |
| `sifs rm --reason` | An admin's **Reason** box beside **Delete** on the SIFs page (the `reason` of `POST /projects/{project_id}/sifs/{upload_id}/delete`), needed while a job uses the file |
| `inputs list` | `GET /projects/{project_id}/inputs` |
| `inputs upload`, `inputs upload --as`, `inputs upload --allow-private-keys`, `inputs upload --replace` | `POST /projects/{project_id}/inputs/begin` |
| `inputs rm` | `POST /projects/{project_id}/inputs/delete` |
| `update`, `update --message`, `update --file`, `update --link` | `POST /projects/{project_id}/updates` |
| `updates` | `GET /projects/{project_id}` |
| `files` | `GET /projects/{project_id}/files` |
| `workspaces list` | `GET /projects/{project_id}/files` |
| `workspaces download` | `GET /projects/{project_id}/files/workspaces/{workspace_id}/downloads` |
| `workspaces download --skip-existing` | Terminal only: a page can't look into the folder. Single files can be downloaded one by one |
| `workspaces rm` | `POST /projects/{project_id}/files/workspaces/{workspace_id}/delete` |
| `workspaces rm --yes` | Terminal only: it answers a question ahead for a script. The page has a tick box |
| `workspaces rm --reason` | An admin's **Reason** on the workspace's page (the `reason` of `POST /projects/{project_id}/files/workspaces/{workspace_id}/delete`), shown while a box uses it |
| `prices`, `prices --all`, `prices --gpu` | `GET /pricing/history` |
