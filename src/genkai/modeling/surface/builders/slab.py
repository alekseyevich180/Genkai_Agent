"""Bulk-to-slab generation built on pymatgen.

The pipeline turns a bulk crystal into a vacuum slab ready for surface
modeling:

1. Convert the bulk to its conventional standard cell, so Miller indices mean
   what papers mean. Materials Project often returns primitive cells, where
   ``(1, 0, 0)`` of an fcc primitive basis is a conventional ``{111}`` plane.
2. Resolve the facet: explicit input -> surface-energy screening with an
   injected energy function (Wulff area fraction) -> reviewed registry ->
   stop for manual review.
3. Enumerate terminations with ``SlabGenerator`` and record stoichiometry,
   symmetry and polarity. Polarity needs oxidation states; without them
   pymatgen's ``Slab.is_polar`` always returns ``False``.
4. Make ``c`` orthogonal to the surface, tile laterally to a minimum width,
   tag atoms (0 = fixed subsurface, 1 = free surface region, the Open
   Catalyst convention) and fix the bottom of the slab.
5. Validate vacuum, interatomic distances and constraints.

The energy function is injected (``Callable[[Atoms], float]``), so this module
does not depend on a particular MLIP runtime.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np
from ase import Atoms
from ase.constraints import FixAtoms
from pymatgen.analysis.wulff import WulffShape
from pymatgen.core import Composition, Structure
from pymatgen.core.surface import (
    Slab,
    SlabGenerator,
    get_symmetrically_distinct_miller_indices,
)
from pymatgen.symmetry.analyzer import SpacegroupAnalyzer

from genkai.contracts.validation import ValidationIssue, ValidationReport


EV_PER_A2_TO_J_PER_M2 = 16.021766208
MillerIndex = tuple[int, int, int]
EnergyFunction = Callable[[Atoms], float]


# ---------------------------------------------------------------------------
# Reviewed stable-facet registry (fallback when no energies are computed)
# ---------------------------------------------------------------------------

STABLE_FACETS_BY_FORMULA: dict[str, MillerIndex] = {
    "CeO2": (1, 1, 1),
    "TiO2": (1, 1, 0),
    "SnO2": (1, 1, 0),
    "RuO2": (1, 1, 0),
    "IrO2": (1, 1, 0),
}

# Space group -> {stoichiometry signature: facet}. The signature is the sorted
# tuple of reduced element amounts, e.g. (1,) for elements, (1, 1) for AB and
# (1, 2) for AB2; ``None`` matches any composition. Fm-3m hosts prototypes with
# different stable facets, so it is split: fcc metals and fluorite/antifluorite
# AB2 expose (111), whereas rock-salt AB oxides (MgO, NiO, CoO) expose the
# non-polar (100); their (111) is polar. Other Fm-3m compositions (double
# perovskites, Heusler alloys, ...) are not registered and require review.
STABLE_FACETS_BY_SPACEGROUP: dict[str, dict[tuple[int, ...] | None, MillerIndex]] = {
    "Fm-3m": {
        (1,): (1, 1, 1),
        (1, 1): (1, 0, 0),
        (1, 2): (1, 1, 1),
    },
    "Im-3m": {None: (1, 1, 0)},
    "P6_3/mmc": {None: (0, 0, 1)},
    "P63/mmc": {None: (0, 0, 1)},
    "P4_2/mnm": {None: (1, 1, 0)},
    "P42/mnm": {None: (1, 1, 0)},
}

STRUCTURE_FAMILY_LABELS: dict[tuple[str, tuple[int, ...] | None], str] = {
    ("Fm-3m", (1,)): "fcc element",
    ("Fm-3m", (1, 1)): "rock-salt AB",
    ("Fm-3m", (1, 2)): "fluorite/antifluorite AB2",
}


@dataclass(frozen=True)
class FacetResolution:
    miller_index: tuple[int, ...]
    source: str
    reason: str


def canonical_formula(formula: str) -> str:
    return Composition(formula).reduced_formula


def stoichiometry_signature(formula: str) -> tuple[int, ...] | None:
    """Sorted reduced integer amounts, e.g. MgO -> (1, 1), CeO2 -> (1, 2)."""
    amounts = Composition(formula).reduced_composition.get_el_amt_dict().values()
    if any(abs(amount - round(amount)) > 1e-6 for amount in amounts):
        return None
    return tuple(sorted(int(round(amount)) for amount in amounts))


def parse_miller_index(value: str | Sequence[int]) -> MillerIndex:
    """Parse ``"1,1,1"``, ``"(1 1 1)"``, compact ``"(111)"`` / ``"(1-10)"``, a
    sequence, or the four-index hexagonal form such as ``"(10-10)"`` or ``"0001"``."""
    if isinstance(value, str):
        text = value.strip().strip("()[]{}").strip()
        if re.fullmatch(r"(?:-?\d){3,4}", text):
            # Compact notation: one digit per index, "-" marks a negative index.
            values = tuple(int(item) for item in re.findall(r"-?\d", text))
        else:
            values = tuple(int(item) for item in re.findall(r"-?\d+", text))
    else:
        values = tuple(int(item) for item in value)
    if len(values) == 4:
        h, k, i, ell = values
        if h + k + i != 0:
            raise ValueError(f"Invalid Miller-Bravais index: {value!r}")
        values = (h, k, ell)
    if len(values) != 3 or not any(values):
        raise ValueError(f"Invalid Miller index: {value!r}")
    return values  # type: ignore[return-value]


def resolve_stable_facet(
    formula: str,
    spacegroup_symbol: str | None,
    explicit_facet: str | Sequence[int] | None = None,
) -> FacetResolution:
    """Explicit facet, else the reviewed registry, else stop for manual review."""
    if explicit_facet is not None:
        return FacetResolution(
            parse_miller_index(explicit_facet),
            "explicit",
            "Facet was explicitly supplied from paper evidence or user input.",
        )

    normalized_formula = canonical_formula(formula)
    if normalized_formula in STABLE_FACETS_BY_FORMULA:
        return FacetResolution(
            STABLE_FACETS_BY_FORMULA[normalized_formula],
            "stable_facet_registry",
            f"Registered commonly stable facet for {normalized_formula}.",
        )

    normalized_spg = (spacegroup_symbol or "").replace(" ", "")
    signature = stoichiometry_signature(normalized_formula)
    for symbol, facets_by_signature in STABLE_FACETS_BY_SPACEGROUP.items():
        if normalized_spg != symbol.replace(" ", ""):
            continue
        for key in (signature, None):
            if key in facets_by_signature:
                family = STRUCTURE_FAMILY_LABELS.get((symbol, key))
                family_text = f" ({family})" if family else ""
                return FacetResolution(
                    facets_by_signature[key],
                    "structure_family_registry",
                    f"Facet selected from the registered structure family {spacegroup_symbol}{family_text}.",
                )

    raise ValueError(
        f"No stable facet is registered for {normalized_formula} ({spacegroup_symbol or 'unknown space group'}). "
        "Provide a facet from paper evidence, or rank facets by computed surface energy."
    )


# ---------------------------------------------------------------------------
# Settings and candidates
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SlabSettings:
    """Geometry and constraint settings; lengths in Angstrom."""

    min_slab_size: float = 12.0
    min_vacuum_size: float = 15.0
    min_lateral_size: float = 8.0
    repeat_xy: tuple[int, int] | None = None
    fixed_fraction: float = 0.5
    fixed_layers: int | None = None
    layer_tolerance: float = 0.3
    min_interatomic_distance: float = 0.7
    symprec: float = 0.1
    # "bottom": lowest atom at ``bottom_margin`` above the cell bottom, all vacuum
    # above the slab; "center": vacuum split above and below.
    slab_position: str = "bottom"
    bottom_margin: float = 0.5
    reduce_in_plane: bool = True
    orthogonalize_ab: bool = False
    max_atoms: int | None = None
    large_slab_warning_atoms: int = 500

    def __post_init__(self) -> None:
        if self.min_slab_size <= 0 or self.min_vacuum_size <= 0 or self.min_lateral_size <= 0:
            raise ValueError("Slab, vacuum and lateral sizes must be positive.")
        if self.slab_position not in ("bottom", "center"):
            raise ValueError("slab_position must be 'bottom' or 'center'.")
        if not 0.0 <= self.bottom_margin < self.min_vacuum_size:
            raise ValueError("bottom_margin must satisfy 0 <= bottom_margin < min_vacuum_size.")
        if not 0.0 <= self.fixed_fraction < 1.0:
            raise ValueError("fixed_fraction must satisfy 0 <= fixed_fraction < 1.")
        if self.fixed_layers is not None and self.fixed_layers < 0:
            raise ValueError("fixed_layers must be >= 0.")
        if self.repeat_xy is not None and (len(self.repeat_xy) != 2 or min(self.repeat_xy) < 1):
            raise ValueError("repeat_xy requires two positive integers.")
        if self.max_atoms is not None and self.max_atoms < 1:
            raise ValueError("max_atoms must be a positive integer.")

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_slab_size_A": self.min_slab_size,
            "min_vacuum_size_A": self.min_vacuum_size,
            "min_lateral_size_A": self.min_lateral_size,
            "repeat_xy": list(self.repeat_xy) if self.repeat_xy else None,
            "fixed_fraction": self.fixed_fraction,
            "fixed_layers": self.fixed_layers,
            "layer_tolerance_A": self.layer_tolerance,
            "min_interatomic_distance_A": self.min_interatomic_distance,
            "symprec": self.symprec,
            "slab_position": self.slab_position,
            "bottom_margin_A": self.bottom_margin,
            "reduce_in_plane": self.reduce_in_plane,
            "orthogonalize_ab": self.orthogonalize_ab,
            "max_atoms": self.max_atoms,
        }


@dataclass
class SlabCandidate:
    miller_index: MillerIndex
    termination_index: int
    slab: Slab = field(repr=False)
    stoichiometric: bool
    symmetric: bool
    polar: bool | None
    surface_energy_J_m2: float | None = None
    surface_energy_note: str | None = None

    def sort_key(self) -> tuple[Any, ...]:
        """Non-polar, stoichiometric, low surface energy, symmetric, small first."""
        energy = self.surface_energy_J_m2
        return (
            self.polar is True,
            not self.stoichiometric,
            energy is None,
            energy if energy is not None else 0.0,
            not self.symmetric,
            len(self.slab),
            self.termination_index,
        )

    def summary(self) -> dict[str, Any]:
        return {
            "miller_index": list(self.miller_index),
            "termination_index": self.termination_index,
            "shift": round(float(self.slab.shift), 6),
            "n_atoms": len(self.slab),
            "formula": self.slab.composition.element_composition.formula,
            "stoichiometric": self.stoichiometric,
            "symmetric": self.symmetric,
            "polar": self.polar,
            "surface_energy_J_m2": (
                round(self.surface_energy_J_m2, 6) if self.surface_energy_J_m2 is not None else None
            ),
            "surface_energy_note": self.surface_energy_note,
        }


@dataclass
class FacetScreening:
    max_index: int
    method: str
    selected: MillerIndex
    facets: list[dict[str, Any]]
    candidates: dict[MillerIndex, list[SlabCandidate]] = field(repr=False)
    note: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "max_index": self.max_index,
            "method": self.method,
            "selected": list(self.selected),
            "facets": self.facets,
            "note": self.note,
        }


@dataclass
class SlabBuildResult:
    atoms: Atoms
    bulk: Structure
    facet: FacetResolution
    selected: SlabCandidate
    candidates: list[SlabCandidate]
    screening: FacetScreening | None
    validation: ValidationReport
    geometry: dict[str, Any]
    settings: SlabSettings
    cut_cell: Structure | None = None
    miller_basis: str = "conventional_standard"
    miller_basis_reason: str = ""

    def manifest(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "generator": "genkai.modeling.surface.builders.slab (pymatgen SlabGenerator)",
            "bulk": {
                "formula": self.bulk.composition.reduced_formula,
                "spacegroup_symbol": SpacegroupAnalyzer(
                    self.bulk, symprec=self.settings.symprec
                ).get_space_group_symbol(),
                "cell": "conventional_standard",
                "n_atoms": len(self.bulk),
            },
            "facet": {
                "miller_index": list(self.facet.miller_index),
                "selection_source": self.facet.source,
                "reason": self.facet.reason,
                "miller_basis": self.miller_basis,
                "miller_basis_reason": self.miller_basis_reason,
                "cut_cell": _describe_lattice(self.cut_cell if self.cut_cell is not None else self.bulk),
            },
            "facet_screening": self.screening.summary() if self.screening else None,
            "selected_termination": self.selected.summary(),
            "terminations": [candidate.summary() for candidate in self.candidates],
            "slab": self.geometry,
            "settings": self.settings.as_dict(),
            "validation": self.validation.model_dump(),
            "validation_passed": self.validation.passed,
        }


# ---------------------------------------------------------------------------
# Bulk preparation and termination enumeration
# ---------------------------------------------------------------------------


def largest_periodic_gap(structure: Structure) -> float:
    """Largest empty gap (Angstrom) along any lattice vector; large values mean vacuum."""
    fractional = np.mod(structure.frac_coords, 1.0)
    largest = 0.0
    for axis, length in enumerate(structure.lattice.abc):
        ordered = np.sort(fractional[:, axis])
        gaps = np.diff(np.r_[ordered, ordered[0] + 1.0])
        largest = max(largest, float(gaps.max() * length))
    return largest


def conventional_bulk(structure: Structure, symprec: float = 0.1, max_gap: float = 5.0) -> Structure:
    """Conventional standard cell; Miller indices in papers refer to this setting.

    Raises ``ValueError`` for slab-like input (a vacuum gap above ``max_gap``),
    because cutting a slab out of a slab gives a meaningless surface.
    """
    plain = structure.copy()
    plain.remove_oxidation_states()
    gap = largest_periodic_gap(plain)
    if gap > max_gap:
        raise ValueError(
            f"Bulk input has a {gap:.1f} A empty gap and looks like a slab, not a bulk crystal. "
            "Provide the bulk unit cell (e.g. from Materials Project) instead."
        )
    return SpacegroupAnalyzer(plain, symprec=symprec).get_conventional_standard_structure()


MILLER_BASES = ("auto", "conventional", "input")


def _same_lattice(first: Any, second: Any, length_tol: float = 0.02, angle_tol: float = 0.5) -> bool:
    return bool(
        np.allclose(first.abc, second.abc, atol=length_tol)
        and np.allclose(first.angles, second.angles, atol=angle_tol)
    )


def _describe_lattice(structure: Structure) -> str:
    a, b, c = structure.lattice.abc
    alpha, beta, gamma = structure.lattice.angles
    return f"a={a:.3f} b={b:.3f} c={c:.3f} A, alpha={alpha:.1f} beta={beta:.1f} gamma={gamma:.1f}"


def select_cut_cell(
    bulk: Structure,
    conventional: Structure,
    *,
    facet_given: bool,
    miller_basis: str = "auto",
) -> tuple[Structure, str, str]:
    """Cell whose axes define the Miller index, its label and the reason.

    ``auto``: registry/screening facets and primitive cells of centered lattices
    use the conventional standard cell (the convention of papers); otherwise the
    input cell is used as given, so a Miller index typed for a non-standard
    setting (e.g. monoclinic WO3 in P2_1/n) keeps its meaning.
    """
    if miller_basis not in MILLER_BASES:
        raise ValueError(f"miller_basis must be one of {', '.join(MILLER_BASES)}.")
    plain = bulk.copy()
    plain.remove_oxidation_states()
    if not facet_given:
        return conventional, "conventional_standard", (
            "Registry and surface-energy facets refer to the conventional standard cell."
        )
    if miller_basis == "conventional":
        return conventional, "conventional_standard", "Requested: the Miller index refers to the conventional standard cell."
    if miller_basis == "input":
        return plain, "input_cell", "Requested: the Miller index refers to the input cell as given."
    if len(plain) < len(conventional):
        return conventional, "conventional_standard", (
            f"The input is a primitive cell ({len(plain)} atoms; conventional cell {len(conventional)}), so the "
            "Miller index is interpreted in the conventional standard cell, as in papers."
        )
    if len(plain) == len(conventional) and _same_lattice(plain.lattice, conventional.lattice):
        return conventional, "conventional_standard", "The input cell matches the conventional standard cell."
    return plain, "input_cell", (
        f"The input cell ({_describe_lattice(plain)}) differs from the conventional standard cell "
        f"({_describe_lattice(conventional)}); the Miller index is interpreted in the input cell as given. "
        "Use miller_basis='conventional' for the standard setting."
    )


def _with_oxidation_states(structure: Structure) -> tuple[Structure, bool]:
    """Decorate with oxidation states so slab polarity can be evaluated.

    Elements and all-metal compositions are treated as charge neutral (metals
    screen surface dipoles). Compounds without a valid oxidation-state guess
    return ``polarity_known=False`` rather than silently reporting non-polar.
    """
    decorated = structure.copy()
    composition = structure.composition.element_composition
    elements = composition.elements
    if len(elements) == 1 or all(element.is_metal for element in elements):
        decorated.add_oxidation_state_by_element({element.symbol: 0 for element in elements})
        return decorated, True
    guesses = composition.reduced_composition.oxi_state_guesses()
    if not guesses:
        return structure.copy(), False
    decorated.add_oxidation_state_by_element(dict(guesses[0]))
    return decorated, True


def enumerate_terminations(
    bulk: Structure,
    miller_index: Sequence[int],
    settings: SlabSettings,
) -> list[SlabCandidate]:
    """All distinct terminations of one facet; ``bulk`` is the cell whose axes define the Miller index."""
    miller = parse_miller_index(miller_index)
    decorated, polarity_known = _with_oxidation_states(bulk)
    generator = SlabGenerator(
        decorated,
        miller,
        settings.min_slab_size,
        settings.min_vacuum_size,
        center_slab=True,
        in_unit_planes=False,
        primitive=True,
        reorient_lattice=True,
    )
    bulk_composition = bulk.composition.element_composition.reduced_composition
    candidates = []
    for index, slab in enumerate(generator.get_slabs(symmetrize=False)):
        composition = slab.composition.element_composition.reduced_composition
        candidates.append(
            SlabCandidate(
                miller_index=miller,
                termination_index=index,
                slab=slab,
                stoichiometric=composition.almost_equals(bulk_composition),
                symmetric=bool(slab.is_symmetric()),
                polar=bool(slab.is_polar()) if polarity_known else None,
            )
        )
    if not candidates:
        raise ValueError(f"No slabs could be generated for facet {miller}.")
    return candidates


# ---------------------------------------------------------------------------
# Surface energies and facet screening
# ---------------------------------------------------------------------------


def _plain_atoms(structure: Structure) -> Atoms:
    plain = structure.copy()
    plain.remove_oxidation_states()
    return Atoms(
        symbols=[site.specie.symbol for site in plain],
        positions=plain.cart_coords,
        cell=plain.lattice.matrix,
        pbc=True,
    )


def energy_function_from_calculator(
    calculator: Any,
    *,
    relax_steps: int = 0,
    fmax: float = 0.05,
) -> EnergyFunction:
    """Wrap an ASE calculator; optionally relax positions (constraints respected)."""

    def energy(atoms: Atoms) -> float:
        work = atoms.copy()
        work.calc = calculator
        if relax_steps > 0:
            from ase.optimize import LBFGS

            LBFGS(work, logfile=None).run(fmax=fmax, steps=relax_steps)
        return float(work.get_potential_energy())

    return energy


def bulk_energy_per_atom(bulk: Structure, energy_fn: EnergyFunction) -> float:
    atoms = _plain_atoms(bulk)
    return float(energy_fn(atoms)) / len(atoms)


def assign_surface_energy(
    candidate: SlabCandidate,
    energy_fn: EnergyFunction,
    bulk_energy: float,
) -> None:
    """gamma = (E_slab - N * e_bulk) / (2 A); defined only for stoichiometric slabs."""
    if candidate.polar is True:
        candidate.surface_energy_note = "polar termination; excluded from surface-energy ranking"
        return
    if not candidate.stoichiometric:
        candidate.surface_energy_note = (
            "non-stoichiometric termination; surface energy requires chemical potentials"
        )
        return
    atoms = _plain_atoms(candidate.slab)
    energy = float(energy_fn(atoms))
    gamma = (energy - len(atoms) * bulk_energy) / (2.0 * candidate.slab.surface_area)
    candidate.surface_energy_J_m2 = gamma * EV_PER_A2_TO_J_PER_M2
    candidate.surface_energy_note = (
        None if candidate.symmetric else "asymmetric slab; value is the average of both terminations"
    )


def screen_facets(
    bulk: Structure,
    settings: SlabSettings,
    energy_fn: EnergyFunction,
    max_index: int = 1,
) -> FacetScreening:
    """Rank symmetry-distinct facets by surface energy and Wulff area fraction."""
    if max_index < 1:
        raise ValueError("max_index must be >= 1.")
    bulk_energy = bulk_energy_per_atom(bulk, energy_fn)
    candidates_by_facet: dict[MillerIndex, list[SlabCandidate]] = {}
    rows: list[dict[str, Any]] = []
    for miller in get_symmetrically_distinct_miller_indices(bulk, max_index):
        miller = tuple(int(value) for value in miller)
        candidates = enumerate_terminations(bulk, miller, settings)
        for candidate in candidates:
            assign_surface_energy(candidate, energy_fn, bulk_energy)
        candidates.sort(key=SlabCandidate.sort_key)
        candidates_by_facet[miller] = candidates
        best = candidates[0]
        rows.append(
            {
                "miller_index": list(miller),
                "surface_energy_J_m2": best.surface_energy_J_m2,
                "termination_index": best.termination_index,
                "terminations": len(candidates),
            }
        )

    valid = [
        (tuple(row["miller_index"]), row["surface_energy_J_m2"])
        for row in rows
        if row["surface_energy_J_m2"] is not None
    ]
    if not valid:
        raise ValueError(
            "No facet up to the requested Miller index has a defined surface energy "
            "(all terminations are polar or non-stoichiometric). Provide a facet explicitly."
        )

    method = "wulff_area_fraction"
    note = None
    fractions: dict[MillerIndex, float] = {}
    if any(gamma <= 0 for _, gamma in valid):
        method = "lowest_surface_energy"
        note = "Non-positive surface energy found; Wulff construction skipped. Check the energy model."
    else:
        try:
            wulff = WulffShape(bulk.lattice, [miller for miller, _ in valid], [gamma for _, gamma in valid])
            fractions = {
                tuple(int(value) for value in miller): float(fraction)
                for miller, fraction in wulff.area_fraction_dict.items()
            }
        except Exception as exc:  # degenerate Wulff shapes
            method = "lowest_surface_energy"
            note = f"Wulff construction failed ({exc}); fell back to the lowest surface energy."

    if fractions:
        selected = max(fractions, key=fractions.__getitem__)
    else:
        selected = min(valid, key=lambda item: item[1])[0]
    for row in rows:
        fraction = fractions.get(tuple(row["miller_index"]))
        row["wulff_area_fraction"] = round(fraction, 6) if fraction is not None else None
        if row["surface_energy_J_m2"] is not None:
            row["surface_energy_J_m2"] = round(row["surface_energy_J_m2"], 6)
    return FacetScreening(
        max_index=max_index,
        method=method,
        selected=selected,
        facets=rows,
        candidates=candidates_by_facet,
        note=note,
    )


# ---------------------------------------------------------------------------
# Final geometry: orthogonal c, lateral tiling, tags and fixed atoms
# ---------------------------------------------------------------------------


def atomic_layers(z_values: np.ndarray, tolerance: float) -> list[np.ndarray]:
    """Group atom indices into layers along z, ordered bottom to top."""
    order = np.argsort(z_values, kind="stable")
    layers: list[list[int]] = [[int(order[0])]]
    for index in order[1:]:
        if z_values[index] - z_values[layers[-1][-1]] <= tolerance:
            layers[-1].append(int(index))
        else:
            layers.append([int(index)])
    return [np.array(layer, dtype=int) for layer in layers]


def _in_plane_gamma_deg(a2: np.ndarray, b2: np.ndarray) -> float:
    denom = float(np.linalg.norm(a2) * np.linalg.norm(b2))
    if denom <= 1e-12:
        return 90.0
    cos_val = float(np.clip(np.dot(a2, b2) / denom, -1.0, 1.0))
    return math.degrees(math.acos(cos_val))


def gauss_reduce_2d(a2: np.ndarray, b2: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Lagrange/Gauss 2D lattice reduction: returns unimodular 2x2 matrix M (det=+1) and reduced (a, b)."""
    matrix = np.eye(2, dtype=int)
    a = np.asarray(a2, dtype=float).copy()
    b = np.asarray(b2, dtype=float).copy()
    for _ in range(64):
        if float(np.dot(a, a)) > float(np.dot(b, b)) + 1e-12:
            a, b = b, a
            matrix = matrix[[1, 0], :]
        aa = float(np.dot(a, a))
        if aa <= 1e-12:
            break
        mu = int(round(float(np.dot(a, b) / aa)))
        if mu == 0:
            break
        b = b - mu * a
        matrix[1] = matrix[1] - mu * matrix[0]
    # Keep right-handed orientation in xy so det(M) == +1 and c remains along +z.
    cross_old = float(a2[0] * b2[1] - a2[1] * b2[0])
    cross_new = float(a[0] * b[1] - a[1] * b[0])
    if (cross_old >= 0.0 and cross_new < 0.0) or (cross_old < 0.0 and cross_new > 0.0):
        b = -b
        matrix[1] = -matrix[1]
    return matrix, a, b


