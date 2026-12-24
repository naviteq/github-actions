#!/usr/bin/env python3
"""Read a scaffolded environment's var-file and decide how to stand it up.

The var-file arrives as JSON — `yq -o json` does the YAML, this does the
decisions, and the tests feed it JSON directly. → see docs/validate-oke.md

    yq -o json '.' terragrunt/demo/eu-frankfurt-1/oke/.boilerplate.yml > vars.json
    python3 .github/actions/environment-facts/environment_facts.py facts --var-file vars.json \\
        --environment-path terragrunt/demo/eu-frankfurt-1/oke
"""

from __future__ import annotations

import argparse
import ipaddress
import itertools
import json
import os
import re
import sys
from pathlib import Path

REVISION = re.compile(r'^(?P<lead>\s*project_repo_revision\s*=\s*)"(?P<value>[^"]*)"\s*$', re.MULTILINE)

PRIVATE_DNS = re.compile(r"\bprivate_dns\s*=\s*\{\s*enabled\s*=\s*(?P<enabled>[^\s}#]+)")
LOCALS = re.compile(r"^locals\s*\{\s*$", re.MULTILINE)
SUBNET_CIDRS = re.compile(r"^\s*subnet_cidrs\s*=\s*\{\s*$", re.MULTILINE)
SUBNET = re.compile(r'^\s*(?P<key>\w+)\s*=\s*"(?P<value>[^"]*)"')
CIDRSUBNET = re.compile(r"^\$\{cidrsubnet\(local\.oci_oke_vcn_cidr,\s*(?P<newbits>\d+),\s*(?P<netnum>\d+)\)\}$")
NO_PRIVATE_ENDPOINTS = {"private_dns": "false", "dns_listener_cidr": "", "load_balancer_cidr": ""}
NO_GOOGLE = {"project_id": "", "gke_mode": "", "cluster_prevent_destroy": "", "vpc_prevent_destroy": "",
             "public_endpoints": "", "predestroy_pvc_cleanup": "", "predestroy_lb_cleanup": "", "state_bucket": "",
             "pods_cidr": ""}

SOURCE_ITEM = re.compile(r'^(?P<indent> *)- +repoURL:')
VALUES_REF = re.compile(r'^\s*ref: +values\s*$')
# `[ \t]*$` and not `\s*$`: the line keeps its newline, and a greedy \s would eat it.
TARGET_REVISION = re.compile(r'^(?P<lead>[ \t]*targetRevision: +)"(?P<value>[^"]*)"[ \t]*$')


CLOUDS = ("oci", "aws", "ecs", "google")


def _flag(variables: dict, key: str, absent: bool) -> bool:
    """A var-file's boolean, or what the templates default it to when unset."""
    return bool(variables[key]) if key in variables else absent


def facts(variables: dict, environment_path: str, cloud: str = "oci") -> dict[str, str]:
    """What the workflow needs that is not in its own inputs."""
    if cloud not in CLOUDS:
        raise SystemExit(f"unknown cloud {cloud!r}; expected one of {', '.join(CLOUDS)}")

    missing = [key for key in ("region", "clusterName") if not variables.get(key)]
    if missing:
        raise SystemExit(f"the var-file records no {' and no '.join(missing)}")

    resolved = {
        "region": variables["region"],
        "cluster_name": variables["clusterName"],
        # Names the secrets and resources this environment owns, so a run can
        # scope a cleanup to its own. → docs/validate-eks.md
        "environment": variables.get("environment", ""),
        # The environment root, not the region: `global/` units sit beside the
        # region, and `run --all` only queues what it can see. → docs/validate-eks.md
        "apply_path": str(Path(environment_path).parent.parent),
        # The zone the environment publishes into, so a run can find the names
        # a client would use rather than the load balancer's own.
        "dns_zone": variables.get("domainZone", ""),
        # Names the subnet router's tier tag.
        "tier": variables.get("tier", ""),
    }
    resolved.update(NO_GOOGLE)
    resolved.update({"oci": _oci, "aws": _aws, "ecs": _ecs, "google": _google}[cloud](variables))
    resolved.update(_private_endpoints(environment_path, resolved["network_cidr"]) if cloud == "oci"
                    else NO_PRIVATE_ENDPOINTS)
    return resolved


