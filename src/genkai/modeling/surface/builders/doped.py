"""Substitutional doping of bulk crystals and surface slabs.

    crystal or slab (CIF, POSCAR, extxyz, ...)
    -> optional supercell expansion (``supercell``, ``supercell_matrix`` or ``min_atoms``)
    -> select host-element sites (all bulk sites, or slab sites within ``surface_depth`` / z window
       and allowed ``components``)
    -> substitute ``dopant_counts`` host atoms with ``dopant_element``
       (``spread`` maximizes periodic dopant-dopant separation; ``nearest`` pairs them; ``random`` samples uniformly)
    -> stably group species so VASP POSCAR exports have contiguous element blocks while preserving
       ``FixAtoms`` constraints and per-atom ``component`` labels
    -> optional MLIP single-point or relaxation (structure-only when ``calculator=none``)
    -> doped_structures.extxyz + doped_NNN.extxyz + doped_manifest.json (+ optional CIF/VASP exports)
"""

from __future__ import annotations

import argparse
import itertools
import math
import random
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

import numpy as np
from ase import Atoms
from ase.build import make_supercell
from ase.calculators.calculator import Calculator
from ase.data import atomic_numbers

from ..mlip.calculators import CALCULATORS, add_mace_arguments, build_calculator, evidence_for, relax
from ..structure_io import (
    CLASH_RATIO,
    components,
    export_frames,
    frame_metrics,
    has_components,
    read_structure,
    sha256_of,
    write_frames,
    write_manifest,
)
from .amorphous_bulk import cell_heights, choose_supercell
from .amorphous_overlayer import density_g_cm3
from .substrate import ensure_fixed_bottom, parse_export, parse_ints

GENERATOR = "genkai.modeling.surface.builders.doped"
PLACEMENTS = ("spread", "random", "nearest")
EXACT_COMBINATION_LIMIT = 5000


class DopedBuildError(ValueError):
    """Input or settings that cannot produce valid doped structures."""


@dataclass
class DopedSettings:
    host_element: str
    dopant_element: str
    dopant_counts: tuple[int, ...] = (1,)
    samples_per_count: int = 1
    placement: str = "spread"
    supercell: tuple[int, int, int] | None = None
    supercell_matrix: tuple[int, ...] | None = None  # 9 ints in row-major 3x3 order
    min_atoms: int | None = None
    allowed_components: tuple[str, ...] = ("substrate",)
    surface_depth: float | None = None
    z_frac_min: float = 0.0
    z_frac_max: float = 1.0
    fixed_fraction: float = 0.0
    seed: int = 42
    fmax: float = 0.05
    max_steps: int = 0
    relax_cell: bool = False

    def __post_init__(self) -> None:
        self.host_element = self.host_element.strip()
        self.dopant_element = self.dopant_element.strip()
        if self.host_element not in atomic_numbers or self.host_element == "X":
            raise DopedBuildError(f"Unknown host_element {self.host_element!r}; pass a valid chemical symbol such as Al.")
        if self.dopant_element not in atomic_numbers or self.dopant_element == "X":
            raise DopedBuildError(
                f"Unknown dopant_element {self.dopant_element!r}; pass a valid chemical symbol such as Zn."
            )
        if self.host_element == self.dopant_element:
            raise DopedBuildError("dopant_element must differ from host_element.")

        counts = tuple(sorted({int(c) for c in self.dopant_counts}))
        if not counts or min(counts) < 1:
            raise DopedBuildError("dopant_counts must contain positive integers, e.g. 1,2.")
        self.dopant_counts = counts

        if self.samples_per_count < 1:
            raise DopedBuildError("samples_per_count must be >= 1.")
        if self.placement not in PLACEMENTS:
            raise DopedBuildError(f"placement must be one of {', '.join(PLACEMENTS)}; got {self.placement!r}.")

        expansion_modes = sum(x is not None for x in (self.supercell, self.supercell_matrix, self.min_atoms))
        if expansion_modes > 1:
            raise DopedBuildError("Specify at most one of supercell, supercell_matrix, and min_atoms.")

        if self.supercell is not None:
            self.supercell = tuple(int(n) for n in self.supercell)  # type: ignore[assignment]
            if len(self.supercell) != 3 or min(self.supercell) < 1:
                raise DopedBuildError("supercell needs three positive integers, e.g. 2,2,2.")
        if self.supercell_matrix is not None:
            self.supercell_matrix = tuple(int(n) for n in self.supercell_matrix)
            if len(self.supercell_matrix) != 9:
                raise DopedBuildError("supercell_matrix needs 9 integers (row-major 3x3 matrix).")
            matrix = np.array(self.supercell_matrix, dtype=int).reshape(3, 3)
            det = int(round(float(np.linalg.det(matrix))))
            if det <= 0:
                raise DopedBuildError(
                    f"supercell_matrix must have a positive integer determinant (right-handed cell); got det={det}."
                )
        if self.min_atoms is not None and self.min_atoms < 1:
            raise DopedBuildError("min_atoms must be >= 1.")

        if self.surface_depth is not None and self.surface_depth <= 0:
            raise DopedBuildError("surface_depth must be positive (A).")
        if not 0.0 <= self.z_frac_min <= self.z_frac_max <= 1.0:
            raise DopedBuildError("z_frac_min and z_frac_max must satisfy 0 <= min <= max <= 1.")
        if not 0.0 <= self.fixed_fraction < 1.0:
            raise DopedBuildError("fixed_fraction must be in [0, 1).")
        if self.max_steps < 0 or self.fmax <= 0:
            raise DopedBuildError("max_steps must be >= 0 and fmax must be positive.")


