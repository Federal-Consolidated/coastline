"""Import legacy `.dd` and `.crproj` CNC job archives into Coastline `ProgramJob` folders.

Legacy `.dd` / `.crproj` files are ZIP archives containing `manifest.yml` (plus optional
sub-manifests), G-code programs (`Code/...`), step images (`Image/...`), markdown prompts,
and optional 3D models. Real-world `.dd` manifests are often hand-edited with mixed tabs and
spaces, unquoted colons inside prose, and mixed-case filenames (`.jpg` vs `.JPG`), so this
module uses a dedicated, fault-tolerant YAML subset parser with zero third-party dependencies.
"""

from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from ...mill.project import Job as LegacyJob
from ...mill.project import Step as LegacyStep
from ...mill.project import WCSCheck as LegacyWCSCheck
from ..post.toolpath import Role
from . import gcode_reader as GCodeReader
from .program_job import (
    JobSetup,
    Model,
    ModelRole,
    ProgramFile,
    ProgramJob,
    Purpose,
    Step,
    StepKind,
    StepPopup,
    WCSCheck,
)

LEGACY_EXTENSIONS = (".dd", ".crproj")

_KNOWN_KEYS = {
    # Job-level keys
    "job_name",
    "job_text",
    "job_prompt",
    "job_steps",
    "steps",
    "operations",
    "guide_files",
    "model_files",
    "min_firmware_version",
    "min_sender_version",
    "allow_wcs_clear_prompt",
    "wcs_checks",
    "wcs_check_failed_message",
    # Step-level keys
    "step_name",
    "step_text",
    "step_markdown",
    "markdown",
    "step_image",
    "image",
    "step_gcode",
    "gcode",
    "pause",
    "reset",
    "timeout",
    "unskippable",
    "popup_text",
    "popup_title",
    "popup_wait_time",
    "popup_yes_step",
    "popup_no_step",
    "go_to",
    "goto",
    "condition_name",
    "condition_value",
    "submanifest",
    "manifest",
    # WCS check keys
    "wcs",
    "x",
    "y",
    "z",
}

_KEY_LINE_RE = re.compile(r"^([ \t]*)(-\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*:(.*)$")
_LIST_SCALAR_RE = re.compile(r"^([ \t]*)-\s+(.+?)\s*$")
_CUSTOM_MCODE_RE = re.compile(r"\bM(10[0-9]|11[0-4])\b", re.IGNORECASE)
_CONTOUR_MCODE_RE = re.compile(r"\bM(11[0-4])\b", re.IGNORECASE)
_PROBE_CODE_RE = re.compile(r"\b(G38\.[2-5]|M10[0-6])\b", re.IGNORECASE)
_INCH_CODE_RE = re.compile(r"\bG20\b", re.IGNORECASE)
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


@dataclass
class LegacyJobSummary:
    index: int
    title: str
    summary: str
    step_count: int
    program_count: int
    image_count: int
    warnings: list[str] = field(default_factory=list)


def _indent_width(prefix: str) -> int:
    return len(prefix.replace("\t", "  "))


