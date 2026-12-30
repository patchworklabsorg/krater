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
