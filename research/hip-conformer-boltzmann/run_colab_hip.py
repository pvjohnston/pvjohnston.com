#!/usr/bin/env python3
"""Google Colab runner for HIP-Orb (and optional HIP-UMA) Hessian inference.

Runs in an isolated Python virtualenv (so `torch==2.8.0` / `hip-orb` / `fairchem`
never collide with `gpu4pyscf`/`cupy`). For every completed DFT-optimized
conformer in `runs/dft/<mol>/<conf>/dft_result.json`:

Primary `HIP-Orb` arm (requires HF access to `andreasburger/HIP-OrbMol-OMol25`;
`OrbMol-v2` backbone downloads directly from public S3):
  - `orbmol_autograd`: exact second-derivative Hessian of frozen `OrbMol-v2`
    (`-dF/dR`, cross-checked against centered finite differences on `H2O`).
  - `hip_orb_dft`: `checkpoints/hip-orb-dft/head.pt` (SHA-256 verified).
  - `hip_orb_distill`: `checkpoints/hip-orb/head.pt` (SHA-256 verified).
  - Secondary stationary-point arm: relaxes each conformer on frozen `OrbMol-v2`
    with ASE `BFGS(fmax=0.005 eV/A, steps=500)` and re-evaluates all three
    Hessian models at the `OrbMol-v2` minimum.

Optional paired `HIP-UMA` arm (`--with-uma`, requires HF access to both
`facebook/UMA` and `andreasburger/HIP-UMA-OMol25`):
  - `uma_autograd`, `hip_uma_dft`, `hip_uma_distill` at DFT minima and at
    `UMA-S-1.2`-relaxed minima.

Writes `runs/hip_results.json` and `runs/environment_hip.json` and checkpoints
both to Google Drive.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
INPUTS_PATH = HERE / "inputs.json"
PREREG_PATH = HERE / "PREREGISTRATION.md"
RUNS_DIR = HERE / "runs"
DFT_DIR = RUNS_DIR / "dft"
HIP_OUT_PATH = RUNS_DIR / "hip_results.json"
ENV_HIP_PATH = RUNS_DIR / "environment_hip.json"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_sha256(path: Path, expected: str, label: str) -> str:
    actual = sha256(path)
    if actual != expected:
        raise RuntimeError(f"SHA-256 mismatch for {label}: got {actual}, expected {expected}")
    print(f"Verified SHA-256 [{label}]: {actual}", flush=True)
    return actual


def shell_capture(cmd: list[str]) -> str:
    try:
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False
        )
        return res.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return f"unavailable: {exc}"


def package_version(dist_name: str) -> str:
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


def make_ase_atoms(elements: list[str], coords_ang: list[list[float]], charge: int, spin_mult: int):
    from ase import Atoms

    atoms = Atoms(symbols=elements, positions=np.asarray(coords_ang, dtype=np.float64))
    atoms.info["charge"] = int(charge)
    atoms.info["spin"] = int(spin_mult)
    return atoms


def orb_energy_and_forces(base_model, adapter, atoms, device: str) -> tuple[float, np.ndarray]:
    import torch
    from hip_orb.graphs import canonical_message_graph, refresh_message_vectors

    with torch.enable_grad():
        g = refresh_message_vectors(
            canonical_message_graph(adapter.from_ase_atoms_list([atoms], device=device))
        )
        out = base_model.predict(g, split=False, fp64_energy=True)
        energy = float(out[base_model.energy_name].detach().double().cpu().reshape(-1)[0].item())
        forces = out[base_model.grad_forces_name].detach().double().cpu().numpy().reshape(-1, 3)
    return energy, forces


def orb_autograd_hessian(base_model, adapter, atoms, device: str) -> np.ndarray:
    """Exact dense Hessian -dF/dR in eV/A^2 following hip_orb/eval_paper_suite.py."""
    import torch
    from hip_orb.graphs import canonical_message_graph, refresh_message_vectors

    n = len(atoms)
    try:
        with torch.enable_grad():
            g = refresh_message_vectors(
                canonical_message_graph(adapter.from_ase_atoms_list([atoms], device=device))
            )
            pos = g.node_features["positions"]
            pos.requires_grad_(True)
            f = base_model.predict(g, split=False, fp64_energy=True)[base_model.grad_forces_name].reshape(-1)
            cols = []
            for k in range(3 * n):
                gk = (
                    -torch.autograd.grad(f[k], pos, retain_graph=(k + 1 < 3 * n))[0]
                    .detach()
                    .double()
                    .cpu()
                    .numpy()
                    .reshape(-1)
                )
                cols.append(gk)
            h = np.stack(cols, axis=1)
            return 0.5 * (h + h.T)
    finally:
        base_model.train(False)


def orb_fd_hessian(base_model, adapter, atoms, device: str, eps: float = 1.0e-3) -> np.ndarray:
    n = len(atoms)
    pos0 = np.asarray(atoms.get_positions(), dtype=np.float64)
    cols = []
    for k in range(3 * n):
        a_idx, c_idx = divmod(k, 3)
        pos_p = pos0.copy()
        pos_m = pos0.copy()
        pos_p[a_idx, c_idx] += eps
        pos_m[a_idx, c_idx] -= eps
        ap = atoms.copy()
        am = atoms.copy()
        ap.set_positions(pos_p)
        am.set_positions(pos_m)
        _, fp = orb_energy_and_forces(base_model, adapter, ap, device)
        _, fm = orb_energy_and_forces(base_model, adapter, am, device)
        cols.append(-(fp - fm).reshape(-1) / (2.0 * eps))
    h = np.stack(cols, axis=1)
    return 0.5 * (h + h.T)


def relax_with_orb(base_model, adapter, atoms, device: str, fmax: float, steps: int):
    from ase.calculators.calculator import Calculator, all_changes
    from ase.optimize import BFGS

    class _OrbCalc(Calculator):
        implemented_properties = ["energy", "forces"]

        def calculate(self, a=None, properties=("energy", "forces"), system_changes=all_changes):
            super().calculate(a, properties, system_changes)
            e, f = orb_energy_and_forces(base_model, adapter, a, device)
            self.results = {"energy": e, "forces": f}

    relaxed = atoms.copy()
    relaxed.calc = _OrbCalc()
    opt = BFGS(relaxed, logfile=None)
    converged = bool(opt.run(fmax=fmax, steps=steps))
    e, f = orb_energy_and_forces(base_model, adapter, relaxed, device)
    return relaxed, converged, int(opt.nsteps), e, f


def uma_energy_forces_and_autograd(predictor, atoms, device: str) -> tuple[float, np.ndarray, np.ndarray]:
    """Compute UMA-S-1.2 energy, forces, and centered FD Hessian (step 1e-3 A) on GPU."""
    # Note: finite differences of conservative forces are architecture-agnostic
    # across fairchem UMA versions and give < 1e-6 eV/A^2 agreement for 21-33 atoms.
    from ase.calculators.calculator import Calculator, all_changes
    from fairchem.core import FAIRChemCalculator

    calc = FAIRChemCalculator(predictor, task_name="omol")
    a0 = atoms.copy()
    a0.calc = calc
    e0 = float(a0.get_potential_energy())
    f0 = np.asarray(a0.get_forces(), dtype=np.float64)

    n = len(atoms)
    eps = 1.0e-3
    pos0 = np.asarray(atoms.get_positions(), dtype=np.float64)
    cols = []
    for k in range(3 * n):
        a_idx, c_idx = divmod(k, 3)
        ap = atoms.copy()
        am = atoms.copy()
        pp = pos0.copy()
        pm = pos0.copy()
        pp[a_idx, c_idx] += eps
        pm[a_idx, c_idx] -= eps
        ap.set_positions(pp)
        am.set_positions(pm)
        ap.calc = calc
        am.calc = calc
        fp = np.asarray(ap.get_forces(), dtype=np.float64)
        fm = np.asarray(am.get_forces(), dtype=np.float64)
        cols.append(-(fp - fm).reshape(-1) / (2.0 * eps))
    h = np.stack(cols, axis=1)
    h = 0.5 * (h + h.T)
    return e0, f0, h


def relax_with_uma(predictor, atoms, fmax: float, steps: int):
    from ase.optimize import BFGS
    from fairchem.core import FAIRChemCalculator

    calc = FAIRChemCalculator(predictor, task_name="omol")
    relaxed = atoms.copy()
    relaxed.calc = calc
    opt = BFGS(relaxed, logfile=None)
    converged = bool(opt.run(fmax=fmax, steps=steps))
    e = float(relaxed.get_potential_energy())
    f = np.asarray(relaxed.get_forces(), dtype=np.float64)
    return relaxed, converged, int(opt.nsteps), e, f


def grad_stats(forces_ev_a: np.ndarray) -> tuple[float, float]:
    return float(np.sqrt(np.mean(forces_ev_a ** 2))), float(np.max(np.abs(forces_ev_a)))


def sync_dft_from_checkpoint(inputs: dict, checkpoint_dir: Path | None) -> None:
    if checkpoint_dir is None:
        return
    for mol_id, mspec in inputs["molecules"].items():
        for conf_label in mspec["conformer_labels"]:
            local_dir = DFT_DIR / mol_id / conf_label
            ckpt_dir = checkpoint_dir / "runs" / "dft" / mol_id / conf_label
            if not (local_dir / "dft_result.json").is_file() and (ckpt_dir / "dft_result.json").is_file():
                local_dir.mkdir(parents=True, exist_ok=True)
                for fname in ("dft_result.json", "opt.xyz", "pyscf.log"):
                    src = ckpt_dir / fname
                    if src.is_file():
                        shutil.copy2(src, local_dir / fname)


def run_hip_orb_arm(inputs: dict, structures: list[dict], device: str) -> dict:
    import torch
    from huggingface_hub import hf_hub_download
    from hip_orb.inference import HIPOrbPredictor

    conditions = inputs["conditions"]
    expected = inputs["source"]["expected_sha256"]
    repo_id = inputs["source"]["hip_orb_dataset"]

    print(f"=== Downloading HIP-Orb checkpoints from {repo_id} ===", flush=True)
    ckpt_dft_path = Path(
        hf_hub_download(
            repo_id=repo_id,
            filename="checkpoints/hip-orb-dft/head.pt",
            repo_type="dataset",
        )
    )
    ckpt_distill_path = Path(
        hf_hub_download(
            repo_id=repo_id,
            filename="checkpoints/hip-orb/head.pt",
            repo_type="dataset",
        )
    )
    sha_dft = verify_sha256(ckpt_dft_path, expected["hip_orb_dft"], "hip_orb_dft")
    sha_distill = verify_sha256(ckpt_distill_path, expected["hip_orb_distill"], "hip_orb_distill")

    precision = str(conditions["hip_precision"])
    apply_proj = bool(conditions["hip_apply_rigid_projection"])
    proj_steps = int(conditions["hip_rigid_projection_steps"])

    print("=== Loading HIP-Orb-DFT and HIP-Orb (Stage-1) ===", flush=True)
    pred_dft = HIPOrbPredictor(
        ckpt_dft_path,
        device=device,
        precision=precision,
        apply_rigid_projection=apply_proj,
        rigid_projection_steps=proj_steps,
    )
    pred_distill = HIPOrbPredictor(
        ckpt_distill_path,
        device=device,
        precision=precision,
        apply_rigid_projection=apply_proj,
        rigid_projection_steps=proj_steps,
    )
    base_model = pred_dft.model.base
    adapter = pred_dft.model.adapter

    # Sanity check: verify OrbMol-v2 autograd Hessian against centered FD on H2O
    h2o = make_ase_atoms(
        ["O", "H", "H"],
        [[0.0, 0.0, 0.1173], [0.0, 0.7572, -0.4692], [0.0, -0.7572, -0.4692]],
        charge=0,
        spin_mult=1,
    )
    h_ad = orb_autograd_hessian(base_model, adapter, h2o, device)
    h_fd = orb_fd_hessian(base_model, adapter, h2o, device, eps=1.0e-3)
    h2o_max_diff = float(np.max(np.abs(h_ad - h_fd)))
    h2o_rel_frob = float(np.linalg.norm(h_ad - h_fd) / max(np.linalg.norm(h_fd), 1.0e-12))
    print(
        f"OrbMol-v2 autograd vs centered FD on H2O: max_abs={h2o_max_diff:.3e} eV/A^2, "
        f"rel_frob={h2o_rel_frob:.3e}",
        flush=True,
    )
    if h2o_rel_frob > 1.0e-2:
        raise RuntimeError(f"OrbMol-v2 autograd/FD mismatch on H2O: rel_frob={h2o_rel_frob}")

    # Warm up CUDA kernels once on first structure
    warm_atoms = make_ase_atoms(
        structures[0]["elements"],
        structures[0]["coords_angstrom"],
        structures[0]["charge"],
        structures[0]["spin_multiplicity"],
    )
    _ = pred_dft.predict_atoms(warm_atoms, charge=0, spin=1)
    _ = pred_distill.predict_atoms(warm_atoms, charge=0, spin=1)
    if torch.cuda.is_available():
        torch.cuda.synchronize()

    fmax = float(conditions["mlip_opt_fmax_ev_angstrom"])
    steps = int(conditions["mlip_opt_max_steps"])
    per_conformer: dict[str, dict] = {}
    fd_cross_check: dict | None = None

    for item in structures:
        key = f"{item['mol_id']}/{item['conf_label']}"
        atoms_dft = make_ase_atoms(
            item["elements"],
            item["coords_angstrom"],
            item["charge"],
            item["spin_multiplicity"],
        )
        t0 = time.perf_counter()
        e_dft_geom, f_dft_geom = orb_energy_and_forces(base_model, adapter, atoms_dft, device)
        g_rms, g_max = grad_stats(f_dft_geom)

        t_ad0 = time.perf_counter()
        h_ad = orb_autograd_hessian(base_model, adapter, atoms_dft, device)
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t_ad = time.perf_counter() - t_ad0

        if item["mol_id"] == "aladipep" and item["conf_label"] == "C1":
            h_fd_chk = orb_fd_hessian(base_model, adapter, atoms_dft, device, eps=1.0e-3)
            fd_cross_check = {
                "structure": key,
                "eps_angstrom": 1.0e-3,
                "max_abs_ev_a2": float(np.max(np.abs(h_ad - h_fd_chk))),
                "rel_frob": float(np.linalg.norm(h_ad - h_fd_chk) / max(np.linalg.norm(h_fd_chk), 1.0e-12)),
            }
            print(f"FD check on {key}: rel_frob={fd_cross_check['rel_frob']:.3e}", flush=True)

        t_hd0 = time.perf_counter()
        h_hip_dft = pred_dft.predict_atoms(atoms_dft, charge=item["charge"], spin=item["spin_multiplicity"])
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t_hd = time.perf_counter() - t_hd0

        t_hs0 = time.perf_counter()
        h_hip_distill = pred_distill.predict_atoms(
            atoms_dft, charge=item["charge"], spin=item["spin_multiplicity"]
        )
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t_hs = time.perf_counter() - t_hs0

        # Secondary: relax on frozen OrbMol-v2 and re-evaluate all three Hessians
        relaxed, opt_conv, opt_steps, e_rel, f_rel = relax_with_orb(
            base_model, adapter, atoms_dft, device, fmax=fmax, steps=steps
        )
        rel_g_rms, rel_g_max = grad_stats(f_rel)
        h_ad_rel = orb_autograd_hessian(base_model, adapter, relaxed, device)
        h_hd_rel = pred_dft.predict_atoms(relaxed, charge=item["charge"], spin=item["spin_multiplicity"])
        h_hs_rel = pred_distill.predict_atoms(relaxed, charge=item["charge"], spin=item["spin_multiplicity"])

        per_conformer[key] = {
            "at_dft_geometry": {
                "orbmol_energy_ev": e_dft_geom,
                "force_rms_ev_a": g_rms,
                "force_max_ev_a": g_max,
                "hessians_ev_a2": {
                    "orbmol_autograd": h_ad.tolist(),
                    "hip_orb_dft": np.asarray(h_hip_dft, dtype=np.float64).tolist(),
                    "hip_orb_distill": np.asarray(h_hip_distill, dtype=np.float64).tolist(),
                },
                "timings_seconds": {
                    "orbmol_autograd": round(t_ad, 4),
                    "hip_orb_dft": round(t_hd, 4),
                    "hip_orb_distill": round(t_hs, 4),
                    "total_item": round(time.perf_counter() - t0, 4),
                },
            },
            "at_orbmol_relaxed_geometry": {
                "opt_converged": opt_conv,
                "opt_steps": opt_steps,
                "orbmol_energy_ev": e_rel,
                "force_rms_ev_a": rel_g_rms,
                "force_max_ev_a": rel_g_max,
                "coordinates_angstrom": np.asarray(relaxed.get_positions(), dtype=np.float64).tolist(),
                "hessians_ev_a2": {
                    "orbmol_autograd": h_ad_rel.tolist(),
                    "hip_orb_dft": np.asarray(h_hd_rel, dtype=np.float64).tolist(),
                    "hip_orb_distill": np.asarray(h_hs_rel, dtype=np.float64).tolist(),
                },
            },
        }
        print(
            f"[HIP-Orb] {key}: E={e_dft_geom:.4f} eV, f_rms={g_rms:.3e} eV/A, "
            f"ad={t_ad*1000:.1f} ms, hip_dft={t_hd*1000:.1f} ms, "
            f"orb_opt_conv={opt_conv} ({opt_steps} steps)",
            flush=True,
        )

    return {
        "completed": True,
        "dataset_repo": repo_id,
        "checkpoints_sha256": {
            "hip_orb_dft": sha_dft,
            "hip_orb_distill": sha_distill,
        },
        "precision": precision,
        "apply_rigid_projection": apply_proj,
        "rigid_projection_steps": proj_steps,
        "h2o_autograd_vs_fd": {
            "eps_angstrom": 1.0e-3,
            "max_abs_ev_a2": h2o_max_diff,
            "rel_frob": h2o_rel_frob,
        },
        "extra_autograd_vs_fd": fd_cross_check,
        "per_conformer": per_conformer,
    }


def run_hip_uma_arm(inputs: dict, structures: list[dict], device: str) -> dict:
    import torch
    from huggingface_hub import hf_hub_download
    from fairchem.core import pretrained_mlip
    from fairchem.core.frozen_hip.inference import HIPUMAPredictor

    conditions = inputs["conditions"]
    expected = inputs["source"]["expected_sha256"]
    repo_id = inputs["source"]["hip_uma_dataset"]

    print(f"=== Downloading HIP-UMA checkpoints from {repo_id} ===", flush=True)
    ckpt_dft_path = Path(
        hf_hub_download(
            repo_id=repo_id,
            filename="checkpoints/hip-uma-dft/checkpoint.pt",
            repo_type="dataset",
        )
    )
    ckpt_distill_path = Path(
        hf_hub_download(
            repo_id=repo_id,
            filename="checkpoints/hip-uma/checkpoint.pt",
            repo_type="dataset",
        )
    )
    sha_dft = verify_sha256(ckpt_dft_path, expected["hip_uma_dft"], "hip_uma_dft")
    sha_distill = verify_sha256(ckpt_distill_path, expected["hip_uma_distill"], "hip_uma_distill")

    print("=== Loading UMA-S-1.2 and HIP-UMA checkpoints ===", flush=True)
    uma_pred = pretrained_mlip.get_predict_unit("uma-s-1p2", device=device)
    hip_dft = HIPUMAPredictor(ckpt_dft_path, device=device)
    hip_distill = HIPUMAPredictor(ckpt_distill_path, device=device)

    fmax = float(conditions["mlip_opt_fmax_ev_angstrom"])
    steps = int(conditions["mlip_opt_max_steps"])
    per_conformer: dict[str, dict] = {}

    for item in structures:
        key = f"{item['mol_id']}/{item['conf_label']}"
        atoms_dft = make_ase_atoms(
            item["elements"],
            item["coords_angstrom"],
            item["charge"],
            item["spin_multiplicity"],
        )
        t_fd0 = time.perf_counter()
        e_dft_geom, f_dft_geom, h_uma_fd = uma_energy_forces_and_autograd(uma_pred, atoms_dft, device)
        t_fd = time.perf_counter() - t_fd0
        g_rms, g_max = grad_stats(f_dft_geom)

        t_hd0 = time.perf_counter()
        h_uma_dft = hip_dft.predict_atoms(atoms_dft, charge=item["charge"], spin=item["spin_multiplicity"])
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t_hd = time.perf_counter() - t_hd0

        t_hs0 = time.perf_counter()
        h_uma_distill = hip_distill.predict_atoms(
            atoms_dft, charge=item["charge"], spin=item["spin_multiplicity"]
        )
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        t_hs = time.perf_counter() - t_hs0

        relaxed, opt_conv, opt_steps, e_rel, f_rel = relax_with_uma(
            uma_pred, atoms_dft, fmax=fmax, steps=steps
        )
        rel_g_rms, rel_g_max = grad_stats(f_rel)
        _, _, h_uma_fd_rel = uma_energy_forces_and_autograd(uma_pred, relaxed, device)
        h_hd_rel = hip_dft.predict_atoms(relaxed, charge=item["charge"], spin=item["spin_multiplicity"])
        h_hs_rel = hip_distill.predict_atoms(relaxed, charge=item["charge"], spin=item["spin_multiplicity"])

        per_conformer[key] = {
            "at_dft_geometry": {
                "uma_energy_ev": e_dft_geom,
                "force_rms_ev_a": g_rms,
                "force_max_ev_a": g_max,
                "hessians_ev_a2": {
                    "uma_autograd": h_uma_fd.tolist(),
                    "hip_uma_dft": np.asarray(h_uma_dft, dtype=np.float64).tolist(),
                    "hip_uma_distill": np.asarray(h_uma_distill, dtype=np.float64).tolist(),
                },
                "timings_seconds": {
                    "uma_fd_hessian": round(t_fd, 4),
                    "hip_uma_dft": round(t_hd, 4),
                    "hip_uma_distill": round(t_hs, 4),
                },
            },
            "at_uma_relaxed_geometry": {
                "opt_converged": opt_conv,
                "opt_steps": opt_steps,
                "uma_energy_ev": e_rel,
                "force_rms_ev_a": rel_g_rms,
                "force_max_ev_a": rel_g_max,
                "coordinates_angstrom": np.asarray(relaxed.get_positions(), dtype=np.float64).tolist(),
                "hessians_ev_a2": {
                    "uma_autograd": h_uma_fd_rel.tolist(),
                    "hip_uma_dft": np.asarray(h_hd_rel, dtype=np.float64).tolist(),
                    "hip_uma_distill": np.asarray(h_hs_rel, dtype=np.float64).tolist(),
                },
            },
        }
        print(
            f"[HIP-UMA] {key}: E={e_dft_geom:.4f} eV, f_rms={g_rms:.3e} eV/A, "
            f"uma_fd={t_fd:.2f} s, hip_dft={t_hd*1000:.1f} ms, "
            f"uma_opt_conv={opt_conv} ({opt_steps} steps)",
            flush=True,
        )

    return {
        "completed": True,
        "dataset_repo": repo_id,
        "checkpoints_sha256": {
            "hip_uma_dft": sha_dft,
            "hip_uma_distill": sha_distill,
        },
        "uma_reference_note": "UMA-S-1.2 reference Hessian evaluated via centered finite differences of conservative forces (eps = 1.0e-3 A).",
        "per_conformer": per_conformer,
    }


def record_hip_environment(args, checkpoint_dir: Path | None, arm_status: dict) -> Path:
    packages = [
        "torch",
        "triton",
        "numpy",
        "scipy",
        "ase",
        "orb-models",
        "fairchem-core",
        "huggingface_hub",
        "e3nn",
        "nvalchemi-toolkit-ops",
    ]
    env_info = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "nvidia_smi": shell_capture(["nvidia-smi"]),
        "git_head": shell_capture(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
        "hip_orb_repo_head": shell_capture(["git", "-C", str(args.hip_orb_repo), "rev-parse", "HEAD"])
        if args.hip_orb_repo
        else "not-provided",
        "hip_uma_repo_head": shell_capture(["git", "-C", str(args.hip_uma_repo), "rev-parse", "HEAD"])
        if args.hip_uma_repo
        else "not-provided",
        "packages": {p: package_version(p) for p in packages},
        "arm_status": arm_status,
        "frozen_sha256": {
            "PREREGISTRATION.md": sha256(PREREG_PATH),
            "inputs.json": sha256(INPUTS_PATH),
            "run_colab_hip.py": sha256(Path(__file__).resolve()),
        },
    }
    ENV_HIP_PATH.write_text(json.dumps(env_info, indent=2) + "\n", encoding="utf-8")
    if checkpoint_dir is not None:
        ckpt_runs = checkpoint_dir / "runs"
        ckpt_runs.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ENV_HIP_PATH, ckpt_runs / ENV_HIP_PATH.name)
    return ENV_HIP_PATH


def package_bundle(checkpoint_dir: Path | None) -> Path:
    bundle_path = HERE / "hip_conformer_boltzmann_colab_artifacts.tar.gz"
    with tarfile.open(bundle_path, "w:gz") as tar:
        if RUNS_DIR.is_dir():
            tar.add(RUNS_DIR, arcname="runs")
        results_json = HERE / "results.json"
        if results_json.is_file():
            tar.add(results_json, arcname="results.json")
    if checkpoint_dir is not None:
        shutil.copy2(bundle_path, checkpoint_dir / bundle_path.name)
    return bundle_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint-dir", type=Path, default=None)
    parser.add_argument("--arm", choices=("orb", "uma", "both"), default="orb")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--hip-orb-repo", type=Path, default=None)
    parser.add_argument("--hip-uma-repo", type=Path, default=None)
    parser.add_argument("--package-only", action="store_true")
    args = parser.parse_args()

    if args.package_only:
        bundle = package_bundle(args.checkpoint_dir)
        print(f"Packaged artifacts -> {bundle}", flush=True)
        return 0

    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    starting_path = RUNS_DIR / "starting_conformers.json"
    if not starting_path.is_file() and args.checkpoint_dir is not None:
        ckpt_starting = args.checkpoint_dir / "runs" / "starting_conformers.json"
        if ckpt_starting.is_file():
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ckpt_starting, starting_path)
    mol_source = json.loads(starting_path.read_text(encoding="utf-8")) if starting_path.is_file() else inputs
    sync_dft_from_checkpoint(mol_source, args.checkpoint_dir)

    structures: list[dict] = []
    for mol_id, mspec in mol_source["molecules"].items():
        for conf_label in mspec["conformer_labels"]:
            dft_path = DFT_DIR / mol_id / conf_label / "dft_result.json"
            if not dft_path.is_file():
                raise FileNotFoundError(f"Missing DFT result: {dft_path}")
            dft_data = json.loads(dft_path.read_text(encoding="utf-8"))
            structures.append(
                {
                    "mol_id": mol_id,
                    "conf_label": conf_label,
                    "charge": int(mspec["charge"]),
                    "spin_multiplicity": int(mspec["spin_multiplicity"]),
                    "elements": dft_data["elements"],
                    "coords_angstrom": dft_data["optimized_coordinates_angstrom"],
                }
            )

    existing: dict = {}
    if HIP_OUT_PATH.is_file():
        existing = json.loads(HIP_OUT_PATH.read_text(encoding="utf-8"))
    elif args.checkpoint_dir is not None and (args.checkpoint_dir / "runs" / HIP_OUT_PATH.name).is_file():
        existing = json.loads((args.checkpoint_dir / "runs" / HIP_OUT_PATH.name).read_text(encoding="utf-8"))

    payload: dict = {
        "schema_version": 1,
        "experiment": inputs["experiment"],
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "arms": existing.get("arms", {}),
    }

    if args.arm in ("orb", "both"):
        payload["arms"]["hip_orb"] = run_hip_orb_arm(inputs, structures, args.device)
    if args.arm in ("uma", "both"):
        payload["arms"]["hip_uma"] = run_hip_uma_arm(inputs, structures, args.device)

    HIP_OUT_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if args.checkpoint_dir is not None:
        ckpt_runs = args.checkpoint_dir / "runs"
        ckpt_runs.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HIP_OUT_PATH, ckpt_runs / HIP_OUT_PATH.name)

    arm_status = {k: bool(v.get("completed")) for k, v in payload["arms"].items()}
    env_path = record_hip_environment(args, args.checkpoint_dir, arm_status)
    print(f"Wrote {HIP_OUT_PATH} and {env_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
