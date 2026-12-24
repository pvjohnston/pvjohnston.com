# Preregistration: HIP conformer Boltzmann fidelity

Frozen before the first RDKit conformer generation, `GPU4PySCF` calculation, or
`HIP-Orb` / `HIP-UMA` inference run.

## Source relationship

Primary literature source: Andreas Burger, Nikolaj Rønne, Luca Thiede, Austin
H. Cheng, Abdulrahman Aldossary, Varinia Bernales, Arghya Bhowmik, Tejs Vegge,
Alán Aspuru-Guzik, and Nandita Vijaykumar, *"Scaling Hessian Interatomic
Potentials via Self-Distillation,"* arXiv:2612.36853v1 [physics.chem-ph]
(22 Dec 2026), https://arxiv.org/abs/2612.36853.

In Appendix L (Table 15), Burger et al. evaluate `HIP-UMA-DFT` vibrational
thermochemistry at 298.15 K with Grimme quasi-RRHO (`omega_0 = 100 cm^-1`) on
three conformer pools (73-atom drug conformers, `1AMC` at 438 atoms, and `1GB1`
at 855 atoms) against `UMA-S-1.2` autograd Hessians. They report tight
cancellation in `Delta ZPE` (`0.025–0.197 kcal/mol`) and `Delta U_vib`
(`0.018–0.129 kcal/mol`), alongside much larger relative free-energy MAEs in
`Delta F_qRRHO` (`1.56`, `4.02`, and `2.35 kcal/mol`), attributing the residual
error to entropy variance from soft modes in `Delta S_qRRHO`.

Because `k_B T = 0.592 kcal/mol` at `298.15 K`, a `1.56 kcal/mol` relative
free-energy error is `2.6 RT` — large enough to rearrange conformer populations
or invert a global minimum. Appendix L does not test analytical hybrid-DFT
Hessians on those pools, does not report Boltzmann population shifts or
rank-1 flips, does not sweep the quasi-RRHO cutoff `omega_0`, and evaluates
`HIP-UMA-DFT` rather than the Apache-licensed `HIP-Orb-DFT` head.

This experiment tests those unmeasured downstream quantities directly on five
flexible neutral organic molecules (4 conformers each; 20 structures total,
21–33 atoms) where analytical `omegaB97M-V/def2-TZVPD` DFT Hessians are
tractable on a single GPU via `GPU4PySCF`. It also maintains direct continuity
with our prior sulfamethoxazole (SMX) series
(`research/smx-conformer-thermochemistry/`,
`research/smx-single-surface-thermochemistry/`) by including SMX conformers A–D
re-optimized in gas phase to match `OMol25`'s isolated-molecule domain.

Note on dispersion model alignment: `OMol25` (the pretraining domain of both
`OrbMol-v2` and `UMA-S-1.2`) uses `omegaB97M-V/def2-TZVPD` (VV10 nonlocal
correlation), whereas Burger et al.'s Stage-2 DFT fine-tuning and test set use
`omegaB97M-D4/def2-TZVPD` because ORCA lacked analytical VV10 Hessians. Comparing
`HIP-Orb-DFT` simultaneously against (a) analytical `omegaB97M-V/def2-TZVPD` DFT
and (b) its own frozen backbone's `OrbMol-v2` autograd Hessian, plus evaluating
the Stage-1 autograd-distilled `HIP-Orb` head, separates Stage-1 distillation
error, Stage-2 `D4`-DFT fine-tuning shift, and backbone-to-DFT discrepancy.

## Question, hypothesis, and falsifier

**Question:** With electronic energies `E_DFT` held fixed at
`omegaB97M-V/def2-TZVPD`, do `HIP-Orb-DFT` predicted Hessians preserve
`298.15 K` conformer free-energy differences, Boltzmann populations, and
global-minimum rankings relative to analytical DFT Hessians across flexible
organic conformer ensembles — and does raising the Grimme quasi-RRHO cutoff
(`omega_0 = 0 -> 50 -> 100 cm^-1`) eliminate soft-mode population errors?

**Hypothesis (conformer-ranking fragility):** At the same-geometry gas-phase
`omegaB97M-V/def2-TZVPD` minima, under the Grimme cutoff used by Burger et al.
(`mrrho100`, `omega_0 = 100.0 cm^-1`) and holding `E_DFT` fixed, **`HIP-Orb-DFT`
fails conformer Boltzmann fidelity** relative to analytical DFT Hessians
(`dft_analytic`): across the valid multi-conformer ensembles, at least one of
the following occurs:

1. at least one molecule has maximum absolute conformer population error
   `max_i |p_HIP(i) - p_DFT(i)| >= 10.0` percentage points; **or**
2. at least one molecule changes its rank-1 (lowest free-energy, highest
   population) conformer relative to `dft_analytic`; **or**
3. across all valid unique intra-molecular conformer pairs `(i < j)`, the
   median absolute error in relative thermochemical correction
   `|(dG_corr,HIP(j) - dG_corr,HIP(i)) - (dG_corr,DFT(j) - dG_corr,DFT(i))|`
   exceeds `0.592 kcal/mol` (`1.0 RT` at `298.15 K`).

**Decision rule:**

- **Supported** if at least 3 of the 5 molecules pass the DFT method-fidelity
  gate and **at least one** of criteria (1)–(3) holds for `hip_orb_dft` vs.
  `dft_analytic` at `mrrho100` (same-geometry DFT minima, fixed `E_DFT`);
- **Falsified** if at least 3 of the 5 molecules pass the DFT method-fidelity
  gate and **none** of criteria (1)–(3) holds — i.e., every valid molecule has
  `max_i |p_HIP(i) - p_DFT(i)| < 10.0 pp`, every valid molecule preserves its
  rank-1 conformer, **and** median pairwise `|Delta Delta G_corr| <= 0.592 kcal/mol`;
- **Inconclusive** if fewer than 3 molecules pass the DFT method-fidelity gate,
  or if `hip_orb_dft` inference fails or produces a checkpoint SHA-256 mismatch
  or invalid output.

## Frozen molecule panel and conformer generation

Five neutral, closed-shell, stereochemically unambiguous organic molecules
spanning `{H, C, N, O, S}` and `21–33` atoms (4 conformers each = 20
structures):

1. `smx` — Sulfamethoxazole (`C10H11N3O3S`, 28 atoms, `A–D`): starting
   coordinates copied verbatim from
   `research/smx-single-surface-thermochemistry/inputs.json` (Blackmon &
   Closser, *Comput. Theor. Chem.* **1264**, 2026, 115931, doi:10.1016/j.comptc.2026.115931).
2. `aladipep` — L-alanine dipeptide (`Ace-Ala-NMe`, `C6H12N2O2`, 22 atoms,
   SMILES `CC(=O)N[C@@H](C)C(=O)NC`, `C1–C4`): canonical peptide backbone.
3. `aspirin` — Acetylsalicylic acid (`C9H8O4`, 21 atoms, SMILES
   `CC(=O)Oc1ccccc1C(=O)O`, `C1–C4`): intramolecular H-bond and ester/acid torsions.
4. `ibuprofen` — (S)-Ibuprofen (`C13H18O2`, 33 atoms, SMILES
   `CC(C)Cc1ccc([C@@H](C)C(=O)O)cc1`, `C1–C4`): flexible alkyl-aryl drug scaffold.
5. `melatonin` — Melatonin (`C13H16N2O2`, 33 atoms, SMILES
   `COc1ccc2[nH]cc(CCNC(C)=O)c2c1`, `C1–C4`): methoxy and ethylamide rotors.

Enantiomers are fixed with explicit `@`/`@@` stereodescriptors on chiral
molecules (`aladipep`, `ibuprofen`) so mirror-image stereoisomers cannot be
selected as distinct conformers. For molecules 2–5, `prepare_conformers.py`
generates 200 conformers using RDKit `ETKDGv3(randomSeed=20261224)`, optimizes
each with `MMFF94(maxIters=1000)`, sorts by ascending MMFF94 energy, and
greedily keeps the first 4 conformers with heavy-atom symmetry-aware
`GetBestRMS >= 0.50` angstrom to every previously kept conformer. No conformer
is selected or discarded after inspecting DFT or MLIP outputs.

## Frozen computational protocol

### Stage 1: Gas-phase analytical DFT reference (`GPU4PySCF`)

For each of the 20 starting conformers (preceded only by an `H2O` smoke test):

- Restricted Kohn–Sham in `GPU4PySCF` / `PySCF`, gas phase (no PCM):
  - functional: `xc = 'wb97m-v'` (exact `OMol25` functional with VV10 NLC);
  - orbital basis: `def2-tzvpd`;
  - density fitting: `auxbasis = 'def2-universal-jkfit'`, with
    `auxbasis_response = 2` for analytical Hessians;
  - XC grid: `grids.level = 4`; VV10 nonlocal grid: `nlcgrids.level = 1`;
  - SCF convergence: `conv_tol = 1.0e-10` Eh, `conv_tol_grad = 1.0e-7` Eh/Bohr,
    `max_cycle = 200`.