# ---------------------------------------------------------------------------
# Supercell and site selection
# ---------------------------------------------------------------------------


def parse_dopant_counts(text: str | Sequence[int] | None) -> tuple[int, ...]:
    if text is None:
        return (1,)
    if not isinstance(text, str):
        counts = [int(item) for item in text]
    else:
        counts = [int(item.strip()) for item in text.split(",") if item.strip()]
    if not counts or min(counts) < 1:
        raise DopedBuildError("dopant_counts must contain positive integers, e.g. 1,2.")
    return tuple(sorted(set(counts)))


def _preserve_components_after_expand(source: Atoms, expanded: Atoms) -> Atoms:
    """Keep per-atom ``component`` labels after ``make_supercell`` when present."""
    if has_components(source) and not has_components(expanded):
        unique = set(components(source).tolist())
        if len(unique) == 1:
            label = next(iter(unique))
            expanded.set_array("component", np.full(len(expanded), label, dtype="U16"))
    return expanded


def expand_structure(atoms: Atoms, settings: DopedSettings) -> tuple[Atoms, dict[str, Any]]:
    """Apply optional supercell expansion (repeat, matrix, or min_atoms) before doping."""
    requested = any(x is not None for x in (settings.supercell, settings.supercell_matrix, settings.min_atoms))
    if not requested:
        expanded = atoms.copy()
        report: dict[str, Any] = {
            "expanded": False,
            "mode": "none",
            "n_atoms": len(expanded),
            "formula": expanded.get_chemical_formula(mode="hill"),
        }
        if expanded.cell.rank == 3 and expanded.pbc.any():
            report["cell_lengths_A"] = [round(float(v), 4) for v in expanded.cell.lengths()]
            report["cell_angles_deg"] = [round(float(v), 3) for v in expanded.cell.angles()]
            report["face_to_face_widths_A"] = [round(float(w), 3) for w in cell_heights(expanded)]
            if expanded.pbc.all():
                report["density_g_cm3"] = round(density_g_cm3(expanded, float(expanded.get_volume())), 4)
        return expanded, report

    if atoms.cell.rank < 3 or not atoms.pbc.any():
        raise DopedBuildError("Supercell expansion requires a 3D periodic cell.")

    if settings.supercell_matrix is not None:
        matrix = np.array(settings.supercell_matrix, dtype=int).reshape(3, 3)
        expanded = make_supercell(atoms, matrix)
        expanded = _preserve_components_after_expand(atoms, expanded)
        mode = "matrix"
        detail: dict[str, Any] = {
            "matrix": matrix.tolist(),
            "determinant": int(round(float(np.linalg.det(matrix)))),
        }
    else:
        if settings.supercell is not None:
            reps = settings.supercell
            mode = "repeat"
        else:
            assert settings.min_atoms is not None
            reps = (1, 1, 1) if len(atoms) >= settings.min_atoms else choose_supercell(atoms, settings.min_atoms)
            mode = "min_atoms"
        expanded = atoms.repeat(reps)
        detail = {"repeats": list(reps)}

    expanded.pbc = atoms.pbc
    report = {
        "expanded": True,
        "mode": mode,
        **detail,
        "n_atoms": len(expanded),
        "formula": expanded.get_chemical_formula(mode="hill"),
        "cell_lengths_A": [round(float(v), 4) for v in expanded.cell.lengths()],
        "cell_angles_deg": [round(float(v), 3) for v in expanded.cell.angles()],
        "face_to_face_widths_A": [round(float(w), 3) for w in cell_heights(expanded)],
    }
    if expanded.pbc.all():
        report["density_g_cm3"] = round(density_g_cm3(expanded, float(expanded.get_volume())), 4)
    return expanded, report


