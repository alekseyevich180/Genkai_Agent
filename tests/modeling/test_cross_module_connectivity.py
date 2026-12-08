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