def _unquote(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        inner = s[1:-1]
        if s[0] == '"':
            return inner.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")
        return inner.replace("''", "'")
    return s


def _as_bool(value: str, default: bool = False) -> bool:
    s = value.strip().lower()
    if s in ("true", "yes", "1", "on"):
        return True
    if s in ("false", "no", "0", "off"):
        return False
    return default


def _as_int(value: str, default: int = 0) -> int:
    try:
        return int(float(value.strip()))
    except (ValueError, TypeError):
        return default


def _as_float(value: str, default: float = 0.0) -> float:
    try:
        return float(value.strip())
    except (ValueError, TypeError):
        return default


def _slugify(name: str, fallback: str = "legacy-job") -> str:
    cleaned = _SLUG_RE.sub("-", name.strip()).strip("-._")
    return (cleaned[:64] or fallback)


def _archive_index(zf: zipfile.ZipFile) -> dict[str, str]:
    """Map normalized lowercase archive paths to exact ZIP member names."""
    index: dict[str, str] = {}
    for info in zf.infolist():
        if info.is_dir():
            continue
        name = info.filename
        norm = name.replace("\\", "/").lstrip("./")
        if norm.startswith("__MACOSX/") or norm.endswith("/.DS_Store") or norm == ".DS_Store":
            continue
        index[norm.lower()] = name
    return index


def _resolve_member(index: dict[str, str], rel_path: str) -> str | None:
    if not rel_path:
        return None
    norm = rel_path.strip().replace("\\", "/").lstrip("./").lower()
    if norm in index:
        return index[norm]
    # Also try stripping a leading single root folder if the archive was zipped inside a folder.
    for key, real in index.items():
        if key.endswith("/" + norm):
            return real
    return None


def parse_manifest(text: str, manifest_name: str = "manifest.yml") -> list[LegacyJob]:
    """Parse a legacy `.dd` / `.crproj` YAML manifest into a list of `LegacyJob` objects.

    Tolerates mixed tabs/spaces, unquoted colons inside prose values, CRLF line endings,
    multiline block scalars (`|`, `>`), and both multi-job lists and single-job documents.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    jobs: list[LegacyJob] = []
    current_job: LegacyJob | None = None
    current_step: LegacyStep | None = None
    current_wcs: LegacyWCSCheck | None = None
    section: str = "job"  # "job", "steps", "wcs_checks", "guide_files", "model_files"

    def ensure_job() -> LegacyJob:
        nonlocal current_job
        if current_job is None:
            current_job = LegacyJob()
            jobs.append(current_job)
        return current_job

    def apply_job_field(job: LegacyJob, key: str, val: str) -> None:
        if key == "job_name":
            job.title = val
        elif key in ("job_text", "job_prompt"):
            job.prompt = val
        elif key == "min_firmware_version":
            job.min_firmware_version = val
        elif key == "min_sender_version":
            job.min_sender_version = val
        elif key == "allow_wcs_clear_prompt":
            job.allow_wcs_clear_prompt = _as_bool(val, True)
        elif key == "wcs_check_failed_message":
            job.wcs_check_failed_message = val

    def apply_step_field(step: LegacyStep, key: str, val: str) -> None:
        if key == "step_name":
            step.title = val
        elif key == "step_text":
            step.prompt = val
        elif key in ("step_markdown", "markdown"):
            step.markdown = val
        elif key in ("step_image", "image"):
            step.image_path = val
        elif key in ("step_gcode", "gcode"):
            step.gcode_path = val
        elif key == "pause":
            step.pause = _as_bool(val, False)
        elif key == "reset":
            step.reset = _as_bool(val, False)
        elif key == "timeout":
            step.timeout = _as_int(val, 0)
        elif key == "unskippable":
            step.unskippable = "true" if _as_bool(val, False) else val.strip().lower()
        elif key == "popup_text":
            step.popup_text = val
        elif key == "popup_title":
            step.popup_title = val
        elif key == "popup_wait_time":
            step.popup_wait_time = _as_int(val, 0)
        elif key == "popup_yes_step":
            step.popup_yes_step = val
        elif key == "popup_no_step":
            step.popup_no_step = val
        elif key in ("go_to", "goto"):
            step.go_to = val
        elif key == "condition_name":
            step.condition_name = val or None
        elif key == "condition_value":
            step.condition_value = _as_int(val, 0)
        elif key in ("submanifest", "manifest"):
            step.manifest = val or manifest_name

    def apply_wcs_field(check: LegacyWCSCheck, key: str, val: str) -> None:
        if key == "wcs":
            check.wcs = _as_int(val, -1)
        elif key == "x":
            check.x = _as_float(val, 0.0)
        elif key == "y":
            check.y = _as_float(val, 0.0)
        elif key == "z":
            check.z = _as_float(val, 0.0)

    i = 0
    n = len(lines)
    while i < n:
        raw = lines[i]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            i += 1
            continue

        m = _KEY_LINE_RE.match(raw)
        if m and m.group(3) in _KNOWN_KEYS:
            indent = _indent_width(m.group(1))
            is_dash = bool(m.group(2))
            key = m.group(3)
            rest = m.group(4).strip()

            # Read multiline block scalar (| or >) or indented continuation lines.
            if rest in ("|", "|-", "|+", ">", ">-", ">+"):
                block_lines: list[str] = []
                fold = rest.startswith(">")
                i += 1
                base_indent: int | None = None
                while i < n:
                    nxt = lines[i]
                    if not nxt.strip():
                        block_lines.append("")
                        i += 1
                        continue
                    nxt_indent = _indent_width(nxt[: len(nxt) - len(nxt.lstrip(" \t"))])
                    if nxt_indent <= indent:
                        break
                    if base_indent is None:
                        base_indent = nxt_indent
                    expanded = nxt.replace("\t", "  ")
                    block_lines.append(expanded[base_indent:] if len(expanded) >= base_indent else expanded.strip())
                    i += 1
                while block_lines and block_lines[-1] == "":
                    block_lines.pop()
                val = " ".join(part.strip() for part in block_lines) if fold else "\n".join(block_lines)
            else:
                val = _unquote(rest)
                i += 1
                # Collect plain continuation lines that aren't new keys or list items.
                if val and key not in ("job_steps", "steps", "operations", "wcs_checks", "guide_files", "model_files"):
                    cont_parts = [val]
                    while i < n:
                        nxt = lines[i]
                        if not nxt.strip():
                            break
                        nxt_indent = _indent_width(nxt[: len(nxt) - len(nxt.lstrip(" \t"))])
                        if nxt_indent <= indent:
                            break
                        nm = _KEY_LINE_RE.match(nxt)
                        if (nm and nm.group(3) in _KNOWN_KEYS) or _LIST_SCALAR_RE.match(nxt):
                            break
                        cont_parts.append(nxt.strip())
                        i += 1
                    val = " ".join(cont_parts)

            if key == "job_name":
                current_job = LegacyJob(title=val)
                jobs.append(current_job)
                current_step = None
                current_wcs = None
                section = "job"
            elif key in ("job_steps", "steps", "operations"):
                ensure_job()
                section = "steps"
                current_step = None
                current_wcs = None
            elif key == "wcs_checks":
                ensure_job()
                section = "wcs_checks"
                current_wcs = None
            elif key == "guide_files":
                ensure_job()
                section = "guide_files"
            elif key == "model_files":
                ensure_job()
                section = "model_files"
            elif key in (
                "job_text",
                "job_prompt",
                "min_firmware_version",
                "min_sender_version",
                "allow_wcs_clear_prompt",
                "wcs_check_failed_message",
            ):
                job = ensure_job()
                apply_job_field(job, key, val)
                section = "job"
            elif section == "wcs_checks" and key in ("wcs", "x", "y", "z"):
                job = ensure_job()
                if is_dash or current_wcs is None:
                    current_wcs = LegacyWCSCheck(wcs=-1, x=0.0, y=0.0, z=0.0)
                    job.wcs_checks.append(current_wcs)
                apply_wcs_field(current_wcs, key, val)
            else:
                # Step-level field
                job = ensure_job()
                section = "steps"
                if is_dash or current_step is None:
                    current_step = LegacyStep(manifest=manifest_name)
                    job.steps.append(current_step)
                apply_step_field(current_step, key, val)
            continue

        # Scalar list items (guide_files / model_files)
        lm = _LIST_SCALAR_RE.match(raw)
        if lm and section in ("guide_files", "model_files"):
            job = ensure_job()
            item = _unquote(lm.group(2))
            if section == "guide_files":
                job.guide_files.append(item)
            else:
                job.model_files.append(item)
        i += 1

    return jobs


def _expand_submanifests(zf: zipfile.ZipFile, index: dict[str, str], job: LegacyJob) -> list[LegacyStep]:
    """Inline any step referencing a sub-manifest YAML inside the archive."""
    expanded: list[LegacyStep] = []
    for idx, step in enumerate(job.steps):
        if step.manifest != "manifest.yml" and not step.title and not step.gcode_path and not step.prompt:
            member = _resolve_member(index, step.manifest)
            if member is not None:
                sub_text = zf.read(member).decode("utf-8", errors="replace")
                sub_jobs = parse_manifest(sub_text, manifest_name=step.manifest)
                for sj in sub_jobs:
                    for sub_step in sj.steps:
                        sub_step.splice_index = idx
                        expanded.append(sub_step)
                continue
        expanded.append(step)
    return expanded


def _classify_gcode(text: str) -> tuple[Purpose, list[str]]:
    """Classify a legacy G-code file's purpose and collect compatibility notes."""
    changes: list[str] = []
    read = GCodeReader.read(text)

    has_inch = bool(_INCH_CODE_RE.search(text))
    if has_inch:
        changes.append("Legacy inch mode (G20) detected — Coastline converts moves to mm for preview.")

    custom_mcodes = sorted({f"M{m}" for m in _CUSTOM_MCODE_RE.findall(text)})
    if custom_mcodes:
        changes.append(f"Uses custom M-codes: {', '.join(custom_mcodes)}.")
    if _CONTOUR_MCODE_RE.search(text):
        changes.append("Uses contour-map surface following (M110–M114).")

    for issue in read.issues[:5]:
        changes.append(issue.message)

    if read.probes > 0 or _PROBE_CODE_RE.search(text):
        return Purpose.PROBE, changes

    cut_moves = [m for m in read.moves if m.role != Role.RAPID]
    if not cut_moves:
        if read.dwell > 0:
            return Purpose.WARMUP, changes
        return Purpose.MOVE, changes
    return Purpose.CUT, changes


def _load_legacy_jobs(archive_path: Path) -> tuple[list[LegacyJob], dict[str, str]]:
    archive_path = Path(archive_path)
    if not zipfile.is_zipfile(archive_path):
        raise ValueError(f"{archive_path.name} is not a valid .dd or .crproj ZIP archive.")

    with zipfile.ZipFile(archive_path, "r") as zf:
        index = _archive_index(zf)
        manifest_member = _resolve_member(index, "manifest.yml") or _resolve_member(index, "manifest.yaml")
        if manifest_member is None:
            raise ValueError(f"{archive_path.name} does not contain a manifest.yml file.")
        manifest_text = zf.read(manifest_member).decode("utf-8", errors="replace")
        jobs = parse_manifest(manifest_text, manifest_name="manifest.yml")
        for job in jobs:
            job.steps = _expand_submanifests(zf, index, job)
    return jobs, index


def inspect_archive(archive_path: Path) -> list[LegacyJobSummary]:
    """Inspect a `.dd` or `.crproj` archive and return a summary for each job inside."""
    jobs, index = _load_legacy_jobs(archive_path)
    summaries: list[LegacyJobSummary] = []
    for idx, job in enumerate(jobs):
        warnings: list[str] = []
        gcode_paths = {s.gcode_path for s in job.steps if s.gcode_path}
        image_paths = {s.image_path for s in job.steps if s.image_path}
        for gp in sorted(gcode_paths):
            if _resolve_member(index, gp) is None:
                warnings.append(f"Missing G-code in archive: {gp}")
        for ip in sorted(image_paths):
            if _resolve_member(index, ip) is None:
                warnings.append(f"Missing image in archive: {ip}")
        summaries.append(
            LegacyJobSummary(
                index=idx,
                title=job.title or f"{Path(archive_path).stem} ({idx + 1})",
                summary=job.prompt,
                step_count=len(job.steps),
                program_count=len(gcode_paths),
                image_count=len(image_paths),
                warnings=warnings,
            )
        )
    return summaries


def _unique_folder(dest_root: Path, base_name: str) -> Path:
    candidate = dest_root / base_name
    if not candidate.exists():
        return candidate
    suffix = 2
    while (dest_root / f"{base_name}-{suffix}").exists():
        suffix += 1
    return dest_root / f"{base_name}-{suffix}"


def import_legacy_archive(
    archive_path: Path,
    dest_root: Path,
    job_index: int | None = None,
) -> list[Path]:
    """Import one or all jobs from a `.dd` / `.crproj` archive into Coastline `ProgramJob` folders.

    Returns the list of created job folder paths (each containing `job.json`, `programs/`,
    and extracted `images/` / `models/`).
    """
    archive_path = Path(archive_path)
    dest_root = Path(dest_root)
    dest_root.mkdir(parents=True, exist_ok=True)

    jobs, index = _load_legacy_jobs(archive_path)
    if not jobs:
        raise ValueError(f"No jobs found in {archive_path.name}.")

    selected_indices = list(range(len(jobs))) if job_index is None else [job_index]
    created_folders: list[Path] = []

    with zipfile.ZipFile(archive_path, "r") as zf:
        for idx in selected_indices:
            if idx < 0 or idx >= len(jobs):
                raise IndexError(f"Job index {idx} out of range (archive has {len(jobs)} jobs).")
            legacy = jobs[idx]
            title = legacy.title.strip() or f"{archive_path.stem} #{idx + 1}"
            slug = _slugify(title, fallback=f"{_slugify(archive_path.stem)}-{idx + 1}")
            folder = _unique_folder(dest_root, slug)
            programs_dir = folder / "programs"
            images_dir = folder / "images"
            models_dir = folder / "models"
            programs_dir.mkdir(parents=True, exist_ok=True)

            program_map: dict[str, str] = {}  # lower archive path -> program id
            image_map: dict[str, str] = {}  # lower archive path -> relative image path
            program_files: list[ProgramFile] = []
            model_files: list[Model] = []
            converted_steps: list[Step] = []

            # Extract any 3D models referenced in model_files
            for m_idx, mf in enumerate(legacy.model_files, start=1):
                member = _resolve_member(index, mf)
                if member is None:
                    continue
                models_dir.mkdir(parents=True, exist_ok=True)
                ext = Path(member).suffix.lower() or ".step"
                out_name = f"{m_idx:02d}_{_slugify(Path(member).stem, 'model')}{ext}"
                (models_dir / out_name).write_bytes(zf.read(member))
                model_files.append(
                    Model(
                        id=f"model-{m_idx}",
                        title=Path(member).stem,
                        file=f"models/{out_name}",
                        role=ModelRole.PART,
                    )
                )

            for s_idx, lstep in enumerate(legacy.steps, start=1):
                prog_id: str | None = None
                if lstep.gcode_path:
                    gkey = lstep.gcode_path.strip().replace("\\", "/").lower()
                    if gkey in program_map:
                        prog_id = program_map[gkey]
                    else:
                        member = _resolve_member(index, lstep.gcode_path)
                        if member is not None:
                            prog_num = len(program_files) + 1
                            prog_id = f"p{prog_num:02d}"
                            raw_bytes = zf.read(member)
                            gcode_text = raw_bytes.decode("utf-8", errors="replace")
                            purpose, changes = _classify_gcode(gcode_text)
                            out_name = f"{prog_num:02d}_{_slugify(Path(member).stem, prog_id)}.nc"
                            (programs_dir / out_name).write_text(gcode_text, encoding="utf-8")
                            program_files.append(
                                ProgramFile(
                                    id=prog_id,
                                    title=lstep.title or Path(member).stem,
                                    file=f"programs/{out_name}",
                                    purpose=purpose,
                                    changes=changes,
                                    source=member,
                                )
                            )
                            program_map[gkey] = prog_id

                rel_image: str | None = None
                if lstep.image_path:
                    ikey = lstep.image_path.strip().replace("\\", "/").lower()
                    if ikey in image_map:
                        rel_image = image_map[ikey]
                    else:
                        member = _resolve_member(index, lstep.image_path)
                        if member is not None:
                            images_dir.mkdir(parents=True, exist_ok=True)
                            ext = Path(member).suffix.lower() or ".jpg"
                            img_num = len(image_map) + 1
                            out_name = f"{img_num:03d}_{_slugify(Path(member).stem, 'img')}{ext}"
                            (images_dir / out_name).write_bytes(zf.read(member))
                            rel_image = f"images/{out_name}"
                            image_map[ikey] = rel_image

                body_text = lstep.markdown.strip() if lstep.markdown.strip() else lstep.prompt.strip()
                popup = (
                    StepPopup(
                        text=lstep.popup_text,
                        title=lstep.popup_title,
                        wait_time=lstep.popup_wait_time,
                        yes_step=lstep.popup_yes_step,
                        no_step=lstep.popup_no_step,
                    )
                    if lstep.popup_text
                    else None
                )

                converted_steps.append(
                    Step(
                        id=f"s{s_idx:03d}",
                        kind=StepKind.RUN if prog_id is not None else StepKind.INSTRUCTION,
                        title=lstep.title or f"Step {s_idx}",
                        text=body_text or None,
                        program=prog_id,
                        image=rel_image,
                        timeout=lstep.timeout,
                        pause=lstep.pause,
                        reset=lstep.reset,
                        unskippable=lstep.is_unskippable,
                        popup=popup,
                        go_to=lstep.go_to or None,
                        condition_name=lstep.condition_name,
                        condition_value=lstep.condition_value,
                    )
                )

            wcs_checks = [
                WCSCheck(wcs=c.wcs, x=c.x, y=c.y, z=c.z)
                for c in legacy.wcs_checks
                if 54 <= c.wcs <= 59
            ]

            requirements = [
                "Verify the workholding and stock match this legacy job package.",
                "Confirm the chip cover is closed and you can reach the E-stop.",
            ]
            if legacy.min_firmware_version:
                requirements.append(f"Minimum firmware version required: {legacy.min_firmware_version}.")

            pjob = ProgramJob(
                id=slug,
                title=title,
                summary=legacy.prompt.strip() or f"Imported from {archive_path.name}",
                machines=["Legacy GRBL"],
                requirements=requirements,
                models=model_files,
                programs=program_files,
                setups=[
                    JobSetup(
                        id="legacy-sequence",
                        title="Guided Sequence",
                        summary=f"Imported from {archive_path.name} ({len(converted_steps)} steps)",
                        steps=converted_steps,
                    )
                ],
                wcs_checks=wcs_checks,
                wcs_check_failed_message=legacy.wcs_check_failed_message or None,
            )
            pjob.save(folder)
            created_folders.append(folder)

    return created_folders


def evaluate_wcs_checks(
    checks: list[WCSCheck],
    offset_lookup,
    *,
    is_open: bool = True,
    failed_message: str | None = None,
    tolerance_mm: float = 0.05,
) -> dict:
    """Compare a job's expected `WCSCheck` offsets against live controller `$#` offsets.

    `offset_lookup(wcs: int)` should return a point-like object with `.x`, `.y`, `.z`
    (or a 3-tuple), or `None` if that WCS offset has not been reported by the controller.
    """
    if not checks:
        return {"hasChecks": False, "status": "none", "ok": True, "message": "", "rows": []}

    rows: list[dict] = []
    missing = 0
    mismatched = 0

    for chk in checks:
        label = f"G{chk.wcs}"
        expected_str = f"X {chk.x:.3f}  Y {chk.y:.3f}  Z {chk.z:.3f} mm"
        actual = offset_lookup(chk.wcs) if (is_open and offset_lookup is not None) else None
        if actual is None:
            missing += 1
            rows.append({
                "wcs": label,
                "expected": expected_str,
                "actual": "—",
                "ok": False,
                "state": "pending",
                "detail": "Not read from controller yet" if is_open else "Mill not connected",
            })
            continue

        ax = actual.x if hasattr(actual, "x") else float(actual[0])
        ay = actual.y if hasattr(actual, "y") else float(actual[1])
        az = actual.z if hasattr(actual, "z") else float(actual[2])
        actual_str = f"X {ax:.3f}  Y {ay:.3f}  Z {az:.3f} mm"
        dx, dy, dz = abs(ax - chk.x), abs(ay - chk.y), abs(az - chk.z)
        passed = max(dx, dy, dz) <= tolerance_mm
        if not passed:
            mismatched += 1
        rows.append({
            "wcs": label,
            "expected": expected_str,
            "actual": actual_str,
            "ok": passed,
            "state": "ok" if passed else "mismatch",
            "detail": "Matches expected offset" if passed else f"Off by ΔX {dx:.3f}, ΔY {dy:.3f}, ΔZ {dz:.3f} mm",
        })

    if not is_open:
        return {
            "hasChecks": True,
            "status": "disconnected",
            "ok": False,
            "message": "Connect to the machine to verify required work offsets ($#).",
            "rows": rows,
        }
    if missing:
        return {
            "hasChecks": True,
            "status": "pending",
            "ok": False,
            "message": "Waiting for controller work offsets ($#). Press Refresh ($#) to query them.",
            "rows": rows,
        }
    if mismatched:
        default_msg = "One or more work offsets do not match what this legacy job expects."
        return {
            "hasChecks": True,
            "status": "failed",
            "ok": False,
            "message": (failed_message or "").strip() or default_msg,
            "rows": rows,
        }
    return {
        "hasChecks": True,
        "status": "ok",
        "ok": True,
        "message": "All required work offsets match.",
        "rows": rows,
    }
