# Preregistration: Does Mixture-of-Experts top-k routing amplify batch-size logit drift above the dense ceiling?

Frozen before executing any `allenai/OLMoE-1B-7B-0125-Instruct` sweep on GPU.

## Source relationship

This experiment answers the open follow-up question logged on `notes/questions.md`
under *"Does Mixture-of-Experts top-k routing amplify batch-size logit drift above
the dense ceiling?"* from `/posts/2026-11-26-batch-size-divergence-onset.html`,
and tests a mechanism left unseparated in Horace He and Thinking Machines Lab,
"Defeating Nondeterminism in LLM Inference," *Thinking Machines Lab:
Connectionism* (September 2025), https://doi.org/10.64434/tml.20250910.

On dense `Qwen/Qwen3-4B-Instruct-2507` in native `bfloat16` on an NVIDIA L4 GPU
(`research/batch-size-divergence-onset`), sweeping fourteen unpadded batch sizes
(`B in {1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128}`) across eight prompts
over `256` greedy tokens showed two tight numerical ceilings:

1. **Step-1 prefill logit drift** `max_v |logit_1(B)[v] - logit_1(1)[v]|` capped
   at `0.50` logit units, or **`2.0` `bfloat16` ulps** at the step-1 maximum
   logit magnitude (`[32, 64)`, where `1 ulp = 0.25`);
2. **Flipped `B = 1` top-two candidate margins** `logit_t,(1) - logit_t,(2)` at
   observed token-divergence steps `t_onset` capped at `0.50` logit units, or
   **`4.0` `bfloat16` ulps** at the top-candidate logit scale (`[16, 32)`, where
   `1 ulp = 0.125`; median `1.0` ulp); and
3. **Zero neighbor-content sensitivity at fixed tensor shape:** replacing rows
   `1..B-1` with distinct token IDs of identical length on `P1_feynman` (`B = 8,
   32`) changed slot `0` logits by `0.0` (`0` token mismatches).

He and Thinking Machines Lab's benchmark used `Qwen3-235B-A22B-Instruct-2507`, a
sparse Mixture-of-Experts (MoE) model. Unlike a dense Transformer—where smooth
`bfloat16` ops only discretize at the final vocabulary `argmax`—a sparse MoE
inserts a discontinuous `topk` expert-selection gate inside every layer. If a
`1–2` ulp reduction change in `router_logits` crosses the `k`-th vs. `(k+1)`-th
expert tie boundary on an identical token prefix, an entire routed expert MLP is
swapped inside the forward pass *before* `argmax`. Furthermore, when co-batched
requests carry different tokens at fixed `(B, L)`, dynamic per-expert token
grouping alters each expert's matrix-multiplication batch size `N_e`.

Here we test MoE routing amplification directly on a single NVIDIA L4 GPU (`24 GB`
VRAM) using AI2's fully open sparse MoE model `allenai/OLMoE-1B-7B-0125-Instruct`
(`6.92B` total / `1.3B` active parameters in native `bfloat16`, `16` layers, `64`
experts per layer, `top_k = 8` token-choice routing; Muennighoff et al., ICLR
2025) across the identical `8 x 14` prompt-by-batch grid, with read-only forward
hooks recording exact `top-8` expert selections at every layer and step.

## Scale-invariant definitions

Because overall output-head logit magnitudes can differ between model families,
all amplification thresholds are defined in **head-scale `bfloat16` units in the
last place (`ulps`)**, where `ulp_bf16(x) = 2^(floor(log2(|x|)) - 7)` for `|x| > 0`:

- **Step-1 vocabulary-ceiling ulp:**
  `u_1,vocab(p) = ulp_bf16(max_v |logit_1^(1)(p)[v]|)`, normalizing the full-vocabulary
  prefill drift:
  `Delta_l1_ulp(p, B) = (max_v |logit_1^(B)(p)[v] - logit_1^(1)(p)[v]|) / u_1,vocab(p)`.
  (Dense `Qwen3-4B` maximum across all `8 x 13 = 104` cells: `2.0` ulps.)
- **Top-candidate `argmax` ulp at step `t`:**
  `u_t,top(p) = ulp_bf16(max(|logit_t,(1)^(1)(p)|, |logit_t,(2)^(1)(p)|))`,
  normalizing the `B = 1` top-1 minus top-2 margin at any observed token-divergence
  onset `t = t_onset(p, B)`:
  `m_flip_ulp(p, B) = (logit_t,(1)^(1)(p) - logit_t,(2)^(1)(p)) / u_t,top(p)`.
  (Dense `Qwen3-4B` maximum across all diverging cells: `4.0` ulps.)
