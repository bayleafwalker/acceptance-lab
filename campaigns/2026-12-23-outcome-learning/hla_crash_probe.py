#!/usr/bin/env python3
"""Run Homelab Analytics' own approve route, kill it at one point, then retry once.

Usage: PYTHONPATH=<checkout> python hla_crash_probe.py   (needs that checkout's dependencies)

Each cell uses a fresh temporary control plane. The first process approves one
synthetic proposal and exits at the crash point; a second process approves it again.
The Home Assistant dispatcher is a stand-in that appends one line per release, so
nothing is contacted. Prints how many releases happened and where the proposal ended.
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

POINTS = ("none", "before-release", "after-release", "after-resolution")


def attempt(root: Path, point: str, action_id: str | None) -> dict:
    from fastapi.testclient import TestClient

    from apps.api.app import create_app
    from packages.domains.finance.pipelines.account_transaction_service import AccountTransactionService
    from packages.pipelines.transformation_service import TransformationService
    from packages.platform.action_proposals import ActionProposalRegistry
    from packages.storage.duckdb_store import DuckDBStore
    from packages.storage.ingestion_config import IngestionConfigRepository
    from packages.storage.run_metadata import RunMetadataRepository

    class Record:
        result = "success"

    class Dispatcher:
        async def resolve_approval(self, proposal, resolution):
            if point == "before-release":
                os._exit(73)
            with (root / "releases").open("a", encoding="utf-8") as log:
                log.write(resolution + "\n")
                log.flush()
                os.fsync(log.fileno())
            if point == "after-release":
                os._exit(73)
            return Record()

    approve = ActionProposalRegistry.approve

    def approve_then_exit(self, *args, **kwargs):
        result = approve(self, *args, **kwargs)
        if point == "after-resolution":
            os._exit(73)
        return result

    ActionProposalRegistry.approve = approve_then_exit
    client = TestClient(
        create_app(
            AccountTransactionService(
                landing_root=root / "landing",
                metadata_repository=RunMetadataRepository(root / "runs.db"),
            ),
            config_repository=IngestionConfigRepository(root / "config.db"),
            transformation_service=TransformationService(DuckDBStore.memory()),
            ha_action_dispatcher=Dispatcher(),
        )
    )
    if action_id is None:
        draft = client.post(
            "/api/ha/actions/proposals",
            json={"policy_id": "probe", "policy_name": "Probe", "verdict": "approval_required", "value": "1"},
        )
        draft.raise_for_status()
        action_id = draft.json()["action_id"]
        (root / "action").write_text(action_id, encoding="utf-8")
    status = client.post(f"/api/ha/actions/proposals/{action_id}/approve").status_code
    state = client.get(f"/api/ha/actions/proposals/{action_id}").json()["status"]
    return {"retry_http_status": status, "final_status": state}


def cell(point: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="hla-probe-") as directory:
        root = Path(directory)
        command = [sys.executable, __file__, "--attempt", directory]
        first = subprocess.run([*command, point], capture_output=True, text=True, timeout=120)
        expected = 0 if point == "none" else 73
        if first.returncode != expected:
            raise SystemExit(f"{point}: exit {first.returncode}, expected {expected}\n{first.stderr}")
        action_id = (root / "action").read_text(encoding="utf-8")
        retry = subprocess.run([*command, "none", action_id], capture_output=True, text=True, timeout=120)
        if retry.returncode:
            raise SystemExit(f"{point}: retry failed\n{retry.stderr}")
        log = root / "releases"
        releases = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
        return {"crash_point": point, "releases": releases, **json.loads(retry.stdout.splitlines()[-1])}


if __name__ == "__main__":
    if sys.argv[1:2] == ["--attempt"]:
        result = attempt(Path(sys.argv[2]), sys.argv[3], sys.argv[4] if len(sys.argv) > 4 else None)
        print(json.dumps(result))
    else:
        import apps

        print(f"probing {Path(next(iter(apps.__path__))).parent}", file=sys.stderr)
        print(json.dumps([cell(point) for point in POINTS], indent=2))