def _apply_in_plane_matrix(atoms: Atoms, m2: np.ndarray) -> Atoms:
    """Apply a 2x2 integer transformation in the ab plane while leaving c untouched."""
    from ase.build import make_supercell

    p3 = np.eye(3, dtype=int)
    p3[:2, :2] = m2
    transformed = make_supercell(atoms, p3)
    transformed.wrap(pbc=[True, True, False])
    return transformed


def reduce_in_plane_2d(atoms: Atoms, *, preserve_axis_order: bool = False) -> tuple[Atoms, np.ndarray, bool]:
    """Apply unimodular 2D Gauss reduction when it strictly makes the ab cell less skewed."""
    cell = atoms.cell.array
    a2, b2 = cell[0, :2], cell[1, :2]
    old_gamma = _in_plane_gamma_deg(a2, b2)
    m2, a_red, b_red = gauss_reduce_2d(a2, b2)
    new_gamma = _in_plane_gamma_deg(a_red, b_red)
    if abs(new_gamma - 90.0) >= abs(old_gamma - 90.0) - 0.5:
        return atoms, np.eye(2, dtype=int), False
    if preserve_axis_order and np.array_equal(m2, np.array([[0, 1], [-1, 0]])):
        return atoms, np.eye(2, dtype=int), False
    return _apply_in_plane_matrix(atoms, m2), m2, True


