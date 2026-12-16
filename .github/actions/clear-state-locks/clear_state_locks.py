#!/usr/bin/env python3
"""Delete the OpenTofu state locks a killed run left behind under one environment's state prefix.

Best effort: every path exits 0 and a refused call only warns. A run that is killed outright never
releases its S3 native lock, so the next run fails every unit on `Error acquiring the state lock`.
On AWS the sweep covers the regional state bucket and the global one, where units under `global/` keep
their state; on OCI (CLOUD=oci) it covers the connection's one bucket through the S3-compatible
endpoint with the state Customer Secret Key; on Google (CLOUD=google) it covers GOOGLE_STATE_BUCKET through the authenticated
gcloud. All stay under the prefix of the working directory. It is safe only where nothing else can
hold a lock on that prefix. The CLI's output is captured and never printed, except gcloud's `ERROR:` line
for a refused GCS listing. It lives beside its
action because the public mirror copies actions only. → docs/terragrunt-apply-fresh.md

    WORKING_DIRECTORY=terragrunt/dev AWS_REGION=eu-central-1 \\
        python3 .github/actions/clear-state-locks/clear_state_locks.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

AWS_TIMEOUT = 120
GLOBAL_REGION = "us-east-1"
PAGE_SIZE = "1000"
OCI_DEFAULT_REGION = "us-ashburn-1"
LOCK_QUERY = "{keys: Contents[?ends_with(Key, '.tflock')].Key, next: NextToken}"


class Refused(Exception):
    """An AWS call that failed for a reason other than a missing bucket."""


def warn(reason: str, title: str = "clear-state-locks") -> None:
    print(f"::warning title={title}::{reason}", flush=True)


def summary(line: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as file:
            file.write(line + "\n")
    except OSError:
        pass


def report(line: str) -> None:
    print(line, flush=True)
    summary(line)


def state_prefix(working_directory: str) -> str | None:
    """`terragrunt/<path from the repository root>/`, the `key` rule of helpers/aws.hcl."""
    parts = [part for part in working_directory.strip().split("/") if part and part != "."]
    if not parts or working_directory.strip().startswith("/") or ".." in parts:
        return None
    return "terragrunt/" + "/".join(parts) + "/"


def aws(args: list[str], endpoint: str = "") -> subprocess.CompletedProcess | None:
    """Run an AWS CLI call with its output captured; None when the CLI did not run."""
    if endpoint:
        args = [*args, "--endpoint-url", endpoint]
    try:
        return subprocess.run(
            ["aws", *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=AWS_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def gcloud(args: list[str]) -> subprocess.CompletedProcess | None:
    """Run a gcloud call with its output captured; None when the CLI did not run."""
    try:
        return subprocess.run(
            ["gcloud", *args],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=AWS_TIMEOUT, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def account() -> str | None:
    result = aws(["sts", "get-caller-identity", "--query", "Account", "--output", "text"])
    if result is None or result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value if value.isdigit() else None


def list_locks(bucket: str, region: str, prefix: str, endpoint: str = "") -> list[str] | None:
    """Every `.tflock` key under the prefix, page by page; None when the bucket does not exist."""
    keys: list[str] = []
    token = ""
    while True:
        args = ["s3api", "list-objects-v2", "--bucket", bucket, "--prefix", prefix, "--region", region,
                "--query", LOCK_QUERY, "--max-items", PAGE_SIZE, "--output", "json"]
        if token:
            args += ["--starting-token", token]
        result = aws(args, endpoint)
        if result is not None and result.returncode != 0 and "NoSuchBucket" in result.stderr:
            return None
        if result is None or result.returncode != 0:
            raise Refused(f"could not list {bucket}")
        try:
            page = json.loads(result.stdout)
        except ValueError as error:
            raise Refused(f"could not read the listing of {bucket}") from error
        keys += [key for key in page.get("keys") or [] if isinstance(key, str) and key.startswith(prefix) and key.endswith(".tflock")]
        token = page.get("next") or ""
        if not isinstance(token, str) or not token:
            return keys


def delete(bucket: str, region: str, key: str, endpoint: str = "") -> bool:
    result = aws(["s3api", "delete-object", "--bucket", bucket, "--key", key, "--region", region], endpoint)
    return result is not None and result.returncode == 0


def list_gcs_locks(bucket: str, prefix: str) -> list[str] | None:
    """Every `.tflock` key under the prefix; None when the bucket does not exist."""
    result = gcloud(["storage", "ls", f"gs://{bucket}/{prefix}**.tflock"])
    if result is not None and result.returncode != 0:
        if "matched no objects" in result.stderr:
            return []
        if "not found: 404" in result.stderr:
            return None
    if result is None or result.returncode != 0:
        reason = next((line.strip() for line in (result.stderr if result else "").splitlines()
                       if line.startswith("ERROR:")), "")
        raise Refused(f"could not list {bucket}" + (f": {reason}" if reason else ""))
    root = f"gs://{bucket}/"
    keys = [line.strip()[len(root):] for line in result.stdout.splitlines() if line.strip().startswith(root)]
    return [key for key in keys if key.startswith(prefix) and key.endswith(".tflock")]


def delete_gcs(bucket: str, key: str) -> bool:
    result = gcloud(["storage", "rm", f"gs://{bucket}/{key}"])
    return result is not None and result.returncode == 0


def sweep(bucket: str, region: str, prefix: str, endpoint: str = "", required: bool = False,
          google: bool = False) -> tuple[int, int] | None:
    """Delete the bucket's locks under the prefix; returns (found, removed), None after a warning. A missing `required` bucket warns."""
    try:
        listed = list_gcs_locks(bucket, prefix) if google else list_locks(bucket, region, prefix, endpoint)
    except Refused as error:
        warn(f"Stale state locks were not cleared: {error}")
        return None
    if listed is None and required:
        warn(f"Stale state locks were not cleared: bucket {bucket} does not exist")
        return None
    keys = listed or []
    removed = 0
    for key in keys:
        if delete_gcs(bucket, key) if google else delete(bucket, region, key, endpoint):
            removed += 1
            warn(f"{key} removed. No other run of this environment can hold one.", title="Stale state lock")
        else:
            warn(f"Stale state lock {key} in {bucket} could not be deleted")
    return len(keys), removed


