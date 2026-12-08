"""One-click summary report and multi-view preview generator (``genkai-surface report``).

Collects per-step statuses, MLIP models, best structures, geometry checks, physics
metrics, warnings and optional top/side preview renders from a pipeline directory,
a multi-step run directory, or a single job directory, and writes ``REPORT.md`` +
``report_summary.json``.
"""

from __future__ import annotations

import csv
import json
import shutil
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

import numpy as np
from ase import Atoms
from ase.data import covalent_radii
from ase.data.colors import jmol_colors
from ase.io import write

from ..structure_io import components, frame_metrics, read_frames, write_manifest

GENERATOR = "genkai.modeling.surface.app.report"

# Preferred single-best structure paths (relative to a step's run_dir), ordered by priority.
BEST_STRUCTURE_CANDIDATES: tuple[str, ...] = (
    "single_adsorbate_best.extxyz",
    "stable_adsorbate_coverage_structure.extxyz",
    "mlip_output/mlip_best_structure.extxyz",
    "sam_search_best.extxyz",
    "interface_best.extxyz",
    "surface_best.extxyz",
    "surface_rank_01.extxyz",
    "stable_vacancy_structure.extxyz",
    "amorphous_bulk_000.extxyz",
    "amorphous_slab_000.extxyz",
    "relaxed_structures.extxyz",
    "slab_relaxed.extxyz",
    "slab.extxyz",
    "doped_structures.extxyz",
    "cluster_structures.extxyz",
    "ald_structures.extxyz",
    "sam_structures.extxyz",
    "adsorbate_structures.extxyz",
    "vacancy_structures.extxyz",
    "amorphous_interfaces_ranked.extxyz",
    "amorphous_surfaces_ranked.extxyz",
    "sam_search_structures.extxyz",
    "mlip_output/mlip_best_structure.cif",
    "single_adsorbate_best.cif",
    "exports/interface_rank_000.cif",
    "exports/surface_rank_000.cif",
    "exports/sam_search_001.cif",
)


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _first_csv_row(path: Path) -> dict[str, str] | None:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            return next(reader, None)
    except OSError:
        return None


def _pick_best_structure(run_dir: Path, preferred: Path | None = None) -> tuple[Path | None, Atoms | None]:
    candidates: list[Path] = []
    if preferred is not None and preferred.is_file():
        candidates.append(preferred)
    for rel in BEST_STRUCTURE_CANDIDATES:
        path = run_dir / rel
        if path.is_file() and path not in candidates:
            candidates.append(path)
    manifest = _load_json(run_dir / "manifest.json")
    if manifest is not None:
        for art in manifest.get("artifacts") or []:
            rel = art.get("path") if isinstance(art, dict) else None
            if rel:
                path = run_dir / rel
                if path.is_file() and path not in candidates:
                    candidates.append(path)
    for path in candidates:
        try:
            frames = read_frames(path)
        except Exception:
            continue
        if not frames:
            continue
        # For sam_search_structures / sam_structures / ald_structures where frame 0 is clean slab, take frame 1.
        if len(frames) > 1 and str(frames[0].info.get("role", "")).startswith("clean_slab"):
            return path, frames[1]
        return path, frames[0]
    return None, None


