# Azure: CPU-only jobs and definition builds

Krater rents Azure VMs for two things ([krater#239](https://github.com/patchworklabsorg/krater/issues/239), which asked
for this on AWS):

- **Jobs with no GPU**, as the provider `azure`: batch jobs on demand or on Spot VMs. Off until
  `KRATER_COMPUTE_PROVIDERS` names it.
- **Builds of teams' definition files**, unattended ("Definition builds" below), in the jobs' subscription or one of
  their own.

One subscription can hold all of it: jobs and builds, for staging and production, each Krater in a resource group of
its own that an admin made ("One subscription" below).

There are no GPU sizes here, and no boxes.

**Nothing here has run on a live Azure account yet.** What Krater relies on and could not check is marked
**unverified**, and "The first paid run" lists what to look at. Prices are from Azure's public price list, read on
2026-12-23. The other facts are from the Microsoft pages linked.

## Setting it up

1. **A subscription.** One is enough for jobs and builds, on staging and production ("One subscription"); a second
   one for builds keeps their machines and quota apart. Spot VMs need an Enterprise Agreement, pay-as-you-go
   (`MS-AZR-0003P`) or sponsored (`0036P`, `0136P`) subscription; student, trial and Visual Studio ones can't have them
   ([Spot VMs](https://learn.microsoft.com/en-us/azure/virtual-machines/spot-vms)). Put a budget alert on it: Krater
   can't read the bill or the credit left ("What Azure doesn't tell Krater").
2. **A resource group for each Krater**, made by an admin: say one for staging and one for production, in the region
   most machines will be in. Krater puts every machine it rents there, and never creates or deletes a group. Name it in
   `KRATER_AZURE_RESOURCE_GROUP`, on the worker: live mode without one has no Azure, and the worker's log says so.
   Keep the group for Krater alone: it deletes what it finds there named like one of its machines' parts
   (`<label>-nic` and so on) once that machine's deployment is gone, and leaves everything else alone. **Don't clear
   the group's deployment history**: a machine's deployment record is how Krater knows the machine is there, and
   Krater takes a machine without one for a destroyed one, whose VM it deletes.
3. **Regions.** `KRATER_AZURE_REGIONS`, `eastus2` by default, with commas or as JSON. Two or three give a job somewhere
   to go when one has no Spot capacity; a machine may be in another region than its group. Sizes are close in price:
   `Standard_D4als_v6` is $0.161 an hour on demand and $0.030 on Spot in `eastus2`, $0.172 and $0.032 in
   `swedencentral`.
4. **Quota**, in the portal under Quotas, for each region: "Total Regional vCPUs", the families Dalsv6, Dasv6 and Dasv5,
   and "Total Regional Spot vCPUs", which is separate
   ([Spot quota](https://learn.microsoft.com/en-us/azure/quotas/spot-quota)). A new subscription can have none for a
   family. A quota that is used up reads as "no machine here now", and the job tries the next size or region. Quota is
   the subscription's, so whoever raises it needs a role on the subscription, not only on a group.
5. **A custom role, and a service principal for each Krater** with that role on its own group and nothing else. Making
   the role and giving it to a service principal needs Owner or User Access Administrator; Contributor on the groups
   isn't enough. The role:

   ```json
   {
     "Name": "Krater machines",
     "Description": "Create, read and delete Krater's machines in its own resource group",
     "AssignableScopes": [
       "/subscriptions/<subscription id>/resourceGroups/<staging's group>",
       "/subscriptions/<subscription id>/resourceGroups/<production's group>"
     ],
     "Actions": [
       "Microsoft.Resources/subscriptions/resourceGroups/read",
       "Microsoft.Resources/subscriptions/resourceGroups/resources/read",
       "Microsoft.Resources/deployments/read",
       "Microsoft.Resources/deployments/write",
       "Microsoft.Resources/deployments/delete",
       "Microsoft.Resources/deployments/cancel/action",
       "Microsoft.Resources/deployments/validate/action",
       "Microsoft.Resources/deployments/operationStatuses/read",
       "Microsoft.Network/networkSecurityGroups/read",
       "Microsoft.Network/networkSecurityGroups/write",
       "Microsoft.Network/networkSecurityGroups/delete",
       "Microsoft.Network/networkSecurityGroups/join/action",
       "Microsoft.Network/virtualNetworks/read",
       "Microsoft.Network/virtualNetworks/write",
       "Microsoft.Network/virtualNetworks/delete",
       "Microsoft.Network/virtualNetworks/subnets/join/action",
       "Microsoft.Network/publicIPAddresses/read",
       "Microsoft.Network/publicIPAddresses/write",
       "Microsoft.Network/publicIPAddresses/delete",
       "Microsoft.Network/publicIPAddresses/join/action",
       "Microsoft.Network/networkInterfaces/read",
       "Microsoft.Network/networkInterfaces/write",
       "Microsoft.Network/networkInterfaces/delete",
       "Microsoft.Network/networkInterfaces/join/action",
       "Microsoft.Compute/virtualMachines/read",
       "Microsoft.Compute/virtualMachines/write",
       "Microsoft.Compute/virtualMachines/delete",
       "Microsoft.Compute/virtualMachines/instanceView/read",
       "Microsoft.Compute/virtualMachines/start/action",
       "Microsoft.Compute/disks/read",
       "Microsoft.Compute/disks/write",
       "Microsoft.Compute/disks/delete",
       "Microsoft.ResourceGraph/resources/read"
     ]
   }
   ```

   The list is from Microsoft's permission reference and is **unverified** as a whole: a missing action shows as
   `AuthorizationFailed` with the action's name, in the job's events and the worker's log. `start` is for a machine that
   shut itself down: the scheduler starts it again. Nothing here deallocates one, so the role can't. On a group alone,
   Resource Graph may show Krater no eviction rates; Krater then goes by its own ("Sizes and prices").

   In Azure Cloud Shell (Bash), as an owner of the subscription, with the JSON above in `role.json`:

   ```bash
   SUB=<subscription id>
   az account set --subscription "$SUB"
   az role definition create --role-definition @role.json
   for pair in staging:<staging's group> production:<production's group>; do
     site=${pair%%:*}; group=${pair#*:}
     az ad sp create-for-rbac --name "krater-$site" --role "Krater machines" \
       --scopes "/subscriptions/$SUB/resourceGroups/$group" --years 2 \
       --query "{tenant_id: tenant, client_id: appId, client_secret: password}" -o json \
       | jq --arg s "$SUB" '. + {subscription_id: $s}' > "krater-$site-azure.json"
   done
   ```

   A new role can take a minute to show up: if `create-for-rbac` says it isn't found, run it again. Download the two
   files (Cloud Shell's Manage files), hand them over privately, and delete them from Cloud Shell. The secret ends after
   two years; a new file counts from the next pass.

   The role can't register resource providers either, which a deployment does by itself for whoever may
   ([registration](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-providers-and-types)).
   So the subscription's owner does it once, if `az provider show -n Microsoft.Compute --query registrationState` and
   the same for `Microsoft.Network` don't already say `Registered`:

   ```bash
   az provider register --namespace Microsoft.Compute
   az provider register --namespace Microsoft.Network
   ```
6. **The credentials**, one JSON file for each service principal, that only the worker can read:
   `{"tenant_id": "...", "client_id": "...", "client_secret": "...", "subscription_id": "..."}`. Name the Krater's own
   in `KRATER_AZURE_CREDENTIALS_FILE`, with `KRATER_AZURE_MODE=live`. A changed file counts from the next pass, with no
   restart. The portal never needs it.
7. **Azure's own transfer price cap**, on `/admin/compute`. Data out of Azure costs $87 a TB, and Krater's global cap is
   $20: **with no cap of its own, Azure finds no machine for any job** (the worker's log says so). At a price multiplier
   of 1×, set $100. The cap is compared with prices after the multiplier.
8. `KRATER_COMPUTE_PROVIDERS=vast,azure`, on the portal and the worker.

## Sizes and prices

`krater/azure/skus.py` lists the sizes: `Standard_D<n>` with 2 to 96 vCPUs in three AMD series.

| Series | Memory per vCPU | Disk controller | Source |
| --- | --- | --- | --- |
| `als_v6` | 2 GB | NVMe only | [Dalsv6](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dalsv6-series) |
| `as_v6` | 4 GB | NVMe only | [Dasv6](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv6-series) |
| `as_v5` | 4 GB | SCSI | [Dasv5](https://learn.microsoft.com/en-us/azure/virtual-machines/sizes/general-purpose/dasv5-series) |

- **VM prices** come from the [Retail Prices API](https://learn.microsoft.com/en-us/rest/api/cost-management/retail-prices/azure-retail-prices),
  with no sign-in, once an hour for each region. When it can't be read, the last prices serve for a day, and then Krater
  rents nothing. Spot prices move: a running Spot VM is billed to the project at the price now
  (`Instance.current_hourly`), and one that goes over its job's max is ended and the job queued again. The API answers
  400 to a filter that names every size, so the client filters by series.
- **The disk** is a Standard SSD, billed for its whole size: 32 GiB $2.40 a month, 64 $4.80, 128 $9.60 and so on. Krater
  takes the smallest that has 10 GB more than the job asked for, and spreads its price over the job's GB.
- **The public IP** is $0.005 an hour. It and the disk bill from the create to the delete.
- **Data** in is free, and out $0.087 a GB after the month's first 100 GB, which Krater doesn't count.

**Which machine a job gets.** Among the sizes and regions that fit, the cheapest, with what interruptions cost added:
the price × the interruption rate × half an hour of lost work. The rate starts from Azure's own figure for the size and
region (the `SpotResources` table of Azure Resource Graph, read once a day) and moves to Krater's own as its rentals of
the last 30 days add up; 20 hours of rentals weigh as much as Azure's figure (`krater/compute/interruptions.py`). The
format of Azure's `evictionRate` isn't documented. Krater reads `0-5` and `20+` as percent an hour, and ignores anything
else (**unverified**).

## A machine

- **One template deployment each**, in the Krater's resource group, named by Krater's label and tagged `krater-label`,
  with its size, region and kind in tags too. It makes a closed security group, a network, a static public IP, a
  network interface and the VM with its disk, each named `<label>-<part>` (`-nsg`, `-net`, `-ip`, `-nic`, `-vm`,
  `-disk`) and tagged with the label, so a create sent twice makes one machine, two machines never share a part, and
  one whose answer was lost is found by its deployment. The mode is incremental: a complete one would delete every
  other machine in the group. Labels are 58 characters at most, so that every name fits Azure's limits.
- **Nothing can connect to it**: no inbound rule, and an SSH key whose private half was never kept. It has **no
  identity**, so it can do nothing in Azure.
- **The image** is Canonical's Ubuntu 24.04 (`Canonical:ubuntu-24_04-lts:server:latest`), with no terms to accept. That
  it boots from NVMe on the v6 sizes is **unverified**.
- **The first boot's script** is custom data, at most 65,535 bytes
  ([custom data](https://learn.microsoft.com/en-us/azure/virtual-machines/custom-data)). It installs Docker from Ubuntu's
  archive, pulls the job's image and starts the job's container. That takes minutes on a machine that already says it
  runs, so the runner has 15 minutes more than usual to start (`ProviderInfo.setup_time`).
- **The runner's token** is in the custom data. Azure keeps that on the VM's disk for root only, and its metadata service
  doesn't return it. The job's container can't reach the metadata service (169.254.169.254) or the platform's address
  (168.63.129.16): a firewall rule that Docker depends on drops all that containers send there. The deployment takes the
  custom data as a `securestring`, which Azure never gives back.
- **Spot VMs** have eviction policy Delete and max price -1: never evicted for the price, and never above the on-demand
  price. When Azure takes one back, it deletes the VM with its disk and interface; Krater destroys the rest and the job
  goes on from its last
  checkpoint on another machine. Krater doesn't use the 30-second notice.
- **No capacity.** Azure can refuse a create at once, or accept it and fail it a minute later, with the same codes:
  `AllocationFailed`, `SkuNotAvailable`, `QuotaExceeded`, or `OperationNotAllowed` with a message about a quota. Either way the job keeps its place in the queue and that size in that region is
  left out for an hour. A create that fails for another reason counts as a host failure, and the third ends the job.

## The client (`krater/azure/`)

`AzureClient` is the only code that calls Azure, and only the worker builds one.

- **Sign-in** is the [client credentials flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow);
  a token is kept until five minutes before it expires, and fetched again once after a 401.
- **Only the Krater's group.** Every call is to its resource group or in it, except the Resource Graph query for
  eviction rates. Nothing at the subscription's level: the role isn't there.
- **API versions:** resources `2021-04-01`, compute `2024-07-01`, disks `2024-03-02`, network `2024-05-01`, resource
  graph `2024-04-01`.
- **Listing** is two calls whatever the count (the group's resources, then its deployments), plus one VM read for each
  machine. The resources come first: Azure writes a deployment's record before it makes any part, so a part seen there
  belongs to a deployment in the listing after, unless its machine was destroyed.
- **Phases:** a deployment under way is provisioning. No VM once it has ended, or none ever started, is gone. A failed
  create is gone for want of capacity, and stopped otherwise. `stopped` (shut down from inside) is stopped, and still
  bills.
- **Destroying** deletes the VM (its disk and network interface go with it: their delete option) and then the
  deployment's record. A deployment still under way is cancelled first, since Azure deletes no running deployment; if
  Azure hasn't ended it yet, the destroy is "try again later" and the machine stays listed. From the moment Azure
  accepts the record's delete, Krater treats the machine as gone.
- **Cleaning up.** Each listing then deletes what is left of machines whose record is gone, a step at a time, since a
  part in use can't go: the VM (when its delete failed), then the network interface, then the IP, security group and
  disk, then the network. Only names of the shape `<label>-<part>`, of a machine with no record, and with a label
  prefix, only those labels. Before it deletes anything of a label, it asks Azure for that label's record once more,
  and goes on only if Azure says it is gone or being deleted. A refusal waits for the next listing. So a leftover
  public IP bills for a few passes at most, and a VM whose delete failed, or that came after its deployment was
  cancelled, is deleted by the next listing, with a warning in the worker's log. The listings are the scheduler's,
  every minute while `KRATER_COMPUTE_PROVIDERS` names `azure`, and the build machines' task, every minute while the
  build credentials are there: **before taking `azure` out of `KRATER_COMPUTE_PROVIDERS`, or the credentials away,
  wait until nothing of Krater's is left in the group.** That Azure refuses to delete a part in use, rather than waiting, is **unverified**; either way the next pass
  tries again.
- **Errors:** 429, 5xx, timeouts and "another operation in progress" are "try again later". The capacity codes come from
  Microsoft's troubleshooting pages
  ([allocation](https://learn.microsoft.com/en-us/troubleshoot/azure/virtual-machines/windows/allocation-failure),
  [quota](https://learn.microsoft.com/en-us/azure/azure-resource-manager/troubleshooting/error-resource-quota)) and are
  **unverified** live.
- `KRATER_AZURE_MODE=fake` (the default) is an in-memory Azure, refused in production.

## What Azure doesn't tell Krater

- **The bill and the credit left.** Sponsored subscriptions have no usage API
  ([Consumption APIs](https://learn.microsoft.com/en-us/rest/api/consumption/)) and no API for the balance. A project's
  spend is Krater's own estimate, and an admin watches the balance in Azure's portal.
- **That Krater is gone.** Shutting a VM down from inside doesn't stop its bill; only Azure's API does, and a key for
  that must not be on a rented machine. So `self_stop` is off, as on Lambda: **while Krater is down, Azure machines keep
  billing** until it is back, or until someone deletes the VMs in the Krater's resource group in the portal.

## Definition builds

`KRATER_COMPUTE_DEFINITION_BUILDER=azure` has Krater build approved definition files on Azure. How that works, and how
Krater makes sure no machine stays behind, is in [definition-files.md](definition-files.md#automatic-builds). Here is what
belongs to Azure (`krater/azure/builder.py`).

1. **Where builds run.** Either in the jobs' subscription: set `KRATER_AZURE_BUILDS_SHARE_JOBS_SUBSCRIPTION=true` on the
   worker, and builds use the jobs' credentials file and resource group ("One subscription" says why that is safe). Or
   in a second subscription with its own resource group, service principal and custom role, as in steps 1 to 6 above,
   named in `KRATER_AZURE_BUILD_CREDENTIALS_FILE` and `KRATER_AZURE_BUILD_RESOURCE_GROUP`. Without the setting, Krater
   refuses a build file that names the jobs' subscription, so that a mistake can't put them together.
2. `KRATER_AZURE_BUILD_REGIONS` is `KRATER_AZURE_REGIONS` when blank. With the setting on,
   `KRATER_AZURE_BUILD_CREDENTIALS_FILE` may stay blank; a file named there is still used, and one that can't be read
   means no builds, never the jobs' file instead. Builds don't need `azure` in `KRATER_COMPUTE_PROVIDERS`, or a transfer cap: the upload of a SIF costs $0.087
   a GB, and counts towards the builds' monthly limit.
3. Quota for 16 vCPUs in one region is enough for one Krater's two builds at once (`KRATER_COMPUTE_BUILD_MAX_OPEN`): 8
   vCPUs each, Spot for the first try and on demand after it, so both kinds of quota. In a shared subscription, add it
   to the jobs' ("One subscription").
4. Set `KRATER_COMPUTE_DEFINITION_BUILDER=azure` on the portal and the worker, and
   `KRATER_COMPUTE_BUILD_MONTHLY_LIMIT_CENTS` (2000 by default).

**The machine** is one of the same VMs, `Standard_D8als_v6` at first: about $0.08 an hour on Spot and $0.34 on demand in
`eastus2`, with its disk and address. It has no Docker. Its label starts with `build-` and Krater's label prefix, so
the jobs' scheduler never takes it for one of its machines, and no other Krater's builds do either. The build's firewall also refuses 168.63.129.16, Azure's own address for DNS and its agent, so Azure's portal can
show the agent as not ready. That this disturbs nothing else is **unverified**.

**To stop:** set the builder back to `by_hand`. No new build starts, and open ones finish. Keep the credentials until no
`build-…` deployment or part is left in the group: without them, Krater can't delete any. It then alerts the admins,
if it knows of one.

## One subscription

Jobs and builds, for staging and production, can all run in one subscription: a resource group for each Krater, and a
service principal for each, whose role is on its own group alone.

**What keeps them apart: the group, then the label.** Staging's service principal can't read, make or delete anything
in production's group, or anywhere else in the subscription. Inside one group, jobs and builds are told apart by
label: `<prefix><12 hex>-<attempt>` for a job and `build-<prefix><12 hex>-<8 hex>` for a build, where the prefix is
`KRATER_COMPUTE_LABEL_PREFIX`. Each lists, sweeps and destroys only the deployments whose label is its prefix followed by
exactly that shape (`krater/providers/labels.py`), so even two Kraters in one group, with one prefix the start of the
other's (`krater-` and `krater-prod-`), keep to their own. A job's prefix may not start with `build-`. Give each Krater
its own prefix anyway, as on a shared Vast account.

**Why a build may share it.** A build runs code that a team wrote, as a job does, and its machine is closed in the same
ways (tested in `tests/compute/test_shared_subscription.py`):

- a network of its own (`10.0.0.0/24`, as every machine's), with no peering, so it can't reach a job's machine or
  another build's, and a security group with no inbound rule;
- no managed identity: nothing on it can get a token for the subscription, also as root;
- no credential on the disk: the service principal stays with the worker, and the first boot's script holds only the
  build's ticket, which the script deletes from the disk before the build;
- the firewall refuses 169.254.169.254 and 168.63.129.16, and the script checks before the upload that it still does,
  and that neither answers.

A `%post` that becomes root can open the firewall. The metadata service then tells it the subscription's id and the
group's name, which hold no secret, and gives it no token, since the VM has no identity. Azure's platform address
serves the VM's own settings, with its custom data: the build's ticket, which only uploads a SIF for this same build
(definition-files.md, "What stays possible"). Nothing there reaches a job's machine or the subscription.

**What sharing costs.**

- **Staging's credential can't reach production.** With a role on each group alone, a staging that someone took over
  can delete staging's machines, not production's. A build shares its Krater's credential, as its machines share the
  group: the label check keeps a mistake in one from ending the other.
- **Quota, credit and the subscription itself are shared.** Staging's jobs can use up the Spot quota production needs,
  and a suspended subscription stops both. One budget alert covers all of it.
- **Two monthly build limits.** `KRATER_COMPUTE_BUILD_MONTHLY_LIMIT_CENTS` holds for each Krater, so the builds can cost
  twice that.
- **The portal.** In each group, jobs' and builds' parts are side by side: `krater-staging-…` and
  `build-krater-staging-…` in staging's, `krater-prod-…` and `build-krater-prod-…` in production's.

**Setting it up**, after steps 1 to 7 above with one subscription:

| Variable | Where | Staging | Production |
| --- | --- | --- | --- |
| `KRATER_AZURE_MODE` | portal and worker | `live` | `live` |
| `KRATER_COMPUTE_PROVIDERS` | portal and worker | with `azure` | with `azure` |
| `KRATER_COMPUTE_DEFINITION_BUILDER` | portal and worker | `azure` | `azure` |
| `KRATER_COMPUTE_LABEL_PREFIX` | portal and worker | its own, already set | its own, already set |
| `KRATER_AZURE_CREDENTIALS_FILE` | worker only | staging's service principal | production's |
| `KRATER_AZURE_RESOURCE_GROUP` | worker | staging's group | production's group |
| `KRATER_AZURE_REGIONS` | worker | the regions | the same regions |
| `KRATER_AZURE_BUILDS_SHARE_JOBS_SUBSCRIPTION` | worker | `true` | `true` |
| `KRATER_AZURE_BUILD_CREDENTIALS_FILE` | worker | blank | blank |
| `KRATER_AZURE_BUILD_RESOURCE_GROUP` | worker | blank | blank |

The portal needs `KRATER_AZURE_MODE=live` too: in production, Krater refuses to start when `azure` is named in
`KRATER_COMPUTE_PROVIDERS` or the builder is `azure` without it, or with the default label prefix. The credentials
file stays with the worker. Each Krater also needs Azure's own transfer price cap on `/admin/compute` (step 7).

**Quota**, in each region that `KRATER_AZURE_REGIONS` names, for the families Dalsv6, Dasv6 and Dasv5 (a build takes the
cheapest size with 8 vCPUs and 16 GB in any of them) and in "Total Regional vCPUs", and the same again in "Total
Regional Spot vCPUs". Count what jobs may use at once on both Kraters, and add 32 vCPUs for builds: two at once on
each Krater, 8 vCPUs each. Builds try Spot first and on demand after, so they need both kinds. Too little quota isn't
an error: the job or build waits for a machine and tries the next size or region.

## The first paid run

First a definition build of a small file (`From: alpine`, one line in `%post`), then a CPU-only job of a few minutes on
staging, on demand and then on Spot. Look at:

1. That the VM boots from NVMe, and that Docker is installed and the runner starts in time (`/var/log/krater-launch.log`
   on the machine isn't reachable: the job's events and log are what there is).
2. From inside the job, that `curl -m 5 http://169.254.169.254/metadata/instance` and `http://168.63.129.16` time out.
3. That nothing named after the job's label is left in the group a few minutes after the job ends: no VM, disk,
   interface, IP, network or security group, and no deployment.
4. Azure's cost for the day against the job's cost in Krater.
5. That the worker's log has no "no eviction rates" line, and what `evictionRate` looks like in Resource Graph Explorer.
6. For the build: that the page goes through its steps to "Ready", and that its parts are gone within minutes. Then
   cancel a second build while it runs, and look again.
7. That no call was refused: `AuthorizationFailed` in the worker's log names an action the role lacks.

The two scripts that machines run at their first boot ran on 2026-12-23 in Ubuntu 24.04 containers on a PC, not on a VM:
the job's with systemd and Docker, and the build's with a real Apptainer build of a small file. That showed the address
block, the container's start and the upload. It showed nothing about Azure.
