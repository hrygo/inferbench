"""End-to-end tests for non-invasive Hygon S0 driver, firmware, /dev/mkfd, topology, auditor, and warehouse ingestion."""

from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import inferbench
from inferbench.adapters.analysis.metadata_extractors import extract_s0_bundle_metadata
from inferbench.adapters.analysis.s0_auditor import S0Auditor
from inferbench.adapters.collectors import HygonCollector
from inferbench.adapters.collectors.hygon_driver_probe import (
    filter_modinfo_output,
    parse_hygon_driver_artifacts,
    probe_hygon_driver_summary,
    probe_hygon_fs_state,
)
from inferbench.adapters.collectors.inference_discovery import collect_node_topology
from inferbench.adapters.collectors.preflight_builder import build_readonly_preflight_tar
from inferbench.adapters.loadgen.external.native_addon import default_driver_version_probe
from inferbench.ports.runner import CommandResult


class _MapRunner:
    def __init__(self, responses: dict[tuple[str, ...], CommandResult | str]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        key = tuple(str(x) for x in argv)
        self.calls.append(key)
        if key in self._responses:
            val = self._responses[key]
            if isinstance(val, CommandResult):
                return val
            return CommandResult(argv=key, returncode=0, stdout=val, stderr="")
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


def _tar_bytes(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def _populate_synthetic_hygon_root(
    root: Path,
    *,
    with_kfd: bool = True,
    with_mkfd: bool = True,
    mkfd_regular_file: bool = False,
    sysfs_hycu_ver: str = "6.4.2",
) -> Path:
    (root / "dev").mkdir(parents=True, exist_ok=True)
    # Symlink to /dev/null exercises real os.stat + stat.S_ISCHR without root privileges
    if with_kfd:
        (root / "dev/kfd").symlink_to("/dev/null")
    if with_mkfd:
        if mkfd_regular_file:
            (root / "dev/mkfd").write_text("accidental-bind-mount-file", encoding="utf-8")
        else:
            (root / "dev/mkfd").symlink_to("/dev/null")
    if sysfs_hycu_ver:
        mod_dir = root / "sys/module/hycu"
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / "version").write_text(f"{sysfs_hycu_ver}\n", encoding="utf-8")
    vbios_nmz = root / "opt/hyhal/firmware/vbios/NMZ"
    vbios_nmz.mkdir(parents=True, exist_ok=True)
    (root / "opt/hyhal/version").write_text("2.1.0\n", encoding="utf-8")
    return root


def test_import_resolves_from_active_checkout() -> None:
    resolved = Path(inferbench.__file__).resolve()
    assert resolved.is_file()


def test_rpm_and_dpkg_fallback_and_modinfo_filtering(tmp_path: Path) -> None:
    raw_modinfo = (
        "filename:       /lib/modules/4.19.90-52.60.v2207.ky10.x86_64/extra/hycu.ko\n"
        "version:        6.3.30\n"
        "license:        GPL\n"
        "srcversion:     9F8E7D6C5B4A3210\n"
        "vermagic:       4.19.90-52.60.v2207.ky10.x86_64 SMP mod_unload modversions\n"
        "sig_id:         PKCS#7\n"
        "signer:         Internal Build Key\n"
        "sig_key:        AA:BB:CC:DD:EE:FF:00:11\n"
        "signature:      30:82:02:11:DE:AD:BE:EF\n"
    )
    filtered = filter_modinfo_output(raw_modinfo)
    assert "sig_key" not in filtered
    assert "signature" not in filtered
    assert "signer" not in filtered
    assert "vermagic: 4.19.90-52.60.v2207.ky10.x86_64 SMP mod_unload modversions" in filtered

    fs_root = _populate_synthetic_hygon_root(tmp_path / "kylin_root", sysfs_hycu_ver="6.3.30")
    fs_state = probe_hygon_fs_state(fs_root)
    assert fs_state["kfd"]["is_char_device"] is True
    assert fs_state["mkfd"]["is_char_device"] is True
    assert fs_state["vbios_families"] == ["NMZ"]
    assert fs_state["hyhal_paths"] == ["/opt/hyhal"]

    # Case A: Kylin V10 RPM rock-6.3.30-V1.4.1a -> DTK 26.04 ready, DTK 26.10 NOT ready
    parsed_rpm = parse_hygon_driver_artifacts(
        packages_out="hyhal-2.0.1.x86_64\nrock-6.3.30-V1.4.1a.x86_64\n",
        hy_smi_driver_out="hy-smi version: 1.4.0\n",
        used_showdriver_flag=False,
        hy_smi_fw_out="HCU[0] : VBIOS version: z.6.312.002400Q.998006\n",
        modinfo_out=raw_modinfo,
        modinfo_module="hycu",
        fs_state=fs_state,
    )
    assert parsed_rpm["driver_version"] == "rock-6.3.30-V1.4.1a"
    assert parsed_rpm["driver_core_version"] == "6.3.30"
    assert parsed_rpm["firmware_version"] == "z.6.312.002400Q.998006"
    assert parsed_rpm["dtk2604_ready"] is True
    assert parsed_rpm["dtk2610_ready"] is False

    # Case B: Ubuntu DPKG fallback + hydcu legacy fallback when rpm & modinfo hycu return non-zero
    dpkg_fmt = "${Package}\t${Version}\t${Status}\n"
    runner = _MapRunner(
        {
            ("hy-smi", "--showdriverversion"): CommandResult(
                argv=("hy-smi", "--showdriverversion"), returncode=1, stdout="", stderr="unsupported flag"
            ),
            ("hy-smi", "--version"): "hy-smi tool version: 1.2.0\n",
            ("hy-smi", "--showfwinfo"): CommandResult(
                argv=("hy-smi", "--showfwinfo"), returncode=1, stdout="", stderr="unsupported"
            ),
            ("hy-smi", "--showvbios"): "HCU[0] : VBIOS: z.6.402.001000Q.998112\n",
            ("modinfo", "hycu"): CommandResult(
                argv=("modinfo", "hycu"), returncode=1, stdout="", stderr="modinfo: ERROR: Module hycu not found."
            ),
            ("modinfo", "hydcu"): "version: 6.2.35\nvermagic: 5.15.0-25-generic SMP mod_unload\n",
            ("rpm", "-qa", "rock*", "z-rock*", "hyhal*", "dtk*"): CommandResult(
                argv=("rpm",), returncode=127, stdout="", stderr="rpm: not found"
            ),
            ("dpkg-query", "-W", f"-f={dpkg_fmt}", "rock*", "z-rock*", "hyhal*", "dtk*"): (
                "rock\t6.4.2-V2.1.0\tinstall ok installed\n"
            ),
        }
    )
    fs_ubuntu = _populate_synthetic_hygon_root(tmp_path / "ubuntu_root", sysfs_hycu_ver="")
    summary = probe_hygon_driver_summary(runner, fs_root=fs_ubuntu, cache_ttl_sec=0.0)
    # Note: tool version "1.2.0" was NOT confused for driver_version; dpkg rock-6.4.2-V2.1.0 won!
    assert summary["driver_version"] == "rock-6.4.2-V2.1.0"
    assert summary["driver_core_version"] == "6.4.2"
    assert summary["firmware_version"] == "z.6.402.001000Q.998112"
    assert summary["kernel_module"] == "hydcu"
    assert summary["mkfd_char_dev"] is True
    assert summary["dtk2604_ready"] is True
    assert summary["dtk2610_ready"] is True
    assert default_driver_version_probe("hygon", runner) == "rock-6.4.2-V2.1.0"


def test_preflight_tar_topology_ext_s0_auditor_and_warehouse_e2e(tmp_path: Path) -> None:
    # 1. Host with rock-6.4.2-V2.1.0 but MISSING /dev/mkfd (accidental regular file instead of char dev)
    #    and mismatched modinfo vermagic -> S0Auditor must flag both!
    bad_root = _populate_synthetic_hygon_root(
        tmp_path / "bad_host",
        with_kfd=True,
        with_mkfd=True,
        mkfd_regular_file=True,
        sysfs_hycu_ver="6.4.2",
    )
    runner_bad = _MapRunner(
        {
            ("uname", "-a"): "Linux secret-internal-host01 4.19.90-52.60.v2207.ky10.x86_64 #3 SMP x86_64 GNU/Linux\n",
            ("cat", "/proc/cmdline"): "BOOT_IMAGE=/vmlinuz iommu=pt quiet\n",
            ("lscpu",): "CPU(s): 256\nVendor ID: HygonGenuine\nModel name: Hygon C86-4G (OPN:7490)\n",
            ("free", "-b"): "              total        used        free\nMem:    1617500024832 1000 2000\n",
            ("hy-smi",): "0  36.0C  210.0W  auto  800.0W  84%  0.0%  0.0%  0.0%  Normal\n",
            ("hy-smi", "--showmeminfo", "vram"): (
                "HCU[0] : vram Total Memory (MiB): 147440\nHCU[1] : vram Total Memory (MiB): 147440\n"
            ),
            ("hy-smi", "--showtopo"): "HCU[0] : (Topology) Numa Node 3\nHCU[1] : (Topology) Numa Node 0\nHSW\n",
            ("hy-smi", "--showdriverversion"): "Driver Version: 6.4.2-V2.1.0 Bearer sk_secret_token_abcdef123456\n",
            ("hy-smi", "--showfwinfo"): "HCU[0] : VBIOS version: z.6.402.001000Q.998112\n",
            ("modinfo", "hycu"): (
                "filename: /lib/modules/4.19.90-89.11.v2401.ky10.x86_64/extra/hycu.ko\n"
                "version: 6.4.2\n"
                "vermagic: 4.19.90-89.11.v2401.ky10.x86_64 SMP mod_unload modversions\n"
                "signature: DE:AD:BE:EF\n"
            ),
            ("rpm", "-qa", "rock*", "z-rock*", "hyhal*", "dtk*"): "rock-6.4.2-V2.1.0.x86_64\n",
        }
    )

    bad_tar = build_readonly_preflight_tar(
        node_id="hg-231",
        vendor="hygon",
        runner=runner_bad,
        output_dir=tmp_path / "out_bad",
        fs_root=bad_root,
        hy_smi_bin="hy-smi",
    )
    with tarfile.open(bad_tar, "r:gz") as tar:
        names = set(tar.getnames())
        for expected in (
            "hg-231_raw/hy_smi_driver.txt",
            "hg-231_raw/hy_smi_firmware.txt",
            "hg-231_raw/hygon_modinfo.txt",
            "hg-231_raw/hygon_packages.txt",
            "hg-231_raw/hygon_host_driver.json",
        ):
            assert expected in names
        drv_txt = tar.extractfile("hg-231_raw/hy_smi_driver.txt").read().decode("utf-8")  # type: ignore[union-attr]
        assert "sk_secret_token_abcdef123456" not in drv_txt
        assert "***REDACTED***" in drv_txt
        mod_txt = tar.extractfile("hg-231_raw/hygon_modinfo.txt").read().decode("utf-8")  # type: ignore[union-attr]
        assert "DE:AD:BE:EF" not in mod_txt

    auditor = S0Auditor()
    bad_audit = auditor.audit_preflight_tar(bad_tar)
    assert bad_audit["status"] == "FAIL"
    assert bad_audit["driver_audit"]["driver_version"] == "rock-6.4.2-V2.1.0"
    assert bad_audit["driver_audit"]["kfd_char_dev"] is True
    assert bad_audit["driver_audit"]["mkfd_char_dev"] is False
    assert bad_audit["driver_audit"]["dtk2610_ready"] is False
    assert any("vermagic" in r for r in bad_audit["redlines"])
    assert any("/dev/mkfd" in w for w in bad_audit["warnings"])
    rendered_md = auditor.render_markdown(bad_audit)
    assert "海光驱动与 DTK 兼容性审计" in rendered_md
    assert "rock-6.4.2-V2.1.0" in rendered_md

    # 2. Healthy DTK 26.10 host -> topology snapshot ext["host_driver"] deterministic + warehouse ingest E2E
    good_root = _populate_synthetic_hygon_root(
        tmp_path / "good_host",
        with_kfd=True,
        with_mkfd=True,
        mkfd_regular_file=False,
        sysfs_hycu_ver="6.4.2",
    )
    runner_good = _MapRunner(
        {
            ("uname", "-a"): "Linux internal-hygon-node01 4.19.90-89.11.v2401.ky10.x86_64 #1 SMP x86_64 GNU/Linux\n",
            ("cat", "/proc/cmdline"): "BOOT_IMAGE=/vmlinuz iommu=pt quiet\n",
            ("lscpu",): "CPU(s): 256\nVendor ID: HygonGenuine\nModel name: Hygon C86-4G (OPN:7490)\n",
            ("free", "-b"): "              total        used        free\nMem:    1617500024832 1000 2000\n",
            ("hy-smi",): "0  36.0C  210.0W  auto  800.0W  84%  0.0%  0.0%  0.0%  Normal\n",
            ("hy-smi", "--showmeminfo", "vram"): (
                "HCU[0] : vram Total Memory (MiB): 147440\nHCU[1] : vram Total Memory (MiB): 147440\n"
            ),
            ("hy-smi", "--showtopo"): "HCU[0] : (Topology) Numa Node 3\nHCU[1] : (Topology) Numa Node 0\nHSW\n",
            ("hy-smi", "--showdriverversion"): "Driver Version: 6.4.2\n",
            ("hy-smi", "--showfwinfo"): "HCU[0] : VBIOS version: z.6.402.001000Q.998112\n",
            ("modinfo", "hycu"): (
                "filename: /lib/modules/4.19.90-89.11.v2401.ky10.x86_64/extra/hycu.ko\n"
                "version: 6.4.2\n"
                "vermagic: 4.19.90-89.11.v2401.ky10.x86_64 SMP mod_unload modversions\n"
            ),
            ("rpm", "-qa", "rock*", "z-rock*", "hyhal*", "dtk*"): "rock-6.4.2-V2.1.0.x86_64\n",
        }
    )

    snap1 = collect_node_topology(
        node_id="HG-230",
        host_ip="10.0.0.1",
        vendor="hygon",
        runner=runner_good,
        process_entries=[],
        fs_root=good_root,
    )
    snap2 = collect_node_topology(
        node_id="HG-230",
        host_ip="10.0.0.1",
        vendor="hygon",
        runner=runner_good,
        process_entries=[],
        fs_root=good_root,
    )
    assert snap1.fingerprint == snap2.fingerprint
    assert snap1.ext["host_driver"]["driver_version"] == "rock-6.4.2-V2.1.0"
    assert snap1.ext["host_driver"]["firmware_version"] == "z.6.402.001000Q.998112"
    assert snap1.ext["host_driver"]["mkfd_char_dev"] is True
    assert snap1.ext["host_driver"]["dtk2610_ready"] is True

    good_tar = HygonCollector(runner_good, driver_bin="hy-smi").preflight(
        node_id="hg-230",
        output_dir=tmp_path / "out_good",
        fs_root=good_root,
    )
    good_audit = auditor.audit_preflight_tar(good_tar)
    assert good_audit["status"] == "PASS"
    assert good_audit["redlines"] == []
    assert good_audit["driver_audit"]["dtk2610_ready"] is True

    # Direct extract_s0_bundle_metadata check (must NOT leak internal-hygon-node01 hostname!)
    with tarfile.open(good_tar, "r:gz") as tar:
        extracted_texts = {
            m.name: tar.extractfile(m).read().decode("utf-8")  # type: ignore[union-attr]
            for m in tar.getmembers()
            if m.isfile()
        }
    meta = extract_s0_bundle_metadata(extracted_texts, good_tar.name)
    meta_str = json.dumps(meta)
    assert "internal-hygon-node01" not in meta_str
    assert meta["hw_observation"]["server_code"] == "HG-230"
    assert meta["hw_observation"]["kernel_version"] == "4.19.90-89.11.v2401.ky10.x86_64"
    assert meta["hw_observation"]["driver_version"] == "rock-6.4.2-V2.1.0"
    assert meta["hw_observation"]["firmware_version"] == "z.6.402.001000Q.998112"
    assert meta["hw_observation"]["card_count"] == 2
    assert meta["hw_observation"]["vram_per_card_gb"] == 144.0

    # End-to-end warehouse CLI ingest check -> hw_observations.driver_version & firmware_version populated!
    perf_bytes = json.dumps(
        {
            "schema": "cluster-perf-bench.raw.v1",
            "engine": "sglang",
            "model": "Muse-Glimmer-1.5-30B",
            "stages": [
                {
                    "stage_name": "s1",
                    "concurrency": 1,
                    "ok_count": 8,
                    "total_count": 8,
                    "wall_sec": 1.0,
                    "agg_output_tps": 42.0,
                }
            ],
        }
    ).encode("utf-8")
    outer_bundle = _tar_bytes(
        tmp_path / "campaign_bundle.tar.gz",
        {
            "exp_r1/arm_a/hg-230_raw.tar.gz": good_tar.read_bytes(),
            "exp_r1/arm_a/perf_HG-230_short.json": perf_bytes,
        },
    )
    db_path = tmp_path / "wh.db"
    ev_root = tmp_path / "evidence"
    ing = subprocess.run(
        [
            sys.executable,
            "-m",
            "inferbench.interfaces.cli.main",
            "warehouse",
            "ingest",
            "--db",
            str(db_path),
            "--evidence-root",
            str(ev_root),
            "--archive",
            str(outer_bundle),
            "--work-dir",
            str(tmp_path / "work"),
            "--batch-id",
            "b-hygon-drv-1",
            "--campaign-id",
            "EXP-HYGON-DRV",
            "--week-code",
            "2027-W01",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ing.returncode == 0, ing.stderr + ing.stdout

    conn = sqlite3.connect(db_path)
    row = conn.execute(
        "SELECT server_code, kernel_version, driver_version, firmware_version, card_count, vram_per_card_gb "
        "FROM hw_observations WHERE server_code = 'HG-230'"
    ).fetchone()
    conn.close()
    assert row == (
        "HG-230",
        "4.19.90-89.11.v2401.ky10.x86_64",
        "rock-6.4.2-V2.1.0",
        "z.6.402.001000Q.998112",
        2,
        144.0,
    )
