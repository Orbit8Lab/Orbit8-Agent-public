"""One jobs folder per organization (#154).

A job's folder decides what the agent's file tools treat as home ground
(`tenancy.py`: the parent of the jobs root is the "project"). With every
organization's jobs in one root they all share a project, and so do the
project-level folders beside it (`30-deliverables/`, `40-reference/`). So
each organization gets its own:

    <ORBIT8_JOBS_ROOT>                 the `default` organization (the team,
                                       where every job lived before #154)
    <tenants>/<tenant_id>/jobs/        every other organization

`<tenants>` is `$ORBIT8_TENANTS_ROOT`, else `tenants/` beside the jobs
root (on Fly, /data/tenants). It is marked private, because for the
default organization it lies inside its project folder (/data), and its
agent must not walk into the other organizations' folders from there.

Job ids are unique across organizations, so a job id alone finds a job
for internal work (the runner) and for the operator, who sees every
organization. Everyone else's requests look only in their own
organization's root (`root_for`).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from ..tenancy import mark_private
from .accounts import DEFAULT_TENANT, TENANT_ID


class TenantRoots:
    def __init__(self, default_root: Path, tenants_dir: Optional[Path] = None):
        self.default_root = Path(default_root)
        configured = os.environ.get("ORBIT8_TENANTS_ROOT")
        self.tenants_dir = Path(
            tenants_dir or configured
            or self.default_root.resolve().parent / "tenants")

    def root_for(self, tenant_id: str, *, create: bool = True) -> Path:
        """The jobs root of an organization."""
        if tenant_id == DEFAULT_TENANT:
            return self.default_root
        if not TENANT_ID.match(tenant_id or ""):
            raise ValueError(f"invalid organization id {tenant_id!r}")
        root = self.tenants_dir / tenant_id / "jobs"
        if create and not root.is_dir():
            mark_private(self.tenants_dir)
            root.mkdir(parents=True, exist_ok=True)
        return root

    def roots(self) -> Dict[str, Path]:
        """Every organization's jobs root that exists."""
        out = {DEFAULT_TENANT: self.default_root}
        if self.tenants_dir.is_dir():
            for child in sorted(self.tenants_dir.iterdir()):
                if (child / "jobs").is_dir() and TENANT_ID.match(child.name):
                    out[child.name] = child / "jobs"
        return out

    def locate(self, job_id: str) -> Optional[Path]:
        """The jobs root holding `job_id`, in any organization, or None.
        For internal work and the operator: other requests use `root_for`."""
        found = self.owner(job_id)
        return self.roots()[found] if found else None

    def owner(self, job_id: str) -> Optional[str]:
        """The organization whose root holds `job_id`, or None."""
        for tenant_id, root in self.roots().items():
            if (root / job_id / "job.json").exists():
                return tenant_id
        return None