def _extract_physics(run_dir: Path, method: str) -> tuple[dict[str, Any], list[str]]:
    """Extract method-specific physics metrics and warnings from manifests and CSVs."""
    metrics: dict[str, Any] = {}
    warnings: list[str] = []

    if sl := _load_json(run_dir / "slab_manifest.json"):
        facet = sl.get("facet", {}).get("miller_index")
        sel = sl.get("selected_termination") or {}
        slab_geo = sl.get("slab") or {}
        metrics["facet"] = facet
        metrics["polar"] = sel.get("polar")
        metrics["stoichiometric"] = sel.get("stoichiometric")
        if sel.get("surface_energy_J_m2") is not None:
            metrics["surface_energy_J_m2"] = round(float(sel["surface_energy_J_m2"]), 4)
        if slab_geo.get("gamma_deg") is not None:
            metrics["gamma_deg"] = slab_geo["gamma_deg"]
        for item in sl.get("validation", {}).get("warnings", []) or []:
            if isinstance(item, dict):
                warnings.append(f"slab[{item.get('code', 'warn')}]: {item.get('message', '')}")

    if ab := _load_json(run_dir / "amorphous_bulk_manifest.json"):
        samples = ab.get("samples") or []
        if samples:
            s0 = samples[0]
            metrics["melt_rms_A"] = s0.get("melt_rms_displacement_A")
            metrics["delta_e_vs_crystal_eV_per_atom"] = s0.get("delta_e_vs_crystal_eV_per_atom")
            diag = s0.get("diagnostics") or {}
            if diag.get("density_g_cm3") is not None:
                metrics["density_g_cm3"] = diag["density_g_cm3"]
            relax_info = s0.get("relax") or {}
            metrics["converged"] = relax_info.get("converged")
            metrics["max_force_eV_A"] = relax_info.get("max_force_eV_A")
        for msg in ab.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"amorphous_bulk: {msg}")

    if rx := _load_json(run_dir / "relax_manifest.json"):
        frames = rx.get("frames") or []
        if frames:
            best = min(frames, key=lambda r: r.get("energy_eV", float("inf")))
            metrics["energy_eV"] = best.get("energy_eV")
            metrics["max_force_eV_A"] = best.get("max_force_eV_A")
            metrics["converged"] = all(bool(r.get("converged", True)) for r in frames)
            if best.get("n_steps") is not None:
                metrics["n_steps"] = best["n_steps"]
        not_conv = rx.get("validation", {}).get("not_converged", []) or []
        if not_conv:
            warnings.append(f"relax: unconverged frames {not_conv}")

    if sf := _load_json(run_dir / "amorphous_surfaces_manifest.json"):
        samples = sf.get("samples") or []
        if samples:
            top = samples[0]
            metrics["surface_energy_J_m2"] = (
                round(float(top["surface_energy_J_m2"]), 4)
                if top.get("surface_energy_J_m2") is not None
                else None
            )
            metrics["n_candidates"] = len(samples)
            if "converged" in top:
                metrics["converged"] = top["converged"]
        for msg in sf.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"amorphous_surfaces: {msg}")

    if iface := _load_json(run_dir / "amorphous_interfaces_manifest.json"):
        cands = iface.get("candidates") or []
        if cands:
            top = cands[0]
            metrics["W_adh_J_m2"] = round(float(top["W_adh_J_m2"]), 4) if top.get("W_adh_J_m2") is not None else None
            metrics["n_candidates"] = len(cands)
            if "converged" in top:
                metrics["converged"] = top["converged"]
        for msg in iface.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"amorphous_interface: {msg}")

    if ss := _load_json(run_dir / "sam_search_manifest.json"):
        ranked = ss.get("ranked_single_molecule") or []
        if ranked:
            top = ranked[0]
            metrics["E_ads_eV"] = round(float(top["E_ads_eV"]), 4) if top.get("E_ads_eV") is not None else None
            metrics["binding_retained"] = top.get("binding_retained")
            metrics["binding_mode"] = ss.get("binding", {}).get("mode")
            if "converged" in top:
                metrics["converged"] = top["converged"]
        for msg in ss.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"sam_search: {msg}")

    if cs := _load_json(run_dir / "cluster_search_manifest.json"):
        best = cs.get("best") or {}
        metrics["E_bind_eV"] = best.get("energy_eV")
        metrics["detached"] = best.get("detached")
        metrics["morphology_ok"] = best.get("morphology_ok")
        if best.get("n_anchor_atoms") is not None:
            metrics["n_anchor_atoms"] = best["n_anchor_atoms"]
        if best.get("n_components") is not None:
            metrics["n_components"] = best["n_components"]
        for msg in cs.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"cluster_search: {msg}")

    if dp := _load_json(run_dir / "doped_manifest.json"):
        sel = dp.get("site_selection") or {}
        cands = dp.get("candidates") or []
        if sel.get("host_element") and sel.get("dopant_element"):
            metrics["doping"] = f"{sel['host_element']}->{sel['dopant_element']}"
        if cands:
            c0 = cands[0]
            metrics["dopant_count"] = c0.get("dopant_count")
            if c0.get("density_g_cm3") is not None:
                metrics["density_g_cm3"] = c0["density_g_cm3"]
            if c0.get("min_dopant_distance_A") is not None:
                metrics["min_dopant_distance_A"] = c0["min_dopant_distance_A"]
        for msg in dp.get("validation", {}).get("warnings", []) or []:
            warnings.append(f"doped: {msg}")

    if vac_row := _first_csv_row(run_dir / "vacancy_energy_landscape.csv"):
        if vac_row.get("E_vac_eV"):
            metrics["E_vac_eV"] = round(float(vac_row["E_vac_eV"]), 4)
        if vac_row.get("vacancy_count"):
            metrics["vacancy_count"] = int(float(vac_row["vacancy_count"]))

    if ads_row := _first_csv_row(run_dir / "adsorbate_coverage_landscape.csv"):
        if ads_row.get("E_ads_per_molecule_eV"):
            metrics["E_ads_per_molecule_eV"] = round(float(ads_row["E_ads_per_molecule_eV"]), 4)
        if ads_row.get("coverage"):
            metrics["coverage"] = round(float(ads_row["coverage"]), 4)
        if ads_row.get("adsorbate_count"):
            metrics["adsorbate_count"] = int(float(ads_row["adsorbate_count"]))

    if method == "cluster_search" and "E_bind_eV" not in metrics:
        best_ext = run_dir / "mlip_output" / "mlip_best_structure.extxyz"
        if best_ext.is_file():
            try:
                frames = read_frames(best_ext)
                if frames:
                    info = frames[0].info
                    if info.get("energy_eV") is not None:
                        metrics["E_bind_eV"] = round(float(info["energy_eV"]), 4)
                    for k in ("detached", "morphology_ok", "n_anchor_atoms", "n_components"):
                        if info.get(k) is not None:
                            metrics[k] = info[k]
            except Exception:
                pass
        if "E_bind_eV" not in metrics:
            table_path = run_dir / "mlip_output" / "mlip_energy_table.csv"
            if table_path.is_file():
                try:
                    best_e: float | None = None
                    with table_path.open("r", encoding="utf-8", newline="") as handle:
                        for row in csv.DictReader(handle):
                            if str(row.get("detached", "")).strip().lower() == "true":
                                continue
                            val_txt = row.get("energy") or row.get("energy_eV")
                            if not val_txt:
                                continue
                            try:
                                val = float(val_txt)
                            except ValueError:
                                continue
                            if best_e is None or val < best_e:
                                best_e = val
                    if best_e is not None:
                        metrics["E_bind_eV"] = round(best_e, 4)
                except OSError:
                    pass
        if "E_bind_eV" not in metrics and (cs_row := _first_csv_row(run_dir / "cluster_search_summary.csv")):
            for key in ("energy_eV", "energy", "value"):
                if cs_row.get(key):
                    try:
                        metrics["E_bind_eV"] = round(float(cs_row[key]), 4)
                    except ValueError:
                        pass
                    break

    return metrics, warnings