def selectable_host_indices(
    atoms: Atoms,
    host_element: str,
    *,
    allowed_components: tuple[str, ...] = ("substrate",),
    surface_depth: float | None = None,
    z_frac_min: float = 0.0,
    z_frac_max: float = 1.0,
) -> list[int]:
    """Return host-atom indices eligible for substitution."""
    labels = components(atoms)
    allowed = np.ones(len(atoms), dtype=bool) if not allowed_components else np.isin(labels, list(allowed_components))
    top = float(atoms.positions[allowed, 2].max()) if allowed.any() else 0.0
    use_scaled = bool(atoms.cell.rank == 3)
    scaled = atoms.get_scaled_positions(wrap=True) if use_scaled else None

    indices: list[int] = []
    for atom in atoms:
        if atom.symbol != host_element or not allowed[atom.index]:
            continue
        if surface_depth is not None:
            if atom.position[2] < top - surface_depth:
                continue
        elif scaled is not None:
            if not (z_frac_min <= scaled[atom.index, 2] <= z_frac_max):
                continue
        indices.append(int(atom.index))

    if not indices:
        available = sorted(set(atoms.get_chemical_symbols()))
        where = (
            f"within {surface_depth} A of the top"
            if surface_depth is not None
            else f"in z_frac [{z_frac_min}, {z_frac_max}]"
        )
        scope = f" of component(s) {', '.join(allowed_components)}" if allowed_components else ""
        raise DopedBuildError(
            f"No {host_element} atoms{scope} found {where}. Available elements: {', '.join(available)}."
        )
    return indices


def _pair_metrics(distances: np.ndarray, combo: tuple[int, ...]) -> tuple[float, float]:
    """Return (minimum pairwise distance, mean pairwise distance) for ``combo``."""
    if len(combo) < 2:
        return float("inf"), float("inf")
    pair_vals = [float(distances[i, j]) for i, j in itertools.combinations(combo, 2)]
    return min(pair_vals), float(np.mean(pair_vals))


def _greedy_candidate(
    candidates: list[int],
    count: int,
    distances: np.ndarray,
    start: int,
    *,
    maximize: bool,
    rng: random.Random,
) -> tuple[int, ...]:
    chosen = [start]
    remaining = [idx for idx in candidates if idx != start]
    while len(chosen) < count:
        scored = []
        for idx in remaining:
            d_min = min(float(distances[idx, prev]) for prev in chosen)
            d_mean = float(np.mean([float(distances[idx, prev]) for prev in chosen]))
            tie = rng.random()
            key = (-round(d_min, 6), -round(d_mean, 6), tie) if maximize else (round(d_min, 6), round(d_mean, 6), tie)
            scored.append((key, idx))
        scored.sort(key=lambda item: item[0])
        pick = scored[0][1]
        chosen.append(pick)
        remaining.remove(pick)
    return tuple(sorted(chosen))