def _lateral_widths_from_cell(cell: np.ndarray) -> tuple[float, float]:
    area = float(np.linalg.norm(np.cross(cell[0], cell[1])))
    return area / float(np.linalg.norm(cell[1])), area / float(np.linalg.norm(cell[0]))


def _find_near_orthogonal_supercell_2d(
    a2: np.ndarray,
    b2: np.ndarray,
    min_lateral_size: float,
    *,
    max_det: int = 24,
) -> tuple[np.ndarray, tuple[int, int]] | None:
    """Find a small-area 2D supercell matrix M (det > 0) with near-90 deg angle and widths >= min_lateral_size."""
    base_area = abs(float(a2[0] * b2[1] - a2[1] * b2[0]))
    if base_area <= 1e-12:
        return None
    # Baseline tiling area on the already-reduced cell to bound the search.
    wa0 = base_area / float(np.linalg.norm(b2))
    wb0 = base_area / float(np.linalg.norm(a2))
    base_rep = (
        max(1, math.ceil(min_lateral_size / wa0 - 1e-6)),
        max(1, math.ceil(min_lateral_size / wb0 - 1e-6)),
    )
    base_det = base_rep[0] * base_rep[1]
    limit_det = min(max_det, max(base_det + 2, int(math.ceil(base_det * 1.5))))
    # Build short integer candidate vectors in 2D.
    max_n = min(6, max(2, int(math.ceil(min_lateral_size / min(np.linalg.norm(a2), np.linalg.norm(b2)))) + 1))
    vecs: list[tuple[tuple[int, int], np.ndarray, float]] = []
    for i in range(-max_n, max_n + 1):
        for j in range(-max_n, max_n + 1):
            if i == 0 and j == 0:
                continue
            v = i * a2 + j * b2
            length = float(np.linalg.norm(v))
            if length >= min_lateral_size - 1e-6 and length <= min_lateral_size * 2.6:
                vecs.append(((i, j), v, length))
    best_key: tuple[float, int, float] | None = None
    best_mat: np.ndarray | None = None
    for (i1, j1), v1, l1 in vecs:
        if i1 < 0 or (i1 == 0 and j1 < 0):
            continue
        for (i2, j2), v2, l2 in vecs:
            det = i1 * j2 - j1 * i2
            if det <= 0 or det > limit_det:
                continue
            area = det * base_area
            w1 = area / l2
            w2 = area / l1
            if w1 < min_lateral_size - 1e-6 or w2 < min_lateral_size - 1e-6:
                continue
            gamma = _in_plane_gamma_deg(v1, v2)
            skew = abs(gamma - 90.0)
            if skew > 15.0:
                continue
            aspect = max(l1, l2) / max(min(l1, l2), 1e-9)
            key = (round(skew, 2), det, round(aspect, 3))
            if best_key is None or key < best_key:
                best_key = key
                best_mat = np.array([[i1, j1], [i2, j2]], dtype=int)
    if best_mat is None:
        return None
    return best_mat, (1, 1)


