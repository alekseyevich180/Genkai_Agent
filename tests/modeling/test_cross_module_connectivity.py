"""Cross-module connectivity integration tests across structure_io, mlip, builders, screening, and app."""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

import pytest
from ase import Atoms
from ase.build import bulk as ase_bulk
from ase.io import write

from genkai.modeling.surface.app import jobs, pipeline
from genkai.modeling.surface.app.report import generate_report
from genkai.modeling.surface.builders.substrate import add_substrate_arguments, substrate_from_args
from genkai.modeling.surface.mlip.mlip_config import load_config, physical_suitability_advisory
from genkai.modeling.surface.structure_io import sha256_of

ROOT = Path(__file__).resolve().parents[2]
CR2O3_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "09_Cr2O3_corundum_mp-19399.cif"
CEO2_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "05_CeO2_fluorite_mp-20194.cif"
SNO2_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "04_SnO2_cassiterite_rutile_mp-856.cif"
AL2O3_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "07_Al2O3_alpha_corundum_mp-1143.cif"


def test_all_methods_registered_in_pipeline_and_substrate_options_aligned() -> None:
    """Every YAML method in app.jobs is wired into app.pipeline and exposes valid templates & substrate flags."""
    assert set(jobs.METHODS) == set(pipeline.STEP_KINDS)
    for name in jobs.METHODS:
        template = jobs.render_template(name)
        assert f"method: {name}" in template
        assert "--resume" in template
        buf = io.StringIO()
        jobs.describe_method(name, buf)
        assert name in buf.getvalue()

    for sub_method in ("sam", "ald", "sam_search", "amorphous_interface"):
        keys = set(jobs.METHODS[sub_method].keys)
        assert {"no_reduce_in_plane", "orthogonalize_ab", "slab_max_atoms"} <= keys


def test_pipeline_mlip_auto_keeps_builders_structure_only_and_routes_mlip_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Top-level mlip: auto must route MLIP-required steps and pick: lowest_energy without activating slab/vacancy."""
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
  relax: uma_omat
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(jobs, "probe_profile", lambda profile, root: {"python": "3.12"})

    cluster_xyz = tmp_path / "pt4.xyz"
    write(cluster_xyz, Atoms("Pt4", positions=[[0, 0, 0], [2.7, 0, 0], [1.35, 2.3, 0], [1.35, 0.8, 2.2]]))

    pipe_file = tmp_path / "auto_pipe.yaml"
    pipe_file.write_text(
        f"config: {cfg_path}\n"
        "mlip: auto\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n"
        "  - method: vacancy\n    vacancy_counts: [1]\n    samples_per_count: 2\n    pick: lowest_energy\n"
        f"  - method: cluster_search\n    cluster: {cluster_xyz}\n    n_trials: 2\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Sn]\n    mlip: auto\n",
        encoding="utf-8",
    )
    loaded = pipeline.load_pipeline(pipe_file)
    # Structure-only builders stay structure-only unless opted in explicitly.
    assert loaded.steps[0].template.profile is None
    assert loaded.steps[1].template.profile is None
    # pick: lowest_energy energy_template routes relax -> uma_omat.
    assert loaded.steps[1].energy_template is not None
    assert loaded.steps[1].energy_template.profile is not None
    assert loaded.steps[1].energy_template.profile.name == "uma_omat"
    # MLIP-required cluster_search & explicitly opted-in adsorbate route to oc25.
    assert loaded.steps[2].template.profile is not None
    assert loaded.steps[2].template.profile.name == "uma_oc25"
    assert loaded.steps[3].template.profile is not None
    assert loaded.steps[3].template.profile.name == "uma_oc25"


def test_pipeline_lowest_energy_resume_preserves_upstream_checksums_and_reports(tmp_path: Path) -> None:
    """End-to-end 3-step pipeline with EMT pick: lowest_energy: fail step 3 -> --resume -> genkai report."""
    bulk_path = tmp_path / "cu.cif"
    write(bulk_path, ase_bulk("Cu", "fcc", a=3.6, cubic=True))
    cfg_path = tmp_path / "genkai.yaml"
    cfg_path.write_text(
        f"""version: 1