def sample_dopant_sets(
    atoms: Atoms,
    candidates: list[int],
    dopant_count: int,
    samples: int,
    placement: str,
    rng: random.Random,
) -> list[tuple[int, ...]]:
    """Select ``samples`` distinct host-index tuples of size ``dopant_count``."""
    if dopant_count < 1 or dopant_count > len(candidates):
        raise DopedBuildError(
            f"dopant_count={dopant_count} is out of range for {len(candidates)} selectable host sites."
        )
    total = math.comb(len(candidates), dopant_count)
    target = min(samples, total)

    if dopant_count == 1:
        pool = list(candidates)
        if placement == "random":
            rng.shuffle(pool)
        return [(idx,) for idx in pool[:target]]

    if placement == "random":
        if total <= target:
            combos = list(itertools.combinations(candidates, dopant_count))
            rng.shuffle(combos)
            return combos[:target]
        selected: set[tuple[int, ...]] = set()
        while len(selected) < target:
            selected.add(tuple(sorted(rng.sample(candidates, dopant_count))))
        return sorted(selected)

    periodic = bool(atoms.pbc.any()) and atoms.cell.rank == 3
    distances = atoms.get_all_distances(mic=periodic)
    maximize = placement == "spread"

    if total <= EXACT_COMBINATION_LIMIT:
        pool_combos = list(itertools.combinations(candidates, dopant_count))
    else:
        seen: set[tuple[int, ...]] = set()
        starts = list(candidates)
        rng.shuffle(starts)
        greedy_budget = min(len(starts), max(64, target * 16))
        for start in starts[:greedy_budget]:
            seen.add(_greedy_candidate(candidates, dopant_count, distances, start, maximize=maximize, rng=rng))
        random_budget = max(256, target * 32)
        while len(seen) < min(total, greedy_budget + random_budget):
            seen.add(tuple(sorted(rng.sample(candidates, dopant_count))))
        pool_combos = sorted(seen)

    ranked = []
    for combo in pool_combos:
        d_min, d_mean = _pair_metrics(distances, combo)
        tie = rng.random()
        key = (-round(d_min, 6), -round(d_mean, 6), tie) if maximize else (round(d_min, 6), round(d_mean, 6), tie)
        ranked.append((key, combo))
    ranked.sort(key=lambda item: item[0])
    return [combo for _, combo in ranked[:target]]


def group_by_species(
    atoms: Atoms,
    preferred_order: Sequence[str] | None = None,
) -> tuple[Atoms, list[int]]:
    """Reorder atoms into contiguous species blocks (preserving constraints and consistent POTCAR order)."""
    symbols = atoms.get_chemical_symbols()
    present = set(symbols)
    species_order: list[str] = []
    if preferred_order:
        for symbol in preferred_order:
            if symbol in present and symbol not in species_order:
                species_order.append(symbol)
    for symbol in symbols:
        if symbol not in species_order:
            species_order.append(symbol)
    order = [idx for sym in species_order for idx, s in enumerate(symbols) if s == sym]
    return atoms[order], order


def substitute_atoms(
    atoms: Atoms,
    site_set: tuple[int, ...],
    dopant_element: str,
    *,
    group_species: bool = True,
) -> tuple[Atoms, list[int]]:
    """Replace ``site_set`` with ``dopant_element``; return (doped atoms, dopant indices in output)."""
    base_species: list[str] = []
    for sym in atoms.get_chemical_symbols():
        if sym not in base_species:
            base_species.append(sym)
    if dopant_element not in base_species:
        base_species.append(dopant_element)

    doped = atoms.copy()
    for index in site_set:
        doped[index].symbol = dopant_element
    if group_species:
        doped, order = group_by_species(doped, preferred_order=base_species)
        inv = {old_idx: new_idx for new_idx, old_idx in enumerate(order)}
        dopant_indices = sorted(inv[old_idx] for old_idx in site_set)
    else:
        dopant_indices = sorted(site_set)
    return doped, dopant_indices


def _max_force(atoms: Atoms) -> float:
    return float(np.linalg.norm(atoms.get_forces(), axis=1).max()) if len(atoms) else 0.0


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


@dataclass
class DopedRunResult:
    frames: list[Atoms]
    manifest: dict[str, Any]
    structures_path: Path
    sample_paths: list[Path]
    manifest_path: Path
    exported: list[Path]