def lateral_repeats(slab: Structure | Atoms, settings: SlabSettings) -> tuple[int, int]:
    """Repeats so both perpendicular in-plane widths reach ``min_lateral_size``."""
    if settings.repeat_xy is not None:
        return settings.repeat_xy
    cell = slab.cell.array if isinstance(slab, Atoms) else slab.lattice.matrix
    width_a, width_b = _lateral_widths_from_cell(cell)
    return (
        max(1, math.ceil(settings.min_lateral_size / width_a - 1e-6)),
        max(1, math.ceil(settings.min_lateral_size / width_b - 1e-6)),
    )


def _fixed_indices(atoms: Atoms, layers: list[np.ndarray], settings: SlabSettings) -> list[int]:
    if len(layers) < 2:
        return []
    if settings.fixed_layers is not None:
        chosen = layers[: min(settings.fixed_layers, len(layers) - 1)]
    else:
        z_values = atoms.positions[:, 2]
        cutoff = z_values.min() + settings.fixed_fraction * (z_values.max() - z_values.min())
        chosen = [layer for layer in layers[:-1] if z_values[layer].mean() < cutoff - 1e-8]
    return sorted(int(index) for layer in chosen for index in layer)


def finalize_slab(candidate: SlabCandidate, settings: SlabSettings) -> tuple[Atoms, dict[str, Any]]:
    """Orthogonalize c, optionally reduce/orthogonalize ab, tile laterally, then tag and fix the bottom."""
    slab = candidate.slab.copy()
    slab.remove_oxidation_states()
    slab = slab.get_orthogonal_c_slab()
    atoms = _plain_atoms(slab)
    # Orthogonalizing c keeps Cartesian positions, which leaves tilted facets as a
    # "staircase" outside the cell. Wrapping in-plane only is physically identical
    # under periodic boundaries and keeps z (and thus layers and vacuum) unchanged.
    atoms.wrap(pbc=[True, True, False])

    in_plane_matrix = np.eye(2, dtype=int)
    in_plane_reduced = False
    if settings.reduce_in_plane:
        atoms, red_mat, in_plane_reduced = reduce_in_plane_2d(
            atoms, preserve_axis_order=settings.repeat_xy is not None
        )
        in_plane_matrix = red_mat

    orthogonalized_ab = False
    if settings.orthogonalize_ab and settings.repeat_xy is None:
        cell_now = atoms.cell.array
        gamma_now = _in_plane_gamma_deg(cell_now[0, :2], cell_now[1, :2])
        if abs(gamma_now - 90.0) > 1.0:
            found = _find_near_orthogonal_supercell_2d(cell_now[0, :2], cell_now[1, :2], settings.min_lateral_size)
            if found is not None:
                ortho_mat, repeats = found
                atoms = _apply_in_plane_matrix(atoms, ortho_mat)
                in_plane_matrix = ortho_mat @ in_plane_matrix
                orthogonalized_ab = True
            else:
                repeats = lateral_repeats(atoms, settings)
                atoms = atoms.repeat((repeats[0], repeats[1], 1))
        else:
            repeats = lateral_repeats(atoms, settings)
            atoms = atoms.repeat((repeats[0], repeats[1], 1))
    else:
        repeats = lateral_repeats(atoms, settings)
        atoms = atoms.repeat((repeats[0], repeats[1], 1))

    if settings.max_atoms is not None and len(atoms) > settings.max_atoms:
        raise ValueError(
            f"Finalized slab has {len(atoms)} atoms, exceeding --max-atoms={settings.max_atoms}. "
            "Reduce --min-lateral-size / --min-slab-size, enable --orthogonalize-ab, or pass --repeat-xy."
        )

    # c is the surface normal here, so z positions map directly onto the cell height.
    cell_height = float(np.linalg.norm(atoms.cell.array[2]))
    z_values = atoms.positions[:, 2]
    if settings.slab_position == "bottom":
        shift = settings.bottom_margin - float(z_values.min())
    else:
        shift = 0.5 * cell_height - 0.5 * float(z_values.min() + z_values.max())
    atoms.translate([0.0, 0.0, shift])
    z_bottom = float(atoms.positions[:, 2].min())
    z_top = float(atoms.positions[:, 2].max())

    layers = atomic_layers(atoms.positions[:, 2], settings.layer_tolerance)
    fixed = _fixed_indices(atoms, layers, settings)
    tags = np.ones(len(atoms), dtype=int)
    tags[fixed] = 0
    atoms.set_tags(tags)
    if fixed:
        atoms.set_constraint(FixAtoms(indices=fixed))

    cell = atoms.cell.array
    area = float(np.linalg.norm(np.cross(cell[0], cell[1])))
    gamma_deg = _in_plane_gamma_deg(cell[0, :2], cell[1, :2])
    geometry = {
        "n_atoms": len(atoms),
        "formula": atoms.get_chemical_formula(mode="hill"),
        "repeat_xy": list(repeats),
        "in_plane_reduced": in_plane_reduced,
        "orthogonalized_ab": orthogonalized_ab,
        "in_plane_matrix": in_plane_matrix.tolist(),
        "gamma_deg": round(gamma_deg, 2),
        "lateral_widths_A": [
            round(area / float(np.linalg.norm(cell[1])), 4),
            round(area / float(np.linalg.norm(cell[0])), 4),
        ],
        "surface_area_A2": round(area, 4),
        "thickness_A": round(float(np.ptp(atoms.positions[:, 2])), 4),
        "vacuum_gap_A": round(vacuum_gap_angstrom(atoms), 4),
        "slab_position": settings.slab_position,
        "vacuum_below_A": round(z_bottom, 4),
        "vacuum_above_A": round(cell_height - z_top, 4),
        "n_layers": len(layers),
        "n_fixed_atoms": len(fixed),
        "fixed_policy": (
            f"bottom {settings.fixed_layers} layer(s)"
            if settings.fixed_layers is not None
            else f"layers below {settings.fixed_fraction:.2f} of the slab thickness"
        ),
        "c_axis": "orthogonal to the surface (z is the surface normal)",
        "tags": "0 = fixed subsurface, 1 = free surface region",
    }
    return atoms, geometry


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def vacuum_gap_angstrom(atoms: Atoms) -> float:
    """Largest periodic gap along the third cell vector."""
    if len(atoms) == 0:
        return 0.0
    scaled_z = np.mod(atoms.get_scaled_positions(wrap=True)[:, 2], 1.0)
    ordered = np.sort(scaled_z)
    fractional_gaps = np.diff(np.r_[ordered, ordered[0] + 1.0])
    return float(fractional_gaps.max() * np.linalg.norm(atoms.cell.array[2]))


