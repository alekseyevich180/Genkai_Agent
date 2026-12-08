"""Tests for the five surface-modeling usability improvements:

1. Native ``--resume`` stage caching for single jobs and pipelines (incl. legacy manifests).
2. 2D Gauss in-plane lattice reduction, ``--orthogonalize-ab`` and ``--max-atoms`` guard in ``slab.py``.
3. Method-aware MLIP routing (``mlip: auto`` / ``mlip_routes`` / ``genkai.yaml routes``) and physical advisories.
4. Uniform ``*_best.extxyz`` outputs, ``ensure_vacuum_gap`` and manifest warning escalation.
5. One-click ``genkai report`` Markdown/JSON summary, previews and structure bundling.
"""

from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from ase import Atoms
from ase.build import bulk as ase_bulk
from ase.constraints import FixAtoms
from ase.io import write

from genkai.modeling.surface.app import jobs, pipeline
from genkai.modeling.surface.app.report import generate_report
from genkai.modeling.surface.builders.slab import SlabSettings, build_slab, load_bulk
from genkai.modeling.surface.builders.substrate import Substrate
from genkai.modeling.surface.mlip.calculators import ContactMockCalculator, relax_with_stats
from genkai.modeling.surface.mlip.mlip_config import load_config, physical_suitability_advisory
from genkai.modeling.surface.screening.amorphous_screen import (
    InterfaceSearchSettings,
    ModelSettings,
    SurfaceScreenSettings,
    screen_surfaces,
    search_interface,
)
from genkai.modeling.surface.structure_io import ensure_vacuum_gap, frame_metrics, label_components, read_frames

ROOT = Path(__file__).resolve().parents[2]
CR2O3_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "09_Cr2O3_corundum_mp-19399.cif"
CEO2_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "05_CeO2_fluorite_mp-20194.cif"
SNO2_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "04_SnO2_cassiterite_rutile_mp-856.cif"
AMORPHOUS_TIO2 = ROOT / "examples" / "recipes" / "inputs" / "a-TiO2.vasp"


# ---------------------------------------------------------------------------
# 1. Native --resume checkpointing
# ---------------------------------------------------------------------------