- **Unordered expert-set flip indicators on identical token prefixes:**
  At any token-layer site `(layer l in 0..15, token pos)`, an **unordered
  expert-set flip** occurs at batch size `B` relative to `B = 1` when the sorted
  set of `8` expert indices selected in slot `0` differs from `B = 1`'s sorted
  set of `8` expert indices (i.e., at least one expert MLP enters and another
  exits the active `top-8`, excluding pure rank-order permutations among the same
  8 experts).
  - `F_prefill(p, B) in {0, 1}` equals `1` iff at least one of the `16 * L_p`
    prefill token-layer sites in slot `0` has an unordered expert-set flip.
  - `F_le_onset(p, B) in {0, 1}` equals `1` iff `F_prefill(p, B) == 1` or at
    least one `(step t, layer l)` site on the shared token prefix `2 <= t <= t_end`
    (where `t_end = t_onset(p, B)` if diverged, else `256`; note that for all
    `t <= t_end`, slot `0`'s input token history is identical to `B = 1`) has an
    unordered expert-set flip.

## Question, hypothesis, and falsifier

Question: In greedy (`temperature = 0`) `bfloat16` inference on sparse
`OLMoE-1B-7B-0125-Instruct` (`64` experts, `top-8` routing across `16` layers),
do batch-size reduction changes trigger internal expert-set flips on identical
token prefixes that amplify step-1 logit drift or flipped `B = 1` token margins
above twice the dense `4.0`-ulp ceiling (`> 8.0` `bfloat16` ulps)?

Hypothesis (**MoE top-k routing amplification**): Across the `8` prompts × `13`
multi-request batch sizes (`104` cells, `B in {2, ..., 128}`):

1. **Active prefix expert-gate flips (`G1`):** At least one `(p, B)` cell
   exhibits an unordered `top-8` expert-set flip on an identical token prefix
   (`sum_{p, B >= 2} F_le_onset(p, B) >= 1`); **and**
2. **Macroscopic amplification beyond `2x` the dense `4.0`-ulp ceiling (`G2`):**
   Either:
   - **`G2a` (Prefill drift amplification):** `max_{p, B >= 2} Delta_l1_ulp(p, B) > 8.0`
     ulps (`> 4x` the dense `2.0`-ulp step-1 max and `> 2x` the `4.0`-ulp dense
     ceiling), **or**
   - **`G2b` (Wide-margin token flip):** `max_{(p, B): diverged} m_flip_ulp(p, B) > 8.0`
     ulps (`> 2x` the dense `4.0`-ulp maximum flipped margin); **and**
3. **Within-model causal attribution to expert flips (`G3`):** Either:
   - **`G3a` (Prefill internal control):** `G2a` holds, at least one cell has
     `F_prefill(p, B) == 1`, and either all `104` cells have `F_prefill == 1`
     with `median(Delta_l1_ulp) > 8.0`, or both `F_prefill == 1` and
     `F_prefill == 0` cells exist with
     `median_{F_prefill=1}(Delta_l1_ulp) >= 2.0 * median_{F_prefill=0}(Delta_l1_ulp)`
     **and**
     `median_{F_prefill=1}(Delta_l1_ulp) - median_{F_prefill=0}(Delta_l1_ulp) >= 4.0`
     ulps; **or**
   - **`G3b` (Onset internal control):** `G2b` holds, at least one diverging cell
     has `m_flip_ulp(p, B) > 8.0`, and **every** diverging cell with
     `m_flip_ulp(p, B) > 8.0` satisfies `F_le_onset(p, B) == 1`.

Falsifier:

- **Falsified** if every method-fidelity gate passes and any of `G1`, `G2`, or
  `G3` fails—for example, if `Delta_l1_ulp` and `m_flip_ulp` stay at or below
  `8.0` `bfloat16` ulps across all `104` cells (even when boundary `8th`-vs-`9th`
  expert swaps occur, because the `8th`-ranked expert carries a small normalized
  routing weight), or if `> 8.0`-ulp drift occurs without internal expert-set flips.
- **Supported** if every method-fidelity gate passes and `G1`, `G2`, and `G3` all
  hold.
- **Inconclusive** if any method-fidelity gate fails.

## Frozen computational protocol

1. **Model and precision:** `allenai/OLMoE-1B-7B-0125-Instruct` loaded via
   Hugging Face `transformers` (`AutoModelForCausalLM`, `dtype = torch.bfloat16`,
   default PyTorch CUDA `sdpa` attention backend, default PyTorch MoE execution,
   `eval()` mode, `torch.inference_mode()`). Strict greedy decoding (`argmax` over
   vocabulary logits at steps `t = 1..256`; no sampling or penalties).
2. **Router instrumentation:** Read-only PyTorch forward hooks attached to each
   of the `16` `OlmoeSparseMoeBlock` router modules (`layer.mlp.gate`), recording
   slot `0`'s selected `top-8` expert indices, normalized `8th`-ranked expert
   weight, and `8th - 9th` router-logit margin without modifying any tensor.
3. **Prompt panel (`8` prompts) and batch grid (`14` sizes):** Identical to
   `research/batch-size-divergence-onset` (`P1_feynman` through `P8_thermodynamics`
   formatted via `tokenizer.apply_chat_template(..., add_generation_prompt=True)`;
   unpadded homogeneous `(B, L_p)` batches across
   `B in [1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128]`).

## Method-fidelity gate

The primary verdict is automatically **inconclusive** if any of the following
occur:

1. **Hardware / architecture mismatch:** GPU compute capability `< 8.0` (lacking
   native `bfloat16` Tensor Cores) or model config differs from `16` layers, `64`
   experts, `top_k = 8`;
2. **Hook non-interference and KV-cache equivalence failure:** Running the toy
   check (`"Count from one to five."`) at `B = 1` and `B = 4` with router
   forward hooks attached vs. removed produces any non-zero step-1 logit
   difference (`!= 0.0`) or token mismatch; step-1 prefill logits fail to match
   `use_cache = False` bitwise (`!= 0.0`); or incremental `DynamicCache`
   decoding at `B = 1` fails to match greedy `model.generate` (either exact
   token match on `"Count from one to five."` with or without `generate`'s
   all-ones `attention_mask`, or matching prefix `>= 3` tokens with `< 1.0`
   step-1 logit diff plus exact token agreement on `"What is the capital of
   France? Reply with one word only."` when `generate`'s 4D mask flips a mid-sentence
   near-tie);
3. **Run-to-run determinism failure:** Repeating `B = 1` twice and `B = 32` twice
   back-to-back on every prompt fails to produce `0.0` step-1 logit difference,
   `0` token mismatches, and `0` prefill/decode expert-index mismatches;
4. **Matmul batch non-invariance sanity gate:** He's `torch.mm` check (`B = 1`
   vs. `B = 2048` at `D = 4096` in `float32` and `bfloat16`) returns zero drift;
