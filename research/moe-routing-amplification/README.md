# Does Mixture-of-Experts top-k routing amplify batch-size logit drift above the dense ceiling?

Follow-up GPU experiment to `research/batch-size-divergence-onset`, testing
whether sparse Mixture-of-Experts (`top-8` of `64` experts across `16` layers in
`allenai/OLMoE-1B-7B-0125-Instruct`, native `bfloat16`) amplifies batch-size
prefill logit drift and flipped `B = 1` token margins above twice the dense
`Qwen3-4B` `4.0`-ulp ceiling (`> 8.0` head-scale `bfloat16` ulps), and whether
co-batched requests of identical length perturb slot `0` through dynamic
per-expert token counts `N_e`.

## Question and boundary

- Post type: research
- Question: In greedy (`temperature = 0`) `bfloat16` decoding on sparse
  `OLMoE-1B-7B-0125-Instruct`, do batch-size reduction perturbations trigger
  internal `top-8` expert-set flips on identical prefixes that amplify step-1
  logit drift or flipped `B = 1` margins above `8.0` `bfloat16` ulps (`> 2x` the
  dense `4.0`-ulp ceiling)?
- Research falsifier: `PREREGISTRATION.md` (`G1`, `G2`, `G3` — falsified if
  `Delta_l1_ulp` and `m_flip_ulp` stay `<= 8.0` ulps across the `8 x 13` sweep,
  if no prefix expert-set flips occur, or if `> 8.0`-ulp drift is not
  attributable to internal expert-set flips).
- Traceability: not yet established (awaiting canonical Colab L4 GPU run)
- Highest reproduction level: not yet established

## Workflow

1. Local preflight & synthetic gate unit test (no GPU or `torch` needed):
   ```sh
   python3 research/moe-routing-amplification/analyze_moe_divergence.py --preflight
   python3 research/moe-routing-amplification/analyze_moe_divergence.py --self-test
   ```
2. Canonical GPU sweep on Google Colab (`L4 GPU` runtime; see `colab_runner.ipynb`):
   ```sh
   python3 research/moe-routing-amplification/run_colab_moe_divergence.py --smoke-test \
     --checkpoint-dir /content/drive/MyDrive/pvjohnston-colab/moe-routing-amplification

   python3 research/moe-routing-amplification/run_colab_moe_divergence.py \
     --checkpoint-dir /content/drive/MyDrive/pvjohnston-colab/moe-routing-amplification
   ```
3. Unpack `moe_routing_amplification_colab_artifacts.tar.gz` into
   `research/moe-routing-amplification/` and verify locally:
   ```sh
   python3 research/moe-routing-amplification/analyze_moe_divergence.py --check
   node research/moe-routing-amplification/generate-metrics.mjs --check
   ```
