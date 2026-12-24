#!/usr/bin/env python3
"""Google Colab GPU4PySCF runner for gas-phase wB97M-V/def2-TZVPD Hessians.

Optimizes each starting conformer from `runs/starting_conformers.json` with
tight `geomeTRIC` convergence, evaluates fresh SCF + analytical nuclear gradient
+ analytical DF-RKS Hessian (`auxbasis='def2-universal-jkfit'`,
`auxbasis_response=2`, `grids.level=4`, `nlcgrids.level=1`), and checkpoints
immediately after every conformer.

Usage:
    python3 research/hip-conformer-boltzmann/run_colab_dft.py --smoke-test
    python3 research/hip-conformer-boltzmann/run_colab_dft.py \
        --checkpoint-dir /content/drive/MyDrive/pvjohnston-colab/hip-conformer-boltzmann
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
INPUTS_PATH = HERE / "inputs.json"
PREREG_PATH = HERE / "PREREGISTRATION.md"
RUNS_DIR = HERE / "runs"
STARTING_PATH = RUNS_DIR / "starting_conformers.json"
DFT_DIR = RUNS_DIR / "dft"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def to_numpy(array_like) -> np.ndarray:
    if hasattr(array_like, "get"):
        array_like = array_like.get()
    return np.asarray(array_like, dtype=float)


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


def record_dft_environment(checkpoint_dir: Path | None) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    packages = [
        "pyscf",
        "gpu4pyscf-cuda12x",
        "gpu4pyscf-cuda13x",
        "gpu4pyscf",
        "cupy-cuda12x",
        "cupy-cuda13x",
        "cupy",
        "cutensor-cu12",
        "cutensor-cu13",
        "geometric",
        "rdkit",
        "numpy",
        "scipy",
        "h5py",
    ]
    env_info = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "git_head": shell_capture(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
        "git_status": shell_capture(["git", "-C", str(ROOT), "status", "--short"]),
        "nvidia_smi": shell_capture(["nvidia-smi"]),
        "lscpu": shell_capture(["lscpu"]),
        "packages": {pkg: package_version(pkg) for pkg in packages},
        "frozen_sha256": {
            "PREREGISTRATION.md": sha256(PREREG_PATH),
            "inputs.json": sha256(INPUTS_PATH),
            "prepare_conformers.py": sha256(HERE / "prepare_conformers.py"),
            "run_colab_dft.py": sha256(Path(__file__).resolve()),
            "thermo_analysis.py": sha256(HERE / "thermo_analysis.py"),
        },
    }
    if STARTING_PATH.is_file():
        env_info["frozen_sha256"]["starting_conformers.json"] = sha256(STARTING_PATH)
    out_path = RUNS_DIR / "environment_dft.json"
    out_path.write_text(json.dumps(env_info, indent=2) + "\n", encoding="utf-8")
    if checkpoint_dir is not None:
        ckpt_runs = checkpoint_dir / "runs"
        ckpt_runs.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_path, ckpt_runs / out_path.name)
    return out_path


def build_mol(atoms: list, conditions: dict, charge: int = 0, spin: int = 0, log_path: Path | None = None):
    from pyscf import gto

    atom_spec = [(sym, tuple(coords)) for sym, *coords in atoms]
    kwargs = {
        "atom": atom_spec,
        "basis": conditions["basis"],
        "unit": "Angstrom",
        "charge": int(charge),
        "spin": int(spin),
        "verbose": 4,
    }
    if log_path is not None:
        kwargs["output"] = str(log_path)
    return gto.M(**kwargs)


def build_gpu_mf(mol, conditions: dict):
    from gpu4pyscf.dft import rks

    mf = rks.RKS(mol, xc=conditions["xc"])
    if conditions.get("density_fit"):
        auxbasis = conditions.get("auxbasis")
        mf = mf.density_fit(auxbasis=auxbasis) if auxbasis else mf.density_fit()
    mf.grids.level = int(conditions["grids_level"])
    if hasattr(mf, "nlcgrids"):
        mf.nlcgrids.level = int(conditions["nlcgrids_level"])
    mf.conv_tol = float(conditions["scf_conv_tol"])
    mf.conv_tol_grad = float(conditions["scf_conv_tol_grad"])
    mf.max_cycle = int(conditions["scf_max_cycle"])
    return mf


def write_xyz(path: Path, comment: str, symbols: list[str], coords_ang: np.ndarray) -> None:
    lines = [str(len(symbols)), comment]
    for sym, (x, y, z) in zip(symbols, coords_ang, strict=True):
        lines.append(f"{sym:<2} {x: .10f} {y: .10f} {z: .10f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_structure(
    label: str,
    atoms: list,
    conditions: dict,
    out_dir: Path,
    charge: int = 0,
    spin: int = 0,
) -> dict:
    from pyscf import dft as cpu_dft
    from pyscf.geomopt.geometric_solver import optimize
    from pyscf.hessian import thermo

    out_dir.mkdir(parents=True, exist_ok=True)
    log_path = out_dir / "pyscf.log"
    opt_xyz_path = out_dir / "opt.xyz"
    dft_json_path = out_dir / "dft_result.json"

    t_start = time.time()
    mol_init = build_mol(atoms, conditions, charge=charge, spin=spin, log_path=log_path)
    mf_init = build_gpu_mf(mol_init, conditions)

    t_opt0 = time.time()
    conv_params = {
        "convergence_energy": float(conditions["opt_convergence_energy_eh"]),
        "convergence_grms": float(conditions["opt_convergence_grms_eh_bohr"]),
        "convergence_gmax": float(conditions["opt_convergence_gmax_eh_bohr"]),
        "convergence_drms": float(conditions["opt_convergence_drms_bohr"]),
        "convergence_dmax": float(conditions["opt_convergence_dmax_bohr"]),
    }
    opt_converged = True
    opt_error = None
    try:
        mol_opt = optimize(
            mf_init,
            maxsteps=int(conditions["opt_maxsteps"]),
            **conv_params,
        )
    except Exception as exc:  # noqa: BLE001
        opt_converged = False
        opt_error = repr(exc)
        raise RuntimeError(f"{label}: geomeTRIC optimization failed: {opt_error}") from exc
    t_opt = time.time() - t_opt0

    coords_opt_ang = to_numpy(mol_opt.atom_coords(unit="Angstrom"))
    symbols = [mol_opt.atom_symbol(i) for i in range(mol_opt.natm)]
    opt_atoms = [[sym, *row.tolist()] for sym, row in zip(symbols, coords_opt_ang, strict=True)]
    write_xyz(
        opt_xyz_path,
        f"{label} optimized gas-phase {conditions['xc']}/{conditions['basis']} DF({conditions.get('auxbasis')})",
        symbols,
        coords_opt_ang,
    )

    mol_final = build_mol(opt_atoms, conditions, charge=charge, spin=spin, log_path=log_path)
    mf_final = build_gpu_mf(mol_final, conditions)

    t_scf0 = time.time()
    e_tot = float(mf_final.kernel())
    scf_converged = bool(mf_final.converged)
    t_scf = time.time() - t_scf0
    if not scf_converged:
        raise RuntimeError(f"{label}: final SCF at optimized geometry did not converge")

    t_grad0 = time.time()
    grad = to_numpy(mf_final.nuc_grad_method().kernel())
    t_grad = time.time() - t_grad0
    grad_rms = float(np.sqrt(np.mean(grad ** 2)))
    grad_max = float(np.max(np.abs(grad)))

    t_hess0 = time.time()
    hess_obj = mf_final.Hessian()
    auxbasis_response_used = None
    if conditions.get("density_fit") and hasattr(hess_obj, "auxbasis_response"):
        auxbasis_response_used = int(conditions.get("auxbasis_response", 2))
        hess_obj.auxbasis_response = auxbasis_response_used
    hess_raw = to_numpy(hess_obj.kernel())
    t_hess = time.time() - t_hess0

    natm = mol_final.natm
    hess_3n = hess_raw.transpose(0, 2, 1, 3).reshape(3 * natm, 3 * natm)

    mol_cpu = mol_final.copy()
    mol_cpu.output = None
    freq_info = thermo.harmonic_analysis(mol_cpu, hess_raw)
    mf_ref = cpu_dft.RKS(mol_cpu)
    mf_ref.e_tot = e_tot
    thermo_info = thermo.thermo(
        mf_ref,
        freq_info["freq_au"],
        float(conditions["temperature_k"]),
        float(conditions["pressure_pa"]),
    )
    freq_wavenumber = np.asarray(freq_info["freq_wavenumber"])
    if np.iscomplexobj(freq_wavenumber):
        pyscf_freqs_cm = [
            float(-abs(val.imag) if abs(val.imag) > abs(val.real) else val.real)
            for val in freq_wavenumber
        ]
    else:
        pyscf_freqs_cm = [float(val) for val in freq_wavenumber]

    payload = {
        "label": label,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "xc": conditions["xc"],
        "basis": conditions["basis"],
        "density_fit": bool(conditions.get("density_fit")),
        "auxbasis": conditions.get("auxbasis"),
        "auxbasis_response": auxbasis_response_used,
        "grids_level": int(conditions["grids_level"]),
        "nlcgrids_level": int(conditions["nlcgrids_level"]),
        "opt_converged": opt_converged,
        "final_scf_converged": scf_converged,
        "hessian_completed": True,
        "nao": int(mol_final.nao_nr()),
        "nelectron": int(mol_final.nelectron),
        "electronic_energy_hartree": e_tot,
        "post_opt_grad_rms_eh_bohr": grad_rms,
        "post_opt_grad_max_eh_bohr": grad_max,
        "elements": symbols,
        "atom_masses_amu": to_numpy(mol_final.atom_mass_list(isotope_avg=True)).tolist(),
        "optimized_coordinates_angstrom": coords_opt_ang.tolist(),
        "pyscf_frequencies_cm": pyscf_freqs_cm,
        "pyscf_rrho_zpe_hartree": float(thermo_info["ZPE"][0]),
        "pyscf_rrho_h_tot_hartree": float(thermo_info["H_tot"][0]),
        "pyscf_rrho_g_tot_hartree": float(thermo_info["G_tot"][0]),
        "hessian_3n_hartree_per_bohr2": hess_3n.tolist(),
        "pyscf_log_sha256": sha256(log_path),
        "opt_xyz_sha256": sha256(opt_xyz_path),
        "timings_seconds": {
            "opt": round(t_opt, 3),
            "final_scf": round(t_scf, 3),
            "final_grad": round(t_grad, 3),
            "hessian": round(t_hess, 3),
            "total": round(time.time() - t_start, 3),
        },
    }
    dft_json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def smoke_test(conditions: dict, checkpoint_dir: Path | None) -> int:
    print(
        f"=== GPU4PySCF smoke test on H2O: {conditions['xc']}/{conditions['basis']} "
        f"DF({conditions.get('auxbasis')}) ===",
        flush=True,
    )
    env_path = record_dft_environment(checkpoint_dir)
    print(f"Recorded DFT environment -> {env_path}", flush=True)
    water_atoms = [
        ["O", 0.0000000, 0.0000000, 0.1173000],
        ["H", 0.0000000, 0.7572000, -0.4692000],
        ["H", 0.0000000, -0.7572000, -0.4692000],
    ]
    smoke_dir = Path("/tmp/hip_gpu4pyscf_smoke_h2o")
    if smoke_dir.exists():
        shutil.rmtree(smoke_dir)
    res = run_structure("H2O_smoke", water_atoms, conditions, smoke_dir, charge=0, spin=0)
    freqs = res["pyscf_frequencies_cm"]
    print(
        f"Smoke test passed in {res['timings_seconds']['total']:.1f}s "
        f"(opt {res['timings_seconds']['opt']:.1f}s, hess {res['timings_seconds']['hessian']:.1f}s) | "
        f"auxbasis_response={res['auxbasis_response']} | "
        f"E={res['electronic_energy_hartree']:.8f} Eh | "
        f"grad_rms={res['post_opt_grad_rms_eh_bohr']:.2e} | "
        f"freqs={[round(f, 1) for f in freqs]}",
        flush=True,
    )
    if len(freqs) != 3 or min(freqs) < 1000.0:
        raise RuntimeError(f"unexpected H2O vibrational frequencies: {freqs}")
    return 0


def sync_from_checkpoint(mol_id: str, conf_label: str, checkpoint_dir: Path | None) -> bool:
    local_dir = DFT_DIR / mol_id / conf_label
    if (local_dir / "dft_result.json").is_file() and (local_dir / "opt.xyz").is_file():
        return True
    if checkpoint_dir is None:
        return False
    ckpt_dir = checkpoint_dir / "runs" / "dft" / mol_id / conf_label
    if (ckpt_dir / "dft_result.json").is_file() and (ckpt_dir / "opt.xyz").is_file():
        local_dir.mkdir(parents=True, exist_ok=True)
        for fname in ("dft_result.json", "opt.xyz", "pyscf.log"):
            src = ckpt_dir / fname
            if src.is_file():
                shutil.copy2(src, local_dir / fname)
        print(f"Restored {mol_id}/{conf_label} from checkpoint {ckpt_dir}", flush=True)
        return True
    return False


def sync_to_checkpoint(mol_id: str, conf_label: str, checkpoint_dir: Path | None) -> None:
    if checkpoint_dir is None:
        return
    local_dir = DFT_DIR / mol_id / conf_label
    ckpt_dir = checkpoint_dir / "runs" / "dft" / mol_id / conf_label
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("dft_result.json", "opt.xyz", "pyscf.log"):
        src = local_dir / fname
        if src.is_file():
            shutil.copy2(src, ckpt_dir / fname)
    print(f"Checkpointed {mol_id}/{conf_label} -> {ckpt_dir}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--molecule", action="append", default=None)
    parser.add_argument("--checkpoint-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    conditions = inputs["conditions"]

    if args.smoke_test:
        return smoke_test(conditions, args.checkpoint_dir)

    if not STARTING_PATH.is_file():
        if args.checkpoint_dir is not None and (args.checkpoint_dir / "runs" / "starting_conformers.json").is_file():
            RUNS_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy2(args.checkpoint_dir / "runs" / "starting_conformers.json", STARTING_PATH)
        else:
            raise FileNotFoundError(f"Missing {STARTING_PATH}; run prepare_conformers.py first.")

    starting = json.loads(STARTING_PATH.read_text(encoding="utf-8"))
    record_dft_environment(args.checkpoint_dir)

    mol_filter = set(args.molecule) if args.molecule else None
    for mol_id, mspec in starting["molecules"].items():
        if mol_filter is not None and mol_id not in mol_filter:
            continue
        charge = int(mspec["charge"])
        spin_pyscf = int(mspec["spin_multiplicity"]) - 1
        for conf_label in mspec["conformer_labels"]:
            local_dir = DFT_DIR / mol_id / conf_label
            if not args.force and sync_from_checkpoint(mol_id, conf_label, args.checkpoint_dir):
                print(f"Skipping completed {mol_id}/{conf_label}", flush=True)
                continue
            if local_dir.exists() and args.force:
                shutil.rmtree(local_dir)
            print(
                f"\n=== [{mol_id}/{conf_label}] {conditions['xc']}/{conditions['basis']} "
                f"DF({conditions.get('auxbasis')}) ({mspec['natoms']} atoms) ===",
                flush=True,
            )
            res = run_structure(
                f"{mol_id}_{conf_label}",
                mspec["conformers"][conf_label]["atoms"],
                conditions,
                local_dir,
                charge=charge,
                spin=spin_pyscf,
            )
            sync_to_checkpoint(mol_id, conf_label, args.checkpoint_dir)
            print(
                f"Finished {mol_id}/{conf_label} in {res['timings_seconds']['total']:.1f}s "
                f"(opt {res['timings_seconds']['opt']:.1f}s, hess {res['timings_seconds']['hessian']:.1f}s) | "
                f"E={res['electronic_energy_hartree']:.8f} Eh | "
                f"lowest 3 = {[round(x, 1) for x in res['pyscf_frequencies_cm'][:3]]} cm^-1",
                flush=True,
            )

    print("\nDFT stage finished.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