default: emt
profiles:
  emt:
    backend: emt
    python: {sys.executable}
    device: cpu
    settings:
      fmax: 0.2
      max_steps: 5
""",
        encoding="utf-8",
    )
    out_dir = tmp_path / "emt_pipe"
    pipe_file = tmp_path / "pipe.yaml"
    # First run: Step 3 requests non-existent Pt site on Cu slab -> Steps 1 & 2 (incl. energy relax) pass, Step 3 fails.
    pipe_file.write_text(
        f"config: {cfg_path}\n"
        "mlip: emt\n"
        f"output: {out_dir}\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {bulk_path}\n    facet: '111'\n    min_slab_size: 5\n    min_lateral_size: 6\n"
        "  - method: cluster\n    cluster_element: Cu\n    cluster_atoms: 4\n"
        "    cluster_structures: [fcc, hcp]\n    pick: lowest_energy\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Pt]\n    n_trials_single: 2\n",
        encoding="utf-8",
    )
    buf1 = io.StringIO()
    assert jobs.command_run([pipe_file], overwrite=False, quiet=True, stream=buf1) == 1

    s1_log = out_dir / "01_slab" / "root" / "run.log"
    s1_cand = out_dir / "01_slab" / "root" / "pipeline" / "candidate_000.extxyz"
    s2_log = out_dir / "02_cluster" / "c0" / "run.log"
    s2_all = out_dir / "02_cluster" / "c0" / "pipeline" / "all_candidates.extxyz"
    s2_energy_log = out_dir / "02_cluster" / "c0" / "energy" / "run.log"
    for p in (s1_log, s1_cand, s2_log, s2_all, s2_energy_log):
        assert p.is_file(), f"missing {p}"

    before_mtimes = {p: p.stat().st_mtime_ns for p in (s1_log, s1_cand, s2_log, s2_all, s2_energy_log)}
    before_hashes = {p: sha256_of(p) for p in (s1_cand, s2_all)}

    # Fix Step 3 to Cu and resume: Steps 1, 2, AND Step 2's energy relax must all resume cleanly without rewriting files.
    pipe_file.write_text(
        f"config: {cfg_path}\n"
        "mlip: emt\n"
        f"output: {out_dir}\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {bulk_path}\n    facet: '111'\n    min_slab_size: 5\n    min_lateral_size: 6\n"
        "  - method: cluster\n    cluster_element: Cu\n    cluster_atoms: 4\n"
        "    cluster_structures: [fcc, hcp]\n    pick: lowest_energy\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Cu]\n    n_trials_single: 2\n",
        encoding="utf-8",
    )
    time.sleep(0.05)
    buf2 = io.StringIO()
    assert jobs.command_run([pipe_file], overwrite=False, resume=True, quiet=True, stream=buf2) == 0

    for p, mtime in before_mtimes.items():
        assert p.stat().st_mtime_ns == mtime, f"{p.name} was unexpectedly rewritten on --resume"
    for p, digest in before_hashes.items():
        assert sha256_of(p) == digest

    pmanifest = json.loads((out_dir / "pipeline_manifest.json").read_text(encoding="utf-8"))
    assert pmanifest["status"] in {"PASS", "WARN"}
    assert pmanifest["steps"][0]["runs"][0]["resumed"] is True
    assert pmanifest["steps"][1]["runs"][0]["resumed"] is True
    assert pmanifest["steps"][1]["runs"][0]["energy_resumed"] is True
    assert pmanifest["steps"][2]["runs"][0]["resumed"] is False

    # End-to-end report generation on the resumed pipeline.
    rep_dir = tmp_path / "rep_out"
    summary = generate_report(out_dir, output_dir=rep_dir, copy_structures=True, render_plots=True)
    assert summary["run_kind"] == "pipeline"
    assert summary["total_steps"] == 3
    assert summary["steps"][0]["resumed"] is True
    assert summary["steps"][1]["resumed"] is True
    assert (rep_dir / "REPORT.md").is_file()
    assert (rep_dir / "structures" / "03_adsorbate_best.extxyz").is_file()
    assert (rep_dir / "previews" / "03_adsorbate.png").is_file()


def test_substrate_bulk_cli_supports_2d_reduction_orthogonalize_and_max_atoms() -> None:
    """builders.substrate inherits slab 2D Gauss reduction and honors --orthogonalize-ab and --slab-max-atoms."""
    parser = argparse.ArgumentParser()
    add_substrate_arguments(parser)

    args_cr = parser.parse_args([
        "--bulk", str(CR2O3_BULK),
        "--facet", "1-102",
        "--min-slab-size", "10",
        "--min-lateral-size", "12",
    ])
    sub_cr = substrate_from_args(args_cr)
    assert sub_cr.record["in_plane_reduced"] is True
    assert abs(sub_cr.record["gamma_deg"] - 90.0) < 1.0
    assert sub_cr.record["n_atoms"] < 350

    args_ortho = parser.parse_args([
        "--bulk", str(CEO2_BULK),
        "--facet", "111",
        "--min-slab-size", "8",
        "--min-lateral-size", "10",
        "--orthogonalize-ab",
    ])
    sub_ortho = substrate_from_args(args_ortho)
    assert sub_ortho.record["orthogonalized_ab"] is True
    assert abs(sub_ortho.record["gamma_deg"] - 90.0) < 1.0

    args_guard = parser.parse_args([
        "--bulk", str(CEO2_BULK),
        "--facet", "111",
        "--min-slab-size", "8",
        "--min-lateral-size", "10",
        "--slab-max-atoms", "40",
    ])
    with pytest.raises(ValueError, match="exceeding --max-atoms"):
        substrate_from_args(args_guard)


def test_report_single_doped_bulk_and_multi_step_legacy_cluster_skips_oom(tmp_path: Path) -> None:
    """genkai report formats bulk doped runs, parses legacy cluster_search CSV, and skips *.cuda-oom-* archives."""
    batch_root = tmp_path / "batch_run"
    doped_dir = batch_root / "01_doped_al2o3"
    doped_yaml = tmp_path / "doped.yaml"
    doped_yaml.write_text(
        f"method: doped\n"
        f"input: {AL2O3_BULK}\n"
        "host_element: Al\n"
        "dopant_element: Zn\n"
        "dopant_counts: [1]\n"
        "supercell: [2, 1, 1]\n"
        f"output: {doped_dir}\n",
        encoding="utf-8",
    )
    assert jobs.command_run([doped_yaml], overwrite=False, quiet=True, stream=io.StringIO()) == 0

    # Single-job report on bulk doped run.
    single_rep = tmp_path / "single_doped_report"
    single_sum = generate_report(doped_dir, output_dir=single_rep, render_plots=False)
    assert single_sum["run_kind"] == "single_job"
    assert single_sum["steps"][0]["physics"]["doping"] == "Al->Zn"
    assert "-(bulk)" in (single_rep / "REPORT.md").read_text(encoding="utf-8")

    # Add a synthetic legacy cluster_search dir (CSV only, no cluster_search_manifest.json) + an archived OOM retry dir.
    legacy_cs = batch_root / "02_ceo2_100_Cu8"
    (legacy_cs / "mlip_output").mkdir(parents=True)
    slab = Atoms("Cu4", positions=[[0, 0, 1], [2, 0, 1], [0, 2, 3], [2, 2, 3]], cell=[6, 6, 18], pbc=True)
    write(legacy_cs / "mlip_output" / "mlip_best_structure.cif", slab)
    (legacy_cs / "mlip_output" / "mlip_energy_table.csv").write_text(
        "trial,energy,detached,min_slab_cluster_distance\n"
        "0,-1.5,True,5.2\n"
        "1,-4.25,False,2.1\n"
        "2,-3.80,False,2.2\n",
        encoding="utf-8",
    )
    (legacy_cs / "manifest.json").write_text(
        json.dumps({
            "metadata": {"method": "cluster_search", "calculator": "uma", "mlip": {"profile": "uma", "task": "oc25"}},
            "stages": [{"metadata": {"status": "PASS", "seconds": 12.3}, "validation": {"warnings": []}}],
        }),
        encoding="utf-8",
    )

    oom_dir = batch_root / "02_ceo2_100_Cu8.cuda-oom-abcd1234" / "output"
    oom_dir.mkdir(parents=True)
    (oom_dir / "manifest.json").write_text(
        json.dumps({"metadata": {"method": "cluster_search"}, "stages": [{"metadata": {"status": "FAIL"}}]}),
        encoding="utf-8",
    )

    multi_rep = tmp_path / "multi_report"
    multi_sum = generate_report(batch_root, output_dir=multi_rep, render_plots=False)
    assert multi_sum["run_kind"] == "multi_step"
    assert multi_sum["total_steps"] == 2  # OOM archive excluded!
    cs_step = next(s for s in multi_sum["steps"] if s["method"] == "cluster_search")
    assert cs_step["physics"]["E_bind_eV"] == pytest.approx(-4.25)
    md_text = (multi_rep / "REPORT.md").read_text(encoding="utf-8")
    assert "02_ceo2_100_Cu8" in md_text
    assert "E_bind=-4.25 eV" in md_text
    assert "cuda-oom" not in md_text


def test_all_structure_examples_and_recipes_pass_check() -> None:
    """All offline structure-only YAML examples and recipes stay 100% valid against current CLI/pipeline schemas."""
    surface_jobs = sorted((ROOT / "examples" / "surface_jobs").glob("*.yaml"))
    recipes = sorted(
        p for p in (ROOT / "examples" / "recipes").glob("*.yaml")
        if "_mlip_" not in p.name
    )
    assert len(surface_jobs) >= 11
    assert len(recipes) >= 10
    for yaml_path in [*surface_jobs, *recipes]:
        buf = io.StringIO()
        rc = jobs.command_check([yaml_path], buf)
        assert rc == 0, f"{yaml_path.name} failed check:\n{buf.getvalue()}"


def _write_five_head_uma_config(cfg_path: Path) -> Path:
    cfg_path.write_text(
        f"""version: 1