5. **Signal floor:** Fewer than `4` of the `8` prompts diverge from `B = 1`
   within `256` tokens across `B >= 2`.

## Primary and secondary outputs

Primary outputs:

- `Delta_l1_ulp(p, B)`, raw `Delta_l1(p, B)`, `m_flip_ulp(p, B)`, raw
  `m_flip(p, B)`, `F_prefill(p, B)`, and `F_le_onset(p, B)` across all `8 x 13`
  multi-request cells;
- gate outcomes `G1`, `G2` (`G2a`, `G2b`), `G3` (`G3a`, `G3b`), and the
  supported / falsified / inconclusive verdict.

Secondary diagnostic outputs (do not govern the primary verdict):

- **Router tie-margin and `8th`-expert weight anatomy:** `B = 1` `8th - 9th`
  router-logit margins and `8th`-expert normalized gate weights at flipped vs.
  non-flipped routing sites, plus unordered set flips vs. rank-only permutations;
- **Onset variance decomposition (`Var_B / Var_p`):** two-way additive ANOVA of
  censored `t_onset(p, B)` on the `8 x 13` grid for direct comparison with dense
  `Qwen3-4B` (`0.094`);
- **Intra-batch row agreement:** whether all `B` homogeneous rows inside each
  `(B, L_p)` call produce identical `256`-token completions; and
- **Cross-request expert-load control at fixed tensor shape (`P1_feynman`,
  `B = 8, 32`):** replacing interior tokens of rows `1..B-1` with distinct tokens
  of identical length `L_{P1}` to test whether batchmates' token *identities*—which
  gave `0.0` logit drift on dense `Qwen3-4B`—perturb slot `0` in a sparse MoE by
  changing per-expert token counts `N_e` in layers `0..15` (verified alongside
  layer-0 router logit diff, which sits upstream of expert dispatch).

## Stopping rule

Execute `--smoke-test` once, then sweep `P1..P8` once across the `14` frozen
batch sizes on one Colab GPU runtime. No prompt, batch size, model, horizon, or
threshold will be modified after viewing any `P1..P8` output.
