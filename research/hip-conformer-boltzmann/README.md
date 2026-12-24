# HIP conformer Boltzmann fidelity

Tests whether self-distilled Hessian Interatomic Potentials (`HIP-Orb-DFT`,
with `OrbMol-v2` autograd, Stage-1 `HIP-Orb`, and an optional paired
`HIP-UMA-DFT` / `UMA-S-1.2` arm) preserve 298.15 K conformer free-energy
differences, Boltzmann populations, and global-minimum rankings relative to
gas-phase analytical `omegaB97M-V/def2-TZVPD` DFT Hessians computed via
`GPU4PySCF`.

## Question and boundary

- Post type: research
- Primary source: Burger et al., *Scaling Hessian Interatomic Potentials via
  Self-Distillation*, arXiv:2612.36853v1 (22 Dec 2026).
- Research falsifier: [PREREGISTRATION.md](PREREGISTRATION.md) — **falsified**
  if at least 3 of 5 molecules pass the DFT fidelity gate and, at `mrrho100`
  (`omega_0 = 100.0 cm^-1`) with fixed `E_DFT`, `HIP-Orb-DFT` keeps every valid
  molecule within `max |p_HIP - p_DFT| < 10.0 pp`, preserves every rank-1
  conformer, and achieves median pairwise `|Delta Delta G_corr| <= 0.592 kcal/mol`
  (`1.0 RT`).
- Status: **preregistration frozen; awaiting canonical Colab GPU run.**

## Colab workflow (see `colab_runner.ipynb`)

1. Request Hugging Face access to `andreasburger/HIP-OrbMol-OMol25` (Apache-2.0,
   required for primary `HIP-Orb` checkpoints) and optionally `facebook/UMA` +
   `andreasburger/HIP-UMA-OMol25` (for `--with-uma`).
2. Run `colab_runner.ipynb` on a Google Colab **A100 GPU** runtime:
   - `prepare_conformers.py` freezes deterministic starting conformers in
     `runs/starting_conformers.json`.
   - `run_colab_dft.py` runs `H2O` smoke test, then optimizes all 20 conformers
     and computes analytical `omegaB97M-V/def2-TZVPD` Hessians in `GPU4PySCF`
     with per-conformer Drive checkpointing.
   - `run_colab_hip.py` runs in an isolated Python venv (avoiding `torch` vs.
     `cupy`/`gpu4pyscf` dependency conflicts), verifies `OrbMol-v2` autograd
     against centered finite differences, evaluates `HIP-Orb-DFT`, Stage-1
     `HIP-Orb`, and `OrbMol-v2` autograd at both DFT minima and
     `OrbMol-v2`-relaxed minima (plus optional `UMA` / `HIP-UMA` with
     `--with-uma`).
   - `thermo_analysis.py --analyze && --check` produces `results.json`.

## Local verification (no GPU required)

```sh
python3 research/hip-conformer-boltzmann/thermo_analysis.py --preflight
python3 research/hip-conformer-boltzmann/thermo_analysis.py --analyze
python3 research/hip-conformer-boltzmann/thermo_analysis.py --check
```
