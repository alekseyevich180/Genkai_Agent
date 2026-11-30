"""Substitutional doping builder, CLI integration, and bulk/surface pipeline chaining."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest
import yaml
from ase import Atoms
from ase.build import bulk
from ase.calculators.emt import EMT
from ase.io import read, write

from genkai.modeling.surface.app import jobs
from genkai.modeling.surface.app.pipeline import PipelineError, load_pipeline
from genkai.modeling.surface.builders.amorphous_overlayer import check_amorphous_bulk
from genkai.modeling.surface.builders.doped import (
    DopedBuildError,
    DopedSettings,
    main,
    run_doped,
)
from genkai.modeling.surface.builders.slab import SlabSettings, build_slab, load_bulk
from genkai.modeling.surface.structure_io import components, frame_metrics, label_components, read_frames

ROOT = Path(__file__).resolve().parents[2]
AL2O3_BULK = ROOT / "sample" / "crystals" / "stable" / "cif" / "07_Al2O3_alpha_corundum_mp-1143.cif"
SNO2_BULK = ROOT / "tests" / "se4c02105_surface_fullrun" / "automatic_modeling" / "sno2_101" / "bulk_from_materials_project.cif"
H2O = ROOT / "agents" / "Agent" / "skills" / "surface-modeling" / "examples" / "H2O.xyz"
AL2O3_60_MATRIX = (2, -1, 0, -1, 2, 0, -1, -1, 2)


def _write_yaml(path: Path, data: dict) -> Path:
    path.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return path


def test_doped_al2o3_near_cubic_60atom_zn_substitution_and_vasp_export(tmp_path: Path) -> None:
    settings = DopedSettings(
        host_element="Al",
        dopant_element="Zn",
        dopant_counts=(1, 2),
        samples_per_count=1,
        placement="spread",
        supercell_matrix=AL2O3_60_MATRIX,
        seed=42,
    )
    result = run_doped(AL2O3_BULK, settings, tmp_path / "doped", export=("cif", "vasp"))
    manifest = result.manifest

    assert manifest["mode"] == "structure-only"
    assert manifest["evidence_level"] == "heuristic"
    assert manifest["energies_available"] is False
    assert manifest["supercell"]["n_atoms"] == 60
    assert manifest["supercell"]["determinant"] == 6
    assert min(manifest["supercell"]["face_to_face_widths_A"]) > 7.4
    assert len(result.frames) == 2

    f1, f2 = result.frames
    assert len(f1) == len(f2) == 60
    assert f1.get_chemical_formula(mode="hill") == "Al23O36Zn"
    assert f2.get_chemical_formula(mode="hill") == "Al22O36Zn2"
    assert not f1.constraints and not f2.constraints
    assert manifest["candidates"][0]["min_dopant_distance_A"] is None
    assert manifest["candidates"][1]["min_dopant_distance_A"] > 4.5

    # Exported VASP POSCAR files must have consistent, contiguous species blocks (Al, O, Zn) for standard POTCAR.
    for idx, expected_counts in ((0, ["23", "36", "1"]), (1, ["22", "36", "2"])):
        poscar = (tmp_path / "doped" / "exports" / f"doped_{idx:03d}.vasp").read_text(encoding="utf-8").splitlines()
        species_line = poscar[5].split()
        counts_line = poscar[6].split()
        assert species_line == ["Al", "O", "Zn"]
        assert counts_line == expected_counts
        recovered = read(tmp_path / "doped" / "exports" / f"doped_{idx:03d}.vasp", format="vasp")
        assert len(recovered) == 60 and frame_metrics(recovered)["min_contact_ratio"] > 0.8


def test_spread_vs_nearest_placement_and_validation_errors(tmp_path: Path) -> None:
    spread = run_doped(
        AL2O3_BULK,
        DopedSettings("Al", "Zn", dopant_counts=(2,), placement="spread", supercell_matrix=AL2O3_60_MATRIX),
        tmp_path / "spread",
        export=(),
    )
    nearest = run_doped(
        AL2O3_BULK,
        DopedSettings("Al", "Zn", dopant_counts=(2,), placement="nearest", supercell_matrix=AL2O3_60_MATRIX),
        tmp_path / "nearest",
        export=(),
    )
    d_spread = spread.manifest["candidates"][0]["min_dopant_distance_A"]
    d_nearest = nearest.manifest["candidates"][0]["min_dopant_distance_A"]
    assert d_spread > d_nearest > 2.0

    with pytest.raises(DopedBuildError, match="differ"):
        DopedSettings("Al", "Al")
    with pytest.raises(DopedBuildError, match="Unknown dopant_element"):
        DopedSettings("Al", "NotAnElement")
    with pytest.raises(DopedBuildError, match="at most one"):
        DopedSettings("Al", "Zn", supercell=(2, 2, 2), min_atoms=60)
    with pytest.raises(DopedBuildError, match="positive integer determinant"):
        DopedSettings("Al", "Zn", supercell_matrix=(-1, 0, 0, 0, 1, 0, 0, 0, 1))
    with pytest.raises(DopedBuildError, match="exceeds selectable"):
        run_doped(AL2O3_BULK, DopedSettings("Al", "Zn", dopant_counts=(5,)), tmp_path / "too_many", export=())
    assert main(["--input", str(AL2O3_BULK), "--host-element", "Fe", "--dopant-element", "Zn", "--output-dir", str(tmp_path / "missing")]) == 2


def test_slab_doping_preserves_fix_atoms_components_and_surface_depth(tmp_path: Path) -> None:
    slab = build_slab(load_bulk(SNO2_BULK), facet="110", settings=SlabSettings()).atoms.repeat((2, 2, 1))
    label_components(slab, "substrate")
    slab_path = tmp_path / "sno2_slab.extxyz"
    write(slab_path, slab, format="extxyz")
    fixed_before = len(slab.constraints[0].get_indices())
    top_sn = max(atom.position[2] for atom in slab if atom.symbol == "Sn")

    result = run_doped(
        slab_path,
        DopedSettings("Sn", "Ti", dopant_counts=(1, 2), surface_depth=2.5, placement="spread"),
        tmp_path / "slab_doped",
        export=(),
    )
    assert len(result.frames) == 2
    for frame, rec in zip(result.frames, result.manifest["candidates"]):
        assert len(frame) == len(slab)
        assert len(frame.constraints[0].get_indices()) == fixed_before
        assert set(components(frame).tolist()) == {"substrate"}
        for idx in rec["dopant_indices"]:
            assert frame[idx].symbol == "Ti"
            assert frame.positions[idx, 2] >= top_sn - 2.5 - 1e-6


def test_doped_with_emt_relaxation_records_real_energies(tmp_path: Path) -> None:
    cu_path = tmp_path / "Cu.cif"
    write(cu_path, bulk("Cu", "fcc", a=3.61, cubic=True))
    result = run_doped(
        cu_path,
        DopedSettings("Cu", "Ag", dopant_counts=(1,), supercell=(2, 2, 2), max_steps=15, fmax=0.1),
        tmp_path / "cu_ag",
        calculator=EMT(),
        calculator_name="emt",
        export=(),
    )
    assert result.manifest["evidence_level"] == "empirical_potential"
    assert result.manifest["energies_available"] is True
    assert "energy_eV" in result.manifest["candidates"][0]
    assert result.frames[0].get_chemical_formula(mode="hill") == "AgCu31"


@pytest.mark.integration
def test_pipeline_chains_doped_bulk_to_amorphous_bulk_with_branches(tmp_path: Path) -> None:
    cu_path = tmp_path / "Cu.cif"
    write(cu_path, bulk("Cu", "fcc", a=3.61, cubic=True))
    config = _write_yaml(tmp_path / "genkai.yaml", {
        "version": 1,
        "default": "test_emt",
        "profiles": {"test_emt": {"backend": "emt", "python": sys.executable, "device": "cpu"}},
    })
    pipe_file = _write_yaml(tmp_path / "doped_to_amorphous.yaml", {
        "output": "runs/cu_ag_amorphous",
        "config": str(config),
        "mlip": "test_emt",
        "pipeline": [
            {
                "method": "doped",
                "input": str(cu_path),
                "supercell": [2, 2, 2],
                "host_element": "Cu",
                "dopant_element": "Ag",
                "dopant_counts": [1, 2],
                "placement": "spread",
                "export": ["cif", "vasp"],
                "pick": "all",
            },
            {
                "method": "amorphous_bulk",
                "melt_temperature": 2500,
                "melt_ps": 0.15,
                "quench_rate": 20000,
                "final_temperature": 300,
                "anneal_ps": 0.05,
                "max_steps": 30,
                "fmax": 0.1,
                "trajectory_interval": 0,
                "export": ["cif", "vasp"],
            },
        ],
    })
    pipe = load_pipeline(pipe_file)
    assert [s.method for s in pipe.steps] == ["doped", "amorphous_bulk"]
    assert pipe.steps[0].makes == "bulk" and pipe.steps[0].kind.stage == 0
    assert pipe.steps[1].defaults_applied == {"supercell": "[1, 1, 1]"}

    assert jobs.main(["check", str(pipe_file)]) == 0
    assert jobs.main(["run", "--quiet", str(pipe_file)]) == 0

    out = tmp_path / "runs" / "cu_ag_amorphous"
    manifest = json.loads((out / "pipeline_manifest.json").read_text(encoding="utf-8"))
    assert manifest["status"] in {"PASS", "WARN"}
    assert len(manifest["structures"]) == 2

    leaves = read_frames(out / "pipeline_structures.extxyz")
    formulas = [frame.get_chemical_formula(mode="hill") for frame in leaves]
    assert formulas == ["AgCu31", "Ag2Cu30"]
    for idx, frame in enumerate(leaves):
        assert len(frame) == 32
        check_amorphous_bulk(frame)
        assert not frame.constraints
        poscar = (out / "02_amorphous_bulk" / f"c{idx}" / "exports" / "amorphous_bulk_000.vasp").read_text(encoding="utf-8").splitlines()
        assert poscar[5].split() == ["Cu", "Ag"]


@pytest.mark.integration
def test_pipeline_chains_slab_to_doped_to_adsorbate_and_rejects_bad_order(tmp_path: Path) -> None:
    pipe_file = _write_yaml(tmp_path / "slab_doped_ads.yaml", {
        "output": "runs/surface_doped",
        "pipeline": [
            {"method": "slab", "bulk": str(SNO2_BULK), "facet": "110", "repeat_xy": [2, 2]},
            {"method": "doped", "host_element": "Sn", "dopant_element": "Ti", "dopant_counts": [1], "surface_depth": 2.5},
            {"method": "adsorbate", "molecule": str(H2O), "site_symbols": ["Ti"], "coverage_counts": [1],
             "patterns": ["uniform"], "n_trials_single": 4},
        ],
    })
    assert jobs.main(["check", str(pipe_file)]) == 0
    assert jobs.main(["run", "--quiet", str(pipe_file)]) == 0
    [leaf] = read_frames(tmp_path / "runs" / "surface_doped" / "pipeline_structures.extxyz")
    assert "Ti" in leaf.get_chemical_symbols() and "H" in leaf.get_chemical_symbols()
    assert frame_metrics(leaf)["vacuum_gap_A"] >= 10.0 - 1e-6
    assert leaf.constraints

    bad_bulk = _write_yaml(tmp_path / "bad_bulk.yaml", {
        "pipeline": [
            {"method": "slab", "bulk": str(SNO2_BULK), "facet": "110"},
            {"method": "amorphous_bulk", "melt_temperature": 3000},
        ],
    })
    with pytest.raises(PipelineError) as err:
        load_pipeline(bad_bulk)
    assert any("体相晶体" in msg for msg in err.value.problems)