def _private_endpoints(environment_path: str, vcn_cidr: str) -> dict[str, str]:
    """The subnets a private-DNS endpoint probe reaches, read from the stack file. → docs/validate-oke.md

    The listener sits in `workers` and the private load balancer in `pub_lb`. Both are empty when
    private DNS is off or a subnet cannot be read, so the grant checks skip rather than misjudge.
    """
    stack = Path(environment_path) / "terragrunt.stack.hcl"
    text = stack.read_text() if stack.is_file() else ""
    flag = PRIVATE_DNS.search(text)
    enabled = _literal(flag.group("enabled"), text) if flag else "false"
    if enabled is None:
        print(f"::warning title=Endpoint grants not checked::{stack}: private_dns.enabled is "
              f"{flag.group('enabled')}, neither true, false nor a local set to one", file=sys.stderr)
    if enabled != "true":
        return NO_PRIVATE_ENDPOINTS
    subnets = _subnet_cidrs(text)
    listener = _cidr(subnets.get("workers", ""), vcn_cidr)
    balancer = _cidr(subnets.get("pub_lb", ""), vcn_cidr)
    if not (listener and balancer):
        print(f"::warning title=Endpoint grants not checked::{stack}: subnet_cidrs.workers and pub_lb "
              "are not literal CIDRs or cidrsubnet(local.oci_oke_vcn_cidr, N, M)", file=sys.stderr)
        listener = balancer = ""
    return {"private_dns": "true", "dns_listener_cidr": listener, "load_balancer_cidr": balancer}


def _literal(value: str, text: str) -> str | None:
    """true or false, as written or through a `local.<name>` the stack's locals block sets; else None."""
    if value in ("true", "false"):
        return value
    name = value.removeprefix("local.")
    if name == value or not name.isidentifier():
        return None
    for block in LOCALS.finditer(text):
        for line in text[block.end():].splitlines():
            if line.strip() == "}" and not line.startswith(" "):
                break
            setting = re.match(rf"^\s*{name}\s*=\s*(true|false)\s*(#.*)?$", line)
            if setting:
                return setting.group(1)
    return None


def _subnet_cidrs(text: str) -> dict[str, str]:
    """The raw values of the stack file's subnet_cidrs block, by key."""
    opener = SUBNET_CIDRS.search(text)
    found: dict[str, str] = {}
    for line in text[opener.end():].splitlines() if opener else []:
        if line.strip() == "}":
            break
        if entry := SUBNET.match(line):
            found[entry.group("key")] = entry.group("value")
    return found


def _cidr(value: str, vcn_cidr: str) -> str:
    """A literal CIDR, or the template's cidrsubnet() of the VCN evaluated; empty when neither."""
    try:
        carve = CIDRSUBNET.match(value)
        if not carve:
            return str(ipaddress.ip_network(value))
        vcn = ipaddress.ip_network(vcn_cidr)
        subnets = vcn.subnets(new_prefix=vcn.prefixlen + int(carve.group("newbits")))
        return str(next(itertools.islice(subnets, int(carve.group("netnum")), None), ""))
    except ValueError:
        return ""


def _oci(variables: dict) -> dict[str, str]:
    public = _flag(variables, "controlPlaneIsPublic", absent=False)
    return {
        # The identity domain serving the token exchange is home-region-only.
        "home_region": variables.get("homeRegion") or variables["region"],
        "kube_endpoint": "PUBLIC_ENDPOINT" if public else "PRIVATE_ENDPOINT",
        # A private endpoint is only reachable from inside the tailnet.
        "needs_tailnet": "false" if public else "true",
        "tailscale_enabled": "true" if _flag(variables, "tailscaleEnabled", absent=False) else "false",
        # Matching kubectl to the cluster, rather than to whatever the runner
        # image happens to carry.
        "kubernetes_version": variables.get("kubernetesVersion", ""),
        # Where ESO reads its secrets from, so a failed run can ask OCI which
        # half of its ambiguous 404 it meant.
        "vault_ocid": variables.get("vaultOcid", ""),
        "vault_compartment_ocid": variables.get("vaultCompartmentOcid", ""),
        "compartment_name": variables.get("compartmentName", ""),
        # Where the teardown looks for what it failed to remove; empty when the
        # environment creates its own. → docs/validate-oke.md
        "compartment_ocid": variables.get("compartmentOcid", ""),
        "parent_compartment_ocid": variables.get("parentCompartmentOcid", ""),
        "network_cidr": variables.get("vcnCidr", ""),
        "predestroy_pvc_cleanup": "true" if _flag(variables, "predestroyPvcCleanupEnabled", absent=False) else "false",
    }