def test_job_resume_skips_passed_and_reruns_on_param_change(tmp_path: Path) -> None:
    bulk_path = tmp_path / "cu.cif"
    write(bulk_path, ase_bulk("Cu", "fcc", a=3.6, cubic=True))
    job_file = tmp_path / "slab_job.yaml"
    out_dir = tmp_path / "out_slab"
    job_file.write_text(
        f"method: slab\nbulk: {bulk_path}\nfacet: '111'\nmin_slab_size: 6\nmin_vacuum_size: 12\noutput: {out_dir}\n",
        encoding="utf-8",
    )

    buf1 = io.StringIO()
    assert jobs.command_run([job_file], overwrite=False, quiet=True, stream=buf1) == 0
    log_mtime_1 = (out_dir / "run.log").stat().st_mtime_ns
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["stages"][-1]["metadata"].get("job_fingerprint")

    # Resuming with identical parameters must skip execution completely.
    time.sleep(0.05)
    buf2 = io.StringIO()
    assert jobs.command_run([job_file], overwrite=False, resume=True, quiet=True, stream=buf2) == 0
    assert "续跑跳过" in buf2.getvalue()
    assert (out_dir / "run.log").stat().st_mtime_ns == log_mtime_1

    # Changing a parameter invalidates the fingerprint and forces a rerun.
    job_file.write_text(
        f"method: slab\nbulk: {bulk_path}\nfacet: '111'\nmin_slab_size: 8\nmin_vacuum_size: 12\noutput: {out_dir}\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    buf3 = io.StringIO()
    assert jobs.command_run([job_file], overwrite=False, resume=True, quiet=True, stream=buf3) == 0
    assert "续跑跳过" not in buf3.getvalue()
    assert (out_dir / "run.log").stat().st_mtime_ns > log_mtime_1


def test_legacy_manifest_without_fingerprint_can_resume(tmp_path: Path) -> None:
    bulk_path = tmp_path / "cu.cif"
    write(bulk_path, ase_bulk("Cu", "fcc", a=3.6, cubic=True))
    job_file = tmp_path / "slab_job.yaml"
    out_dir = tmp_path / "out_legacy"
    job_file.write_text(
        f"method: slab\nbulk: {bulk_path}\nfacet: '100'\nmin_slab_size: 6\nmin_vacuum_size: 12\noutput: {out_dir}\n",
        encoding="utf-8",
    )
    assert jobs.command_run([job_file], overwrite=False, quiet=True, stream=io.StringIO()) == 0

    # Strip job_fingerprint to simulate a historical manifest created before this feature.
    manifest_path = out_dir / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["stages"][-1]["metadata"].pop("job_fingerprint", None)
    manifest_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    [job] = jobs.load_job_file(job_file)
    ok, cached, reason = jobs.can_resume_job(job)
    assert ok, reason
    assert cached is not None and cached.resumed is True


def test_pipeline_resume_recovers_after_failed_step(tmp_path: Path) -> None:
    out_dir = tmp_path / "pipe_run"
    pipe_file = tmp_path / "pipe.yaml"
    # Step 2 intentionally asks for S vacancy on SnO2 -> FAIL on step 2, PASS on step 1.
    pipe_file.write_text(
        f"output: {out_dir}\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n    min_slab_size: 6\n"
        "  - method: vacancy\n    element: S\n    vacancy_counts: [1]\n    samples_per_count: 1\n",
        encoding="utf-8",
    )
    buf1 = io.StringIO()
    assert jobs.command_run([pipe_file], overwrite=False, quiet=True, stream=buf1) == 1
    step1_log = out_dir / "01_slab" / "root" / "run.log"
    assert step1_log.is_file()
    step1_mtime = step1_log.stat().st_mtime_ns

    # Fix step 2 to O vacancy and resume: step 1 should be skipped, step 2 should succeed.
    pipe_file.write_text(
        f"output: {out_dir}\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n    min_slab_size: 6\n"
        "  - method: vacancy\n    element: O\n    vacancy_counts: [1]\n    samples_per_count: 1\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    buf2 = io.StringIO()
    assert jobs.command_run([pipe_file], overwrite=False, resume=True, quiet=True, stream=buf2) == 0
    assert step1_log.stat().st_mtime_ns == step1_mtime
    pmanifest = json.loads((out_dir / "pipeline_manifest.json").read_text(encoding="utf-8"))
    assert pmanifest["status"] in {"PASS", "WARN"}
    assert pmanifest["steps"][0]["runs"][0]["resumed"] is True
    assert pmanifest["steps"][1]["runs"][0]["resumed"] is False


# ---------------------------------------------------------------------------
# 2. Slab 2D Gauss reduction, orthogonalize_ab and max_atoms guard
# ---------------------------------------------------------------------------


def test_slab_2d_gauss_reduction_shrinks_skewed_corundum_cell() -> None:
    bulk = load_bulk(CR2O3_BULK)
    reduced = build_slab(
        bulk,
        facet="1-102",
        settings=SlabSettings(min_slab_size=10.0, min_vacuum_size=18.0, min_lateral_size=12.0, reduce_in_plane=True),
        miller_basis="conventional",
    )
    legacy = build_slab(
        bulk,
        facet="1-102",
        settings=SlabSettings(min_slab_size=10.0, min_vacuum_size=18.0, min_lateral_size=12.0, reduce_in_plane=False),
        miller_basis="conventional",
    )
    assert reduced.geometry["in_plane_reduced"] is True
    assert abs(reduced.geometry["gamma_deg"] - 90.0) < 1.0
    assert reduced.geometry["n_atoms"] < legacy.geometry["n_atoms"] * 0.5
    assert min(reduced.geometry["lateral_widths_A"]) >= 12.0 - 1e-6


def test_slab_orthogonalize_ab_produces_rectangular_hex_supercell() -> None:
    bulk = load_bulk(CEO2_BULK)
    result = build_slab(
        bulk,
        facet="111",
        settings=SlabSettings(
            min_slab_size=8.0, min_vacuum_size=15.0, min_lateral_size=10.0, orthogonalize_ab=True
        ),
        miller_basis="conventional",
    )
    assert result.geometry["orthogonalized_ab"] is True
    assert abs(result.geometry["gamma_deg"] - 90.0) < 1.0
    assert min(result.geometry["lateral_widths_A"]) >= 10.0 - 1e-6


def test_slab_max_atoms_guard_and_large_slab_warning() -> None:
    bulk = load_bulk(CEO2_BULK)
    with pytest.raises(ValueError, match="exceeding --max-atoms"):
        build_slab(
            bulk,
            facet="111",
            settings=SlabSettings(min_slab_size=8.0, min_vacuum_size=15.0, min_lateral_size=10.0, max_atoms=40),
            miller_basis="conventional",
        )
    warned = build_slab(
        bulk,
        facet="111",
        settings=SlabSettings(
            min_slab_size=8.0, min_vacuum_size=15.0, min_lateral_size=10.0, large_slab_warning_atoms=50
        ),
        miller_basis="conventional",
    )
    assert any(issue.code == "large_slab" for issue in warned.validation.warnings)


# ---------------------------------------------------------------------------
# 3. Method-aware MLIP routing & physical suitability advisories
# ---------------------------------------------------------------------------


def test_mlip_auto_and_routes_select_appropriate_task_heads(tmp_path: Path) -> None:
    cfg_path = tmp_path / "genkai.yaml"
    cfg_path.write_text(
        f"""version: 1
default: uma_omat
profiles:
  uma_omat:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p1
    task: omat
    device: cpu
  uma_oc25:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: oc25
    device: cpu
routes:
  vacancy: uma_omat
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    p_bulk, note_bulk = cfg.select_for_method("amorphous_bulk", "auto")
    p_ads, note_ads = cfg.select_for_method("adsorbate", "auto")
    p_clu, _ = cfg.select_for_method("cluster_search", "auto")
    p_vac, note_vac = cfg.select_for_method("vacancy", "auto")
    assert p_bulk.name == "uma_omat" and note_bulk
    assert p_ads.name == "uma_oc25" and note_ads
    assert p_clu.name == "uma_oc25"
    assert p_vac.name == "uma_omat" and "routes.vacancy" in (note_vac or "")

    adv_omat_ads = physical_suitability_advisory("adsorbate", p_bulk, cfg)
    assert adv_omat_ads is not None and "uma_oc25" in adv_omat_ads
    assert physical_suitability_advisory("adsorbate", p_ads, cfg) is None
    adv_oc25_bulk = physical_suitability_advisory("amorphous_bulk", p_ads, cfg)
    assert adv_oc25_bulk is not None and "uma_omat" in adv_oc25_bulk


def test_pipeline_mlip_routes_and_check_physical_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "genkai.yaml"
    cfg_path.write_text(
        f"""version: 1
default: uma_omat
profiles:
  uma_omat:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p1
    task: omat
    device: cpu
  uma_oc25:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: oc25
    device: cpu
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(jobs, "probe_profile", lambda profile, root: {"python": "3.12"})

    pipe_file = tmp_path / "routed_pipe.yaml"
    pipe_file.write_text(
        f"config: {cfg_path}\n"
        "mlip: uma_omat\n"
        "mlip_routes:\n"
        "  adsorbate: uma_oc25\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n"
        "  - method: relax\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Sn]\n",
        encoding="utf-8",
    )
    loaded = pipeline.load_pipeline(pipe_file)
    assert loaded.steps[1].template.profile is not None and loaded.steps[1].template.profile.name == "uma_omat"
    assert loaded.steps[2].template.profile is not None and loaded.steps[2].template.profile.name == "uma_oc25"

    # Now verify physical advisory appears when adsorbate explicitly uses omat without D3.
    warn_file = tmp_path / "omat_ads_pipe.yaml"
    warn_file.write_text(
        f"config: {cfg_path}\n"
        "mlip: uma_omat\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Sn]\n    mlip: uma_omat\n",
        encoding="utf-8",
    )
    buf = io.StringIO()
    assert jobs.command_check([warn_file], buf) == 0
    assert "[物理提示]" in buf.getvalue() and "uma_oc25" in buf.getvalue()


# ---------------------------------------------------------------------------
# 4. Uniform *_best.extxyz, ensure_vacuum_gap & manifest warning escalation
# ---------------------------------------------------------------------------


def test_ensure_vacuum_gap_extends_thin_orthogonal_cell() -> None:
    atoms = Atoms(
        "Cu2",
        positions=[[0.0, 0.0, 0.5], [1.8, 1.8, 3.0]],
        cell=[3.6, 3.6, 10.0],
        pbc=True,
    )
    atoms.set_constraint(FixAtoms(indices=[0]))
    added = ensure_vacuum_gap(atoms, min_vacuum=12.0)
    assert added == pytest.approx(5.0)
    assert atoms.cell.array[2, 2] == pytest.approx(15.0)
    assert frame_metrics(atoms)["vacuum_gap_A"] >= 12.0 - 1e-3
    assert frame_metrics(atoms)["n_fixed"] == 1


def test_amorphous_screen_writes_best_extxyz_and_convergence_fields(tmp_path: Path) -> None:
    model = ModelSettings(calculator="none", max_steps=5, seed=7)
    surf_dir = tmp_path / "amorphous_surfaces"
    s_manifest = screen_surfaces(
        AMORPHOUS_TIO2,
        SurfaceScreenSettings(periods=1, samples=2, vacuum=12.0, min_lateral_size=5.0, both_sides_free=False),
        model,
        surf_dir,
        export=("cif",),
    )
    best_surf = Path(s_manifest["files"]["best_structure"])
    assert best_surf.name == "surface_best.extxyz" and best_surf.is_file()
    assert "converged" in s_manifest["samples"][0] and "n_steps" in s_manifest["samples"][0]
    assert "not_converged" in s_manifest["validation"]

    # Interface search should also produce interface_best.extxyz with vacuum >= 12 A.
    slab_res = build_slab(
        load_bulk(SNO2_BULK),
        facet="110",
        settings=SlabSettings(min_slab_size=6.0, min_vacuum_size=12.0, min_lateral_size=6.0),
        miller_basis="conventional",
    )
    label_components(slab_res.atoms, "substrate")
    sub = Substrate(atoms=slab_res.atoms, record={"source": "test"})
    iface_dir = tmp_path / "amorphous_interface"
    i_manifest = search_interface(
        sub,
        AMORPHOUS_TIO2,
        InterfaceSearchSettings(thickness=4.0, film_fit="cut", n_rotations=1, n_trials=2, screen_steps=2),
        model,
        iface_dir,
        export=("cif",),
    )
    best_iface = Path(i_manifest["files"]["best_structure"])
    assert best_iface.name == "interface_best.extxyz" and best_iface.is_file()
    [best_frame] = read_frames(best_iface)
    assert frame_metrics(best_frame)["vacuum_gap_A"] >= 12.0 - 1e-3
    assert "converged" in i_manifest["candidates"][0]


def test_relax_with_stats_and_warning_escalation(tmp_path: Path) -> None:
    atoms = Atoms("Cu2", positions=[[0, 0, 0], [0, 0, 2.5]], cell=[10, 10, 10], pbc=True)
    stats = relax_with_stats(atoms, ContactMockCalculator(), fmax=0.05, steps=5)
    assert set(stats) == {"energy_eV", "max_force_eV_A", "n_steps", "converged"}
    assert stats["converged"] is True

    # Simulate an unconverged relax manifest & low melt-RMS amorphous_bulk manifest on a real-profile job.
    fake_out = tmp_path / "fake_run"
    fake_out.mkdir()
    (fake_out / "relax_manifest.json").write_text(
        json.dumps({"settings": {"fmax": 0.02}, "validation": {"not_converged": [0]}}),
        encoding="utf-8",
    )
    (fake_out / "amorphous_bulk_manifest.json").write_text(
        json.dumps({"validation": {"warnings": ["sample 0: Sn moved only 0.343 A (RMS) during the melt (< 1.5 A)"]}}),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "genkai.yaml"
    cfg_path.write_text(
        f"version: 1\ndefault: emt\nprofiles:\n  emt:\n    backend: emt\n    python: {sys.executable}\n    device: cpu\n",
        encoding="utf-8",
    )
    profile = load_config(cfg_path).select("emt")
    dummy_job = jobs.Job(
        source=tmp_path / "j.yaml",
        index=None,
        method=jobs.METHODS["relax"],
        values={},
        raw={},
        output=fake_out,
        profile=profile,
    )
    escalated, all_warns = jobs._collect_method_warnings(dummy_job, since=0.0)
    assert len(escalated) == 2 and len(all_warns) == 2
    assert any("未在步数上限内收敛" in m for m in escalated)
    assert any("0.343 A" in m for m in escalated)


# ---------------------------------------------------------------------------
# 5. One-click genkai report
# ---------------------------------------------------------------------------


def test_genkai_report_on_pipeline_generates_markdown_json_previews_and_copies(tmp_path: Path) -> None:
    out_dir = tmp_path / "pipe_for_report"
    pipe_file = tmp_path / "pipe.yaml"
    pipe_file.write_text(
        f"output: {out_dir}\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n    min_slab_size: 6\n"
        "  - method: vacancy\n    element: O\n    vacancy_counts: [1]\n    samples_per_count: 1\n",
        encoding="utf-8",
    )
    assert jobs.command_run([pipe_file], overwrite=False, quiet=True, stream=io.StringIO()) == 0

    rep_dir = tmp_path / "bundle_report"
    rc = jobs.main(["report", str(out_dir), "-o", str(rep_dir), "--copy-structures"])
    assert rc == 0
    assert (rep_dir / "REPORT.md").is_file()
    assert (rep_dir / "report_summary.json").is_file()
    assert (rep_dir / "previews" / "01_slab.png").is_file()
    assert (rep_dir / "previews" / "02_vacancy.png").is_file()
    assert (rep_dir / "structures" / "01_slab_best.extxyz").is_file()
    assert (rep_dir / "structures" / "01_slab_best.cif").is_file()
    assert (rep_dir / "structures" / "02_vacancy_best.extxyz").is_file()

    summary = json.loads((rep_dir / "report_summary.json").read_text(encoding="utf-8"))
    assert summary["run_kind"] == "pipeline"
    assert summary["total_steps"] == 2
    assert summary["steps"][0]["geometry"]["n_atoms"] > 0
    md_text = (rep_dir / "REPORT.md").read_text(encoding="utf-8")
    assert "Genkai 表面建模运行报告" in md_text and "previews/01_slab.png" in md_text
