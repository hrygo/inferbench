"""Unit tests for 4-tier physical GPU/NPU device attribution and PCIe/NUMA probing (Phase 1 A4/A8)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.device_attribution import (
    attribute_instance_devices,
    collect_smi_pid_device_map,
    probe_device_numa_nodes,
)
from inferbench.adapters.collectors.env_topology import probe_hardware_fabric
from inferbench.domain.topology import ContainerWorkload
from inferbench.ports.runner import CommandResult


class _FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], str] | None = None) -> None:
        self._responses = responses or {}

    def run(self, argv: Any, *, timeout_sec: float = 5.0, **_: Any) -> CommandResult:
        key = tuple(str(x) for x in argv)
        if key in self._responses:
            return CommandResult(argv=key, returncode=0, stdout=self._responses[key], stderr="")
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


class TestDeviceAttributionAndNuma(unittest.TestCase):
    def test_smi_tier1_rolls_up_child_worker_pids(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Parent listener PID 1000 -> child worker PIDs 1001, 1002
            for pid, ppid in ((1000, 1), (1001, 1000), (1002, 1000), (2000, 1)):
                pdir = root / "proc" / str(pid)
                pdir.mkdir(parents=True)
                (pdir / "stat").write_text(f"{pid} (python3) S {ppid} 0 0\n", encoding="utf-8")

            runner = _FakeRunner(
                {
                    ("nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits"): (
                        "0, GPU-AAA\n1, GPU-BBB\n4, GPU-EEE\n5, GPU-FFF\n"
                    ),
                    ("nvidia-smi", "--query-compute-apps=pid,gpu_uuid", "--format=csv,noheader,nounits"): (
                        "1001, GPU-EEE\n1002, GPU-FFF\n2000, GPU-AAA\n"
                    ),
                }
            )
            smi_map = collect_smi_pid_device_map(vendor="nvidia", runner=runner)
            devs, src = attribute_instance_devices(pid=1000, smi_pid_map=smi_map, fs_root=root)
            self.assertEqual(src, "smi")
            self.assertEqual(devs, (4, 5))

    def test_device_mount_tier2_parses_davinci_and_nvidia_paths(self) -> None:
        ctr = ContainerWorkload(
            container_id="abc123456789",
            allocated_devices=("/dev/davinci4", "/dev/davinci5", "/dev/davinci6", "/dev/davinci7"),
        )
        devs, src = attribute_instance_devices(pid=None, container=ctr)
        self.assertEqual(src, "device_mount")
        self.assertEqual(devs, (4, 5, 6, 7))

    def test_env_tier3_reads_proc_environ_whitelist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "proc" / "5555"
            pdir.mkdir(parents=True)
            (pdir / "environ").write_bytes(
                b"HIP_VISIBLE_DEVICES=4,5,6,7\x00API_SECRET=should-ignore\x00"
            )
            devs, src = attribute_instance_devices(pid=5555, fs_root=root)
            self.assertEqual(src, "env")
            self.assertEqual(devs, (4, 5, 6, 7))

    def test_k8s_limit_count_and_unknown_tier4_fail_closed(self) -> None:
        k8s_ctr = ContainerWorkload(
            container_id="k8s-ctr",
            allocated_devices=("k8s:nvidia.com/gpu:0", "k8s:nvidia.com/gpu:1"),
        )
        devs, src = attribute_instance_devices(pid=None, container=k8s_ctr)
        self.assertEqual(src, "k8s_limit_count")
        self.assertEqual(devs, ())

        devs2, src2 = attribute_instance_devices(pid=None, container=None)
        self.assertEqual(src2, "unknown")
        self.assertEqual(devs2, ())

    def test_numa_probing_reads_sysfs_and_never_modulo_guesses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "sys/devices/system/node").mkdir(parents=True)
            (root / "sys/devices/system/node/online").write_text("0-1\n", encoding="utf-8")

            # Without PCIe/SMI topo data, numa_node must stay None (no idx % 2 guess)
            fabric, _ = probe_hardware_fabric(
                vendor="hygon",
                arch="x86_64",
                card_count=8,
                fs_root=root,
            )
            self.assertEqual(fabric.numa_nodes, (0, 1))
            self.assertTrue(all(d.numa_node is None for d in fabric.devices))

            # With sysfs PCIe numa_node, read exact mapping
            for bdf, numa in (("0000:01:00.0", "0"), ("0000:81:00.0", "1")):
                d = root / "sys/bus/pci/devices" / bdf
                d.mkdir(parents=True)
                (d / "numa_node").write_text(f"{numa}\n", encoding="utf-8")
            numa_map = probe_device_numa_nodes(
                vendor="nvidia",
                card_count=2,
                fs_root=root,
                pci_bus_ids={0: "0000:01:00.0", 1: "0000:81:00.0"},
            )
            self.assertEqual(numa_map, {0: 0, 1: 1})

    def test_nvidia_topo_numa_handles_modern_gpu_numa_id_and_na_columns(self) -> None:
        modern_topo = (
            "\tGPU0\tGPU1\tGPU2\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
            "GPU0\tX\tNV18\tSYS\t0-31\t0\tN/A\n"
            "GPU1\tNV18\tX\tSYS\t32-63\t1\t2\n"
            "GPU2\tSYS\tSYS\tX\t0-31\tN/A\tN/A\n"
            "\n"
            "Legend:\n"
            "  NV# = Connection traversing a bonded set of # NVLinks\n"
        )
        runner = _FakeRunner({("nvidia-smi", "topo", "-m"): modern_topo})
        numa_map = probe_device_numa_nodes(vendor="nvidia", card_count=3, runner=runner)
        self.assertEqual(numa_map, {0: 0, 1: 1, 2: None})

        legacy_topo = (
            "        GPU0    GPU1    CPU Affinity    NUMA Affinity\n"
            "GPU0     X      PIX     0-15            0\n"
            "GPU1    PIX      X      16-31           1\n"
        )
        legacy_runner = _FakeRunner({("nvidia-smi", "topo", "-m"): legacy_topo})
        self.assertEqual(
            probe_device_numa_nodes(vendor="nvidia", card_count=2, runner=legacy_runner),
            {0: 0, 1: 1},
        )

    def test_interconnect_ignores_legend_on_pcie_nvidia_and_ascend(self) -> None:
        nvidia_pcie_topo = (
            "\tGPU0\tGPU1\tCPU Affinity\tNUMA Affinity\tGPU NUMA ID\n"
            "GPU0\tX\tPIX\t0-31\t0\tN/A\n"
            "GPU1\tPIX\tX\t0-31\t0\tN/A\n"
            "\n"
            "Legend:\n"
            "  NV# = Connection traversing a bonded set of # NVLinks\n"
        )
        fabric_nv_pcie, _ = probe_hardware_fabric(
            vendor="nvidia",
            arch="x86_64",
            card_count=2,
            runner=_FakeRunner({("nvidia-smi", "topo", "-m"): nvidia_pcie_topo}),
        )
        self.assertEqual(fabric_nv_pcie.interconnect, "pcie")

        ascend_pcie_topo = (
            "        NPU0    NPU1    CPU Affinity\n"
            "NPU0    X       PIX     0-31\n"
            "NPU1    PIX     X       0-31\n"
            "Legend:\n"
            "  HCCS = Connection traversing on-chip HCCS\n"
        )
        fabric_asc_pcie, _ = probe_hardware_fabric(
            vendor="ascend",
            arch="aarch64",
            card_count=2,
            runner=_FakeRunner({("npu-smi", "info", "-t", "topo"): ascend_pcie_topo}),
        )
        self.assertEqual(fabric_asc_pcie.interconnect, "pcie")

    def test_hygon_hcu_and_ascend_single_column_pid_and_numa_parity(self) -> None:
        hy_runner = _FakeRunner(
            {
                ("hy-smi", "--showpids"): (
                    "PID     PROCESS NAME    GPU\n"
                    "4201    vllm            HCU[0] HCU[1]\n"
                    "4202    sglang          GPU[2,3]\n"
                    "4203    python3         4\n"
                ),
                ("hy-smi", "--showtoponuma"): (
                    "HCU[0] : NUMA Node: 0\n"
                    "HCU[1] : NUMA Node: 1\n"
                ),
            }
        )
        self.assertEqual(
            collect_smi_pid_device_map(vendor="hygon", runner=hy_runner),
            {4201: (0, 1), 4202: (2, 3), 4203: (4,)},
        )
        self.assertEqual(
            probe_device_numa_nodes(vendor="hygon", card_count=2, runner=hy_runner),
            {0: 0, 1: 1},
        )
        ctr = ContainerWorkload(
            container_id="hcu-ctr",
            allocated_devices=("/dev/hcu0", "/dev/dcu1"),
        )
        devs, src = attribute_instance_devices(pid=None, container=ctr)
        self.assertEqual(src, "device_mount")
        self.assertEqual(devs, (0, 1))

        asc_runner = _FakeRunner(
            {
                ("npu-smi", "info"): (
                    "| NPU   Chip    | Process id    | Process name   |\n"
                    "| 0     0       | 3101          | vllm           |\n"
                    "| 1             | 3102          | mindie         |\n"
                )
            }
        )
        self.assertEqual(
            collect_smi_pid_device_map(vendor="ascend", runner=asc_runner),
            {3101: (0,), 3102: (1,)},
        )

    def test_proc_safe_env_uses_shared_whitelist_and_strips_secrets(self) -> None:
        from inferbench.adapters.collectors.device_attribution import read_proc_safe_env

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "proc" / "7777"
            pdir.mkdir(parents=True)
            (pdir / "environ").write_bytes(
                b"VLLM_DP_RANK=1\x00HCCL_WHITELIST_DISABLE=1\x00"
                b"VLLM_DP_API_TOKEN=secret\x00CUDA_VISIBLE_DEVICES=0,1\x00"
            )
            env = read_proc_safe_env(7777, fs_root=root)
            self.assertEqual(
                env,
                {
                    "VLLM_DP_RANK": "1",
                    "HCCL_WHITELIST_DISABLE": "1",
                    "CUDA_VISIBLE_DEVICES": "0,1",
                },
            )


if __name__ == "__main__":
    unittest.main()