def run_doped(
    input_path: str | Path,
    settings: DopedSettings,
    output_dir: str | Path,
    *,
    calculator: Calculator | None = None,
    calculator_name: str = "none",
    model: dict[str, Any] | None = None,
    input_format: str | None = None,
    export: Sequence[str] = ("cif",),
) -> DopedRunResult:
    """Generate substitutionally doped bulk or slab structures and write manifest/exports."""
    if calculator_name != "none" and calculator is None:
        raise DopedBuildError(f"Calculator {calculator_name!r} requested without an initialized calculator instance.")

    outdir = Path(output_dir)
    outdir.mkdir(parents=True, exist_ok=True)

    source_atoms, used_format = read_structure(input_path, input_format)
    base_atoms, supercell_report = expand_structure(source_atoms, settings)
    base_atoms, constraint_source = ensure_fixed_bottom(base_atoms, settings.fixed_fraction)

    all_host = selectable_host_indices(
        base_atoms,
        settings.host_element,
        allowed_components=(),
        surface_depth=None,
        z_frac_min=0.0,
        z_frac_max=1.0,
    )
    selectable = selectable_host_indices(
        base_atoms,
        settings.host_element,
        allowed_components=settings.allowed_components,
        surface_depth=settings.surface_depth,
        z_frac_min=settings.z_frac_min,
        z_frac_max=settings.z_frac_max,
    )
    for count in settings.dopant_counts:
        if count > len(selectable):
            raise DopedBuildError(
                f"Requested dopant count {count} exceeds selectable {settings.host_element} sites ({len(selectable)})."
            )
        if count >= len(base_atoms):
            raise DopedBuildError(
                f"Requested dopant count {count} would replace every atom in the structure ({len(base_atoms)} atoms)."
            )

    rng = random.Random(settings.seed)
    periodic = bool(base_atoms.pbc.any()) and base_atoms.cell.rank == 3
    distances = base_atoms.get_all_distances(mic=periodic)
    frames: list[Atoms] = []
    sample_paths: list[Path] = []
    records: list[dict[str, Any]] = []
    warnings: list[str] = []

    frame_id = 0
    for count in settings.dopant_counts:
        combos = sample_dopant_sets(base_atoms, selectable, count, settings.samples_per_count, settings.placement, rng)
        for sample_idx, combo in enumerate(combos):
            clock = time.perf_counter()
            doped, dopant_indices = substitute_atoms(base_atoms, combo, settings.dopant_element, group_species=True)
            min_d, mean_d = _pair_metrics(distances, combo)

            energy_info: dict[str, Any] = {}
            if calculator_name != "none":
                assert calculator is not None
                if settings.max_steps > 0:
                    energy = relax(
                        doped, calculator, fmax=settings.fmax, steps=settings.max_steps, cell=settings.relax_cell
                    )
                else:
                    doped.calc = calculator
                    energy = float(doped.get_potential_energy())
                max_f = _max_force(doped)
                energy_info = {
                    "energy_eV": round(energy, 6),
                    "energy_per_atom_eV": round(energy / len(doped), 6),
                    "max_force_eV_A": round(max_f, 4),
                    "converged": (max_f <= settings.fmax * 1.0001) if settings.max_steps > 0 else None,
                    "relaxed_cell": settings.relax_cell if settings.max_steps > 0 else False,
                }
                if settings.max_steps > 0 and not energy_info["converged"]:
                    warnings.append(
                        f"frame {frame_id}: relaxation not converged (max force {energy_info['max_force_eV_A']} eV/A)."
                    )

            doped.arrays.pop("momenta", None)
            doped.info = {
                "task": "doped",
                "role": "doped",
                "host_element": settings.host_element,
                "dopant_element": settings.dopant_element,
                "dopant_count": count,
                "sample": sample_idx,
                "frame_id": frame_id,
            }
            metrics = frame_metrics(doped)
            ratio = metrics.get("min_contact_ratio")
            if ratio is not None and ratio < CLASH_RATIO:
                warnings.append(f"frame {frame_id}: atoms too close (min contact ratio {ratio} < {CLASH_RATIO}).")

            scaled_dopants = (
                doped.get_scaled_positions(wrap=True)[dopant_indices].tolist() if doped.cell.rank == 3 else None
            )
            sample_path = write_frames(outdir / f"doped_{frame_id:03d}.extxyz", [doped])
            sample_paths.append(sample_path)
            frames.append(doped)

            rec: dict[str, Any] = {
                "frame_id": frame_id,
                "dopant_count": count,
                "sample": sample_idx,
                "formula": doped.get_chemical_formula(mode="hill"),
                "n_atoms": len(doped),
                "host_substituted_fraction": round(count / len(all_host), 6),
                "total_atomic_fraction": round(count / len(doped), 6),
                "substituted_source_indices": list(combo),
                "dopant_indices": dopant_indices,
                "dopant_positions_A": [[round(float(x), 5) for x in pos] for pos in doped.positions[dopant_indices]],
                "dopant_scaled_positions": (
                    [[round(float(x), 6) for x in pos] for pos in scaled_dopants] if scaled_dopants is not None else None
                ),
                "min_dopant_distance_A": round(min_d, 4) if math.isfinite(min_d) else None,
                "mean_dopant_distance_A": round(mean_d, 4) if math.isfinite(mean_d) else None,
                "min_contact_ratio": ratio,
                "n_fixed": metrics.get("n_fixed", 0),
                "file": sample_path.as_posix(),
                "wall_seconds": round(time.perf_counter() - clock, 3),
                **energy_info,
            }
            if doped.cell.rank == 3 and doped.pbc.all():
                rec["density_g_cm3"] = round(density_g_cm3(doped, float(doped.get_volume())), 4)
            records.append(rec)
            frame_id += 1

    structures_path = write_frames(outdir / "doped_structures.extxyz", frames)
    exported = export_frames(frames, outdir / "exports", "doped", export) if export else []

    calculating = calculator_name != "none"
    manifest = {
        "schema_version": "1.0",
        "generator": GENERATOR,
        "mode": "doped-relaxed" if (calculating and settings.max_steps > 0) else ("doped-sp" if calculating else "structure-only"),
        "calculator": calculator_name,
        "model": model or {},
        "evidence_level": evidence_for(calculator_name) if calculating else "heuristic",
        "scientific_calculation_started": calculating,
        "energies_available": calculating,
        "note": (
            "Substitutional doping with MLIP evaluation; check convergence and charge-compensation assumptions."
            if calculating
            else "Geometric substitutional doping only (unrelaxed; calculator=none)."
        ),
        "input": {
            "path": Path(input_path).as_posix(),
            "format": used_format,
            "sha256": sha256_of(input_path),
            "formula": source_atoms.get_chemical_formula(mode="hill"),
            "n_atoms": len(source_atoms),
        },
        "supercell": supercell_report,
        "constraints": constraint_source,
        "site_selection": {
            "host_element": settings.host_element,
            "dopant_element": settings.dopant_element,
            "total_host_sites": len(all_host),
            "selectable_host_sites": len(selectable),
            "allowed_components": list(settings.allowed_components),
            "surface_depth_A": settings.surface_depth,
            "z_frac_window": None if settings.surface_depth is not None else [settings.z_frac_min, settings.z_frac_max],
            "placement": settings.placement,
        },
        "settings": asdict(settings),
        "candidates": records,
        "files": {
            "structures": structures_path.as_posix(),
            "samples": [p.as_posix() for p in sample_paths],
            "exports": [p.as_posix() for p in exported],
        },
        "validation": {"warnings": warnings},
        "conventions": {
            "species_grouping": "atoms grouped into contiguous species blocks so VASP POSCAR exports cleanly",
            "constraints": "existing FixAtoms constraints are preserved; bulk crystals stay unconstrained unless --fixed-fraction > 0",
        },
    }
    manifest_path = write_manifest(outdir / "doped_manifest.json", manifest)
    return DopedRunResult(frames, manifest, structures_path, sample_paths, manifest_path, exported)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Substitutional doping of a bulk crystal or slab: optionally expand a supercell, "
            "replace host atoms with dopant atoms, and export extxyz/CIF/VASP structures."
        )
    )
    parser.add_argument("--input", type=Path, required=True, help="Bulk crystal or slab structure (CIF, POSCAR, extxyz).")
    parser.add_argument("--input-format", default=None, help="Explicit ASE input format when extension is missing.")
    parser.add_argument("--host-element", required=True, help="Host element symbol to replace, e.g. Al.")
    parser.add_argument("--dopant-element", required=True, help="Substituent element symbol to introduce, e.g. Zn.")
    parser.add_argument(
        "--dopant-counts",
        default="1",
        help="Comma-separated numbers of substituted atoms, e.g. 1,2 (default: 1).",
    )
    parser.add_argument("--samples-per-count", type=int, default=1, help="Number of distinct configurations per count.")
    parser.add_argument(
        "--placement",
        choices=PLACEMENTS,
        default="spread",
        help="Multi-dopant placement strategy: spread (maximize periodic separation), random, or nearest.",
    )
    size = parser.add_mutually_exclusive_group()
    size.add_argument("--supercell", default=None, help="Supercell repeats before doping, e.g. 2,2,2.")
    size.add_argument(
        "--supercell-matrix",
        default=None,
        help="Row-major 3x3 integer supercell matrix before doping (9 comma-separated ints).",
    )
    size.add_argument("--min-atoms", type=int, default=None, help="Smallest near-cubic repeat supercell with >= N atoms.")
    parser.add_argument(
        "--components",
        default="substrate",
        help="Comma-separated component labels eligible for substitution (substrate, overlayer).",
    )
    parser.add_argument(
        "--surface-depth",
        type=float,
        default=None,
        help="Only substitute host atoms within this depth (A) below the top of allowed atoms.",
    )
    parser.add_argument("--z-frac-min", type=float, default=0.0, help="Minimum fractional z for selectable host sites.")
    parser.add_argument("--z-frac-max", type=float, default=1.0, help="Maximum fractional z for selectable host sites.")
    parser.add_argument(
        "--fixed-fraction",
        type=float,
        default=0.0,
        help="Fix atoms below this thickness fraction when input has no FixAtoms (0 keeps bulk unconstrained).",
    )
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--export", default="cif", help="Comma-separated export formats (cif, vasp) or 'none'.")
    parser.add_argument("--calculator", choices=CALCULATORS, default="none", help="Optional MLIP backend (default: none).")
    parser.add_argument("--uma-model", default="uma-s-1p2")
    parser.add_argument("--task-name", default="omat")
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--include-d3", action="store_true")
    add_mace_arguments(parser)
    parser.add_argument("--fmax", type=float, default=0.05, help="Force convergence threshold (eV/A) when MLIP is enabled.")
    parser.add_argument("--max-steps", type=int, default=0, help="Relaxation step limit (0 = single-point when MLIP is enabled).")
    parser.add_argument("--relax-cell", action="store_true", help="Also relax cell vectors when MLIP relaxation is enabled.")
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        allowed_components = tuple(item.strip() for item in args.components.split(",") if item.strip())
        settings = DopedSettings(
            host_element=args.host_element,
            dopant_element=args.dopant_element,
            dopant_counts=parse_dopant_counts(args.dopant_counts),
            samples_per_count=args.samples_per_count,
            placement=args.placement,
            supercell=parse_ints(args.supercell),  # type: ignore[arg-type]
            supercell_matrix=parse_ints(args.supercell_matrix),
            min_atoms=args.min_atoms,
            allowed_components=allowed_components,
            surface_depth=args.surface_depth,
            z_frac_min=args.z_frac_min,
            z_frac_max=args.z_frac_max,
            fixed_fraction=args.fixed_fraction,
            seed=args.seed,
            fmax=args.fmax,
            max_steps=args.max_steps,
            relax_cell=args.relax_cell,
        )
        model: dict[str, Any] = {}
        calculator = None
        if args.calculator != "none":
            model = {"device": args.device}
            if args.calculator == "uma":
                model.update(uma_model=args.uma_model, task_name=args.task_name, include_d3=args.include_d3)
            elif args.calculator == "mace":
                model.update(mace_model=args.mace_model, mace_dtype=args.mace_dtype)
            calculator = build_calculator(
                args.calculator,
                uma_model=args.uma_model,
                task_name=args.task_name,
                device=args.device,
                include_d3=args.include_d3,
                mace_model=args.mace_model,
                mace_dtype=args.mace_dtype,
            )
        result = run_doped(
            args.input,
            settings,
            args.output_dir,
            calculator=calculator,
            calculator_name=args.calculator,
            model=model,
            input_format=args.input_format,
            export=parse_export(args.export),
        )
    except (DopedBuildError, ValueError, FileNotFoundError, ImportError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2

    manifest = result.manifest
    sc = manifest["supercell"]
    print(
        f"Input {manifest['input']['formula']} ({manifest['input']['n_atoms']} atoms) -> "
        f"{sc['formula']} ({sc['n_atoms']} atoms); "
        f"{settings.host_element}->{settings.dopant_element} counts={list(settings.dopant_counts)}, "
        f"placement={settings.placement}"
    )
    for rec in manifest["candidates"]:
        sep = f", min {settings.dopant_element}-{settings.dopant_element}={rec['min_dopant_distance_A']} A" if rec["min_dopant_distance_A"] else ""
        energy_text = f", E={rec['energy_eV']} eV" if "energy_eV" in rec else ""
        print(
            f"  frame {rec['frame_id']:03d}: {rec['formula']} "
            f"({rec['dopant_count']} {settings.dopant_element}, {100.0 * rec['host_substituted_fraction']:.2f}% of {settings.host_element}"
            f"{sep}{energy_text})"
        )
    for warning in manifest["validation"]["warnings"]:
        print(f"WARNING {warning}")
    print(
        f"Wrote {result.structures_path} ({len(result.frames)} frame(s)) and {len(result.exported)} export(s); "
        f"manifest {result.manifest_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