def validate_slab(
    atoms: Atoms,
    settings: SlabSettings,
    selected: SlabCandidate | None = None,
) -> ValidationReport:
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
    checks: list[ValidationIssue] = []

    gap = vacuum_gap_angstrom(atoms)
    checks.append(ValidationIssue(code="vacuum_gap", message=f"{gap:.3f} A", context={"value_A": gap}))
    if gap < 5.0:
        errors.append(ValidationIssue(code="no_vacuum", message=f"Periodic z-gap is only {gap:.3f} A."))
    elif gap < settings.min_vacuum_size - 0.5:
        warnings.append(
            ValidationIssue(
                code="thin_vacuum",
                message=f"Vacuum gap {gap:.3f} A is below the requested {settings.min_vacuum_size} A.",
            )
        )

    if len(atoms) > 1:
        distances = atoms.get_all_distances(mic=True)
        np.fill_diagonal(distances, np.inf)
        shortest = float(distances.min())
        checks.append(
            ValidationIssue(code="min_distance", message=f"{shortest:.3f} A", context={"value_A": shortest})
        )
        if shortest < settings.min_interatomic_distance:
            errors.append(
                ValidationIssue(
                    code="atomic_overlap",
                    message=f"Shortest interatomic distance {shortest:.3f} A is below "
                    f"{settings.min_interatomic_distance} A.",
                )
            )

    cell = atoms.cell.array
    area = float(np.linalg.norm(np.cross(cell[0], cell[1])))
    widths = [area / float(np.linalg.norm(cell[1])), area / float(np.linalg.norm(cell[0]))]
    if min(widths) < settings.min_lateral_size - 1e-6:
        warnings.append(
            ValidationIssue(
                code="small_lateral_cell",
                message=f"In-plane widths {widths[0]:.2f} / {widths[1]:.2f} A are below "
                f"{settings.min_lateral_size} A; adsorbates or clusters may interact with images.",
            )
        )
    if settings.large_slab_warning_atoms > 0 and len(atoms) > settings.large_slab_warning_atoms:
        warnings.append(
            ValidationIssue(
                code="large_slab",
                message=f"Slab has {len(atoms)} atoms (> {settings.large_slab_warning_atoms}); "
                "MLIP searches may be slow. Consider smaller --min-lateral-size or --orthogonalize-ab.",
                context={"n_atoms": len(atoms)},
            )
        )

    tags = atoms.get_tags()
    top_layer = atomic_layers(atoms.positions[:, 2], settings.layer_tolerance)[-1]
    if np.any(tags[top_layer] == 0):
        errors.append(ValidationIssue(code="top_layer_fixed", message="The top atomic layer is fixed."))
    if settings.fixed_layers is not None:
        wants_fixed = settings.fixed_layers > 0
    else:
        wants_fixed = settings.fixed_fraction > 0
    if wants_fixed and not np.any(tags == 0):
        warnings.append(
            ValidationIssue(code="no_fixed_atoms", message="No atoms were fixed; the slab may be too thin.")
        )

    if selected is not None:
        if selected.polar is True:
            warnings.append(
                ValidationIssue(
                    code="polar_termination",
                    message="Selected termination is polar; a dipole correction or reconstruction is needed.",
                )
            )
        elif selected.polar is None:
            warnings.append(
                ValidationIssue(
                    code="polarity_unknown",
                    message="No oxidation-state guess was available, so polarity was not evaluated.",
                )
            )
        if not selected.stoichiometric:
            warnings.append(
                ValidationIssue(
                    code="non_stoichiometric_termination",
                    message="Selected termination is not stoichiometric with the bulk.",
                )
            )
    return ValidationReport(errors=errors, warnings=warnings, checks=checks)


