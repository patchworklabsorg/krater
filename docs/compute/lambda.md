# Lambda: what Krater Compute will rely on

Lambda's GPU cloud (formerly Lambda Labs) rents whole VMs with 1 to 8 NVIDIA GPUs, on demand, at fixed prices. It is
a provider of Krater Compute, on staging since 2026-12-20. `krater/lambda_cloud/` has the client and its fake
(not `krater/lambda/`: `lambda` is a Python keyword), and `krater/lambda_cloud/launch.py` the cloud-init script that
starts a job. Lambda is registered as the provider `lambda`, and stays off until `KRATER_COMPUTE_PROVIDERS` names it.

Facts below were read on 2026-12-19 from Lambda's API reference
([docs.lambda.com/api/cloud](https://docs.lambda.com/api/cloud), its
[OpenAPI spec](https://docs.lambda.com/api/cloud/spec.json)), the
[on-demand docs](https://docs.lambda.com/public-cloud/on-demand/), the
[billing page](https://docs.lambda.com/public-cloud/on-demand/billing/) and [pricing](https://lambda.com/pricing).
Lambda moved from lambda.ai and lambdalabs.com to lambda.com; the old API hosts are listed as deprecated.

## The API

| Item | Fact |
| --- | --- |
| Base URL | `https://cloud.lambda.com/api/v1/...` (`cloud.lambda.ai` and `cloud.lambdalabs.com` are deprecated) |
| Auth | `Authorization: Bearer <API key>` (Basic with the key as user name also works) |
| Answers | `{"data": ...}`; errors `{"error": {"code", "message", "suggestion"}}`. Branch on `code` |
| Rate limits | About **1 request a second**; launches **1 every 12 seconds** (5 a minute). A 429 is `global/rate-limited` with `Retry-After`. Lambda says the limits aren't part of the API contract |
| Instance types | `GET /instance-types`: a map from type name to `{instance_type, regions_with_capacity_available}`. `instance_type` has `price_cents_per_hour` (integer cents, the whole machine), `gpu_description` ("A100 (40 GB SXM4)"), `specs` (`vcpus`, `memory_gib`, `storage_gib`, `gpus`) and `architecture` (`x86_64` or `arm64`) |
| Launch | `POST /instance-operations/launch`: `region_name`, `instance_type_name` and `ssh_key_names` are required, and **exactly one SSH key** must be named. Also `name` (at most 64 characters), `tags` (`[{key, value}]`, the `lambda-ai-` prefix is reserved), `user_data` (plain-text cloud-init, at most 1 MB), `image` (`{id}` or `{family}`; default the latest Lambda Stack), `firewall_rulesets` (`[{id}]`, same region), `file_system_names`. One machine per launch. Answers `{instance_ids: [...]}` |
| Terminate | `POST /instance-operations/terminate` with `{instance_ids}`; answers `terminated_instances` (status `terminating`) |
| Restart | `POST /instance-operations/restart` with `{instance_ids}` |
| Instances | `GET /instances` (without paging parameters, every instance at once, oldest first), `GET /instances/{id}` (404 `global/object-does-not-exist` when unknown), `POST /instances/{id}` to rename or retag |
| Statuses | `booting`, `active`, `unhealthy`, `terminating`, `terminated`, `preempted` (the spec gives no meaning for each) |
| Errors Krater branches on | 400 `instance-operations/launch/insufficient-capacity`, 400 `global/quota-exceeded`, 400 `global/invalid-parameters`, 401 `global/invalid-api-key`, 403 `global/account-inactive`, 404 `global/object-does-not-exist`, 429 `global/rate-limited` |
| Not there | **No stop, start or suspend** (only launch, restart and terminate); **no spot or interruptible** rental; **no usage, charges or credit-balance API** (`GET /account` has only `id` and `name`). Searched the whole spec (v1.10.0, 2026-12-20). `GET /audit-events` lists each machine's `launched` and `terminated` times, but not when it went `active`, where billing starts |

Also in the API, unused so far: SSH keys, images by region, filesystems, firewall rules and rulesets, and IAM
(identities, roles, API keys per identity, workspaces).

## Billing and prices

- **Per minute**, from the moment a launched machine passes its health checks until the terminate call, "regardless
  if they're actively being used". There is no stopped state that stops billing: a machine shut down from inside goes
  to Alert and still bills, and Lambda's docs say instances can't be suspended.
- **Data in and out is free.** The root disk comes with the type (`storage_gib`), billed in the hourly price.
  Filesystems are extra (per GiB used per month, billed hourly while the filesystem exists, mounted or not); Krater
  uses none.
- **Sales tax** (or VAT/GST) is added by the billing address. Lambda's docs list no other fee (none for IPs, firewalls, minimums or
  idle machines). Invoices are weekly. December 2026's $0.42 on the dashboard was exactly the five machines' lines.
- **How Krater counts it** (`krater.compute.spend`, `ProviderInfo.bills_up_to_terminate`): the full price from the
  machine coming up (the first pass that sees it `active`, or the runner's start if that's earlier) in every state,
  up to Krater's terminate call (it's listed as `terminating` for a few seconds after). Lambda's dashboard is the
  only place for the real bill and the grant's balance. Staging, 2026-12-20: an H100 PCIe smoke test went `active`
  about 17:48 and was terminated at 17:50:23; Lambda billed 0.04 h ($0.14), and Krater, which then counted the GPU
  only once a pass saw it `active` (none did), counted $0.00. Counting from the runner's start (17:49:02) would have
  given about $0.08: a pass that misses `active` still undercounts by up to the time before the runner starts.
- Published on-demand prices per GPU-hour (2026-12-19): A10 $1.29, RTX A6000 $1.09, Quadro RTX 6000 $0.69, A100
  40 GB $1.99, A100 80 GB (8×) $3.19, H100 PCIe $3.79, H100 SXM $4.69–$4.89, B200 $7.69–$7.99, B300 $9.50, GH200
  $2.59 (arm64), V100 (8×) $0.79. Multi-GPU types cost the per-GPU price times the GPUs. The price page lists no CPU-only
  types; the API does (below).

## How the client uses it (`krater/lambda_cloud/`)

- **Offers** are instance types in regions with capacity now: id `<type>@<region>`, no `machine_id`
  (`machine_is_host` off: one bad VM doesn't ban a type in a region). The price is the whole machine's, on demand
  only (an interruptible search finds nothing). Disk and transfer cost nothing extra, so the transfer cap never
  filters Lambda out. A type's disk must be at least the job's `disk_gb`. `arm64` types (GH200) are left out: the
  runner and most members' images are amd64. One instance-types answer serves searches for a minute.
- **GPU names** come from `gpu_description` and the GPU count, not from type names (which the docs don't list):
  "A100 (40 GB SXM4)" is `A100 SXM4`, "H100 (80 GB SXM5)" `H100 SXM`, "RTX 6000 (24 GB)" `Q RTX 6000`. A description
  Krater can't name leaves its type out, with one warning in the log. The catalog gained `B200`, `B300` and
  `Q RTX 6000` for Lambda.
- **Labels:** Krater's label is the instance's `name` and a `krater-label` tag. A launch whose answer is lost is found
  by label on the next pass. Labels longer than 64 characters are refused before Lambda sees them.
- **Statuses:** `booting` is provisioning (not billed yet); `active` is running; `unhealthy` is interrupted (the
  scheduler waits, and its heartbeat timeout ends the machine if it doesn't recover); `preempted` is gone (the job
  queues again); an unknown status is provisioning. **A terminating or terminated machine is gone:** `show_instance`
  is `None` and listings leave it out, as Vast's destroyed instances vanish. Billing ends at terminate, so this hides
  nothing that still bills.
- **Destroy** reads the machine first, and is `False` for one already gone or terminating; otherwise it terminates.
- `stop_instance`, `start_instance` and `change_bid` refuse without asking Lambda; `charges` is `[]` and
  `account_credit` `None`.
- **Errors:** a 429 is `LambdaRateLimitedError` with `Retry-After`; a 5xx or timeout is unavailable; no capacity and
  over quota set `unavailable`, so the offer sits out for a while.
- **Settings:** `KRATER_LAMBDA_MODE` (`fake` or `live`; the fake is refused in production once Lambda is a provider
  there), `KRATER_LAMBDA_API_KEY_FILE` (read by the worker only, re-read every pass) or else `KRATER_LAMBDA_API_KEY`, `KRATER_LAMBDA_SSH_KEY_NAME`
  (the account's key every launch names), `KRATER_LAMBDA_REGIONS` (empty: any region), `KRATER_LAMBDA_API_URL`.

## What Lambda's limits mean for Krater

- **No self-stop.** Vast's runner stops its own machine through Vast's API when Krater has been gone too long. On
  Lambda the only way to stop billing is a terminate through the API, and the account key must never be on a member's
  machine. Lambda's IAM can limit a key to terminating, but only for a whole workspace (below), so Lambda registers
  without `self_stop`: **while Krater is down, Lambda machines keep billing until Krater comes back or an
  admin terminates them in Lambda's console.** The compute guards (stop switch, caps, alerts) still apply.
- **No boxes and no limit orders.** No stop and start means no paused boxes, and no bids means no limit orders. Lambda
  registers with `on_demand` only.
- **Launch pacing.** One launch every 12 seconds: the client waits out the gap before a second launch, so a pass
  that starts several Lambda jobs takes a little longer. A 429 on a launch anyway is a refusal (Lambda made nothing):
  the job goes back to the queue, keeping its place.
- **SSH and the firewall.** Lambda opens port 22 to everyone by default and requires an SSH key at launch. Krater's
  key is the account's own; nothing logs in with it. Closing 22 is a change to the account's global firewall ruleset:
  Adam's call.

## Answered from Lambda's docs (2026-12-19)

- **Image.** Lambda Stack (Ubuntu 22.04 by default; a 24.04 image exists) includes the NVIDIA driver, CUDA, Docker
  and the NVIDIA Container Toolkit, so GPU containers run with no setup
  ([base images](https://docs.lambda.com/products/instances/base-images/),
  [Lambda Stack](https://lambda.com/lambda-stack-deep-learning-software): CUDA toolkit 12.8, container toolkit
  1.18.1). The driver version isn't published: a live machine answers it.
- **The pull login.** With image imports on, the launch script pulls Patchwork's private copy: `docker login` through
  standard input, into a temporary Docker configuration that is deleted after the pull. Not yet run on a real Lambda
  machine ([images.md](images.md#private-pulls)).
- **Shutdown doesn't stop billing.** Lambda says `sudo shutdown` leaves the machine billed; only terminate ends it
  ([terminating](https://docs.lambda.com/products/instances/terminating-instance/)). So a self-stop has to terminate
  through the API.
- **Key scoping.** IAM roles are per action but scoped to a whole workspace ("Instance Terminate: can terminate
  instances in the specified workspace"); nothing limits a key to one instance
  ([IAM](https://docs.lambda.com/public-cloud/iam/), [roles](https://docs.lambda.com/public-cloud/predefined-roles/)).
  A terminate-only key on a member's machine could end every Krater machine, so Lambda stays without `self_stop`;
  Krater's own reaper and the spend cap are the guard.
- **Quota.** New accounts can launch a limited number of instances, raised automatically as invoices are paid
  ([on-demand](https://docs.lambda.com/public-cloud/on-demand/)). The number isn't published.
- **Firewall.** Inbound ICMP and TCP 22 only, by default. Global rules cover a whole workspace; per-instance rulesets
  are attached at launch and can't be removed ([firewalls](https://docs.lambda.com/products/firewalls/)). The runner
  only dials out, so Krater needs no inbound port.

## Seen on a live machine (2026-12-20)

One `gpu_1x_rtx6000` in `us-south-2`, launched and terminated by `LambdaClient` (about $0.07):

- **Instance types the account sees:** `gpu_1x_rtx6000` "RTX 6000 (24 GB)" $0.69, `gpu_1x_a6000` "A6000 (48 GB)",
  `gpu_1x_a100` "A100 (40 GB PCIe)", `gpu_1x_h100_pcie`, `gpu_1x_h100_sxm5` "H100 (80 GB SXM5)", `gpu_8x_v100`,
  multi-GPU A100, A6000 and H100 types, `gpu_1x_gh200` (arm64), and **CPU-only types** `cpu_4x_general` (4 vCPU,
  16 GiB, $0.20/h, `gpu_description` "N/A"). Few types had capacity at once; regions included `us-south-2`,
  `us-south-3`, `us-southeast-1`.
- **Boot:** `booting` to `active` in about 5.7 minutes. Cloud-init ran the user data as root before Lambda reported
  `active`.
- **Image:** Ubuntu **24.04.4** (not the 22.04 the docs say), x86_64, NVIDIA driver **580.105.08** (CUDA 13.0),
  Docker 29.2.1, NVIDIA Container Toolkit 1.18.1 through CDI (`docker info` lists no `nvidia` runtime, but
  `docker run --gpus all` works). The `ubuntu` user isn't in the `docker` group (root's cloud-init is). Disk 495 GB
  on `/`; 14 vCPUs and 54 GiB for this type.
- **User data** is kept root-only (0600) under `/var/lib/cloud/instance/`, delivered on a config disk; there is **no
  metadata service** (169.254.169.254 times out from the VM and from a container).
- **Terminate:** `terminating` for about a minute, then `terminated`; `GET /instances/{id}` still answers with
  `terminated`, and the list leaves it out.

## End to end through Krater (2026-12-20)

A local Krater (this branch, stub Weave, fake storage) rented through its own scheduler, with the runner reaching it
over a public tunnel. Three jobs on `gpu_1x_rtx6000` in `us-south-2`, about $0.22 of billed time in all:

- **Cancel:** the job's machine was terminated and confirmed gone on the next pass.
- **A job, start to finish** (`python:3.12-slim`): cloud-init pulled the image and started the container, the runner
  fetched itself, started (about 3 minutes after the launch), reported the Quadro RTX 6000 in its metrics from inside
  the container, exited 0, and Krater terminated the machine. Krater's accrual ran from `active` to destroyed, as
  Lambda bills.
- **A VM restart** (`POST /instance-operations/restart` while the job ran): Docker started the container again, the
  runner reported its second start ("Resuming"), and the job finished with exit 0. Lambda kept reporting the machine
  `active` throughout, so only the runner tells Krater that a machine restarted.
- **An image needs curl, wget or Python**, as on Vast: plain `ubuntu:24.04` started but couldn't fetch the runner,
  and the machine waited until Krater ended it. (On Lambda the VM itself has curl, so a later change could fetch the
  runner on the host and mount it in, lifting that rule there.)
- Not covered: checkpoint and output uploads to real storage (the test used fake storage, so the runner retried its
  log uploads for about five minutes before exiting), a preempted or unhealthy machine, and CPU-only types (none had
  capacity).

## Where it's on

- **Staging** rents on Vast and Lambda since 2026-12-20 (patchworklabsorg/infra#120): `compute.lambda` in infra's
  `modules/krater` sets `KRATER_COMPUTE_PROVIDERS=vast,lambda`, `KRATER_LAMBDA_MODE=live` and
  `KRATER_LAMBDA_SSH_KEY_NAME=krater-staging`, and gives only the worker `KRATER_LAMBDA_API_KEY`. The Lambda account
  holds the public half of `krater-staging` and nobody holds the private half. Labels use staging's `krater-staging-`
  prefix.
- **Production** doesn't rent on Lambda.

## Still open (a live machine answers these)

1. What `preempted` means on demand (not documented). An `unhealthy` machine is counted as billed, as Lambda's
   Alert state is. Lambda's docs also have a
   page on suspending instances, which the API spec doesn't show: check whether suspend exists.
2. Whether the `gpu_description` strings of types not seen yet (B200, A100 SXM4) match the forms above.
3. The account's quota.