def main_oci(prefix: str) -> None:
    """The connection's state bucket, `OCI_STATE_BUCKET` in `OCI_STATE_BUCKET_REGION` as oci.hcl reads them."""
    namespace = os.environ.get("OCI_NAMESPACE", "").strip()
    if not namespace or not os.environ.get("AWS_ACCESS_KEY_ID") or not os.environ.get("AWS_SECRET_ACCESS_KEY"):
        warn("Stale state locks were not cleared: no OCI namespace or no state key")
        return
    region = os.environ.get("OCI_STATE_BUCKET_REGION", "").strip() or OCI_DEFAULT_REGION
    bucket = os.environ.get("OCI_STATE_BUCKET", "").strip()
    if not bucket:
        warn("Stale state locks were not cleared: no OCI state bucket (OCI_STATE_BUCKET)")
        return
    endpoint = f"https://{namespace}.compat.objectstorage.{region}.oraclecloud.com"
    swept = sweep(bucket, region, prefix, endpoint, required=True)
    if swept is None:
        return
    found, removed = swept
    if found:
        report(f"{removed} stale state locks removed under {prefix}.")
    else:
        report(f"No state lock is held under {prefix}.")


def main_google(prefix: str) -> None:
    """`GOOGLE_STATE_BUCKET`, read with the credential gcloud already holds."""
    bucket = os.environ.get("GOOGLE_STATE_BUCKET", "").strip()
    if not bucket:
        warn("Stale state locks were not cleared: no Google state bucket (google_state_bucket)")
        return
    swept = sweep(bucket, "", prefix, required=True, google=True)
    if swept is None:
        return
    found, removed = swept
    if found:
        report(f"{removed} stale state locks removed under {prefix}.")
    else:
        report(f"No state lock is held under {prefix}.")


def main() -> int:
    working_directory = os.environ.get("WORKING_DIRECTORY", "")
    region = os.environ.get("AWS_REGION", "").strip()
    try:
        prefix = state_prefix(working_directory)
        if prefix is None:
            warn("Stale state locks were not cleared: no working directory")
            return 0
        if os.environ.get("CLOUD", "").strip() == "oci":
            main_oci(prefix)
            return 0
        if os.environ.get("CLOUD", "").strip() == "google":
            main_google(prefix)
            return 0
        if not region:
            warn("Stale state locks were not cleared: no AWS region")
            return 0
        owner = account()
        if owner is None:
            warn("Stale state locks were not cleared: could not read the AWS account")
            return 0
        found, removed = sweep(f"{owner}-{region}-terraform-states", region, prefix) or (0, 0)
        found_global, removed_global = sweep(f"{owner}-global-terraform-states", GLOBAL_REGION, prefix) or (0, 0)
        if found + found_global:
            report(f"{removed + removed_global} stale state locks removed under {prefix}.")
        else:
            report(f"No state lock is held under {prefix}.")
    except Exception:  # noqa: BLE001 - best effort, never fail the run
        warn("Stale state locks were not cleared: unexpected error")
    return 0


if __name__ == "__main__":
    sys.exit(main())