# ---------------------------------------------------------------------------
# Top-level entry points
# ---------------------------------------------------------------------------


def build_slab(
    bulk: Structure,
    *,
    facet: str | Sequence[int] | None = None,
    settings: SlabSettings | None = None,
    energy_fn: EnergyFunction | None = None,
    max_index: int = 1,
    formula: str | None = None,
    spacegroup_symbol: str | None = None,
    miller_basis: str = "auto",
) -> SlabBuildResult:
    """Build a validated slab from a bulk crystal.

    Facet order: explicit ``facet`` -> surface-energy screening when
    ``energy_fn`` is given -> reviewed registry -> ``ValueError`` for manual
    review. With an explicit facet and ``energy_fn``, terminations are ranked
    by surface energy. ``miller_basis`` decides which cell's axes the explicit
    facet refers to (see :func:`select_cut_cell`).
    """
    settings = settings or SlabSettings()
    conventional = conventional_bulk(bulk, settings.symprec)
    cut_cell, basis, basis_reason = select_cut_cell(
        bulk,
        conventional,
        facet_given=facet is not None,
        miller_basis=miller_basis,
    )
    screening: FacetScreening | None = None

    if facet is not None:
        resolution = FacetResolution(
            parse_miller_index(facet),
            "explicit",
            "Facet was explicitly supplied from paper evidence or user input.",
        )
    elif energy_fn is not None:
        screening = screen_facets(conventional, settings, energy_fn, max_index)
        resolution = FacetResolution(
            screening.selected,
            "computed_surface_energy",
            f"Selected by {screening.method} among facets up to Miller index {max_index}.",
        )
    else:
        resolution = resolve_stable_facet(
            formula or conventional.composition.reduced_formula,
            spacegroup_symbol
            or SpacegroupAnalyzer(conventional, symprec=settings.symprec).get_space_group_symbol(),
        )

    miller = parse_miller_index(resolution.miller_index)
    if screening is not None and miller in screening.candidates:
        candidates = screening.candidates[miller]
    else:
        candidates = enumerate_terminations(cut_cell, miller, settings)
        if energy_fn is not None:
            bulk_energy = bulk_energy_per_atom(cut_cell, energy_fn)
            for candidate in candidates:
                assign_surface_energy(candidate, energy_fn, bulk_energy)
        candidates.sort(key=SlabCandidate.sort_key)

    selected = candidates[0]
    atoms, geometry = finalize_slab(selected, settings)
    validation = validate_slab(atoms, settings, selected)
    return SlabBuildResult(
        atoms=atoms,
        bulk=conventional,
        facet=resolution,
        selected=selected,
        candidates=candidates,
        screening=screening,
        validation=validation,
        geometry=geometry,
        settings=settings,
        cut_cell=cut_cell,
        miller_basis=basis,
        miller_basis_reason=basis_reason,
    )