def _aws(variables: dict) -> dict[str, str]:
    """The EKS var-file records less than the OKE one. → docs/validate-eks.md"""
    # Absent is not false here: the cluster module defaults to a private-only
    # API server and the stack defaults the subnet router on. → NR-942
    public = _flag(variables, "controlPlaneIsPublic", absent=False)
    return {
        # No home region on AWS; STS is reached in the environment's own.
        "home_region": variables["region"],
        # EKS has no endpoint selector — one DNS name serves both.
        "kube_endpoint": "",
        "needs_tailnet": "false" if public else "true",
        "tailscale_enabled": "true" if _flag(variables, "tailscaleEnabled", absent=True) else "false",
        # Read from the cluster after the apply, not pinned here.
        "kubernetes_version": "",
        "vault_ocid": "",
        "vault_compartment_ocid": "",
        "compartment_name": "",
        "compartment_ocid": "",
        "parent_compartment_ocid": "",
        # The range a tailnet grant has to cover to reach the cluster.
        "network_cidr": variables.get("vpcCidr", ""),
        "predestroy_pvc_cleanup": "true" if _flag(variables, "predestroyPvcCleanupEnabled", absent=False) else "false",
    }


def _ecs(variables: dict) -> dict[str, str]:
    """ECS has no control plane of its own and no subnet router. → docs/validate-ecs.md"""
    return {
        "home_region": variables["region"],
        "kube_endpoint": "",
        # The ECS API is public and the stack's load balancer is internet-facing,
        # so nothing a run touches sits behind a tailnet.
        "needs_tailnet": "false",
        "tailscale_enabled": "false",
        "kubernetes_version": "",
        "vault_ocid": "",
        "vault_compartment_ocid": "",
        "compartment_name": "",
        "compartment_ocid": "",
        "parent_compartment_ocid": "",
        "network_cidr": "",
    }


def _google(variables: dict) -> dict[str, str]:
    """The API is reached through the GKE DNS endpoint, or its internal IP when private. → docs/validate-gke.md"""
    # Unlike EKS and OKE, the template defaults the API to public.
    public = _flag(variables, "controlPlaneIsPublic", absent=True)
    return {
        "home_region": variables["region"],
        "kube_endpoint": "",
        "needs_tailnet": "false" if public else "true",
        # The template defaults the subnet router on; it serves workloads, and a private API.
        "tailscale_enabled": "true" if _flag(variables, "tailscaleEnabled", absent=True) else "false",
        # Read from the cluster after the apply: the var-file usually says `latest`.
        "kubernetes_version": "",
        "vault_ocid": "",
        "vault_compartment_ocid": "",
        "compartment_name": "",
        "compartment_ocid": "",
        "parent_compartment_ocid": "",
        "network_cidr": variables.get("subnetCidr", ""),
        # The subnet router advertises it beside the node subnet; the services range is never routed.
        "pods_cidr": variables.get("podsCidr", ""),
        # The template keeps a stale projectId it ignores when it creates the project.
        "project_id": "" if _flag(variables, "createProject", absent=True) else variables.get("projectId", ""),
        "gke_mode": variables.get("gkeMode") or "standard",
        # run --all destroy keeps a prevent_destroy unit and its dependencies standing.
        "cluster_prevent_destroy": "true" if _flag(variables, "clusterPreventDestroy", absent=True) else "false",
        # Only production keeps its VPC, NAT address and router, and vpcPreventDestroy: false lets go of them.
        "vpc_prevent_destroy": "true" if variables.get("tier") == "production"
        and _flag(variables, "vpcPreventDestroy", absent=True) else "false",
        # Internal load balancers only, which a runner off the tailnet cannot probe.
        "public_endpoints": "true" if _flag(variables, "publicEndpoints", absent=False) else "false",
        # Off by default, and then the claims' disks outlive the destroy.
        "predestroy_pvc_cleanup": "true" if _flag(variables, "predestroyPvcCleanupEnabled", absent=False) else "false",
        # The hook that does both cleanups; off, it exits before either. On by default.
        "predestroy_lb_cleanup": "true" if _flag(variables, "predestroyLbCleanupEnabled", absent=True) else "false",
        # Where a killed run's .tflock objects are swept from before a destroy.
        "state_bucket": variables.get("stateBucket", ""),
    }


def summary(variables: dict, facts_: dict[str, str], environment_path: str, revision: str) -> str:
    lines = [
        f"### Validating `{environment_path}`",
        "",
        f"- cluster: `{facts_['cluster_name']}` in `{facts_['region']}`",
        # Off needs_tailnet, not kube_endpoint: only OKE has the latter, and
        # ECS has no control plane to describe at all.
        f"- network: {_network(facts_)}",
    ]
    if facts_.get("gke_mode"):
        lines.append(f"- GKE mode: `{facts_['gke_mode']}`")
    if revision:
        lines.append(f"- GitOps revision under test: `{revision}`")
    lines += [
        f"- catalog ref the tree was rendered from: `{variables.get('renderedFromRef') or 'unrecorded'}`",
        "",
        "| | version |",
        "|---|---|",
    ]
    for group in ("modulesVersions", "chartVersions"):
        for name, version in sorted((variables.get(group) or {}).items()):
            lines.append(f"| `{name}` | {version} |")
    return "\n".join(lines) + "\n"