- Tight `geomeTRIC` optimization (`convergence_energy = 1.0e-6` Eh,
  `convergence_grms = 1.0e-4` Eh/Bohr, `convergence_gmax = 3.0e-4` Eh/Bohr,
  `convergence_drms = 4.0e-4` Bohr, `convergence_dmax = 1.2e-3` Bohr,
  `maxsteps = 150`).
- Rebuild a fresh mean-field object at the optimized geometry, converge SCF,
  evaluate the analytical nuclear gradient, and compute the analytical nuclear
  Hessian (`mf.Hessian().kernel()` with `auxbasis_response = 2`).
- Record `pyscf.hessian.thermo` RRHO values as an independent cross-check on
  our pure-Python normal-mode thermochemistry implementation.

### Stage 2: MLIP / HIP Hessian evaluations (`run_colab_hip.py`)

Primary `HIP-Orb` arm (evaluated in an isolated Python venv with `hip-orb`
installed from `BurgerAndreas/hip-orb` at `float32-highest` precision,
default force-consistent rigid projection enabled for HIP heads):

1. `orbmol_autograd`: exact second-derivative Hessian of frozen `OrbMol-v2`
   (`-dF/dR` via row-wise `torch.autograd.grad` on `grad_forces`, verified
   against centered finite differences on `H2O` and `aladipep/C1`).
2. `hip_orb_dft`: `andreasburger/HIP-OrbMol-OMol25`
   `checkpoints/hip-orb-dft/head.pt` (expected SHA-256
   `0f9d0dd009ca11360eec933e3f9b50d9a5a5d004ce013dc4e411f870745f3cf5`).
3. `hip_orb_distill`: `andreasburger/HIP-OrbMol-OMol25`
   `checkpoints/hip-orb/head.pt` (expected SHA-256
   `26be0ebf4d212dac0132a03c3786ea40e78079a2cef1e634ee6669ea8d00a0d4`).

Optional paired `HIP-UMA` arm (run automatically when Hugging Face access to
both `facebook/UMA` and `andreasburger/HIP-UMA-OMol25` is granted; omission
does not block or invalidate the primary `HIP-Orb-DFT` verdict):

4. `uma_autograd`: exact autograd Hessian of frozen `UMA-S-1.2`.
5. `hip_uma_dft`: `andreasburger/HIP-UMA-OMol25`
   `checkpoints/hip-uma-dft/checkpoint.pt` (expected SHA-256
   `d50d572d6a56e9db0faebd79011cd71fa6c94a028a6c44179f39f49e14bda6fb`).
6. `hip_uma_distill`: `andreasburger/HIP-UMA-OMol25`
   `checkpoints/hip-uma/checkpoint.pt` (expected SHA-256
   `f78916e2812d538f0756805720362cad02422bffb5a30900930b16dd035e08ab`).

Secondary stationary-point arm (no extra DFT cost):

- Re-optimize every DFT-optimized conformer on frozen `OrbMol-v2` with ASE
  `BFGS` (`fmax = 0.005 eV/A`, `steps = 500`), verify basin retention via
  heavy-atom Kabsch RMSD, and evaluate `orbmol_autograd`, `hip_orb_dft`, and
  `hip_orb_distill` (plus `OrbMol-v2` electronic energy `E_orbmol`) at the
  `OrbMol-v2`-relaxed stationary points. (Same if `UMA` is enabled.)

### Stage 3: Thermochemistry analysis (`thermo_analysis.py`)

All methods share the identical Eckart mass-weighted projection (isotope-averaged
atomic masses from PySCF, exact CODATA 2018 unit conversions), `T = 298.15 K`,
`P = 101325 Pa`, rotational symmetry number `sigma = 1`, frequency scale factor
`1.0`, Grimme exponent `alpha = 4`, and average moment of inertia
`B_av = 1.0e-44 kg m^2`, across three cutoff arms:

- `rrho`: `omega_0 = 0.0 cm^-1` (pure harmonic RRHO);
- `mrrho50`: `omega_0 = 50.0 cm^-1` (matches our two SMX notes);
- `mrrho100`: `omega_0 = 100.0 cm^-1` (matches Burger et al. Appendix L).

Imaginary-mode handling: raw counts of projected vibrational modes `< 0.0 cm^-1`
and `< -20.0 cm^-1` are reported per conformer and method as primary diagnostic
outputs (spurious imaginary modes are never hidden). Modes in `[-20.0, 0.0)`
cm^-1 are inverted in sign (`|nu|`) for thermochemistry, matching the SMX
convention. For MLIP/HIP methods evaluated at a verified DFT minimum, any
predicted mode strictly below `-20.0 cm^-1` is counted as a spurious deep
imaginary mode and inverted (`|nu|`) in the primary comparison table so every
valid conformer remains comparable, while an auxiliary sensitivity calculation
reports the impact of dropping vs. inverting such modes.

