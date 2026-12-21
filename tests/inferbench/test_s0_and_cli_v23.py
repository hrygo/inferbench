"""Unit and CLI tests for v2.3 S0 metadata extraction and warehouse operations CLI."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

from inferbench.adapters.analysis.metadata_extractors import extract_s0_bundle_metadata


def _tar_files(path: Path, files: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_extract_s0_bundle_metadata_parses_hw_os_vram_numa_and_cmdline() -> None:
    files = {
        "raw/01_host_os.txt": (
            "ts=2026-12-16T12:14:24+08:00\n"
            "host=internal-node-05\n"
            "uname=Linux internal-node-05 4.19.90-52.60.v2207.ky10.x86_64 #3 SMP x86_64 GNU/Linux\n"
            'PRETTY_NAME="Kylin Linux Advanced Server V10 (Lance)"\n'
            "--- nproc / free ---\n"
            "256\n"
            "              total        used        free\n"
            "Mem:    1617500024832 88055070720 1040402046976\n"
        ),
        "raw/02_numa_cgroup.txt": "厂商 ID： HygonGenuine\n型号名称： Hygon C86-4G (OPN:7490)\n",
        "raw/04_dcu_hysmi.txt": (
            "HCU[0] : vram Total Memory (MiB): 147440\n"
            "HCU[1] : vram Total Memory (MiB): 147440\n"
            "HCU[1]    HSW       None\n"
            "HCU[0] : (Topology) Numa Node 3\n"
            "HCU[1] : (Topology) Numa Node 0\n"
        ),
        "raw/06_proc_1_pid317113.txt": (
            "=== PID 317113 ===\n"
            "--- cmdline ---\n"
            "python -m sglang.launch_server --model-path /models/Qwen3.6 --served-model-name Qwen3.6-35B-A3B "
            "--host 10.20.30.40 --port 8000 --tp-size 4 --kv-cache-dtype fp8_e4m3 --api-key supersecret123\n"
            "--- env ---\n"
            "SECRET=should_not_appear\n"
        ),
        "raw/07_versions_pid317113.txt": "python 3.12.3\ntorch 2.6.0\nsglang 0.5.18\n",
    }
    meta = extract_s0_bundle_metadata(files, "hg-05_raw.tar.gz")
    serialized = json.dumps(meta)
    assert "10.20.30.40" not in serialized
    assert "supersecret123" not in serialized
    assert "should_not_appear" not in serialized
    assert "internal-node-05" not in serialized

    hw = meta["hw_observation"]
    assert hw["server_code"] == "HG-05"
    assert hw["observed_vendor"] == "hygon"
    assert hw["os_release"] == "Kylin Linux Advanced Server V10 (Lance)"
    assert hw["kernel_version"] == "4.19.90-52.60.v2207.ky10.x86_64"
    assert hw["cpu_cores"] == 256
    assert hw["cpu_model"] == "Hygon C86-4G (OPN:7490)"
    assert hw["ram_gb"] == 1506.4
    assert hw["card_count"] == 2
    assert hw["vram_per_card_gb"] == 144.0
    assert hw["total_vram_gb"] == 288.0
    assert hw["interconnect_type"] == "HSW"
    assert hw["topology_json"] == {"numa_node": {"HCU0": 3, "HCU1": 0}}

    cfg = meta["config"]
    assert cfg["served_model_name"] == "Qwen3.6-35B-A3B"
    assert cfg["tp_size"] == 4
    assert cfg["kv_cache_dtype"] == "fp8_e4m3"
    assert "--host=[REDACTED]" in cfg["argv_sanitized_json"]
    assert "--api-key=[REDACTED]" in cfg["argv_sanitized_json"]

    stk = meta["stack"]
    assert stk["engine_name"] == "sglang"
    assert stk["engine_version"] == "0.5.18"
    assert stk["python_version"] == "3.12.3"
    assert stk["torch_version"] == "2.6.0"


def test_warehouse_cli_ingest_analyze_campaign_and_inspect(tmp_path: Path) -> None:
    db_path = tmp_path / "wh.db"
    ev_root = tmp_path / "evidence"
    s0_inner = _tar_files(
        tmp_path / "hg-05_raw.tar.gz",
        {
            "raw/01_host_os.txt": (
                "ts=2026-12-16T12:14:24+08:00\n"
                'PRETTY_NAME="Kylin Linux V10"\n'
                "uname=Linux host-a 4.19.90 x86_64\n"
                "--- nproc / free ---\n256\nMem: 1617500024832 0 0\n"
            ).encode(),
            "raw/02_numa_cgroup.txt": "厂商 ID： HygonGenuine\n型号名称： Hygon C86-4G\n".encode(),
            "raw/04_dcu_hysmi.txt": (
                b"HCU[0] : vram Total Memory (MiB): 147440\nHCU[1] : vram Total Memory (MiB): 147440\nHSW\n"
            ),
            "raw/06_proc_1_pid1.txt": (
                b"--- cmdline ---\npython -m sglang.launch_server --model-path /m/Q --served-model-name Q --tp-size 2 --host 10.1.2.3\n"
            ),
        },
    )
    perf_bytes = json.dumps(
        {
            "schema": "cluster-perf-bench.raw.v1",
            "engine": "sglang",
            "model": "Q",
            "stages": [{"stage_name": "s1", "concurrency": 1, "ok_count": 8, "total_count": 8, "wall_sec": 1.0, "agg_output_tps": 20.0}],
        }
    ).encode()
    outer = _tar_files(
        tmp_path / "bundle.tar.gz",
        {
            "exp_r1/arm_a/hg-05_raw.tar.gz": s0_inner.read_bytes(),
            "exp_r1/arm_a/perf_HG-05_short.json": perf_bytes,
        },
    )

    ing = subprocess.run(
        [
            sys.executable, "-m", "inferbench.interfaces.cli.main", "warehouse", "ingest",
            "--db", str(db_path), "--evidence-root", str(ev_root),
            "--archive", str(outer), "--work-dir", str(tmp_path / "work"),
            "--batch-id", "b-cli-1", "--campaign-id", "EXP-CLI", "--week-code", "2026-W51",
            "--importer-version", "warehouse-bundle-v2.3",
            "--redaction-policy-version", "redaction-v2.3",
            "--allow-artifact-upgrade", "--allow-metadata-enrichment",
        ],
        capture_output=True, text=True, check=False,
    )
    assert ing.returncode == 0, ing.stderr + ing.stdout
    ing_json = json.loads(ing.stdout)
    assert ing_json["ok"] is True

    ana = subprocess.run(
        [
            sys.executable, "-m", "inferbench.interfaces.cli.main", "warehouse", "analyze",
            "--db", str(db_path), "--evidence-root", str(ev_root),
            "--campaign", "EXP-CLI", "--no-code-exec", "--code-timeout", "3.0",
        ],
        capture_output=True, text=True, check=False,
    )
    assert ana.returncode == 0, ana.stderr + ana.stdout
    ana_json = json.loads(ana.stdout)
    assert ana_json["round_count"] == 1
    assert ana_json["rounds"][0]["perf_stage_count"] == 1

    ins = subprocess.run(
        [
            sys.executable, "-m", "inferbench.interfaces.cli.main", "warehouse", "inspect",
            "--db", str(db_path), "--campaign", "EXP-CLI",
        ],
        capture_output=True, text=True, check=False,
    )
    assert ins.returncode == 0, ins.stderr + ins.stdout
    ins_json = json.loads(ins.stdout)
    r = ins_json["rounds"][0]
    assert r["server_code"] == "HG-05"
    assert r["card_count"] == 2
    assert r["ram_gb"] == 1506.4
    assert r["vram_per_card_gb"] == 144.0
    assert r["os_release"] == "Kylin Linux V10"
    assert r["tp_size"] == 2
    assert r["perf_stages"] == 1