default: uma_omat
profiles:
  uma_omat:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: omat
    device: cpu
  uma_oc25:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: oc25
    device: cpu
  uma_omol:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: omol
    device: cpu
  uma_odac:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: odac
    device: cpu
  uma_omc:
    backend: uma
    python: {sys.executable}
    model: uma-s-1p2
    task: omc
    device: cpu
""",
        encoding="utf-8",
    )
    return cfg_path


def test_system_type_routes_all_uma_task_heads_and_advisories(tmp_path: Path) -> None:
    """system_type drives 2D (system_type, method) UMA head routing and tailored non-blocking advisories."""
    cfg = load_config(_write_five_head_uma_config(tmp_path / "genkai.yaml"))

    expected = [
        ("auto", "slab", None, "uma_omat"),
        ("auto", "adsorbate", None, "uma_oc25"),
        ("auto", "relax", "sam", "uma_oc25"),
        ("auto", "relax", "cluster", "uma_oc25"),
        ("auto", "relax", "vacancy", "uma_omat"),
        ("auto", "relax", "ald", "uma_omat"),
        ("magnetic", "relax", "ald", "uma_omat"),
        ("inorganic", "slab", None, "uma_omat"),
        ("inorganic", "cluster_search", None, "uma_oc25"),
        ("magnetic", "vacancy", None, "uma_omat"),
        ("magnetic", "adsorbate", None, "uma_oc25"),
        ("catalysis", "slab", None, "uma_oc25"),
        ("catalysis", "relax", None, "uma_oc25"),
        ("catalysis", "amorphous_bulk", None, "uma_omat"),
        ("solvated", "adsorbate", None, "uma_oc25"),
        ("solvated", "relax", None, "uma_oc25"),
        ("solvated", "amorphous_bulk", None, "uma_omat"),
        ("molecule", "relax", None, "uma_omol"),
        ("molecule", "amorphous_bulk", None, "uma_omol"),
        ("mof", "adsorbate", None, "uma_odac"),
        ("mof", "relax", None, "uma_odac"),
        ("molecular_crystal", "relax", None, "uma_omc"),
        ("molecular_crystal", "amorphous_bulk", None, "uma_omc"),
    ]
    for stype, method, ctx, want_profile in expected:
        prof, note = cfg.select_for_method(method, "auto", system_type=stype, context_method=ctx)
        assert prof.name == want_profile, f"({stype}, {method}, ctx={ctx}) routed to {prof.name}, expected {want_profile}"
        assert note is not None

    # Matched selections stay clean for non-magnetic systems; magnetic + oc25 surface emits spin-DFT reminder.
    assert physical_suitability_advisory("adsorbate", cfg.profiles["uma_oc25"], cfg, system_type="inorganic") is None
    assert physical_suitability_advisory("relax", cfg.profiles["uma_odac"], cfg, system_type="mof") is None
    assert physical_suitability_advisory("relax", cfg.profiles["uma_omc"], cfg, system_type="molecular_crystal") is None
    assert physical_suitability_advisory("relax", cfg.profiles["uma_omol"], cfg, system_type="molecule") is None
    assert physical_suitability_advisory("adsorbate", cfg.profiles["uma_oc25"], cfg, system_type="solvated") is None
    assert physical_suitability_advisory("slab", cfg.profiles["uma_oc25"], cfg, system_type="catalysis") is None
    assert physical_suitability_advisory("vacancy", cfg.profiles["uma_omat"], cfg, system_type="magnetic") is None

    mag_surf = physical_suitability_advisory("adsorbate", cfg.profiles["uma_oc25"], cfg, system_type="magnetic")
    assert mag_surf is not None and "自旋极化 DFT+U+D3" in mag_surf
    mag_sam_pick = physical_suitability_advisory(
        "relax", cfg.profiles["uma_oc25"], cfg, system_type="magnetic", context_method="sam"
    )
    assert mag_sam_pick is not None and "自旋极化 DFT+U+D3" in mag_sam_pick
    mof_mismatch = physical_suitability_advisory("adsorbate", cfg.profiles["uma_omat"], cfg, system_type="mof")
    assert mof_mismatch is not None and "uma_odac" in mof_mismatch
    solv_mismatch = physical_suitability_advisory("adsorbate", cfg.profiles["uma_omat"], cfg, system_type="solvated")
    assert solv_mismatch is not None and "uma_oc25" in solv_mismatch

    # Invalid system_type is rejected in both single-job and pipeline loaders.
    bad_job = tmp_path / "bad_job.yaml"
    bad_job.write_text(f"method: slab\nsystem_type: superconductor\nbulk: {SNO2_BULK}\nfacet: '110'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="未知的 system_type"):
        jobs.load_job_file(bad_job)

    bad_pipe = tmp_path / "bad_pipe.yaml"
    bad_pipe.write_text(
        f"system_type: plasma\npipeline:\n  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="未知的 system_type"):
        pipeline.load_pipeline(bad_pipe)


def test_pipeline_and_jobs_system_type_context_routing_and_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pipeline pick: lowest_energy context routing, jobs: top-level inheritance, and magnetic report notes."""
    cfg_path = _write_five_head_uma_config(tmp_path / "genkai.yaml")
    monkeypatch.setattr(jobs, "probe_profile", lambda profile, root: {"python": "3.12"})
    acid_file = ROOT / "agents" / "Agent" / "skills" / "surface-modeling" / "examples" / "4-acid.vasp"

    # 1. Pipeline with system_type: magnetic -> vacancy energy_pick uses omat; cluster/sam energy_pick & adsorbate use oc25.
    pipe_file = tmp_path / "mag_pipe.yaml"
    pipe_file.write_text(
        f"config: {cfg_path}\n"
        "system_type: magnetic\n"
        "mlip: auto\n"
        "pipeline:\n"
        f"  - method: slab\n    bulk: {SNO2_BULK}\n    facet: '110'\n    repeat_xy: [2, 2]\n"
        "  - method: vacancy\n    vacancy_counts: [1]\n    samples_per_count: 2\n    pick: lowest_energy\n"
        "  - method: cluster\n    cluster_element: Pt\n    cluster_atoms: 4\n    pick: lowest_energy\n"
        f"  - method: sam\n    molecule: {acid_file}\n    binding_mode: monodentate\n    counts: [1]\n    pick: lowest_energy\n"
        "  - method: adsorbate\n    molecule: CO\n    site_symbols: [Sn]\n    mlip: auto\n",
        encoding="utf-8",
    )
    loaded = pipeline.load_pipeline(pipe_file)
    assert loaded.system_type == "magnetic"
    assert loaded.steps[1].energy_template is not None and loaded.steps[1].energy_template.profile.name == "uma_omat"
    assert loaded.steps[2].energy_template is not None and loaded.steps[2].energy_template.profile.name == "uma_oc25"
    assert loaded.steps[3].energy_template is not None and loaded.steps[3].energy_template.profile.name == "uma_oc25"
    assert loaded.steps[4].template.profile is not None and loaded.steps[4].template.profile.name == "uma_oc25"

    check_buf = io.StringIO()
    assert pipeline.check_pipeline(loaded, check_buf) == 0
    check_text = check_buf.getvalue()
    assert "体系类型：magnetic" in check_text
    assert "先用 uma_omat 弛豫全部候选" in check_text
    assert "先用 uma_oc25 弛豫全部候选" in check_text
    assert "自旋极化 DFT+U+D3" in check_text

    # 2. jobs: top-level system_type inheritance + per-job override.
    slab_file = tmp_path / "slab.cif"
    write(slab_file, ase_bulk("Cu", "fcc", a=3.6, cubic=True))
    batch_file = tmp_path / "batch_jobs.yaml"
    batch_file.write_text(
        f"config: {cfg_path}\n"
        "system_type: mof\n"
        "jobs:\n"
        f"  - method: relax\n    structures: {slab_file}\n    mlip: auto\n"
        f"  - method: relax\n    structures: {slab_file}\n    system_type: molecular_crystal\n    mlip: auto\n",
        encoding="utf-8",
    )
    loaded_jobs = jobs.load_job_file(batch_file)
    assert [j.system_type for j in loaded_jobs] == ["mof", "molecular_crystal"]
    assert [j.profile.name for j in loaded_jobs] == ["uma_odac", "uma_omc"]

    # 3. report.py records system_type and non-escalating physics_notes for magnetic runs (incl. energy/manifest.json).
    mag_run = tmp_path / "mag_run"
    sam_step = mag_run / "01_sam"
    (sam_step / "energy").mkdir(parents=True)
    slab = Atoms("Fe2O3", positions=[[0, 0, 1], [2, 0, 1], [1, 1, 2], [0, 2, 2], [2, 2, 2]], cell=[6, 6, 18], pbc=True)
    write(sam_step / "sam_structures.extxyz", slab)
    (sam_step / "manifest.json").write_text(
        json.dumps({
            "metadata": {"method": "sam", "calculator": "none", "system_type": "magnetic"},
            "stages": [{"metadata": {"status": "PASS", "seconds": 3.2}, "validation": {"warnings": []}}],
        }),
        encoding="utf-8",
    )
    (sam_step / "energy" / "manifest.json").write_text(
        json.dumps({
            "metadata": {
                "method": "relax",
                "calculator": "uma",
                "system_type": "magnetic",
                "mlip": {"profile": "uma_oc25", "task": "oc25"},
            },
            "stages": [{"metadata": {"status": "PASS", "seconds": 8.4}, "validation": {"warnings": []}}],
        }),
        encoding="utf-8",
    )
    rep_dir = tmp_path / "mag_report"
    rep = generate_report(mag_run, output_dir=rep_dir, render_plots=False)
    assert rep["system_type"] == "magnetic"
    assert rep["overall_status"] == "PASS"
    assert rep["warnings_count"] == 0
    assert any("自旋极化 DFT+U+D3" in note for note in rep["physics_notes"])
    md_text = (rep_dir / "REPORT.md").read_text(encoding="utf-8")
    assert "**体系类型**：`magnetic`" in md_text
    assert "**[体系提示]**" in md_text