DEFAULT_SLAB_RELAX_STEPS = 200


def relax_slab(
    atoms: Atoms,
    calculator: Any,
    *,
    fmax: float = 0.05,
    max_steps: int = DEFAULT_SLAB_RELAX_STEPS,
) -> tuple[Atoms, dict[str, Any]]:
    """Relax a finalized slab in place on a copy (honouring FixAtoms) and return ``(relaxed, summary)``."""
    from ase.optimize import LBFGS

    from ..structure_io import sanitize_atoms_info

    relaxed = atoms.copy()
    sanitize_atoms_info(relaxed)
    relaxed.calc = calculator
    steps = max(1, int(max_steps))
    optimizer = LBFGS(relaxed, logfile=None)
    converged = bool(optimizer.run(fmax=fmax, steps=steps))
    energy = float(relaxed.get_potential_energy())
    forces = np.asarray(relaxed.get_forces(), dtype=float)
    max_force = float(np.linalg.norm(forces, axis=1).max()) if len(forces) else 0.0
    relaxed.calc = None
    summary = {
        "energy_eV": energy,
        "max_force_eV_A": round(max_force, 6),
        "converged": converged,
        "steps": int(optimizer.nsteps),
        "max_steps": steps,
        "fmax": float(fmax),
    }
    return relaxed, summary


