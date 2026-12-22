"""Discovery of non-Kubernetes Docker/containerd/Podman bridge inference containers.

Containers running in isolated bridge network namespaces are invisible to host
``psutil.net_connections`` (or appear only as ``docker-proxy``). This module
synthesizes candidate inference entries from ``ContainerWorkload`` metadata.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from inferbench.domain.topology import ContainerWorkload

_INFERENCE_IMAGE_OR_CMD_TOKENS = (
    "sglang",
    "vllm",
    "mindie",
    "trtllm",
    "tensorrt",
    "tritonserver",
    "text-generation",
    "ollama",
)


@dataclass(frozen=True)
class ContainerInferenceCandidate:
    """A non-K8s bridge container candidate for inference discovery."""

    container: ContainerWorkload
    primary_port: int
    extra_ports: tuple[int, ...]
    cmdline: tuple[str, ...]
    instance_id: str


def _looks_like_inference_container(container: ContainerWorkload, cmdline: Sequence[str]) -> bool:
    haystack = " ".join((container.name, container.image, *cmdline)).lower()
    return any(tok in haystack for tok in _INFERENCE_IMAGE_OR_CMD_TOKENS)


def _extract_container_ports(container: ContainerWorkload, watch_ports: Sequence[int]) -> tuple[int, tuple[int, ...]]:
    declared: list[int] = []
    for item in container.ports:
        raw_cp = item.get("container_port")
        try:
            cp = int(raw_cp)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if 1 <= cp <= 65535 and cp not in declared:
            declared.append(cp)
    if not declared:
        return 0, ()
    watch_set = set(watch_ports)
    primary = next((p for p in watch_ports if p in declared), declared[0])
    if primary not in watch_set and not declared:
        return 0, ()
    extras = tuple(sorted(p for p in declared if p != primary))
    return primary, extras


def discover_unmatched_container_instances(
    *,
    node_id: str,
    containers: Iterable[ContainerWorkload],
    matched_container_ids: set[str],
    matched_pids: set[int],
    watch_ports: Sequence[int],
) -> list[ContainerInferenceCandidate]:
    """Find running non-K8s containers that were not matched by host listening PIDs."""
    candidates: list[ContainerInferenceCandidate] = []
    for ctr in containers:
        if ctr.k8s_pod_name or ctr.k8s_namespace:
            continue
        if ctr.status and ctr.status.lower() != "running":
            continue
        if ctr.container_id in matched_container_ids:
            continue
        if ctr.pid and ctr.pid in matched_pids:
            continue
        raw_cmd = ctr.ext.get("cmdline")
        cmdline = tuple(str(x) for x in raw_cmd) if isinstance(raw_cmd, (list, tuple)) else ()
        if not _looks_like_inference_container(ctr, cmdline):
            continue
        primary_port, extra_ports = _extract_container_ports(ctr, watch_ports)
        if not primary_port:
            continue
        short_id = ctr.container_id[:12] if ctr.container_id else ctr.name
        candidates.append(
            ContainerInferenceCandidate(
                container=ctr,
                primary_port=primary_port,
                extra_ports=extra_ports,
                cmdline=cmdline or (ctr.name,),
                instance_id=f"{node_id}:{short_id}:{primary_port}",
            )
        )
    return candidates
