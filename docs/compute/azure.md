# Azure: CPU-only jobs and definition builds

Krater rents Azure VMs for two things ([krater#239](https://github.com/patchworklabsorg/krater/issues/239), which asked
for this on AWS):

- **Jobs with no GPU**, as the provider `azure`: batch jobs on demand or on Spot VMs. Off until
  `KRATER_COMPUTE_PROVIDERS` names it.
- **Builds of teams' definition files**, unattended, in a subscription of their own ("Definition builds" below).

There are no GPU sizes here, and no boxes.

**Nothing here has run on a live Azure account yet.** What Krater relies on and could not check is marked
**unverified**, and "The first paid run" lists what to look at. Prices are from Azure's public price list, read on
2026-12-23. The other facts are from the Microsoft pages linked.

## Setting it up

1. **A subscription for jobs, and a second one for builds.** Spot VMs need an Enterprise Agreement, pay-as-you-go
   (`MS-AZR-0003P`) or sponsored (`0036P`, `0136P`) subscription; student, trial and Visual Studio ones can't have them
   ([Spot VMs](https://learn.microsoft.com/en-us/azure/virtual-machines/spot-vms)). Put a budget alert on each: Krater
   can't read the bill or the credit left ("What Azure doesn't tell Krater").
2. **Regions.** `KRATER_AZURE_REGIONS`, `eastus2` by default, with commas or as JSON. Two or three give a job somewhere
   to go when one has no Spot capacity. Sizes are close in price: `Standard_D4als_v6` is $0.161 an hour on demand and
   $0.030 on Spot in `eastus2`, $0.172 and $0.032 in `swedencentral`.
3. **Quota**, in the portal under Quotas, for each region: "Total Regional vCPUs", the families Dalsv6, Dasv6 and Dasv5,
   and "Total Regional Spot vCPUs", which is separate
   ([Spot quota](https://learn.microsoft.com/en-us/azure/quotas/spot-quota)). A new subscription can have none for a
   family. A quota that is used up reads as "no machine here now", and the job tries the next size or region.
4. **A service principal for each subscription**, with a custom role on that subscription and nothing else. The role:

   ```json
   {
     "Name": "Krater machines",
     "Description": "Create, read and delete Krater's machines, one resource group each",
     "AssignableScopes": ["/subscriptions/<subscription id>"],
     "Actions": [
       "Microsoft.Resources/subscriptions/resourceGroups/read",
       "Microsoft.Resources/subscriptions/resourceGroups/write",
       "Microsoft.Resources/subscriptions/resourceGroups/delete",
       "Microsoft.Resources/deployments/read",
       "Microsoft.Resources/deployments/write",
       "Microsoft.Resources/deployments/delete",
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
   shut itself down: the scheduler starts it again. Nothing here deallocates one, so the role can't.

   The role can't register resource providers either, which a deployment does by itself for whoever may
   ([registration](https://learn.microsoft.com/en-us/azure/azure-resource-manager/management/resource-providers-and-types)).
   So the subscription's owner does it once, in each of the two:

   ```bash
   az provider register --namespace Microsoft.Compute
   az provider register --namespace Microsoft.Network
   ```
5. **The credentials**, one JSON file for each service principal, that only the worker can read:
   `{"tenant_id": "...", "client_id": "...", "client_secret": "...", "subscription_id": "..."}`. Name the jobs' one in
   `KRATER_AZURE_CREDENTIALS_FILE`, with `KRATER_AZURE_MODE=live`. A changed file counts from the next pass, with no
   restart. The portal never needs it.
6. **Azure's own transfer price cap**, on `/admin/compute`. Data out of Azure costs $87 a TB, and Krater's global cap is
   $20: **with no cap of its own, Azure finds no machine for any job** (the worker's log says so). At a price multiplier
   of 1×, set $100. The cap is compared with prices after the multiplier.
7. `KRATER_COMPUTE_PROVIDERS=vast,azure`, on the portal and the worker.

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

- **One resource group each**, named by Krater's label and tagged `krater-label`. One template deployment in it makes a
  closed security group, a network, a static public IP, a network interface and the VM, at fixed names, so a create sent
  twice makes one machine, and one whose answer was lost is found by its tag. Deleting the group deletes it all.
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
  price. When Azure takes one back, it deletes the VM; Krater deletes the group and the job goes on from its last
  checkpoint on another machine. Krater doesn't use the 30-second notice.
- **No capacity.** Azure can refuse a create at once, or accept it and fail it a minute later, with the same codes:
  `AllocationFailed`, `SkuNotAvailable`, `QuotaExceeded`, or `OperationNotAllowed` with a message about a quota. Either way the job keeps its place in the queue and that size in that region is
  left out for an hour. A create that fails for another reason counts as a host failure, and the third ends the job.

## The client (`krater/azure/`)

`AzureClient` is the only code that calls Azure, and only the worker builds one.

- **Sign-in** is the [client credentials flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow);
  a token is kept until five minutes before it expires, and fetched again once after a 401.
- **API versions:** resources `2021-04-01`, compute `2024-07-01`, network `2024-05-01`, resource graph `2024-04-01`.
- **Listing** is two calls whatever the count (tagged groups, and every VM with its power state), plus one for each group
  that has no VM.
- **Phases:** a deployment under way is provisioning. No VM once it has ended, or none ever started, is gone. A failed
  create is gone for want of capacity, and stopped otherwise. `stopped` (shut down from inside) is stopped, and still
  bills.
- **Destroying** deletes the group. From the moment Azure accepts that, Krater treats the machine as gone. A delete that
  fails puts the group back, and the sweep deletes it again (**unverified**: from memory, not from Microsoft's pages). A
  group stuck in "Deleting" is invisible to Krater and keeps billing: look for one in the portal if the bill looks wrong.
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
  billing** until it is back, or until someone deletes the `krater-…` resource groups in the portal.

## Definition builds

`KRATER_COMPUTE_DEFINITION_BUILDER=azure` has Krater build approved definition files on Azure. How that works, and how
Krater makes sure no machine stays behind, is in [definition-files.md](definition-files.md#automatic-builds). Here is what
belongs to Azure (`krater/azure/builder.py`).

1. Set up the **second subscription** with its own service principal and the custom role, as in steps 1 to 5 above. A
   build runs code that a team wrote, so nothing else may be in it. Krater refuses the jobs' subscription there.
2. Give the worker `KRATER_AZURE_BUILD_CREDENTIALS_FILE`. `KRATER_AZURE_BUILD_REGIONS` is `KRATER_AZURE_REGIONS` when
   blank. Builds don't need `azure` in `KRATER_COMPUTE_PROVIDERS`, or a transfer cap: the upload of a SIF costs $0.087
   a GB, and counts towards the builds' monthly limit.
3. Quota for 16 vCPUs in one region is enough for two builds at once: 8 vCPUs each, Spot for the first try and on demand
   after it.
4. Set `KRATER_COMPUTE_DEFINITION_BUILDER=azure` on the portal and the worker, and
   `KRATER_COMPUTE_BUILD_MONTHLY_LIMIT_CENTS` (2000 by default).

**The machine** is one of the same VMs, `Standard_D8als_v6` at first: about $0.08 an hour on Spot and $0.34 on demand in
`eastus2`, with its disk and address. It has no Docker. Its resource group starts with `build-` and Krater's label
prefix. The build's firewall also refuses 168.63.129.16, Azure's own address for DNS and its agent, so Azure's portal can
show the agent as not ready. That this disturbs nothing else is **unverified**.

**To stop:** set the builder back to `by_hand`. No new build starts, and open ones finish. Keep the credentials until no
`build-…` group is left: without them, Krater can't delete any. It then alerts the admins, if it knows of one.

## The first paid run

First a definition build of a small file (`From: alpine`, one line in `%post`), then a CPU-only job of a few minutes on
staging, on demand and then on Spot. Look at:

1. That the VM boots from NVMe, and that Docker is installed and the runner starts in time (`/var/log/krater-launch.log`
   on the machine isn't reachable: the job's events and log are what there is).
2. From inside the job, that `curl -m 5 http://169.254.169.254/metadata/instance` and `http://168.63.129.16` time out.
3. That the resource group is gone from the portal a few minutes after the job ends.
4. Azure's cost for the day against the job's cost in Krater.
5. That the worker's log has no "no eviction rates" line, and what `evictionRate` looks like in Resource Graph Explorer.
6. For the build: that the page goes through its steps to "Ready", and that the group is gone within minutes. Then cancel
   a second build while it runs, and look again.

The two scripts that machines run at their first boot ran on 2026-12-23 in Ubuntu 24.04 containers on a PC, not on a VM:
the job's with systemd and Docker, and the build's with a real Apptainer build of a small file. That showed the address
block, the container's start and the upload. It showed nothing about Azure.