def render_structure_preview(atoms: Atoms, output_png: Path, *, title: str = "") -> Path:
    """Render a clean top-view (xy) + side-view (xz) static preview using matplotlib."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    output_png.parent.mkdir(parents=True, exist_ok=True)
    pos = atoms.get_positions()
    nums = atoms.get_atomic_numbers()
    comps = components(atoms)
    colors = np.array([jmol_colors[int(z)] if 0 <= int(z) < len(jmol_colors) else [0.5, 0.5, 0.5] for z in nums])
    radii = np.array([covalent_radii[int(z)] if 0 <= int(z) < len(covalent_radii) else 1.0 for z in nums])
    sizes = np.clip(radii * 95.0, 22.0, 220.0)

    # Highlight non-substrate components with thicker colored outlines.
    edge_colors = []
    line_widths = []
    for comp in comps:
        if comp == "adsorbate":
            edge_colors.append("#d62728")
            line_widths.append(1.4)
        elif comp == "cluster":
            edge_colors.append("#ff7f0e")
            line_widths.append(1.2)
        elif comp == "sam":
            edge_colors.append("#2ca02c")
            line_widths.append(1.2)
        elif comp == "overlayer":
            edge_colors.append("#1f77b4")
            line_widths.append(0.9)
        else:
            edge_colors.append("#222222")
            line_widths.append(0.4)

    fig, (ax_top, ax_side) = plt.subplots(1, 2, figsize=(10.5, 4.4), dpi=140)
    cell = atoms.cell.array if atoms.cell.rank == 3 else None

    # Top view (x, y) sorted by z ascending so top atoms draw last.
    order_z = np.argsort(pos[:, 2])
    ax_top.scatter(
        pos[order_z, 0],
        pos[order_z, 1],
        s=sizes[order_z],
        c=colors[order_z],
        edgecolors=[edge_colors[i] for i in order_z],
        linewidths=[line_widths[i] for i in order_z],
        alpha=0.95,
    )
    if cell is not None:
        a, b = cell[0, :2], cell[1, :2]
        loop = np.array([[0.0, 0.0], a, a + b, b, [0.0, 0.0]])
        ax_top.plot(loop[:, 0], loop[:, 1], "--", color="#555555", linewidth=0.9)
    ax_top.set_aspect("equal", adjustable="datalim")
    ax_top.set_xlabel("x (Å)")
    ax_top.set_ylabel("y (Å)")
    ax_top.set_title("Top view (xy)")
    ax_top.grid(True, linestyle=":", alpha=0.35)

    # Side view (x, z) sorted by y descending so front atoms draw last.
    order_y = np.argsort(-pos[:, 1])
    ax_side.scatter(
        pos[order_y, 0],
        pos[order_y, 2],
        s=sizes[order_y],
        c=colors[order_y],
        edgecolors=[edge_colors[i] for i in order_y],
        linewidths=[line_widths[i] for i in order_y],
        alpha=0.95,
    )
    if cell is not None:
        x_lo = min(0.0, float(cell[0, 0]), float(cell[1, 0]), float(cell[0, 0] + cell[1, 0]))
        x_hi = max(0.0, float(cell[0, 0]), float(cell[1, 0]), float(cell[0, 0] + cell[1, 0]))
        cz = float(np.linalg.norm(cell[2]))
        ax_side.plot([x_lo, x_hi, x_hi, x_lo, x_lo], [0.0, 0.0, cz, cz, 0.0], "--", color="#555555", linewidth=0.9)
    ax_side.set_aspect("equal", adjustable="datalim")
    ax_side.set_xlabel("x (Å)")
    ax_side.set_ylabel("z (Å)")
    ax_side.set_title("Side view (xz)")
    ax_side.grid(True, linestyle=":", alpha=0.35)

    if title:
        fig.suptitle(title, fontsize=11)
    fig.tight_layout()
    fig.savefig(output_png, bbox_inches="tight")
    plt.close(fig)
    return output_png


def _discover_steps(run_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    """Return (run_kind, step_descriptors) for a pipeline, multi-step directory, or single job."""
    pipe = _load_json(run_dir / "pipeline_manifest.json")
    if pipe is not None:
        descriptors: list[dict[str, Any]] = []
        for step in pipe.get("steps") or []:
            for run in step.get("runs") or []:
                rd = Path(run["run_dir"])
                picked = run.get("picked") or []
                preferred = None
                if picked:
                    cand = rd / "pipeline" / f"candidate_{int(picked[0]):03d}.extxyz"
                    if cand.is_file():
                        preferred = cand
                descriptors.append({
                    "step": step.get("step"),
                    "method": step.get("method", "unknown"),
                    "branch": run.get("branch"),
                    "run_dir": rd,
                    "preferred_structure": preferred,
                    "pipeline_status": run.get("status"),
                    "resumed": bool(run.get("resumed", False)),
                    "energies": run.get("energies"),
                })
        return "pipeline", descriptors

    if (run_dir / "manifest.json").is_file():
        m = _load_json(run_dir / "manifest.json") or {}
        method = (m.get("metadata") or {}).get("method") or run_dir.name
        return "single_job", [{"step": 1, "method": method, "branch": None, "run_dir": run_dir, "preferred_structure": None}]

    # Multi-step / batch directory: discover child run directories with manifest.json
    # (skip nested energy/ helpers, generated report/ folders, and archived *.cuda-oom-* retries).
    found = sorted(
        p.parent
        for p in run_dir.rglob("manifest.json")
        if p.parent.name != "energy"
        and "report" not in p.relative_to(run_dir).parts
        and not any(".cuda-oom-" in part for part in p.relative_to(run_dir).parts)
    )
    descriptors = []
    for idx, rd in enumerate(found, start=1):
        m = _load_json(rd / "manifest.json") or {}
        method = (m.get("metadata") or {}).get("method") or rd.name
        descriptors.append({
            "step": idx,
            "method": method,
            "branch": rd.relative_to(run_dir).as_posix(),
            "run_dir": rd,
            "preferred_structure": None,
        })
    return "multi_step", descriptors


def _format_physics_brief(metrics: dict[str, Any]) -> str:
    parts: list[str] = []
    if metrics.get("facet") is not None:
        parts.append(f"facet={metrics['facet']}")
    if metrics.get("doping") is not None:
        cnt = f"×{metrics['dopant_count']}" if metrics.get("dopant_count") is not None else ""
        parts.append(f"doping={metrics['doping']}{cnt}")
    if metrics.get("min_dopant_distance_A") is not None:
        parts.append(f"d_min={metrics['min_dopant_distance_A']} Å")
    if metrics.get("surface_energy_J_m2") is not None:
        parts.append(f"γ={metrics['surface_energy_J_m2']} J/m²")
    if metrics.get("W_adh_J_m2") is not None:
        parts.append(f"W_adh={metrics['W_adh_J_m2']} J/m²")
    if metrics.get("energy_eV") is not None:
        parts.append(f"E={metrics['energy_eV']:.4f} eV")
    if metrics.get("E_vac_eV") is not None:
        parts.append(f"E_vac={metrics['E_vac_eV']} eV")
    if metrics.get("E_bind_eV") is not None:
        parts.append(f"E_bind={metrics['E_bind_eV']} eV")
    if metrics.get("E_ads_eV") is not None:
        parts.append(f"E_ads={metrics['E_ads_eV']} eV")
    if metrics.get("E_ads_per_molecule_eV") is not None:
        parts.append(f"E_ads/N={metrics['E_ads_per_molecule_eV']} eV")
    if metrics.get("melt_rms_A"):
        rms_txt = ", ".join(f"{k}:{v}" for k, v in metrics["melt_rms_A"].items())
        parts.append(f"melt_RMS=({rms_txt}) Å")
    if metrics.get("morphology_ok") is not None:
        parts.append(f"morph_ok={metrics['morphology_ok']}")
    if metrics.get("binding_retained") is not None:
        parts.append(f"bind_ok={metrics['binding_retained']}")
    if metrics.get("converged") is False:
        parts.append("NOT_CONVERGED")
    return "; ".join(parts) if parts else "-"


def generate_report(
    run_dir: str | Path,
    *,
    output_dir: str | Path | None = None,
    copy_structures: bool = False,
    render_plots: bool = True,
) -> dict[str, Any]:
    """Build a structured report (``REPORT.md`` + ``report_summary.json``) for ``run_dir``."""
    source = Path(run_dir).resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"运行目录不存在：{source}")

    out_dir = Path(output_dir).resolve() if output_dir is not None else (source / "report")
    out_dir.mkdir(parents=True, exist_ok=True)
    kind, descriptors = _discover_steps(source)

    step_rows: list[dict[str, Any]] = []
    all_warnings: list[str] = []
    physics_notes: list[str] = []
    total_seconds = 0.0
    pipe_meta = _load_json(source / "pipeline_manifest.json") or {}
    system_type = str((pipe_meta.get("settings") or {}).get("system_type") or "auto")
    step_system_types: set[str] = set()
    used_nonspin_surface = False

    for idx, desc in enumerate(descriptors, start=1):
        rd: Path = desc["run_dir"]
        manifest = _load_json(rd / "manifest.json") or {}
        meta = manifest.get("metadata") or {}
        stages = manifest.get("stages") or []
        stage_meta = (stages[-1].get("metadata") or {}) if stages else {}
        stage_val = (stages[-1].get("validation") or {}) if stages else {}

        method = str(desc.get("method") or meta.get("method") or rd.name)
        status = str(desc.get("pipeline_status") or stage_meta.get("status") or "UNKNOWN")
        seconds = float(stage_meta.get("seconds") or 0.0)
        total_seconds += seconds
        calculator = str(meta.get("calculator") or "none")
        if meta.get("system_type") and str(meta["system_type"]) != "auto":
            step_system_types.add(str(meta["system_type"]))
        mlip_info = meta.get("mlip") if isinstance(meta.get("mlip"), dict) else None
        if mlip_info and calculator == "uma" and mlip_info.get("task") in {"oc25", "oc20"}:
            used_nonspin_surface = True
        else:
            energy_meta = ((_load_json(rd / "energy" / "manifest.json") or {}).get("metadata") or {})
            energy_mlip = energy_meta.get("mlip") if isinstance(energy_meta.get("mlip"), dict) else None
            if energy_mlip and energy_meta.get("calculator") == "uma" and energy_mlip.get("task") in {"oc25", "oc20"}:
                used_nonspin_surface = True
        model_label = (
            f"{mlip_info.get('profile')} ({calculator}/{mlip_info.get('task') or mlip_info.get('model')})"
            if mlip_info
            else calculator
        )

        best_path, best_atoms = _pick_best_structure(rd, desc.get("preferred_structure"))
        geo_metrics: dict[str, Any] = {}
        comp_counts: dict[str, int] = {}
        if best_atoms is not None:
            geo_metrics = frame_metrics(best_atoms)
            comp_counts = dict(Counter(components(best_atoms).tolist()))
            if best_atoms.cell.rank == 3:
                geo_metrics["gamma_deg"] = round(float(best_atoms.cell.angles()[2]), 2)

        physics, phys_warnings = _extract_physics(rd, method)
        step_warnings: list[str] = []
        for item in stage_val.get("warnings") or []:
            msg = item.get("message") if isinstance(item, dict) else str(item)
            if msg and msg not in step_warnings:
                step_warnings.append(msg)
        for msg in stage_meta.get("method_warnings") or []:
            if msg and msg not in step_warnings:
                step_warnings.append(msg)
        for msg in phys_warnings:
            if msg and msg not in step_warnings:
                step_warnings.append(msg)
        for msg in step_warnings:
            all_warnings.append(f"[{idx:02d}_{method}] {msg}")

        preview_rel: str | None = None
        if render_plots and best_atoms is not None:
            preview_path = out_dir / "previews" / f"{idx:02d}_{method}.png"
            try:
                render_structure_preview(
                    best_atoms,
                    preview_path,
                    title=f"Step {idx:02d}: {method} | {geo_metrics.get('formula', '')} ({geo_metrics.get('n_atoms', 0)} atoms)",
                )
                preview_rel = preview_path.relative_to(out_dir).as_posix()
            except Exception as exc:
                step_warnings.append(f"preview_render_failed: {exc}")

        copied_files: list[str] = []
        if copy_structures and best_path is not None and best_atoms is not None:
            struct_dir = out_dir / "structures"
            struct_dir.mkdir(parents=True, exist_ok=True)
            stem = f"{idx:02d}_{method}_best"
            ext_dst = struct_dir / f"{stem}.extxyz"
            write(ext_dst, best_atoms, format="extxyz")
            copied_files.append(ext_dst.relative_to(out_dir).as_posix())
            cif_dst = struct_dir / f"{stem}.cif"
            write(cif_dst, best_atoms, format="cif")
            copied_files.append(cif_dst.relative_to(out_dir).as_posix())
            for png in sorted(rd.glob("*.png")):
                png_dst = struct_dir / f"{idx:02d}_{method}_{png.name}"
                shutil.copy2(png, png_dst)
                copied_files.append(png_dst.relative_to(out_dir).as_posix())

        existing_plots = [p.as_posix() for p in sorted(rd.glob("*.png"))]
        step_rows.append({
            "step": idx,
            "method": method,
            "branch": desc.get("branch"),
            "status": status,
            "resumed": bool(desc.get("resumed", False)),
            "seconds": round(seconds, 1),
            "model": model_label,
            "run_dir": rd.as_posix(),
            "best_structure": best_path.as_posix() if best_path is not None else None,
            "geometry": geo_metrics,
            "components": comp_counts,
            "physics": physics,
            "warnings": step_warnings,
            "preview": preview_rel,
            "existing_plots": existing_plots,
            "copied_files": copied_files,
        })

    statuses = [row["status"] for row in step_rows]
    if not step_rows:
        overall = "EMPTY"
    elif "FAIL" in statuses:
        overall = "FAIL"
    elif "WARN" in statuses or all_warnings:
        overall = "WARN"
    else:
        overall = "PASS"

    if system_type == "auto" and len(step_system_types) == 1:
        system_type = next(iter(step_system_types))
    elif system_type == "auto" and len(step_system_types) > 1:
        system_type = ",".join(sorted(step_system_types))
    if "magnetic" in {system_type, *step_system_types} and used_nonspin_surface:
        physics_notes.append(
            "磁性体系（system_type=magnetic）：表面粗筛阶段使用无自旋极化的 UMA 催化任务头（oc25/oc20）以获得色散修正并避免 PBE+U 跳变；"
            "对磁性活性位点或顺磁吸附分子（O2/NO/NO2），建议将前若干低能构型交由自旋极化 DFT+U+D3 精算复核。"
        )

    summary = {
        "schema_version": "1.0",
        "generator": GENERATOR,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_dir": source.as_posix(),
        "report_dir": out_dir.as_posix(),
        "run_kind": kind,
        "system_type": system_type,
        "overall_status": overall,
        "total_steps": len(step_rows),
        "total_seconds": round(total_seconds, 1),
        "warnings_count": len(all_warnings),
        "warnings": all_warnings,
        "physics_notes": physics_notes,
        "steps": step_rows,
    }
    json_path = write_manifest(out_dir / "report_summary.json", summary)

    # Render Markdown report.
    stype_txt = f" ｜ **体系类型**：`{system_type}`" if system_type != "auto" else ""
    md: list[str] = [
        f"# Genkai 表面建模运行报告：`{source.name}`",
        "",
        f"- **来源目录**：`{source.as_posix()}`",
        f"- **运行类型**：`{kind}`{stype_txt} ｜ **总状态**：**{overall}** ｜ **步骤数**：{len(step_rows)} ｜ **累计耗时**：{round(total_seconds, 1)} s",
        f"- **告警数**：{len(all_warnings)}",
        "",
        "## 一、各阶段汇总表",
        "",
        "| 步骤 | 方法 | 状态 | 模型 | 耗时 (s) | 原子数 / 化学式 | 最小接触比 | 真空 (Å) | 关键物理指标 |",
        "|---:|---|---|---|---:|---|---:|---:|---|",
    ]
    for row in step_rows:
        geo = row["geometry"]
        n_formula = f"{geo.get('n_atoms', '-')} ({geo.get('formula', '-')})" if geo else "-"
        ratio = f"{geo['min_contact_ratio']:.3f}" if geo.get("min_contact_ratio") is not None else "-"
        vac_val = geo.get("vacuum_gap_A")
        is_bulk = row["method"] == "amorphous_bulk" or (
            row["method"] == "doped" and vac_val is not None and vac_val < 3.0
        )
        vac = "-(bulk)" if is_bulk else (f"{vac_val:.2f}" if vac_val is not None else "-")
        st = row["status"] + (" (resume)" if row["resumed"] else "")
        method_cell = f"`{row['method']}`"
        if kind == "multi_step" and row.get("branch"):
            leaf = Path(row["branch"]).name
            if leaf in {"root", "c0", "c1", "c2"} and len(Path(row["branch"]).parts) >= 2:
                leaf = "/".join(Path(row["branch"]).parts[-2:])
            if leaf and leaf != row["method"]:
                method_cell = f"`{row['method']}` ({leaf})"
        md.append(
            f"| {row['step']:02d} | {method_cell} | **{st}** | `{row['model']}` | {row['seconds']} "
            f"| {n_formula} | {ratio} | {vac} | {_format_physics_brief(row['physics'])} |"
        )

    if all_warnings or physics_notes:
        md += ["", "## 二、告警与物理提示", ""]
        for warning in all_warnings:
            md.append(f"- {warning}")
        for note in physics_notes:
            md.append(f"- **[体系提示]** {note}")

    md += ["", "## 三、各阶段最优结构与预览", ""]
    for row in step_rows:
        branch_note = f" — `{row['branch']}`" if kind == "multi_step" and row.get("branch") else ""
        md.append(f"### Step {row['step']:02d}：`{row['method']}`（{row['status']}）{branch_note}")
        if row["best_structure"]:
            md.append(f"- 最优结构：`{row['best_structure']}`")
        if row["components"]:
            comp_str = ", ".join(f"{k}: {v}" for k, v in row["components"].items())
            md.append(f"- 组分拆分：{comp_str}")
        if row["copied_files"]:
            md.append(f"- 归档副本：{', '.join(f'`{f}`' for f in row['copied_files'])}")
        if row["existing_plots"]:
            md.append(f"- 已有图表：{', '.join(f'`{p}`' for p in row['existing_plots'])}")
        if row["preview"]:
            md.append("")
            md.append(f"![Step {row['step']:02d} {row['method']}]({row['preview']})")
        md.append("")

    md_path = out_dir / "REPORT.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")
    summary["files"] = {"markdown": md_path.as_posix(), "json": json_path.as_posix()}
    write_manifest(json_path, summary)
    return summary


def run_report(
    run_dir: Path,
    *,
    output_dir: Path | None = None,
    copy_structures: bool = False,
    render_plots: bool = True,
    emit_json: bool = False,
    stream: TextIO = sys.stdout,
) -> int:
    try:
        summary = generate_report(
            run_dir,
            output_dir=output_dir,
            copy_structures=copy_structures,
            render_plots=render_plots,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"生成报告失败：{exc}", file=stream)
        return 2
    if emit_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2), file=stream)
    else:
        print(f"[报告已生成] {summary['files']['markdown']}", file=stream)
        print(
            f"    来源：{summary['source_dir']}（{summary['run_kind']}，"
            f"共 {summary['total_steps']} 步，状态 {summary['overall_status']}，告警 {summary['warnings_count']} 条）",
            file=stream,
        )
        print(f"    JSON：{summary['files']['json']}", file=stream)
    return 0
