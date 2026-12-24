#!/usr/bin/env python3
"""Deterministic normal-mode, RRHO / mRRHO-50 / mRRHO-100, and verdict analysis.

Runs in pure Python + NumPy (no GPU, PySCF, RDKit, or PyTorch required) from
committed `runs/dft/<mol>/<conf>/dft_result.json` and `runs/hip_results.json`.

Usage:
    python3 research/hip-conformer-boltzmann/thermo_analysis.py --preflight
    python3 research/hip-conformer-boltzmann/thermo_analysis.py --analyze
    python3 research/hip-conformer-boltzmann/thermo_analysis.py --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
INPUTS_PATH = HERE / "inputs.json"
PREREG_PATH = HERE / "PREREGISTRATION.md"
RESULTS_PATH = HERE / "results.json"
RUNS_DIR = HERE / "runs"
DFT_DIR = RUNS_DIR / "dft"
HIP_PATH = RUNS_DIR / "hip_results.json"
ARM_NAMES = ("rrho", "mrrho50", "mrrho100")


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def repository_path(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()


def load_inputs() -> dict:
    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    if tuple(inputs["thermochemistry_arms"]) != ARM_NAMES:
        raise ValueError(f"arms must be ordered {ARM_NAMES}")
    if inputs["primary_arm"] != "mrrho100":
        raise ValueError("primary_arm must be mrrho100")
    smx_orders = {
        tuple(atom[0] for atom in spec["atoms"])
        for spec in inputs["molecules"]["smx"]["conformers"].values()
    }
    if len(smx_orders) != 1 or len(next(iter(smx_orders))) != 28:
        raise ValueError("SMX conformers must share one 28-atom ordering")
    return inputs


def ev_a2_to_eh_bohr2(hess_ev_a2: np.ndarray, constants: dict) -> np.ndarray:
    factor = float(constants["ev_to_hartree"]) * (float(constants["bohr_to_angstrom"]) ** 2)
    return np.asarray(hess_ev_a2, dtype=float) * factor


def boltzmann_populations(
    energies_hartree: dict[str, float],
    temperature_k: float,
    boltzmann_hartree_per_k: float,
) -> dict[str, float]:
    minimum = min(energies_hartree.values())
    weights = {
        name: math.exp(-(energy - minimum) / (boltzmann_hartree_per_k * temperature_k))
        for name, energy in energies_hartree.items()
    }
    total = sum(weights.values())
    return {name: weight / total for name, weight in weights.items()}


def effective_count(populations: dict[str, float]) -> float:
    return 1.0 / sum(val * val for val in populations.values())


def kabsch_rmsd(
    elements: list[str],
    coords_a: list[list[float]] | np.ndarray,
    coords_b: list[list[float]] | np.ndarray,
) -> float:
    heavy = np.asarray([el != "H" for el in elements], dtype=bool)
    a = np.asarray(coords_a, dtype=float)[heavy]
    b = np.asarray(coords_b, dtype=float)[heavy]
    a = a - a.mean(axis=0)
    b = b - b.mean(axis=0)
    cov = a.T @ b
    left, _, right_t = np.linalg.svd(cov)
    sign = -1.0 if np.linalg.det(left @ right_t) < 0.0 else 1.0
    rot = left @ np.diag([1.0, 1.0, sign]) @ right_t
    aligned = a @ rot
    return float(np.sqrt(np.mean(np.sum((aligned - b) ** 2, axis=1))))


def vib_basis_and_mw_hessian(
    coords_angstrom: np.ndarray,
    masses_amu: np.ndarray,
    hessian_3n_eh_bohr2: np.ndarray,
    constants: dict,
) -> tuple[np.ndarray, np.ndarray]:
    natm = len(masses_amu)
    coords_bohr = np.asarray(coords_angstrom, dtype=float) / constants["bohr_to_angstrom"]
    masses = np.asarray(masses_amu, dtype=float)
    hess = 0.5 * (hessian_3n_eh_bohr2 + hessian_3n_eh_bohr2.T)

    sqrt_m = np.repeat(np.sqrt(masses), 3)
    mw_hess = hess / np.outer(sqrt_m, sqrt_m)

    total_mass = float(np.sum(masses))
    com = np.sum(masses[:, None] * coords_bohr, axis=0) / total_mass
    rel = coords_bohr - com

    tr_vectors = []
    for axis in range(3):
        vec = np.zeros((natm, 3), dtype=float)
        vec[:, axis] = np.sqrt(masses)
        tr_vectors.append(vec.reshape(-1))
    unit_axes = np.eye(3, dtype=float)
    for axis in range(3):
        rot_disp = np.cross(unit_axes[axis], rel) * np.sqrt(masses)[:, None]
        tr_vectors.append(rot_disp.reshape(-1))

    tr_mat = np.column_stack(tr_vectors)
    u_tr, s_tr, _ = np.linalg.svd(tr_mat, full_matrices=True)
    n_tr = int(np.sum(s_tr > 1.0e-6 * max(float(s_tr[0]), 1.0)))
    if n_tr != 6:
        raise ValueError(f"expected 6 rigid-body modes for nonlinear molecule, got {n_tr}")
    vib_basis = u_tr[:, n_tr:]
    vib_hess = vib_basis.T @ mw_hess @ vib_basis
    vib_hess = 0.5 * (vib_hess + vib_hess.T)
    return vib_basis, vib_hess


def harmonic_frequencies_from_hessian(
    coords_angstrom: np.ndarray,
    masses_amu: np.ndarray,
    hessian_3n_eh_bohr2: np.ndarray,
    constants: dict,
) -> tuple[list[float], np.ndarray]:
    _, vib_hess = vib_basis_and_mw_hessian(coords_angstrom, masses_amu, hessian_3n_eh_bohr2, constants)
    eigvals = np.linalg.eigvalsh(vib_hess)
    conv = constants["hartree_to_j"] / ((constants["bohr_to_m"] ** 2) * constants["amu_to_kg"])
    two_pi_c = 2.0 * math.pi * constants["speed_of_light_cm_s"]
    freqs_cm = [
        float(math.copysign(math.sqrt(abs(val) * conv) / two_pi_c, val))
        for val in eigvals
    ]
    freqs_cm.sort()
    return freqs_cm, vib_hess


def compute_thermo_from_modes(
    coords_angstrom: np.ndarray,
    masses_amu: np.ndarray,
    frequencies_cm: list[float],
    conditions: dict,
    constants: dict,
    rotor_cutoff_cm: float,
    *,
    deep_imag_mode: str = "invert",
) -> dict:
    """Compute 298.15 K RRHO or Grimme-2012 mRRHO thermochemistry in Hartree."""
    t_k = float(conditions["temperature_k"])
    p_pa = float(conditions["pressure_pa"])
    sigma_r = float(conditions["rotational_symmetry_number"])
    scale = float(conditions["frequency_scale"])
    imag_thr = float(conditions["imaginary_threshold_cm"])
    b_av = float(conditions["grimme_b_av_kg_m2"])
    alpha = int(conditions["grimme_alpha"])

    h = constants["planck_j_s"]
    hbar = h / (2.0 * math.pi)
    kb = constants["boltzmann_j_per_k"]
    c_cm = constants["speed_of_light_cm_s"]
    eh_j = constants["hartree_to_j"]
    amu_kg = constants["amu_to_kg"]

    masses = np.asarray(masses_amu, dtype=float)
    coords_m = np.asarray(coords_angstrom, dtype=float) * 1.0e-10
    total_mass_kg = float(np.sum(masses)) * amu_kg
    com_m = np.sum((masses * amu_kg)[:, None] * coords_m, axis=0) / total_mass_kg
    rel_m = coords_m - com_m

    r2 = np.sum(rel_m ** 2, axis=1)
    inertia = np.zeros((3, 3), dtype=float)
    for idx in range(len(masses)):
        m_i = masses[idx] * amu_kg
        inertia += m_i * (r2[idx] * np.eye(3) - np.outer(rel_m[idx], rel_m[idx]))
    i_vals = np.linalg.eigvalsh(inertia)
    if np.any(i_vals <= 0.0):
        raise ValueError(f"non-positive principal moments of inertia: {i_vals}")

    q_trans_over_n = ((2.0 * math.pi * total_mass_kg * kb * t_k) / (h ** 2)) ** 1.5 * (
        kb * t_k / p_pa
    )
    u_trans_j = 1.5 * kb * t_k
    s_trans_j_k = kb * (2.5 + math.log(q_trans_over_n))

    theta_rot = (hbar ** 2) / (2.0 * i_vals * kb)
    q_rot = (math.sqrt(math.pi) / sigma_r) * math.sqrt((t_k ** 3) / float(np.prod(theta_rot)))
    u_rot_j = 1.5 * kb * t_k
    s_rot_j_k = kb * (1.5 + math.log(q_rot))

    scaled = [freq * scale for freq in frequencies_cm]
    n_neg = sum(1 for freq in scaled if freq < 0.0)
    n_deep_neg = sum(1 for freq in scaled if freq < imag_thr)

    eff_freqs = []
    for freq in scaled:
        if freq < imag_thr and deep_imag_mode == "drop":
            continue
        eff_freqs.append(abs(freq))

    zpe_j = 0.0
    u_vib_j = 0.0
    s_vib_j_k = 0.0
    for nu_cm in eff_freqs:
        if nu_cm <= 0.0:
            continue
        hv = h * c_cm * nu_cm
        x = hv / (kb * t_k)
        zpe_j += 0.5 * hv
        exp_x = math.exp(x) if x < 500.0 else float("inf")
        u_vib_j += hv / (exp_x - 1.0) if math.isfinite(exp_x) else 0.0
        s_ho = (
            kb * (x / (exp_x - 1.0) - math.log(1.0 - math.exp(-x)))
            if x < 500.0
            else 0.0
        )
        if rotor_cutoff_cm > 0.0:
            weight = 1.0 / (1.0 + (rotor_cutoff_cm / nu_cm) ** alpha)
            mu = h / (8.0 * (math.pi ** 2) * c_cm * nu_cm)
            mu_eff = (mu * b_av) / (mu + b_av)
            s_fr = kb * (
                0.5 + math.log(math.sqrt((8.0 * (math.pi ** 3) * mu_eff * kb * t_k) / (h ** 2)))
            )
            s_vib_j_k += weight * s_ho + (1.0 - weight) * s_fr
        else:
            s_vib_j_k += s_ho

    h_corr_j = zpe_j + u_trans_j + u_rot_j + u_vib_j + kb * t_k
    s_tot_j_k = s_trans_j_k + s_rot_j_k + s_vib_j_k
    g_corr_j = h_corr_j - t_k * s_tot_j_k

    return {
        "rotor_cutoff_cm": rotor_cutoff_cm,
        "deep_imag_mode": deep_imag_mode,
        "n_imag_lt_0": n_neg,
        "n_imag_lt_minus20": n_deep_neg,
        "lowest_3_cm": scaled[:3],
        "zpe_hartree": zpe_j / eh_j,
        "u_vib_hartree": u_vib_j / eh_j,
        "s_vib_hartree_per_k": s_vib_j_k / eh_j,
        "t_s_vib_hartree": (t_k * s_vib_j_k) / eh_j,
        "h_corr_hartree": h_corr_j / eh_j,
        "s_tot_hartree_per_k": s_tot_j_k / eh_j,
        "g_corr_hartree": g_corr_j / eh_j,
    }


def hessian_error_vs_ref(vib_hess_pred: np.ndarray, vib_hess_ref: np.ndarray, freqs_pred: list[float], freqs_ref: list[float], soft_cutoff_cm: float) -> dict:
    rel_frob = float(
        np.linalg.norm(vib_hess_pred - vib_hess_ref)
        / max(np.linalg.norm(vib_hess_ref), 1.0e-15)
    )
    abs_diffs = [abs(p - r) for p, r in zip(freqs_pred, freqs_ref, strict=True)]
    soft_diffs = [abs(p - r) for p, r in zip(freqs_pred, freqs_ref, strict=True) if r < soft_cutoff_cm]
    return {
        "vib_rel_frob": rel_frob,
        "freq_mae_all_cm": float(statistics.mean(abs_diffs)),
        "freq_mae_soft_cm": float(statistics.mean(soft_diffs)) if soft_diffs else None,
        "n_soft_modes": len(soft_diffs),
    }


def compare_model_to_reference(
    valid_molecules: dict[str, list[str]],
    e_fixed_eh: dict[str, dict[str, float]],
    model_thermo: dict[str, dict[str, dict[str, dict]]],
    ref_thermo: dict[str, dict[str, dict[str, dict]]],
    arm: str,
    constants: dict,
    conditions: dict,
    *,
    e_model_eh: dict[str, dict[str, float]] | None = None,
) -> dict:
    """Compare model free energies and Boltzmann populations against reference."""
    t_k = float(conditions["temperature_k"])
    kb_eh = float(constants["boltzmann_hartree_per_k"])
    eh_to_kcal = float(constants["hartree_to_kcal_per_mol"])

    per_mol: dict[str, dict] = {}
    all_ddg_corr: list[float] = []
    all_dzpe: list[float] = []
    all_duvib: list[float] = []
    all_tdsvib: list[float] = []
    max_pop_shifts: list[float] = []
    rank1_flips: list[str] = []

    for mol_id, labels in valid_molecules.items():
        e_base_m = e_fixed_eh[mol_id] if e_model_eh is None else e_model_eh[mol_id]
        e_base_r = e_fixed_eh[mol_id]

        g_model = {c: e_base_m[c] + model_thermo[mol_id][c][arm]["g_corr_hartree"] for c in labels}
        g_ref = {c: e_base_r[c] + ref_thermo[mol_id][c][arm]["g_corr_hartree"] for c in labels}
        p_model = boltzmann_populations(g_model, t_k, kb_eh)
        p_ref = boltzmann_populations(g_ref, t_k, kb_eh)
        neff_model = effective_count(p_model)
        neff_ref = effective_count(p_ref)

        rank1_model = min(labels, key=lambda c: g_model[c])
        rank1_ref = min(labels, key=lambda c: g_ref[c])
        flipped = rank1_model != rank1_ref
        if flipped:
            rank1_flips.append(mol_id)

        shifts_pp = {c: (p_model[c] - p_ref[c]) * 100.0 for c in labels}
        max_shift_pp = max(abs(v) for v in shifts_pp.values())
        max_pop_shifts.append(max_shift_pp)

        pair_ddg = []
        pair_dzpe = []
        pair_duvib = []
        pair_tdsvib = []
        for c1, c2 in combinations(labels, 2):
            m1, m2 = model_thermo[mol_id][c1][arm], model_thermo[mol_id][c2][arm]
            r1, r2 = ref_thermo[mol_id][c1][arm], ref_thermo[mol_id][c2][arm]
            ddg = abs(((m2["g_corr_hartree"] - m1["g_corr_hartree"]) - (r2["g_corr_hartree"] - r1["g_corr_hartree"])) * eh_to_kcal)
            dzpe = abs(((m2["zpe_hartree"] - m1["zpe_hartree"]) - (r2["zpe_hartree"] - r1["zpe_hartree"])) * eh_to_kcal)
            duv = abs(((m2["u_vib_hartree"] - m1["u_vib_hartree"]) - (r2["u_vib_hartree"] - r1["u_vib_hartree"])) * eh_to_kcal)
            tds = abs(((m2["t_s_vib_hartree"] - m1["t_s_vib_hartree"]) - (r2["t_s_vib_hartree"] - r1["t_s_vib_hartree"])) * eh_to_kcal)
            pair_ddg.append(ddg)
            pair_dzpe.append(dzpe)
            pair_duvib.append(duv)
            pair_tdsvib.append(tds)
            all_ddg_corr.append(ddg)
            all_dzpe.append(dzpe)
            all_duvib.append(duv)
            all_tdsvib.append(tds)

        per_mol[mol_id] = {
            "labels": labels,
            "populations_model_pct": {c: p_model[c] * 100.0 for c in labels},
            "populations_ref_pct": {c: p_ref[c] * 100.0 for c in labels},
            "pop_shift_pp": shifts_pp,
            "max_abs_pop_shift_pp": max_shift_pp,
            "neff_model": neff_model,
            "neff_ref": neff_ref,
            "neff_diff": neff_model - neff_ref,
            "rank1_model": rank1_model,
            "rank1_ref": rank1_ref,
            "rank1_flipped": flipped,
            "mae_pair_abs_ddg_corr_kcal_mol": float(statistics.mean(pair_ddg)),
            "max_pair_abs_ddg_corr_kcal_mol": float(max(pair_ddg)),
            "mae_pair_abs_dzpe_kcal_mol": float(statistics.mean(pair_dzpe)),
            "mae_pair_abs_duvib_kcal_mol": float(statistics.mean(pair_duvib)),
            "mae_pair_abs_tdsvib_kcal_mol": float(statistics.mean(pair_tdsvib)),
        }

    return {
        "arm": arm,
        "energy_source": "model_electronic" if e_model_eh is not None else "fixed_dft_electronic",
        "per_molecule": per_mol,
        "n_molecules": len(valid_molecules),
        "n_pairs": len(all_ddg_corr),
        "max_pop_shift_pp_across_molecules": max(max_pop_shifts) if max_pop_shifts else None,
        "median_max_pop_shift_pp": float(statistics.median(max_pop_shifts)) if max_pop_shifts else None,
        "rank1_flip_molecules": rank1_flips,
        "n_rank1_flips": len(rank1_flips),
        "median_pair_abs_ddg_corr_kcal_mol": float(statistics.median(all_ddg_corr)) if all_ddg_corr else None,
        "mae_pair_abs_ddg_corr_kcal_mol": float(statistics.mean(all_ddg_corr)) if all_ddg_corr else None,
        "max_pair_abs_ddg_corr_kcal_mol": float(max(all_ddg_corr)) if all_ddg_corr else None,
        "mae_pair_abs_dzpe_kcal_mol": float(statistics.mean(all_dzpe)) if all_dzpe else None,
        "mae_pair_abs_duvib_kcal_mol": float(statistics.mean(all_duvib)) if all_duvib else None,
        "mae_pair_abs_tdsvib_kcal_mol": float(statistics.mean(all_tdsvib)) if all_tdsvib else None,
    }


def run_preflight() -> int:
    inputs = load_inputs()
    constants = inputs["constants"]
    conditions = inputs["conditions"]

    # 1. Cross-check eV/(amu*A^2) -> cm^-1 conversion against hip_orb's _EIG_TO_CM1 = 521.47083
    conv_eh = constants["hartree_to_j"] / ((constants["bohr_to_m"] ** 2) * constants["amu_to_kg"])
    conv_ev = constants["ev_to_j"] / ((1.0e-10 ** 2) * constants["amu_to_kg"])
    two_pi_c = 2.0 * math.pi * constants["speed_of_light_cm_s"]
    eig_to_cm1 = math.sqrt(conv_ev) / two_pi_c
    if abs(eig_to_cm1 - 521.47083) > 1.0e-4:
        raise AssertionError(f"unexpected eV/A^2->cm^-1 factor: {eig_to_cm1}")

    # 2. Check RT at 298.15 K
    rt_kcal = constants["boltzmann_hartree_per_k"] * 298.15 * constants["hartree_to_kcal_per_mol"]
    if abs(rt_kcal - inputs["decision"]["max_median_abs_ddg_corr_kcal_mol"]) > 1.0e-6:
        raise AssertionError(f"RT mismatch: {rt_kcal} vs threshold")

    # 3. Synthetic unit tests: Boltzmann, N_eff, Kabsch, Eckart, and RRHO/mRRHO ordering
    pops = boltzmann_populations({"a": 0.0, "b": 0.0}, 298.15, constants["boltzmann_hartree_per_k"])
    assert abs(pops["a"] - 0.5) < 1e-12 and abs(effective_count(pops) - 2.0) < 1e-12

    c_a = np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [0.0, 1.5, 0.0], [0.0, 0.0, 2.0]])
    rot = np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]])
    c_b = c_a @ rot + np.array([3.0, -2.0, 1.0])
    assert kabsch_rmsd(["C", "N", "O", "C"], c_a, c_b) < 1e-12

    # Check Grimme entropy monotonicity on a soft 20 cm^-1 mode
    t0 = compute_thermo_from_modes(c_a, np.array([12.0, 14.0, 16.0, 12.0]), [20.0, 100.0, 1000.0, 1500.0, 3000.0, 3100.0], conditions, constants, 0.0)
    t50 = compute_thermo_from_modes(c_a, np.array([12.0, 14.0, 16.0, 12.0]), [20.0, 100.0, 1000.0, 1500.0, 3000.0, 3100.0], conditions, constants, 50.0)
    t100 = compute_thermo_from_modes(c_a, np.array([12.0, 14.0, 16.0, 12.0]), [20.0, 100.0, 1000.0, 1500.0, 3000.0, 3100.0], conditions, constants, 100.0)
    assert t0["s_vib_hartree_per_k"] > t50["s_vib_hartree_per_k"] > t100["s_vib_hartree_per_k"]
    assert abs(t0["zpe_hartree"] - t100["zpe_hartree"]) < 1e-15

    # 4. Verify unit-conversion roundtrip on synthetic diagonal Hessian
    k_ev = np.diag([10.0] * 12)
    k_eh = ev_a2_to_eh_bohr2(k_ev, constants)
    assert abs((k_eh[0, 0] * conv_eh) / (k_ev[0, 0] * conv_ev) - 1.0) < 1e-12

    print(
        f"Preflight passed | molecules={len(inputs['molecules'])} "
        f"| eig_to_cm1={eig_to_cm1:.5f} | RT_298={rt_kcal:.7f} kcal/mol "
        f"| prereg_sha256={sha256(PREREG_PATH)[:12]}",
        flush=True,
    )
    return 0


def build_results() -> dict:
    inputs = load_inputs()
    conditions = inputs["conditions"]
    constants = inputs["constants"]
    decision = inputs["decision"]
    arms = inputs["thermochemistry_arms"]

    if not HIP_PATH.is_file():
        raise FileNotFoundError(f"Missing {HIP_PATH}; run run_colab_hip.py first.")
    hip_data = json.loads(HIP_PATH.read_text(encoding="utf-8"))

    dft_records: dict[str, dict[str, dict]] = {}
    dft_thermo: dict[str, dict[str, dict[str, dict]]] = {}
    dft_thermo_drop: dict[str, dict[str, dict[str, dict]]] = {}
    dft_vib_hess: dict[str, dict[str, np.ndarray]] = {}
    dft_freqs: dict[str, dict[str, list[float]]] = {}
    dft_elec: dict[str, dict[str, float]] = {}

    mol_gate: dict[str, dict] = {}
    valid_molecules: dict[str, list[str]] = {}
    conformer_checks: dict[str, dict[str, dict]] = {}

    for mol_id, mspec in inputs["molecules"].items():
        dft_records[mol_id] = {}
        dft_thermo[mol_id] = {}
        dft_thermo_drop[mol_id] = {}
        dft_vib_hess[mol_id] = {}
        dft_freqs[mol_id] = {}
        dft_elec[mol_id] = {}
        conformer_checks[mol_id] = {}

        passing_labels: list[str] = []
        for label in mspec["conformer_labels"]:
            path = DFT_DIR / mol_id / label / "dft_result.json"
            if not path.is_file():
                conformer_checks[mol_id][label] = {"exists": False, "passed": False}
                continue
            rec = json.loads(path.read_text(encoding="utf-8"))
            dft_records[mol_id][label] = rec
            coords = np.asarray(rec["optimized_coordinates_angstrom"], dtype=float)
            masses = np.asarray(rec["atom_masses_amu"], dtype=float)
            hess = np.asarray(rec["hessian_3n_hartree_per_bohr2"], dtype=float)
            freqs, vib_h = harmonic_frequencies_from_hessian(coords, masses, hess, constants)
            dft_freqs[mol_id][label] = freqs
            dft_vib_hess[mol_id][label] = vib_h
            dft_elec[mol_id][label] = float(rec["electronic_energy_hartree"])

            dft_thermo[mol_id][label] = {
                arm_name: compute_thermo_from_modes(
                    coords, masses, freqs, conditions, constants, float(arm_cfg["rotor_cutoff_cm"])
                )
                for arm_name, arm_cfg in arms.items()
            }
            dft_thermo_drop[mol_id][label] = {
                arm_name: compute_thermo_from_modes(
                    coords,
                    masses,
                    freqs,
                    conditions,
                    constants,
                    float(arm_cfg["rotor_cutoff_cm"]),
                    deep_imag_mode="drop",
                )
                for arm_name, arm_cfg in arms.items()
            }
            pyscf_diff = abs(
                (float(rec["electronic_energy_hartree"]) + dft_thermo[mol_id][label]["rrho"]["g_corr_hartree"])
                - float(rec["pyscf_rrho_g_tot_hartree"])
            )
            chk = {
                "exists": True,
                "opt_converged": bool(rec["opt_converged"]),
                "scf_converged": bool(rec["final_scf_converged"]),
                "hessian_completed": bool(rec["hessian_completed"]),
                "grad_rms_ok": float(rec["post_opt_grad_rms_eh_bohr"]) <= float(decision["max_post_opt_grad_rms_eh_bohr"]),
                "grad_max_ok": float(rec["post_opt_grad_max_eh_bohr"]) <= float(decision["max_post_opt_grad_max_eh_bohr"]),
                "n_imag_lt_0": dft_thermo[mol_id][label]["rrho"]["n_imag_lt_0"],
                "n_imag_lt_minus20": dft_thermo[mol_id][label]["rrho"]["n_imag_lt_minus20"],
                "no_deep_imag": dft_thermo[mol_id][label]["rrho"]["n_imag_lt_minus20"] == 0,
                "pyscf_rrho_g_diff_eh": pyscf_diff,
                "pyscf_match_ok": pyscf_diff <= float(decision["max_pyscf_thermo_discrepancy_eh"]),
            }
            chk["passed"] = all(
                chk[k]
                for k in (
                    "opt_converged",
                    "scf_converged",
                    "hessian_completed",
                    "grad_rms_ok",
                    "grad_max_ok",
                    "no_deep_imag",
                    "pyscf_match_ok",
                )
            )
            conformer_checks[mol_id][label] = chk
            if chk["passed"]:
                passing_labels.append(label)

        # Deduplicate basin collapses (heavy-atom Kabsch RMSD < 0.10 A -> keep lower E_DFT)
        collapsed_pairs = []
        unique_labels = sorted(passing_labels, key=lambda c: dft_elec[mol_id][c])
        kept: list[str] = []
        min_rmsd = float(decision["distinct_conformer_min_heavy_atom_rmsd_angstrom"])
        pairwise_rmsd: dict[str, float] = {}
        for c1, c2 in combinations(passing_labels, 2):
            d = kabsch_rmsd(
                dft_records[mol_id][c1]["elements"],
                dft_records[mol_id][c1]["optimized_coordinates_angstrom"],
                dft_records[mol_id][c2]["optimized_coordinates_angstrom"],
            )
            pairwise_rmsd[f"{c1}-{c2}"] = d
            if d < min_rmsd:
                collapsed_pairs.append({"pair": [c1, c2], "rmsd_angstrom": d})
        for c in unique_labels:
            if all(
                kabsch_rmsd(
                    dft_records[mol_id][c]["elements"],
                    dft_records[mol_id][c]["optimized_coordinates_angstrom"],
                    dft_records[mol_id][prev]["optimized_coordinates_angstrom"],
                )
                >= min_rmsd
                for prev in kept
            ):
                kept.append(c)
        # Preserve original canonical label order
        kept = [c for c in mspec["conformer_labels"] if c in kept]
        mol_valid = len(kept) >= int(decision["min_distinct_conformers_per_molecule"])
        mol_gate[mol_id] = {
            "passing_conformers": passing_labels,
            "unique_basin_conformers": kept,
            "collapsed_pairs": collapsed_pairs,
            "pairwise_heavy_rmsd_angstrom": pairwise_rmsd,
            "valid": mol_valid,
        }
        if mol_valid:
            valid_molecules[mol_id] = kept

    dft_valid_count = len(valid_molecules)
    dft_gate_passed = dft_valid_count >= int(decision["min_valid_molecules"])

    # Evaluate every completed model arm
    model_thermo: dict[str, dict[str, dict[str, dict[str, dict]]]] = {}
    model_thermo_drop: dict[str, dict[str, dict[str, dict[str, dict]]]] = {}
    model_hess_err: dict[str, dict[str, dict[str, dict]]] = {}
    model_imag_counts: dict[str, dict[str, int]] = {}
    model_energies_ev: dict[str, dict[str, dict[str, float]]] = {}
    soft_cut = float(decision["soft_mode_cutoff_cm"])

    def ingest_models(arm_key: str, model_names: tuple[str, ...], energy_key: str) -> None:
        arm_blob = hip_data["arms"].get(arm_key)
        if not arm_blob or not arm_blob.get("completed"):
            return
        model_energies_ev[arm_key] = {}
        for mname in model_names:
            model_thermo[mname] = {}
            model_thermo_drop[mname] = {}
            model_hess_err[mname] = {}
            n_neg_tot = 0
            n_deep_tot = 0
            n_confs_deep = 0
            for mol_id, labels in valid_molecules.items():
                model_thermo[mname][mol_id] = {}
                model_thermo_drop[mname][mol_id] = {}
                model_hess_err[mname][mol_id] = {}
                model_energies_ev[arm_key].setdefault(mol_id, {})
                for label in labels:
                    key = f"{mol_id}/{label}"
                    blob = arm_blob["per_conformer"][key]["at_dft_geometry"]
                    if energy_key in blob:
                        model_energies_ev[arm_key][mol_id][label] = float(blob[energy_key])
                    rec = dft_records[mol_id][label]
                    coords = np.asarray(rec["optimized_coordinates_angstrom"], dtype=float)
                    masses = np.asarray(rec["atom_masses_amu"], dtype=float)
                    h_eh = ev_a2_to_eh_bohr2(np.asarray(blob["hessians_ev_a2"][mname], dtype=float), constants)
                    freqs, vib_h = harmonic_frequencies_from_hessian(coords, masses, h_eh, constants)
                    model_thermo[mname][mol_id][label] = {
                        arm_name: compute_thermo_from_modes(
                            coords, masses, freqs, conditions, constants, float(arm_cfg["rotor_cutoff_cm"])
                        )
                        for arm_name, arm_cfg in arms.items()
                    }
                    model_thermo_drop[mname][mol_id][label] = {
                        arm_name: compute_thermo_from_modes(
                            coords,
                            masses,
                            freqs,
                            conditions,
                            constants,
                            float(arm_cfg["rotor_cutoff_cm"]),
                            deep_imag_mode="drop",
                        )
                        for arm_name, arm_cfg in arms.items()
                    }
                    n_neg = model_thermo[mname][mol_id][label]["rrho"]["n_imag_lt_0"]
                    n_deep = model_thermo[mname][mol_id][label]["rrho"]["n_imag_lt_minus20"]
                    n_neg_tot += n_neg
                    n_deep_tot += n_deep
                    if n_deep > 0:
                        n_confs_deep += 1
                    model_hess_err[mname][mol_id][label] = hessian_error_vs_ref(
                        vib_h, dft_vib_hess[mol_id][label], freqs, dft_freqs[mol_id][label], soft_cut
                    )
            model_imag_counts[mname] = {
                "total_imag_lt_0": n_neg_tot,
                "total_imag_lt_minus20": n_deep_tot,
                "conformers_with_imag_lt_minus20": n_confs_deep,
            }

    ingest_models("hip_orb", ("orbmol_autograd", "hip_orb_dft", "hip_orb_distill"), "orbmol_energy_ev")
    ingest_models("hip_uma", ("uma_autograd", "hip_uma_dft", "hip_uma_distill"), "uma_energy_ev")

    # Comparisons vs dft_analytic (and HIP vs its own backbone autograd)
    comparisons_vs_dft: dict[str, dict[str, dict]] = {}
    comparisons_vs_dft_drop: dict[str, dict[str, dict]] = {}
    for mname in model_thermo:
        comparisons_vs_dft[mname] = {
            arm_name: compare_model_to_reference(
                valid_molecules, dft_elec, model_thermo[mname], dft_thermo, arm_name, constants, conditions
            )
            for arm_name in ARM_NAMES
        }
        comparisons_vs_dft_drop[mname] = {
            arm_name: compare_model_to_reference(
                valid_molecules, dft_elec, model_thermo_drop[mname], dft_thermo_drop, arm_name, constants, conditions
            )
            for arm_name in ARM_NAMES
        }

    comparisons_vs_autograd: dict[str, dict[str, dict]] = {}
    for child, parent in (
        ("hip_orb_dft", "orbmol_autograd"),
        ("hip_orb_distill", "orbmol_autograd"),
        ("hip_uma_dft", "uma_autograd"),
        ("hip_uma_distill", "uma_autograd"),
    ):
        if child in model_thermo and parent in model_thermo:
            comparisons_vs_autograd[f"{child}_vs_{parent}"] = {
                arm_name: compare_model_to_reference(
                    valid_molecules, dft_elec, model_thermo[child], model_thermo[parent], arm_name, constants, conditions
                )
                for arm_name in ARM_NAMES
            }

    # End-to-end diagnostic: E_backbone + dG_corr(model) vs E_DFT + dG_corr(DFT)
    e2e_vs_dft: dict[str, dict[str, dict]] = {}
    for arm_key, mnames in (
        ("hip_orb", ("orbmol_autograd", "hip_orb_dft")),
        ("hip_uma", ("uma_autograd", "hip_uma_dft")),
    ):
        if arm_key in model_energies_ev:
            e_eh = {
                mol_id: {
                    label: model_energies_ev[arm_key][mol_id][label] * float(constants["ev_to_hartree"])
                    for label in labels
                }
                for mol_id, labels in valid_molecules.items()
            }
            for mname in mnames:
                if mname in model_thermo:
                    e2e_vs_dft[mname] = {
                        arm_name: compare_model_to_reference(
                            valid_molecules,
                            dft_elec,
                            model_thermo[mname],
                            dft_thermo,
                            arm_name,
                            constants,
                            conditions,
                            e_model_eh=e_eh,
                        )
                        for arm_name in ARM_NAMES
                    }

    # Secondary: MLIP-relaxed stationary-point imaginary-mode summary
    relaxed_imag_summary: dict[str, dict] = {}
    for arm_key, geom_key, mnames in (
        ("hip_orb", "at_orbmol_relaxed_geometry", ("orbmol_autograd", "hip_orb_dft", "hip_orb_distill")),
        ("hip_uma", "at_uma_relaxed_geometry", ("uma_autograd", "hip_uma_dft", "hip_uma_distill")),
    ):
        arm_blob = hip_data["arms"].get(arm_key)
        if not arm_blob or not arm_blob.get("completed"):
            continue
        summary: dict[str, dict] = {}
        for mname in mnames:
            n_neg_tot = 0
            n_deep_tot = 0
            n_confs_deep = 0
            max_rmsd = 0.0
            for mol_id, labels in valid_molecules.items():
                for label in labels:
                    key = f"{mol_id}/{label}"
                    blob = arm_blob["per_conformer"][key][geom_key]
                    rec = dft_records[mol_id][label]
                    coords_rel = np.asarray(blob["coordinates_angstrom"], dtype=float)
                    masses = np.asarray(rec["atom_masses_amu"], dtype=float)
                    rmsd = kabsch_rmsd(rec["elements"], coords_rel, rec["optimized_coordinates_angstrom"])
                    max_rmsd = max(max_rmsd, rmsd)
                    h_eh = ev_a2_to_eh_bohr2(np.asarray(blob["hessians_ev_a2"][mname], dtype=float), constants)
                    freqs, _ = harmonic_frequencies_from_hessian(coords_rel, masses, h_eh, constants)
                    n_neg_tot += sum(1 for f in freqs if f < 0.0)
                    n_deep = sum(1 for f in freqs if f < float(conditions["imaginary_threshold_cm"]))
                    n_deep_tot += n_deep
                    if n_deep > 0:
                        n_confs_deep += 1
            summary[mname] = {
                "total_imag_lt_0": n_neg_tot,
                "total_imag_lt_minus20": n_deep_tot,
                "conformers_with_imag_lt_minus20": n_confs_deep,
                "max_dft_to_mlip_heavy_rmsd_angstrom": max_rmsd,
            }
        relaxed_imag_summary[arm_key] = summary

    # Primary verdict on hip_orb_dft vs dft_analytic at mrrho100 (fixed E_DFT)
    primary_model = inputs["primary_model"]
    primary_arm = inputs["primary_arm"]
    if not dft_gate_passed or primary_model not in comparisons_vs_dft:
        verdict = "inconclusive"
        clauses = None
    else:
        prim = comparisons_vs_dft[primary_model][primary_arm]
        c1 = prim["max_pop_shift_pp_across_molecules"] >= float(decision["max_population_shift_pp"])
        c2 = prim["n_rank1_flips"] >= 1
        c3 = prim["median_pair_abs_ddg_corr_kcal_mol"] > float(decision["max_median_abs_ddg_corr_kcal_mol"])
        clauses = {
            "c1_max_pop_shift_ge_10pp": c1,
            "c2_any_rank1_flip": c2,
            "c3_median_abs_ddg_corr_gt_1rt": c3,
        }
        verdict = "supported" if (c1 or c2 or c3) else "falsified"

    # Aggregate Hessian error summaries
    hess_summary: dict[str, dict] = {}
    for mname, mol_map in model_hess_err.items():
        frob_vals = []
        all_mae_vals = []
        soft_mae_vals = []
        for labels_map in mol_map.values():
            for entry in labels_map.values():
                frob_vals.append(entry["vib_rel_frob"])
                all_mae_vals.append(entry["freq_mae_all_cm"])
                if entry["freq_mae_soft_cm"] is not None:
                    soft_mae_vals.append(entry["freq_mae_soft_cm"])
        hess_summary[mname] = {
            "median_vib_rel_frob": float(statistics.median(frob_vals)) if frob_vals else None,
            "median_freq_mae_all_cm": float(statistics.median(all_mae_vals)) if all_mae_vals else None,
            "median_freq_mae_soft_cm": float(statistics.median(soft_mae_vals)) if soft_mae_vals else None,
        }

    return {
        "schema_version": 1,
        "experiment": inputs["experiment"],
        "preregistration_sha256": sha256(PREREG_PATH),
        "inputs_sha256": sha256(INPUTS_PATH),
        "hip_results_sha256": sha256(HIP_PATH),
        "primary_model": primary_model,
        "primary_arm": primary_arm,
        "dft_valid_molecule_count": dft_valid_count,
        "dft_gate_passed": dft_gate_passed,
        "verdict": verdict,
        "verdict_clauses": clauses,
        "molecule_gates": mol_gate,
        "conformer_checks": conformer_checks,
        "hessian_error_summary": hess_summary,
        "imaginary_mode_counts_at_dft_geom": model_imag_counts,
        "imaginary_mode_counts_at_mlip_relaxed": relaxed_imag_summary,
        "comparisons_vs_dft_fixed_e": comparisons_vs_dft,
        "comparisons_vs_dft_fixed_e_drop_deep_imag": comparisons_vs_dft_drop,
        "comparisons_vs_backbone_autograd": comparisons_vs_autograd,
        "end_to_end_vs_dft": e2e_vs_dft,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--analyze", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    if args.preflight:
        return run_preflight()
    if args.analyze:
        res = build_results()
        RESULTS_PATH.write_text(json.dumps(res, indent=2) + "\n", encoding="utf-8")
        print(
            f"Wrote {repository_path(RESULTS_PATH)} | verdict={res['verdict']} | "
            f"dft_valid={res['dft_valid_molecule_count']}/5",
            flush=True,
        )
        return 0
    if args.check:
        if not RESULTS_PATH.is_file():
            raise FileNotFoundError(f"Missing {RESULTS_PATH}")
        committed = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        computed = build_results()
        if committed != computed:
            print("ERROR: results.json differs from recomputed output", file=sys.stderr)
            return 1
        print(f"OK: {repository_path(RESULTS_PATH)} matches recomputed output", flush=True)
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