def write_slab_outputs(
    result: SlabBuildResult,
    output_dir: Any,
    *,
    prefix: str = "slab",
    extra_manifest: dict[str, Any] | None = None,
    relaxed_atoms: Atoms | None = None,
    relaxed_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Write POSCAR (selective dynamics), extxyz, conventional bulk and a manifest."""
    from ase.io import write

    outdir = Path(output_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    slab_path = outdir / f"{prefix}.vasp"
    extxyz_path = outdir / f"{prefix}.extxyz"
    bulk_path = outdir / "bulk_conventional.cif"
    manifest_path = outdir / f"{prefix}_manifest.json"

    write(slab_path, result.atoms, format="vasp", direct=True, sort=True)
    write(extxyz_path, result.atoms, format="extxyz")
    result.bulk.to(filename=str(bulk_path), fmt="cif")

    manifest = result.manifest()
    if extra_manifest:
        manifest.update(extra_manifest)
    manifest["files"] = {
        "surface_slab": str(slab_path),
        "surface_slab_extxyz": str(extxyz_path),
        "bulk_conventional": str(bulk_path),
        "slab_manifest": str(manifest_path),
    }
    if relaxed_atoms is not None:
        relaxed_extxyz_path = outdir / f"{prefix}_relaxed.extxyz"
        write(relaxed_extxyz_path, relaxed_atoms, format="extxyz")
        manifest["files"]["surface_slab_relaxed_extxyz"] = str(relaxed_extxyz_path)
        manifest["relaxed_slab"] = relaxed_summary
    if result.miller_basis == "input_cell" and result.cut_cell is not None:
        # The facet was cut in the user's own cell; keep that cell next to the slab.
        cut_cell_path = outdir / "bulk_cut_cell.cif"
        result.cut_cell.to(filename=str(cut_cell_path), fmt="cif")
        manifest["files"]["bulk_cut_cell"] = str(cut_cell_path)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


# ---------------------------------------------------------------------------
# Command-line entry point (wrapped by the surface-modeling skill)
# ---------------------------------------------------------------------------

FACET_EVIDENCE = {
    "explicit": "paper_extracted_or_user",
    "stable_facet_registry": "heuristic",
    "structure_family_registry": "heuristic",
}


def load_bulk(path: str | Path) -> Structure:
    """Read a bulk crystal with pymatgen, falling back to ASE readers."""
    try:
        return Structure.from_file(str(path))
    except Exception:
        from ase.io import read
        from pymatgen.io.ase import AseAtomsAdaptor

        return AseAtomsAdaptor.get_structure(read(path))


def build_energy_calculator(
    name: str, uma_model: str, task_name: str, device: str,
    *, mace_model: str | None = None, mace_dtype: str = "float32",
) -> Any:
    """ASE surface-energy calculator; ``none`` keeps geometry-only facet selection."""
    if name == "none":
        return None
    from ..mlip.calculators import build_calculator

    return build_calculator(
        name, uma_model=uma_model, task_name=task_name, device=device,
        mace_model=mace_model, mace_dtype=mace_dtype,
    )


def _parse_repeat_xy(text: str) -> tuple[int, int] | None:
    if text.strip().lower() == "auto":
        return None
    values = tuple(int(item) for item in text.split(","))
    if len(values) != 2 or min(values) < 1:
        raise ValueError("--repeat-xy requires 'auto' or two positive integers, e.g. 3,3.")
    return values  # type: ignore[return-value]


def _build_parser() -> argparse.ArgumentParser:
    from ..mlip.calculators import CALCULATORS, add_mace_arguments

    parser = argparse.ArgumentParser(description="Build a validated surface slab from a bulk crystal.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--bulk", type=Path, help="Bulk crystal file readable by pymatgen or ASE (CIF, POSCAR, ...).")
    source.add_argument("--formula", help="Most stable Materials Project bulk for this formula (needs MP_API_KEY).")
    source.add_argument("--material-id", help="Materials Project id, e.g. mp-20194 (needs MP_API_KEY).")
    parser.add_argument("--facet", default=None, help="Miller index in the conventional cell, e.g. 111, (1-10), 1,1,0, 0001.")
    parser.add_argument("--max-index", type=int, default=1, help="Highest Miller index ranked by surface energy.")
    parser.add_argument(
        "--calculator",
        choices=CALCULATORS,
        default="none",
        help="Energy model for surface-energy ranking; 'none' uses the reviewed facet registry.",
    )
    parser.add_argument("--uma-model", default="uma-s-1p2")
    add_mace_arguments(parser)
    parser.add_argument("--task-name", default="omat", help="UMA task head used for bulk and slab energies.")
    parser.add_argument("--device", choices=["cuda", "cpu"], default="cuda")
    parser.add_argument("--relax-steps", type=int, default=0, help="LBFGS steps before each energy (0 = static).")
    parser.add_argument("--fmax", type=float, default=0.05)
    parser.add_argument(
        "--export-relaxed",
        action="store_true",
        help="Relax the finalized slab (honouring FixAtoms) with the energy calculator and write <prefix>_relaxed.extxyz.",
    )
    parser.add_argument("--min-slab-size", type=float, default=12.0)
    parser.add_argument("--min-vacuum-size", type=float, default=15.0)
    parser.add_argument("--min-lateral-size", type=float, default=8.0)
    parser.add_argument("--repeat-xy", default="auto", help="'auto' (from --min-lateral-size) or two integers.")
    parser.add_argument("--fixed-fraction", type=float, default=0.5, help="Fix layers below this fraction of the thickness.")
    parser.add_argument("--fixed-layers", type=int, default=None, help="Fix this many bottom layers instead.")
    parser.add_argument(
        "--slab-position",
        choices=["bottom", "center"],
        default="bottom",
        help="bottom: slab at the cell bottom with all vacuum above (default); center: vacuum on both sides.",
    )
    parser.add_argument(
        "--bottom-margin",
        type=float,
        default=0.5,
        help="Gap in A between the cell bottom and the lowest atom for --slab-position bottom.",
    )
    parser.add_argument(
        "--miller-basis",
        choices=list(MILLER_BASES),
        default="auto",
        help=(
            "Cell whose axes define --facet. auto: the input cell as given, except primitive cells of centered "
            "lattices, which use the conventional standard cell; conventional; input."
        ),
    )
    parser.add_argument(
        "--no-reduce-in-plane",
        action="store_true",
        help="Disable unimodular 2D Gauss reduction of skewed in-plane (a, b) vectors before lateral tiling.",
    )
    parser.add_argument(
        "--orthogonalize-ab",
        action="store_true",
        help="Search a small near-orthogonal 2D supercell (gamma ~ 90 deg) when tiling laterally.",
    )
    parser.add_argument(
        "--max-atoms",
        type=int,
        default=None,
        help="Fail with an error if the finalized slab exceeds this atom count.",
    )
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--prefix", default="slab")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = SlabSettings(
        min_slab_size=args.min_slab_size,
        min_vacuum_size=args.min_vacuum_size,
        min_lateral_size=args.min_lateral_size,
        repeat_xy=_parse_repeat_xy(args.repeat_xy),
        fixed_fraction=args.fixed_fraction,
        fixed_layers=args.fixed_layers,
        slab_position=args.slab_position,
        bottom_margin=args.bottom_margin,
        reduce_in_plane=not args.no_reduce_in_plane,
        orthogonalize_ab=args.orthogonalize_ab,
        max_atoms=args.max_atoms,
    )
    args.output_dir.mkdir(parents=True, exist_ok=True)
    run_config = {key: str(value) if isinstance(value, Path) else value for key, value in vars(args).items()}
    (args.output_dir / "run_config.json").write_text(json.dumps(run_config, indent=2) + "\n", encoding="utf-8")

    formula = spacegroup = None
    if args.bulk is not None:
        bulk = load_bulk(args.bulk)
        source: dict[str, Any] = {"type": "file", "path": str(args.bulk)}
    else:
        from .materials_project_slab import fetch_bulk_structure

        bulk, metadata = fetch_bulk_structure(formula=args.formula, material_id=args.material_id)
        source = {"type": "materials_project", **metadata}
        formula, spacegroup = metadata["formula"], metadata.get("spacegroup_symbol")

    if args.calculator == "mace":
        from ..mlip.calculators import resolve_mace_model

        args.mace_model = resolve_mace_model(args.mace_model)
    calculator = build_energy_calculator(
        args.calculator, args.uma_model, args.task_name, args.device,
        mace_model=args.mace_model, mace_dtype=args.mace_dtype,
    )
    if args.export_relaxed and calculator is None:
        print(
            "ERROR: --export-relaxed requires an energy calculator (--calculator uma/mace/emt), not 'none'.",
            file=sys.stderr,
        )
        return 2
    energy_fn = (
        energy_function_from_calculator(calculator, relax_steps=args.relax_steps, fmax=args.fmax)
        if calculator is not None
        else None
    )
    result = build_slab(
        bulk,
        facet=args.facet,
        settings=settings,
        energy_fn=energy_fn,
        max_index=args.max_index,
        formula=formula,
        spacegroup_symbol=spacegroup,
        # Materials Project facets come from papers, which use the standard setting.
        miller_basis=args.miller_basis if args.bulk is not None else "conventional",
    )
    relaxed_atoms: Atoms | None = None
    relaxed_summary: dict[str, Any] | None = None
    if args.export_relaxed and calculator is not None:
        slab_steps = args.relax_steps if args.relax_steps > 0 else DEFAULT_SLAB_RELAX_STEPS
        relaxed_atoms, relaxed_summary = relax_slab(
            result.atoms, calculator, fmax=args.fmax, max_steps=slab_steps
        )
    energy_model = None
    if calculator is not None:
        energy_model = {
            "calculator": args.calculator,
            "uma_model": args.uma_model if args.calculator == "uma" else None,
            "task_name": args.task_name if args.calculator == "uma" else None,
            "mace_model": args.mace_model if args.calculator == "mace" else None,
            "mace_dtype": args.mace_dtype if args.calculator == "mace" else None,
            "device": args.device,
            "relax_steps": args.relax_steps,
            "fmax": args.fmax,
            "export_relaxed": args.export_relaxed,
        }
    facet_evidence = FACET_EVIDENCE.get(
        result.facet.source,
        "mlip_predicted" if args.calculator in ("uma", "mace") else "heuristic",
    )
    manifest = write_slab_outputs(
        result,
        args.output_dir,
        prefix=args.prefix,
        extra_manifest={"source": source, "energy_model": energy_model, "facet_evidence_level": facet_evidence},
        relaxed_atoms=relaxed_atoms,
        relaxed_summary=relaxed_summary,
    )

    selected = manifest["selected_termination"]
    print(f"Bulk: {manifest['bulk']['formula']} ({manifest['bulk']['spacegroup_symbol']})")
    print(f"Facet: {manifest['facet']['miller_index']} via {manifest['facet']['selection_source']}")
    print(f"Miller basis: {manifest['facet']['miller_basis']} - {manifest['facet']['miller_basis_reason']}")
    if manifest["facet_screening"]:
        for row in manifest["facet_screening"]["facets"]:
            print(
                f"  {row['miller_index']}: gamma={row['surface_energy_J_m2']} J/m^2, "
                f"Wulff fraction={row['wulff_area_fraction']}"
            )
    print(
        f"Termination {selected['termination_index'] + 1}/{len(manifest['terminations'])}: "
        f"stoichiometric={selected['stoichiometric']} symmetric={selected['symmetric']} polar={selected['polar']}"
    )
    print(
        f"Slab: {manifest['slab']['n_atoms']} atoms, repeat {manifest['slab']['repeat_xy']}, "
        f"{manifest['slab']['n_fixed_atoms']} fixed; placed at the {manifest['slab']['slab_position']}, "
        f"vacuum below {manifest['slab']['vacuum_below_A']} A / above {manifest['slab']['vacuum_above_A']} A"
    )
    for issue in result.validation.warnings:
        print(f"WARNING [{issue.code}] {issue.message}")
    print(f"Wrote {manifest['files']['surface_slab']}")
    if "surface_slab_relaxed_extxyz" in manifest["files"]:
        print(f"Wrote {manifest['files']['surface_slab_relaxed_extxyz']}")
    print(f"Wrote {manifest['files']['slab_manifest']}")
    if not result.validation.passed:
        for issue in result.validation.errors:
            print(f"ERROR [{issue.code}] {issue.message}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
