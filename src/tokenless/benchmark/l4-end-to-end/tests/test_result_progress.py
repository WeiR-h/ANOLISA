# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).parents[1] / "assets" / "scripts"


def save(arm: Path, path: str, iid: str, success: bool, *, bom: bool = False) -> None:
    result = arm / "run/results" / path
    result.parent.mkdir(parents=True, exist_ok=True)
    result.write_text(
        json.dumps({"instance_id": iid, "success": success, "error": "timeout"}),
        encoding="utf-8-sig" if bom else "utf-8",
    )


def progress(repeat: Path) -> tuple[str, str]:
    # Execute only the reporting portions. Run the fleet's remote stdin
    # locally without starting a runner or opening a connection.
    run = (SCRIPTS / "remote_run.sh").read_text(encoding="utf-8")
    begin = run.index(
        "\n", run.index("    esac", run.index("OPENCLAW_HEADROOM_NO_PROXY_TRAFFIC"))
    )
    end = run.index('    if [ -n "$PORT" ]; then', begin)
    fleet = (SCRIPTS / "remote_fleet.sh").read_text(encoding="utf-8")
    status = fleet[fleet.index("phase_status() {") : fleet.index("phase_collect() {")]
    summary = repeat / "sweep-summary.txt"
    summary.write_text("[sweep] --- arm a\n[sweep]   runner rc=0\n", encoding="utf-8")
    script = (
        "set -uo pipefail\n"
        'note() { echo "[sweep] $*" | tee -a "$SUMMARY"; }\n'
        + run[begin:end]
        + "\nrsh() { (set +u; pgrep() { return 1; }; source /dev/stdin); }\n"
        + "sleep() { :; }\nHOSTS=(local)\n"
        + status
        + "\nphase_status\n"
    )
    result = subprocess.run(
        ["bash", "-c", script],
        env=dict(
            os.environ,
            out=str(repeat / "arm-a"),
            SUMMARY=str(summary),
            SCRIPTS=str(SCRIPTS),
            REMOTE_SCRIPTS=str(SCRIPTS),
            L4_REMOTE_WORK=str(repeat.parents[1]),
            L4_REPEAT="2",
        ),
        text=True,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return summary.read_text(encoding="utf-8"), result.stdout.splitlines()[-1]


def test_progress_counts_each_instance_once_per_arm(tmp_path: Path) -> None:
    repeat = tmp_path / "out/repeat-2"
    arm = repeat / "arm-a"
    save(arm, "a/case.json", "a/case", True, bom=True)
    save(arm, "b/team/case.json", "b/team/case", False)
    save(arm, "archive.json", "a/case", True)
    save(arm, "backup/case.json", "b/team/case", True)
    save(arm, "legacy.json", "single", True)
    save(repeat / "arm-b", "a/case.json", "a/case", True)
    save(repeat / "arm-a/previous-attempts/old", "stale.json", "stale", True)
    save(repeat.parent / "repeat-1/arm-a", "old.json", "old", True)
    summary, status = progress(repeat)
    assert "instances_completed=2 harness_failures=1" in summary
    assert summary.count("failed b/team/case: timeout") == 1
    assert "arms_started=1 arms_finished=1 instances_done=4 guard_failures=0" in status


def test_empty_and_equivalent_flat_results(tmp_path: Path) -> None:
    repeat = tmp_path / "out/repeat-2"
    repeat.mkdir(parents=True)
    summary, status = progress(repeat)
    assert "instances_completed=0 harness_failures=0" in summary
    assert "instances_done=0 " in status
    for i in range(7):
        save(repeat / "arm-a", f"{i}.json", str(i), False)
    save(repeat / "arm-a", "copy.json", "0", False)
    summary, status = progress(repeat)
    assert "instances_completed=0 harness_failures=7" in summary
    assert summary.count("    failed ") == 5
    assert "instances_done=7 " in status


@pytest.mark.parametrize("broken", ["conflict", "bad-json"])
def test_unreliable_progress_is_not_reported_as_zero(
    tmp_path: Path, broken: str
) -> None:
    repeat = tmp_path / "out/repeat-2"
    arm = repeat / "arm-a"
    save(arm, "team/case.json", "team/case", True)
    if broken == "conflict":
        save(arm, "copy.json", "team/case", False)
    else:
        (arm / "run/results/copy.json").write_bytes(b"{")
    summary, status = progress(repeat)
    assert "copy.json" in summary
    assert "instances_completed=unknown harness_failures=unknown" in summary
    assert "instances_done=unknown guard_failures=0" in status
    assert "Traceback" not in summary


def test_live_repeat_path_and_archived_arm(tmp_path: Path) -> None:
    repeat = tmp_path / "fleet [restored]/out/repeat-2"
    save(repeat / "arm-a", "nested/x.json", "nested/x", True)
    save(repeat / "arm-f", "nested/x.json", "nested/x", False)
    save(repeat / "arm-a-old", "ignored.json", "ignored", True)
    summary, status = progress(repeat)
    assert "instances_completed=1 harness_failures=0" in summary
    assert "arms_started=1 arms_finished=1 instances_done=2 " in status
