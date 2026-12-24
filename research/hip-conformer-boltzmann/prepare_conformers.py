#!/usr/bin/env python3
"""Deterministically construct the frozen 5-molecule x 4-conformer starting pool.

- `smx` (`A`..`D`): copied verbatim from `inputs.json` (originating from
  Blackmon & Closser 2026 via `research/smx-single-surface-thermochemistry/inputs.json`).
- `aladipep`, `aspirin`, `ibuprofen`, `melatonin` (`C1`..`C4`): generated with
  RDKit `ETKDGv3(randomSeed=20261224)`, `numConfs=200`, `MMFF94(maxIters=1000)`,
  sorted by ascending MMFF94 energy, and greedily filtered by symmetry-aware
  heavy-atom `GetBestRMS >= 0.50` angstrom to every previously kept conformer.

Requires `rdkit` (installed in the Colab runner environment). Writes
`runs/starting_conformers.json` and optionally copies it to Drive checkpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
INPUTS_PATH = HERE / "inputs.json"
RUNS_DIR = HERE / "runs"
OUT_PATH = RUNS_DIR / "starting_conformers.json"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def generate_rdkit_conformers(smiles: str, expected_natoms: int, labels: list[str], conditions: dict) -> tuple[dict, dict]:
    from rdkit import Chem
    from rdkit.Chem import AllChem, rdMolAlign

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        raise ValueError(f"RDKit failed to parse SMILES: {smiles}")
    mol_h = Chem.AddHs(mol)
    if mol_h.GetNumAtoms() != expected_natoms:
        raise ValueError(
            f"atom count mismatch for {smiles}: got {mol_h.GetNumAtoms()}, expected {expected_natoms}"
        )

    params = AllChem.ETKDGv3()
    params.randomSeed = int(conditions["rdkit_seed"])
    params.numThreads = 0
    num_confs = int(conditions["rdkit_num_confs"])
    conf_ids = list(AllChem.EmbedMultipleConfs(mol_h, numConfs=num_confs, params=params))
    if not conf_ids:
        raise RuntimeError(f"ETKDGv3 embedded zero conformers for {smiles}")

    mmff_props = AllChem.MMFFGetMoleculeProperties(mol_h, mmffVariant="MMFF94")
    if mmff_props is None:
        raise RuntimeError(f"MMFF94 typing failed for {smiles}")

    max_iters = int(conditions["rdkit_mmff_max_iters"])
    energies: list[tuple[float, int, int]] = []
    not_converged = 0
    for cid in conf_ids:
        ff = AllChem.MMFFGetMoleculeForceField(mol_h, mmff_props, confId=cid)
        if ff is None:
            continue
        status = ff.Minimize(maxIts=max_iters)
        if status != 0:
            not_converged += 1
        energies.append((float(ff.CalcEnergy()), status, cid))

    energies.sort(key=lambda item: (item[0], item[2]))
    mol_no_h = Chem.RemoveHs(mol_h)
    ladder = [
        float(x)
        for x in conditions.get(
            "rdkit_prune_heavy_rms_ladder_angstrom",
            [conditions["rdkit_prune_heavy_rms_angstrom"]],
        )
    ]

    selected: list[tuple[float, int, int]] = []
    min_rms_table: list[float | None] = []
    rung_used: list[float] = []
    for prune_rms in ladder:
        for energy, status, cid in energies:
            if any(cid == prev_cid for _, _, prev_cid in selected):
                continue
            if not selected:
                selected.append((energy, status, cid))
                min_rms_table.append(None)
                rung_used.append(prune_rms)
            else:
                min_rms = min(
                    float(rdMolAlign.GetBestRMS(mol_no_h, mol_no_h, prbId=cid, refId=prev_cid))
                    for _, _, prev_cid in selected
                )
                if min_rms >= prune_rms:
                    selected.append((energy, status, cid))
                    min_rms_table.append(min_rms)
                    rung_used.append(prune_rms)
            if len(selected) == len(labels):
                break
        if len(selected) == len(labels):
            break

    if len(selected) < 2:
        raise RuntimeError(
            f"{smiles}: only found {len(selected)} distinct conformers across ladder {ladder} "
            f"(needed >= 2; embedded {len(conf_ids)})"
        )

    used_labels = labels[: len(selected)]
    symbols = [atom.GetSymbol() for atom in mol_h.GetAtoms()]
    conformers: dict[str, dict] = {}
    for label, (energy, status, cid), min_rms, rung in zip(
        used_labels, selected, min_rms_table, rung_used, strict=True
    ):
        conf = mol_h.GetConformer(cid)
        atoms = []
        for idx, sym in enumerate(symbols):
            pt = conf.GetAtomPosition(idx)
            atoms.append([sym, round(float(pt.x), 7), round(float(pt.y), 7), round(float(pt.z), 7)])
        conformers[label] = {
            "atoms": atoms,
            "rdkit_conf_id": int(cid),
            "mmff94_energy_kcal_mol": energy,
            "mmff94_converged": status == 0,
            "min_heavy_rms_to_prior_selected_angstrom": min_rms,
            "prune_rung_angstrom": rung,
        }

    meta = {
        "smiles": smiles,
        "embedded_confs": len(conf_ids),
        "mmff_not_converged": not_converged,
        "selected_count": len(used_labels),
        "prune_ladder_angstrom": ladder,
        "lowest_prune_rung_used_angstrom": min(rung_used),
        "lowest_mmff_energy_kcal_mol": energies[0][0],
        "selected_mmff_span_kcal_mol": selected[-1][0] - selected[0][0],
    }
    return conformers, meta


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--checkpoint-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    if not args.force and OUT_PATH.is_file():
        print(f"Using existing frozen starting pool: {OUT_PATH}", flush=True)
        return 0
    if not args.force and args.checkpoint_dir is not None:
        ckpt_file = args.checkpoint_dir / "runs" / "starting_conformers.json"
        if ckpt_file.is_file():
            shutil.copy2(ckpt_file, OUT_PATH)
            print(f"Restored frozen starting pool from checkpoint: {ckpt_file}", flush=True)
            return 0

    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    conditions = inputs["conditions"]
    rdkit_ver = importlib.metadata.version("rdkit")

    molecules_out: dict[str, dict] = {}
    for mol_id, spec in inputs["molecules"].items():
        labels = list(spec["conformer_labels"])
        if spec["source"] == "fixed_coordinates_from_smx_single_surface":
            confs = {
                label: {"atoms": spec["conformers"][label]["atoms"]}
                for label in labels
            }
            meta = {"source": spec["source"]}
            print(f"[{mol_id}] copied {len(labels)} verbatim SMX conformers ({spec['natoms']} atoms)", flush=True)
        elif spec["source"] == "rdkit_etkdgv3_mmff94":
            confs, meta = generate_rdkit_conformers(
                spec["smiles"], int(spec["natoms"]), labels, conditions
            )
            span = meta["selected_mmff_span_kcal_mol"]
            print(
                f"[{mol_id}] selected {len(labels)} conformers from {meta['embedded_confs']} embedded "
                f"(MMFF span = {span:.3f} kcal/mol)",
                flush=True,
            )
        else:
            raise ValueError(f"unknown source for {mol_id}: {spec['source']}")

        molecules_out[mol_id] = {
            "display_name": spec["display_name"],
            "formula": spec["formula"],
            "natoms": int(spec["natoms"]),
            "charge": int(spec["charge"]),
            "spin_multiplicity": int(spec["spin_multiplicity"]),
            "conformer_labels": list(confs.keys()),
            "generation_meta": meta,
            "conformers": confs,
        }

    payload = {
        "schema_version": 1,
        "experiment": inputs["experiment"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "inputs_sha256": sha256(INPUTS_PATH),
        "rdkit_version": rdkit_ver,
        "rdkit_seed": int(conditions["rdkit_seed"]),
        "rdkit_num_confs": int(conditions["rdkit_num_confs"]),
        "rdkit_prune_heavy_rms_angstrom": float(conditions["rdkit_prune_heavy_rms_angstrom"]),
        "molecules": molecules_out,
    }
    OUT_PATH.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    digest = sha256(OUT_PATH)
    print(f"Wrote {OUT_PATH} (sha256={digest})", flush=True)

    if args.checkpoint_dir is not None:
        ckpt_runs = args.checkpoint_dir / "runs"
        ckpt_runs.mkdir(parents=True, exist_ok=True)
        shutil.copy2(OUT_PATH, ckpt_runs / OUT_PATH.name)
        print(f"Checkpointed starting conformers -> {ckpt_runs / OUT_PATH.name}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
