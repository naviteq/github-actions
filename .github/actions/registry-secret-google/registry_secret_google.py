#!/usr/bin/env python3
"""Make sure a Google environment's project holds naviteq-registry, with the catalog's own script.

It fetches the catalog at exactly CATALOG_SHA and runs `scripts/client-setup-google.sh
--registry-secret <ENVIRONMENT> --yes` from the current directory, the repository root. The script
reads the client pair from RUNESTRA_CLIENT_ID / RUNESTRA_CLIENT_SECRET, never from argv, creates the
secret when it is missing and leaves an existing one alone. The step fails exactly when the script
fails. It lives beside its action because the public mirror copies actions only.
→ docs/terragrunt-apply-fresh.md

    ENVIRONMENT=dev CATALOG_SHA=<40-hex> RUNESTRA_CLIENT_ID=... RUNESTRA_CLIENT_SECRET=... \\
        python3 .github/actions/registry-secret-google/registry_secret_google.py
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "state-backend"))
from state_backend import SHA_RE, fetch_catalog  # noqa: E402 - the sibling action owns the catalog fetch

TITLE = "Registry secret"
SCRIPT_PATH = "scripts/client-setup-google.sh"
ENVIRONMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
EXIT_FAILED, EXIT_USAGE = 1, 2


def error(message: str) -> None:
    print(f"::error title={TITLE}::{message}", flush=True)


def mask(value: str) -> None:
    """One add-mask per line: a workflow command ends at a newline, so the rest would print."""
    for line in value.splitlines():
        if line.strip():
            print(f"::add-mask::{line}", flush=True)


def summary(line: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as file:
            file.write(line + "\n")
    except OSError:
        pass


def run_script(script: Path, environment: str) -> int:
    """The script's exit status; its stdout and stderr are the step's own."""
    sys.stdout.flush()
    try:
        result = subprocess.run(["bash", str(script), "--registry-secret", environment, "--yes"],
                                stdin=subprocess.DEVNULL, env=dict(os.environ), check=False)
    except (OSError, subprocess.SubprocessError):
        error("client-setup-google.sh could not be started")
        return EXIT_FAILED
    return result.returncode if result.returncode >= 0 else EXIT_FAILED


def write(temp: Path) -> int:
    """Check the inputs, fetch the catalog and run its script; the script's status."""
    environment = os.environ.get("ENVIRONMENT", "")
    sha = os.environ.get("CATALOG_SHA", "")
    client_id = os.environ.get("RUNESTRA_CLIENT_ID", "")
    client_secret = os.environ.get("RUNESTRA_CLIENT_SECRET", "")
    mask(client_id)
    mask(client_secret)
    if not ENVIRONMENT_RE.match(environment):
        error("environment must be the environment's name under terragrunt/")
        return EXIT_FAILED
    if not SHA_RE.match(sha):
        error("catalog_sha must be the catalog commit as 40 lowercase hex characters")
        return EXIT_FAILED
    if not client_id or not client_secret:
        error("client_id and client_secret are both needed to write naviteq-registry; pass runestra_client_id and runestra_client_secret")
        return EXIT_FAILED
    catalog = Path(tempfile.mkdtemp(prefix="registry-secret-catalog-", dir=temp))
    try:
        if not fetch_catalog(sha, catalog):
            error(f"the catalog commit could not be fetched: {sha}")
            return EXIT_FAILED
        script = catalog / SCRIPT_PATH
        if not script.is_file():
            error(f"the catalog at {sha} has no {SCRIPT_PATH}")
            return EXIT_FAILED
        status = run_script(script, environment)
        if status == EXIT_USAGE:
            error(f"client-setup-google.sh at {sha} refused --registry-secret: a catalog that old predates it; "
                  "re-render the environment from a newer catalog")
        elif status != 0:
            error(f"naviteq-registry is not in place in the project of {environment}; the stack's iam unit fails without it")
        return status
    finally:
        shutil.rmtree(catalog, ignore_errors=True)


def main() -> int:
    summary("### Registry secret")
    temp = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir())
    status = EXIT_FAILED
    try:
        status = write(temp)
    except Exception:  # noqa: BLE001 - an unexpected error fails the step it could not finish
        error("the registry secret step stopped on an unexpected error")
    summary("naviteq-registry is in place." if status == 0 else f"The step failed with exit status {status}.")
    return status


if __name__ == "__main__":
    sys.exit(main())