## Method-fidelity gate (on `dft_analytic`)

A molecule is marked **DFT-valid** only if at least 2 of its 4 conformers
satisfy every individual conformer check below (if 2 conformers collapse to the
same basin with heavy-atom Kabsch RMSD `< 0.10` angstrom, retain the lower
`E_DFT` representative for unique-basin ensemble statistics and record the
collapse explicitly):

1. `geomeTRIC` optimization, final SCF, and analytical Hessian all succeed and
   converge;
2. post-optimization analytical Cartesian gradient satisfies
   `grad_rms <= 3.0e-4` Eh/Bohr and `grad_max <= 1.0e-3` Eh/Bohr;
3. no projected vibrational frequency is strictly below `-20.0 cm^-1`; and
4. pure-Python `rrho` free energy agrees with PySCF's `harmonic_analysis` /
   `thermo.thermo` output within `1.0e-5` Eh.

At least **3 of the 5 molecules** must be DFT-valid for a decisive (`supported`
or `falsified`) verdict; otherwise the verdict is `inconclusive`.

## Primary and secondary outputs

Primary outputs (governing the verdict, all at `mrrho100`, same-geometry DFT
minima, fixed `E_DFT`, comparing `hip_orb_dft` vs `dft_analytic`):

- per-molecule `max_i |p_HIP(i) - p_DFT(i)|` (percentage points), `N_eff`
  shift, and rank-1 conformer preservation flag;
- median (and max) pairwise relative correction error `|Delta Delta G_corr|`
  in kcal/mol across all valid intra-molecular pairs; and
- pass/fail of the DFT fidelity gate, all three verdict clauses, and the
  `supported / falsified / inconclusive` verdict.

Secondary diagnostic outputs (do not govern the primary verdict):

- identical population, ranking, `N_eff`, `Delta ZPE`, `Delta U_vib`,
  `T Delta S`, and `Delta Delta G_corr` tables at `rrho` (`0 cm^-1`) and
  `mrrho50` (`50 cm^-1`);
- decomposition separating `hip_orb_dft` vs `orbmol_autograd`,
  `orbmol_autograd` vs `dft_analytic`, and `hip_orb_distill` vs `hip_orb_dft`;
- same metrics for `hip_uma_dft`, `hip_uma_distill`, and `uma_autograd` if the
  paired `UMA` arm is executed;
- stationary-point comparison at `OrbMol-v2`-relaxed minima (testing whether
  spurious imaginary modes or soft-mode errors are caused by residual MLIP
  forces at DFT geometries);
- end-to-end fast workflow (`E_MLIP + dG_corr(HIP)` vs `E_DFT + dG_corr(DFT)`);
- raw spurious-imaginary mode counts (`< 0` and `< -20 cm^-1`), soft-mode
  (`nu < 150 cm^-1`) frequency MAEs, relative Frobenius Hessian errors, and
  per-structure inference / DFT wall times.

## Stopping rule

Each of the 20 conformers runs once under the frozen protocol above (preceded
by `H2O` smoke tests). Completed checkpoints are immutable on resume. No
molecule, conformer, functional, basis set, dispersion model, quasi-RRHO
cutoff, checkpoint, or decision threshold will be added, removed, or tuned
after inspecting any DFT or HIP output.

## Pre-data amendment (2026-12-24, before any DFT or HIP run)

During deterministic starting-conformer generation in `prepare_conformers.py`
(zero DFT or MLIP outputs generated or inspected), `aspirin`
(`CC(=O)Oc1ccccc1C(=O)O`) yielded only 2 conformers passing heavy-atom
symmetry-aware `GetBestRMS >= 0.50` angstrom across 200 MMFF94-minimized
ETKDGv3 embeddings because its rigid ortho-substituted ring maps carboxylic
acid rotamers closely after hydrogen removal. Without changing any molecule,
seed, or decision rule, `prepare_conformers.py` now keeps the `0.50` angstrom
threshold first and, only if a molecule yields fewer than 4 conformers, steps
down deterministically along `[0.50, 0.35, 0.20]` angstrom (keeping already
selected conformers and accepting `2..4` distinct starting conformers). Each
molecule's selected count and lowest rung used are recorded in
`runs/starting_conformers.json`.
