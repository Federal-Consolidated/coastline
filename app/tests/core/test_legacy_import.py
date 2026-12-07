"""Tests for legacy `.dd` and `.crproj` job archive import."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from coastline_app.core.program.legacy_import import (
    import_legacy_archive,
    inspect_archive,
    parse_manifest,
)
from coastline_app.core.program.program_job import ProgramJob, Purpose, StepKind


def _make_archive(path: Path, files: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def test_parse_manifest_tolerates_tabs_unquoted_colons_and_multi_job():
    manifest = (
        "- job_name: Job A: Steel Frame\n"
        "  job_text: First line: with colon\n"
        "  job_steps:\n"
        "\t  \n"
        "    - step_name: Caution\n"
        "      step_text: Read carefully: never put hands inside.\n"
        "      step_image: Image/Caution.JPG\n"
        "    - step_name: Home\n"
        "      step_gcode: Code/01_Home.txt\n"
        "      timeout: 120\n"
        "- job_name: Job B\n"
        "  job_steps:\n"
        "    - step_name: Confirm\n"
        "      popup_title: Check clearance\n"
        "      popup_text: Is the fixture clear?\n"
        "      popup_yes_step: +1\n"
        "      popup_no_step: 0\n"
        "      unskippable: true\n"
    )
    jobs = parse_manifest(manifest)
    assert len(jobs) == 2
    assert jobs[0].title == "Job A: Steel Frame"
    assert len(jobs[0].steps) == 2
    assert jobs[0].steps[0].prompt == "Read carefully: never put hands inside."
    assert jobs[0].steps[1].timeout == 120
    assert jobs[1].steps[0].has_popup
    assert jobs[1].steps[0].popup_yes_step == "+1"
    assert jobs[1].steps[0].popup_no_step == "0"
    assert jobs[1].steps[0].is_unskippable


def test_import_legacy_archive_roundtrip_and_case_insensitive_paths(tmp_path: Path):
    archive = _make_archive(
        tmp_path / "sample.dd",
        {
            "manifest.yml": (
                "- job_name: Sample Legacy Job\n"
                "  job_text: Test archive with mixed-case paths and WCS checks.\n"
                "  wcs_checks:\n"
                "    - wcs: 54\n"
                "      x: -10.5\n"
                "      y: 20.0\n"
                "      z: -5.25\n"
                "  job_steps:\n"
                "    - step_name: Inspect Setup\n"
                "      step_text: Verify fixture bolts.\n"
                "      step_image: Image/Setup.jpg\n"
                "    - step_name: Probe Part\n"
                "      step_gcode: Code/01_probe.txt\n"
                "      timeout: 90\n"
                "    - step_name: Cut Pocket\n"
                "      step_gcode: Code/02_cut.txt\n"
                "      go_to: +1\n"
            ),
            "Image/SETUP.JPG": b"\xff\xd8\xff\xe0fake-jpeg",
            "Code/01_Probe.TXT": "G20\nG38.2 Z-10 F100\nM100\n",
            "Code/02_Cut.txt": "G21\nG90\nG0 X0 Y0 Z5\nG1 Z-1 F100\nG1 X10 Y0 F300\n",
        },
    )

    summaries = inspect_archive(archive)
    assert len(summaries) == 1
    assert summaries[0].step_count == 3
    assert summaries[0].program_count == 2
    assert summaries[0].image_count == 1
    assert summaries[0].warnings == []

    dest = tmp_path / "Jobs"
    folders = import_legacy_archive(archive, dest)
    assert len(folders) == 1

    loaded = ProgramJob.load(folders[0])
    assert loaded.title == "Sample Legacy Job"
    assert loaded.problems(folders[0]) == []
    assert len(loaded.wcs_checks) == 1
    assert loaded.wcs_checks[0].wcs == 54
    assert loaded.wcs_checks[0].x == pytest.approx(-10.5)

    steps = loaded.setups[0].steps
    assert steps[0].kind is StepKind.INSTRUCTION
    assert steps[0].image is not None
    assert (folders[0] / steps[0].image).exists()

    assert steps[1].kind is StepKind.RUN
    probe_prog = loaded.program(steps[1].program)
    assert probe_prog is not None
    assert probe_prog.purpose is Purpose.PROBE
    assert any("G20" in c for c in probe_prog.changes)
    assert any("M100" in c for c in probe_prog.changes)

    cut_prog = loaded.program(steps[2].program)
    assert cut_prog is not None
    assert cut_prog.purpose is Purpose.CUT
    assert steps[2].go_to == "+1"


def test_import_real_gg3_1911_dd_if_present(tmp_path: Path):
    dd_path = Path("/Users/pd/Project/coastline/1911 job/Ghost_Gunner_3_1911_Steel_Cutcode/GG3 1911 Steel V1.dd")
    if not dd_path.exists():
        pytest.skip("Local GG3 1911 .dd fixture not present")

    summaries = inspect_archive(dd_path)
    assert len(summaries) == 4
    assert sum(s.step_count for s in summaries) == 185

    folders = import_legacy_archive(dd_path, tmp_path / "Jobs", job_index=0)
    assert len(folders) == 1
    job = ProgramJob.load(folders[0])
    assert job.problems(folders[0]) == []
    assert len(job.programs) > 0
    assert any(st.image for st in job.setups[0].steps)


def test_evaluate_wcs_checks_live_and_mismatch():
    from coastline_app.core.program.legacy_import import evaluate_wcs_checks
    from coastline_app.core.program.program_job import WCSCheck

    checks = [WCSCheck(wcs=54, x=-10.0, y=20.0, z=-5.0)]

    # Disconnected
    disc = evaluate_wcs_checks(checks, lambda w: None, is_open=False)
    assert disc["hasChecks"] is True
    assert disc["ok"] is False
    assert disc["status"] == "disconnected"

    # Connected, within tolerance
    ok_res = evaluate_wcs_checks(checks, lambda w: (-10.02, 19.99, -5.01) if w == 54 else None, is_open=True)
    assert ok_res["ok"] is True
    assert ok_res["status"] == "ok"

    # Connected, out of tolerance with custom failure message
    fail_res = evaluate_wcs_checks(
        checks,
        lambda w: (-11.0, 20.0, -5.0) if w == 54 else None,
        is_open=True,
        failed_message="Re-probe G54 before cutting.",
    )
    assert fail_res["ok"] is False
    assert fail_res["status"] == "failed"
    assert fail_res["message"] == "Re-probe G54 before cutting."

