"""How a job names another job's stored files as its inputs: `job:<id>/outputs/`, `job:<id>/checkpoints/best.pt`.

A colon is in no input's own name (`runner_api.check_name`), so the two can't be confused. On the machine such a file
is at `$KRATER_INPUT_DIR/jobs/<id>/outputs/...`. Its storage key is built from the asking job's own project, so a job of
another project can't be read whatever the id says.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

PREFIX = "job:"
#: What of a job another one can use. Not its logs: they are for people.
AREAS = ("outputs", "checkpoints")
#: The first characters of an id are enough, from this many on.
MIN_ID = 8
_REF = re.compile(rf"job:(?P<job>[0-9a-f-]{{{MIN_ID},36}})/(?P<area>{'|'.join(AREAS)})(?:/(?P<name>.*))?", re.DOTALL)


@dataclass(frozen=True)
class JobRef:
    job: str  # its id, or the first characters of it until `compute_inputs.resolve_jobs` looked it up
    area: str
    name: str  # a file's, a folder's ending in "/", or blank for the whole area

    def __str__(self) -> str:
        return f"{PREFIX}{self.job}/{self.area}/{self.name}"

    @property
    def folder(self) -> str:
        """Where its area is in the inputs' folder."""
        return f"jobs/{self.job}/{self.area}/"

    def picks(self, name: str) -> bool:
        """Whether the stored file `name` of the area is asked for."""
        return not self.name or name == self.name or (self.name.endswith("/") and name.startswith(self.name))


def is_ref(name: str) -> bool:
    return name.startswith(PREFIX)


def parse(name: str) -> JobRef | None:
    """None for what isn't one. The file's own name in it is not checked."""
    found = _REF.fullmatch(name)
    return JobRef(found["job"], found["area"], found["name"] or "") if found else None


def area_prefix(project_id: uuid.UUID, job_id: uuid.UUID | str, area: str) -> str:
    return f"projects/{project_id}/jobs/{uuid.UUID(str(job_id))}/{area}/"