def _network(facts_: dict[str, str]) -> str:
    if facts_["needs_tailnet"] == "true":
        return "private, reached over the tailnet"
    return "reached through the GKE DNS endpoint" if facts_.get("gke_mode") else "public"


def set_revision(text: str, revision: str, optional: bool = False) -> str:
    """Point the GitOps source at the branch under test, in the checkout only.

    `optional` accepts a stack that declares none: the GKE stack keeps the revision in the
    ApplicationSet alone. → docs/validate-gke.md
    """
    found = REVISION.findall(text)
    if optional and not found:
        return text
    if len(found) != 1:
        raise SystemExit(
            f"expected exactly one project_repo_revision, found {len(found)} — "
            "the environment is not shaped the way the templates emit it"
        )
    return REVISION.sub(lambda match: f'{match.group("lead")}"{revision}"', text)


def set_gitops_revision(text: str, revision: str) -> str:
    """Repoint the ApplicationSet's own copy of the same decision.

    The rendered manifest declares two sources and Argo CD resolves both at sync
    time, so the stack value alone leaves a branch run reading its day-2 values
    from `main`. → see docs/validate-eks.md
    """
    lines = text.splitlines(keepends=True)
    rewritten = 0
    for start, line in enumerate(lines):
        marker = SOURCE_ITEM.match(line)
        if not marker:
            continue
        # The item runs until something no deeper than its own dash, which is
        # either the next source or the end of the sources list.
        depth = len(marker.group("indent"))
        end = start + 1
        while end < len(lines):
            body = lines[end]
            if body.strip() and (len(body) - len(body.lstrip(" "))) <= depth:
                break
            end += 1
        item = lines[start:end]
        # `ref: values` is what makes a source the project repository: it is the
        # one the chart's valueFiles resolve `$values` against.
        if not any(VALUES_REF.match(one) for one in item):
            continue
        for offset, one in enumerate(item):
            replaced, count = TARGET_REVISION.subn(
                lambda match: f'{match.group("lead")}"{revision}"', one
            )
            if count:
                lines[start + offset] = replaced
                rewritten += count

    if rewritten != 1:
        raise SystemExit(
            f"expected exactly one project-repository targetRevision, found {rewritten} — "
            "the manifest is not shaped the way the templates render it"
        )
    return "".join(lines)


def _emit(pairs: dict[str, str]) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    handle = open(output, "a", encoding="utf-8") if output else sys.stdout
    try:
        for key, value in pairs.items():
            print(f"{key}={value}", file=handle)
    finally:
        if output:
            handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    fact = commands.add_parser("facts", help="emit the facts as step outputs")
    fact.add_argument("--var-file", required=True, help="the var-file as JSON")
    fact.add_argument("--environment-path", required=True)
    fact.add_argument("--cloud", default="oci", choices=CLOUDS, help="which cloud's var-file shape this is")
    fact.add_argument("--revision", default="", help="the GitOps revision under test")
    fact.add_argument("--summary", action="store_true", help="also write the job summary")

    revise = commands.add_parser("set-revision", help="rewrite project_repo_revision in place")
    revise.add_argument("--stack-file", required=True)
    revise.add_argument("--revision", required=True)
    revise.add_argument("--optional", action="store_true", help="leave a stack that declares no revision untouched")

    argo = commands.add_parser(
        "set-gitops-revision", help="rewrite the ApplicationSet's project-repository targetRevision in place"
    )
    argo.add_argument("--manifest", required=True, help="argo/<cluster>/cluster-services.yaml")
    argo.add_argument("--revision", required=True)

    args = parser.parse_args(argv)

    if args.command == "facts":
        variables = json.loads(Path(args.var_file).read_text())
        resolved = facts(variables, args.environment_path, args.cloud)
        _emit(resolved)
        if args.summary:
            text = summary(variables, resolved, args.environment_path, args.revision)
            target = os.environ.get("GITHUB_STEP_SUMMARY")
            if target:
                with open(target, "a", encoding="utf-8") as handle:
                    handle.write(text)
            else:
                print(text, end="")
        return 0

    if args.command == "set-gitops-revision":
        manifest = Path(args.manifest)
        manifest.write_text(set_gitops_revision(manifest.read_text(), args.revision))
        print(f"the project-repository source now tracks {args.revision} in {manifest}")
        return 0

    path = Path(args.stack_file)
    text = path.read_text()
    rewritten = set_revision(text, args.revision, args.optional)
    if rewritten == text and args.optional:
        print(f"{path} declares no project_repo_revision; the ApplicationSet carries it")
        return 0
    path.write_text(rewritten)
    print(f"project_repo_revision is now {args.revision} in {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
