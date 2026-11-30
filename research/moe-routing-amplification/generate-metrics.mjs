#!/usr/bin/env node

import { createHash } from 'node:crypto';
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const experimentDir = dirname(fileURLToPath(import.meta.url));
const root = resolve(experimentDir, '../..');
const outputPath = resolve(experimentDir, 'metrics.json');
const resultsPath = resolve(experimentDir, 'results.json');
const checkOnly = process.argv.includes('--check');

const promptIds = [
  'P1_feynman',
  'P2_noether',
  'P3_lavoisier',
  'P4_turing',
  'P5_curie',
  'P6_boltzmann',
  'P7_maxwell',
  'P8_thermodynamics',
];

const inputPaths = [
  'research/moe-routing-amplification/PREREGISTRATION.md',
  'research/moe-routing-amplification/inputs.json',
  'research/moe-routing-amplification/analyze_moe_divergence.py',
  'research/moe-routing-amplification/results.json',
  'research/moe-routing-amplification/runs/smoke_and_mm_check.json',
  'research/moe-routing-amplification/runs/environment_colab.json',
  ...promptIds.map((pid) => `research/moe-routing-amplification/runs/${pid}.json`),
];

const sha256 = (path) => createHash('sha256')
  .update(readFileSync(resolve(root, path)))
  .digest('hex');

const fixed = (value, digits, description, unit) => ({
  type: 'number',
  value,
  format: { style: 'fixed', digits },
  description,
  ...(unit ? { unit } : {}),
});

const integer = (value, description, unit) => ({
  type: 'integer',
  value,
  description,
  ...(unit ? { unit } : {}),
});

const boolean = (value, description) => ({
  type: 'boolean',
  value,
  description,
});

function median(arr) {
  const s = [...arr].sort((a, b) => a - b);
  const mid = Math.floor(s.length / 2);
  return s.length % 2 === 0 ? 0.5 * (s[mid - 1] + s[mid]) : s[mid];
}

function build(generatedAt) {
  if (!existsSync(resultsPath)) {
    throw new Error(`${relative(root, resultsPath)} does not exist yet.`);
  }
  const result = JSON.parse(readFileSync(resultsPath, 'utf8'));
  const sum = result.summary;
  const anova = sum.two_way_anova_all_prompts;
  const rba = sum.router_boundary_anatomy;
  const gates = sum.gates;
  const smoke = result.smoke_and_mm_check;
  const curve = result.batch_size_curve;
  const prompts = result.prompts;
  const multiBatches = result.protocol.conditions.batch_sizes.filter((b) => b >= 2);

  const rawPromptRuns = Object.fromEntries(
    promptIds.map((pid) => [
      pid,
      JSON.parse(readFileSync(resolve(experimentDir, 'runs', `${pid}.json`), 'utf8')),
    ]),
  );

  const rhos = Object.values(prompts).map((p) => p.spearman_rho_batch_vs_censored_onset);

  // Derive post-hoc locality & boundary-weight statistics deterministically from runs/*.json
  const lastTokFlipS1Ulps = [];
  const noLastTokFlipS1Ulps = [];
  const top16S1Ulps = [];
  const flippedPrefillMedW8 = [];
  const flippedDecodeMedW8 = [];
  let nStep1Gt8Cells = 0;
  let nNoLastTokGt8Cells = 0;
  let nZeroMarginDiverged = 0;
  let nLe4UlpDiverged = 0;
  let nGt4UlpDiverged = 0;
  let nGt4UlpWithOnsetFlip = 0;

  for (const pid of promptIds) {
    const pSum = prompts[pid];
    const pRun = rawPromptRuns[pid];
    const u1 = pSum.b1_step1_vocab_ulp;
    for (const b of multiBatches) {
      const bStr = String(b);
      const bSum = pSum.batches[bStr];
      const rv = pRun.batches[bStr].router_vs_b1;
      const s1Ulp = bSum.step1_logit_diff_ulp_vs_b1;
      const top16Ulp = bSum.step1_top16_logit_max_abs_diff_vs_b1 / u1;
      top16S1Ulps.push(top16Ulp);

      if (s1Ulp > 8.0) {
        nStep1Gt8Cells += 1;
      }
      if (rv.prefill_last_token_set_flip_layers.length > 0) {
        lastTokFlipS1Ulps.push(s1Ulp);
      } else {
        noLastTokFlipS1Ulps.push(s1Ulp);
        if (s1Ulp > 8.0) {
          nNoLastTokGt8Cells += 1;
        }
      }

      if (rv.prefill_flipped_sites_median_b1_weight_8 !== null) {
        flippedPrefillMedW8.push(rv.prefill_flipped_sites_median_b1_weight_8);
      }
      if (rv.decode_flipped_sites_median_b1_weight_8 !== null) {
        flippedDecodeMedW8.push(rv.decode_flipped_sites_median_b1_weight_8);
      }

      if (bSum.diverged) {
        const mUlp = bSum.b1_margin_ulp_at_onset;
        if (mUlp === 0.0) {
          nZeroMarginDiverged += 1;
        }
        if (mUlp <= 4.0) {
          nLe4UlpDiverged += 1;
        } else {
          nGt4UlpDiverged += 1;
          if (bSum.onset_step_set_flip_layers.length > 0) {
            nGt4UlpWithOnsetFlip += 1;
          }
        }
      }
    }
  }

  const p5B2Rv = rawPromptRuns.P5_curie.batches['2'].router_vs_b1;
  const nc8 = sum.anchor_neighbor_content_control['8'];
  const nc32 = sum.anchor_neighbor_content_control['32'];

  const metrics = {
    n_prompts_total: integer(sum.n_prompts_total, 'Total preregistered prompts evaluated', 'prompts'),
    n_cells_multi_batch: integer(sum.n_cells_multi_batch, 'Total multi-request prompt-by-batch cells evaluated (8 prompts x 13 batch sizes)', 'cells'),
    n_diverging_prompts: integer(sum.n_diverging_prompts, 'Prompts that diverged from B=1 within 256 tokens at one or more B >= 2', 'prompts'),
    n_diverged_cells: integer(sum.n_diverged_cells, 'Multi-request (p, B) cells that diverged from B=1 within 256 tokens', 'cells'),
    n_nondiverged_cells: integer(sum.n_cells_multi_batch - sum.n_diverged_cells, 'Multi-request (p, B) cells matching B=1 across all 256 tokens', 'cells'),

    method_fidelity_passed: boolean(result.fidelity.passed, 'Whether all five preregistered method-fidelity gates passed'),
    all_intra_batch_rows_identical: boolean(sum.all_intra_batch_rows_identical, 'Whether all B homogeneous rows inside each call produced identical 256-token sequences'),
    torch_mm_fp32_max_diff: fixed(smoke.torch_mm_fp32_max_abs_diff, 2, 'Maximum absolute difference between B=1 and B=2048 float32 torch.mm on row 0'),
    torch_mm_bf16_max_diff: fixed(smoke.torch_mm_bf16_max_abs_diff, 1, 'Maximum absolute difference between B=1 and B=2048 bfloat16 torch.mm on row 0'),
    b128_dryrun_peak_mib: fixed(smoke.b128_short_dryrun_peak_allocated_mib, 0, 'Peak allocated GPU memory during the B=128 smoke dry-run', 'MiB'),

    g1_active_prefix_expert_flips: boolean(gates.g1_active_prefix_expert_flips, 'Gate G1: whether at least one cell exhibited an unordered top-8 expert-set flip on an identical token prefix'),
    g2a_step1_ulp_gt_8: boolean(gates.g2a_step1_ulp_gt_8, 'Gate G2a: whether maximum step-1 prefill logit drift exceeded 8.0 bfloat16 ulps'),
    g2b_flip_margin_ulp_gt_8: boolean(gates.g2b_flip_margin_ulp_gt_8, 'Gate G2b: whether maximum flipped B=1 candidate margin exceeded 8.0 bfloat16 ulps'),
    g2_macroscopic_amplification: boolean(gates.g2_macroscopic_amplification, 'Gate G2: whether G2a or G2b exceeded 8.0 bfloat16 ulps'),
    g3a_prefill_internal_control: boolean(gates.g3a_prefill_internal_control, 'Gate G3a: whether prefill internal-control attribution passed'),
    g3b_onset_internal_control: boolean(gates.g3b_onset_internal_control, 'Gate G3b: whether onset internal-control attribution passed'),
    g3_causal_attribution: boolean(gates.g3_causal_attribution, 'Gate G3: whether within-model causal attribution (G3a or G3b) passed'),
    hypothesis_supported: boolean(result.verdict.hypothesis_supported, 'Whether the preregistered MoE routing amplification hypothesis was supported'),
    hypothesis_falsified: boolean(result.verdict.hypothesis_falsified, 'Whether the preregistered MoE routing amplification hypothesis was falsified'),
    result_inconclusive: boolean(result.verdict.result_inconclusive, 'Whether the preregistered result was inconclusive'),

    n_prefill_expert_flip_cells: integer(sum.n_prefill_expert_flip_cells, 'Multi-request cells with at least one unordered top-8 expert-set flip during prefill', 'cells'),
    n_prefill_expert_noflip_cells: integer(sum.n_prefill_expert_noflip_cells, 'Multi-request cells with zero unordered top-8 expert-set flips during prefill', 'cells'),
    n_prefix_expert_flip_cells: integer(sum.n_prefix_expert_flip_cells, 'Multi-request cells with at least one unordered top-8 expert-set flip on the shared prefix', 'cells'),
    n_diverged_cells_with_onset_step_expert_flip: integer(sum.n_diverged_cells_with_onset_step_expert_flip, 'Diverging cells with at least one unordered expert-set flip on the onset token step itself', 'cells'),
    total_prefill_unordered_set_flip_sites: integer(sum.total_prefill_unordered_set_flip_sites, 'Total prefill (layer, token) sites across all 104 cells with an unordered top-8 expert-set flip', 'sites'),
    total_prefill_rank_only_swap_sites: integer(sum.total_prefill_rank_only_swap_sites, 'Total prefill (layer, token) sites across all 104 cells with a rank-order permutation among the same 8 experts', 'sites'),
    total_shared_decode_unordered_set_flip_sites: integer(sum.total_shared_decode_unordered_set_flip_sites, 'Total shared-prefix decode (step, layer) sites across all 104 cells with an unordered top-8 expert-set flip', 'sites'),
    total_shared_decode_rank_only_swap_sites: integer(sum.total_shared_decode_rank_only_swap_sites, 'Total shared-prefix decode (step, layer) sites across all 104 cells with a rank-only swap among the same 8 experts', 'sites'),

    b1_prefill_median_margin_8_9: fixed(rba.b1_prefill_median_margin_8_9, 4, 'Median across prompts of the B=1 prefill 8th-minus-9th router-logit margin', 'logit units'),
    b1_prefill_median_weight_8: fixed(rba.b1_prefill_median_weight_8, 3, 'Median across prompts of the B=1 prefill 8th-ranked expert softmax weight'),
    b1_prefill_median_weight_8_pct: fixed(100.0 * rba.b1_prefill_median_weight_8, 1, 'Median across prompts of the B=1 prefill 8th-ranked expert softmax weight in percent', 'percent'),
    flipped_prefill_sites_median_b1_margin_8_9: fixed(rba.flipped_prefill_sites_median_b1_margin_8_9, 4, 'Median across cells of the median B=1 8th-minus-9th router-logit margin at flipped prefill sites', 'logit units'),
    flipped_prefill_sites_max_b1_margin_8_9: fixed(rba.flipped_prefill_sites_max_b1_margin_8_9, 3, 'Maximum B=1 8th-minus-9th router-logit margin at any flipped prefill site', 'logit units'),
    flipped_decode_sites_median_b1_margin_8_9: fixed(rba.flipped_decode_sites_median_b1_margin_8_9, 4, 'Median across cells of the median B=1 8th-minus-9th router-logit margin at flipped shared-decode sites', 'logit units'),
    flipped_decode_sites_max_b1_margin_8_9: fixed(rba.flipped_decode_sites_max_b1_margin_8_9, 3, 'Maximum B=1 8th-minus-9th router-logit margin at any flipped shared-decode site', 'logit units'),
    flipped_prefill_sites_median_b1_weight_8: fixed(median(flippedPrefillMedW8), 3, 'Median across cells of the median B=1 8th-ranked expert softmax weight at flipped prefill sites'),
    flipped_prefill_sites_median_b1_weight_8_pct: fixed(100.0 * median(flippedPrefillMedW8), 1, 'Median across cells of the median B=1 8th-ranked expert softmax weight at flipped prefill sites in percent', 'percent'),
    flipped_decode_sites_median_b1_weight_8_pct: fixed(100.0 * median(flippedDecodeMedW8), 1, 'Median across cells of the median B=1 8th-ranked expert softmax weight at flipped decode sites in percent', 'percent'),

    max_step1_logit_diff_raw: fixed(sum.max_step1_logit_diff_raw, 2, 'Maximum step-1 prefill vocabulary logit drift vs B=1 across all 104 cells', 'logit units'),
    max_step1_logit_diff_ulp: fixed(sum.max_step1_logit_diff_ulp, 2, 'Maximum step-1 prefill vocabulary logit drift vs B=1 in head-scale bfloat16 ulps', 'ulps'),
    median_step1_logit_diff_ulp: fixed(sum.median_step1_logit_diff_ulp, 2, 'Median step-1 prefill vocabulary logit drift vs B=1 across all 104 cells in head-scale bfloat16 ulps', 'ulps'),
    n_step1_gt_8ulp_cells: integer(nStep1Gt8Cells, 'Multi-request cells with step-1 prefill logit drift exceeding 8.0 bfloat16 ulps', 'cells'),
    n_last_token_flip_cells: integer(lastTokFlipS1Ulps.length, 'Multi-request cells with at least one unordered expert-set flip on the final prompt token', 'cells'),
    n_no_last_token_flip_cells: integer(noLastTokFlipS1Ulps.length, 'Multi-request cells with zero unordered expert-set flips on the final prompt token', 'cells'),
    last_token_flip_median_step1_ulp: fixed(median(lastTokFlipS1Ulps), 2, 'Median step-1 logit drift in bfloat16 ulps among cells with a final-prompt-token expert-set flip', 'ulps'),
    last_token_flip_max_step1_ulp: fixed(Math.max(...lastTokFlipS1Ulps), 2, 'Maximum step-1 logit drift in bfloat16 ulps among cells with a final-prompt-token expert-set flip', 'ulps'),
    no_last_token_flip_median_step1_ulp: fixed(median(noLastTokFlipS1Ulps), 2, 'Median step-1 logit drift in bfloat16 ulps among cells with zero final-prompt-token expert-set flips', 'ulps'),
    no_last_token_flip_max_step1_ulp: fixed(Math.max(...noLastTokFlipS1Ulps), 2, 'Maximum step-1 logit drift in bfloat16 ulps among cells with zero final-prompt-token expert-set flips', 'ulps'),
    n_no_last_token_flip_gt_8ulp_cells: integer(nNoLastTokGt8Cells, 'Cells without a final-prompt-token expert-set flip whose step-1 drift exceeded 8.0 ulps', 'cells'),
    max_step1_top16_ulp: fixed(Math.max(...top16S1Ulps), 2, 'Maximum step-1 drift among B=1 top-16 candidate tokens across all 104 cells in bfloat16 ulps', 'ulps'),
    median_step1_top16_ulp: fixed(median(top16S1Ulps), 2, 'Median step-1 drift among B=1 top-16 candidate tokens across all 104 cells in bfloat16 ulps', 'ulps'),

    max_b1_margin_at_diverged_cells_raw: fixed(sum.max_b1_margin_at_diverged_cells_raw, 3, 'Maximum B=1 top-1 minus top-2 logit margin across all diverging cells', 'logit units'),
    max_b1_margin_at_diverged_cells_ulp: fixed(sum.max_b1_margin_at_diverged_cells_ulp, 1, 'Maximum B=1 top-1 minus top-2 margin in top-candidate bfloat16 ulps across all diverging cells', 'ulps'),
    median_b1_margin_at_diverged_cells_raw: fixed(sum.median_b1_margin_at_diverged_cells_raw, 4, 'Median B=1 top-1 minus top-2 logit margin across all diverging cells', 'logit units'),
    median_b1_margin_at_diverged_cells_ulp: fixed(sum.median_b1_margin_at_diverged_cells_ulp, 1, 'Median B=1 top-1 minus top-2 margin in top-candidate bfloat16 ulps across all diverging cells', 'ulps'),
    median_b1_margin_nonflip_steps_raw: fixed(sum.median_b1_margin_nonflip_steps_raw, 2, 'Median across prompts of the median B=1 top-1 minus top-2 logit margin at non-flipping steps', 'logit units'),
    median_b1_margin_nonflip_steps_ulp: fixed(sum.median_b1_margin_nonflip_steps_ulp, 1, 'Median across prompts of the median B=1 top-1 minus top-2 margin in bfloat16 ulps at non-flipping steps', 'ulps'),
    n_wide_margin_flips_gt_8ulp: integer(sum.n_wide_margin_flips_gt_8ulp, 'Diverging cells whose flipped B=1 margin exceeded 8.0 bfloat16 ulps', 'cells'),
    n_zero_margin_diverged_cells: integer(nZeroMarginDiverged, 'Diverging cells whose onset occurred at an exact 0.0 bfloat16 top-two tie in B=1', 'cells'),
    n_le_4ulp_diverged_cells: integer(nLe4UlpDiverged, 'Diverging cells whose flipped B=1 margin was at or below the 4.0-ulp dense ceiling', 'cells'),
    n_gt_4ulp_diverged_cells: integer(nGt4UlpDiverged, 'Diverging cells whose flipped B=1 margin fell in (4.0, 7.0] bfloat16 ulps', 'cells'),
    n_gt_4ulp_with_onset_step_flip: integer(nGt4UlpWithOnsetFlip, 'Diverging cells with flipped B=1 margin in (4.0, 7.0] ulps that had a direct onset-step expert-set flip', 'cells'),

    p5_curie_b2_prefill_set_flips: integer(p5B2Rv.prefill_unordered_set_flip_sites, 'Unordered expert-set flips during prefill on P5_curie at B=2 (where all 256 output tokens matched B=1)', 'sites'),
    p5_curie_b2_decode_set_flips: integer(p5B2Rv.shared_decode_unordered_set_flip_sites, 'Unordered expert-set flips during decode on P5_curie at B=2 (where all 256 output tokens matched B=1)', 'sites'),
    p5_curie_b2_total_set_flips: integer(
      p5B2Rv.prefill_unordered_set_flip_sites + p5B2Rv.shared_decode_unordered_set_flip_sites,
      'Total unordered expert-set flips across prefill and decode on P5_curie at B=2 with zero token divergence',
      'sites',
    ),

    min_unique_completions_per_prompt: integer(sum.min_unique_completions_per_prompt, 'Minimum distinct 256-token completions observed across the 14 batch sizes for a single prompt', 'completions'),
    max_unique_completions_per_prompt: integer(sum.max_unique_completions_per_prompt, 'Maximum distinct 256-token completions observed across the 14 batch sizes for a single prompt', 'completions'),
    median_unique_completions_per_prompt: fixed(sum.median_unique_completions_per_prompt, 1, 'Median distinct 256-token completions observed across the 14 batch sizes', 'completions'),
    median_within_prompt_censored_range_tokens: fixed(sum.median_within_prompt_censored_range_tokens, 1, 'Median within-prompt censored onset range across B >= 2', 'tokens'),
    median_within_prompt_uncensored_range_tokens: fixed(sum.median_within_prompt_uncensored_range_tokens, 1, 'Median within-prompt uncensored onset range across diverging batch sizes', 'tokens'),
    grand_mean_censored_onset_tokens: fixed(anova.grand_mean_tokens, 1, 'Grand mean censored onset token across the 8 x 13 sweep', 'tokens'),
    prompt_share_of_total_variance_pct: fixed(100.0 * anova.prompt_share_of_total, 1, 'Share of total onset variance explained by prompt main effects', 'percent'),
    batch_share_of_total_variance_pct: fixed(100.0 * anova.batch_share_of_total, 1, 'Share of total onset variance explained by batch-size main effects', 'percent'),
    residual_share_of_total_variance_pct: fixed(100.0 * anova.residual_share_of_total, 1, 'Share of total onset variance in prompt-by-batch interaction residual', 'percent'),
    batch_to_prompt_variance_ratio: fixed(anova.batch_to_prompt_variance_ratio, 3, 'Ratio of batch-size main-effect variance to prompt main-effect variance on censored onset'),
    spearman_rho_min: fixed(Math.min(...rhos), 2, 'Minimum within-prompt Spearman rank correlation between B and censored onset'),
    spearman_rho_max: fixed(Math.max(...rhos), 2, 'Maximum within-prompt Spearman rank correlation between B and censored onset'),
    spearman_rho_median: fixed(median(rhos), 2, 'Median within-prompt Spearman rank correlation between B and censored onset'),

    feynman_neighbor_b8_layer0_rlogit_diff: fixed(nc8.layer0_router_logit_max_abs_diff_vs_homogeneous_same_b, 1, 'Layer-0 prefill router-logit max abs difference at B=8 when rows 1..7 carry distinct tokens at fixed length', 'logit units'),
    feynman_neighbor_b32_layer0_rlogit_diff: fixed(nc32.layer0_router_logit_max_abs_diff_vs_homogeneous_same_b, 1, 'Layer-0 prefill router-logit max abs difference at B=32 when rows 1..31 carry distinct tokens at fixed length', 'logit units'),
    feynman_neighbor_b8_prefill_flips: integer(nc8.prefill_unordered_set_flip_sites_vs_homogeneous_same_b, 'Unordered prefill expert-set flip sites in slot 0 at B=8 between heterogeneous and homogeneous co-batches', 'sites'),
    feynman_neighbor_b32_prefill_flips: integer(nc32.prefill_unordered_set_flip_sites_vs_homogeneous_same_b, 'Unordered prefill expert-set flip sites in slot 0 at B=32 between heterogeneous and homogeneous co-batches', 'sites'),
    feynman_neighbor_b8_step1_raw: fixed(nc8.step1_logit_max_abs_diff_vs_homogeneous_same_b, 3, 'Step-1 logit max abs diff in slot 0 at B=8 between heterogeneous and homogeneous co-batches', 'logit units'),
    feynman_neighbor_b8_step1_ulp: fixed(nc8.step1_logit_diff_ulp_vs_homogeneous_same_b, 2, 'Step-1 logit diff in bfloat16 ulps in slot 0 at B=8 between heterogeneous and homogeneous co-batches', 'ulps'),
    feynman_neighbor_b32_step1_raw: fixed(nc32.step1_logit_max_abs_diff_vs_homogeneous_same_b, 3, 'Step-1 logit max abs diff in slot 0 at B=32 between heterogeneous and homogeneous co-batches', 'logit units'),
    feynman_neighbor_b32_step1_ulp: fixed(nc32.step1_logit_diff_ulp_vs_homogeneous_same_b, 2, 'Step-1 logit diff in bfloat16 ulps in slot 0 at B=32 between heterogeneous and homogeneous co-batches', 'ulps'),
    feynman_neighbor_b8_onset_vs_hom: integer(nc8.onset_token_vs_homogeneous_same_b, 'First token mismatch position in slot 0 between heterogeneous and homogeneous B=8 batches on P1_feynman', 'token'),
    feynman_neighbor_b8_mismatches: integer(nc8.token_mismatches_vs_homogeneous_same_b, 'Token mismatches out of 256 in slot 0 between heterogeneous and homogeneous B=8 batches on P1_feynman', 'tokens'),
    feynman_neighbor_b32_onset_vs_hom: integer(nc32.onset_token_vs_homogeneous_same_b, 'First token mismatch position in slot 0 between heterogeneous and homogeneous B=32 batches on P1_feynman', 'token'),
    feynman_neighbor_b32_mismatches: integer(nc32.token_mismatches_vs_homogeneous_same_b, 'Token mismatches out of 256 in slot 0 between heterogeneous and homogeneous B=32 batches on P1_feynman', 'tokens'),
  };

  for (const [bStr, cRow] of Object.entries(curve)) {
    const bMargins = Object.values(prompts)
      .map((p) => p.batches[bStr])
      .filter((bd) => bd.diverged)
      .map((bd) => bd.b1_margin_ulp_at_onset);

    metrics[`b${bStr}_diverged_prompts`] = integer(
      cRow.n_prompts_diverged,
      `Prompts (out of 8) diverging from B=1 within 256 tokens at batch size ${bStr}`,
      'prompts',
    );
    metrics[`b${bStr}_prefill_flip_prompts`] = integer(
      cRow.n_prompts_prefill_expert_flip,
      `Prompts (out of 8) with at least one prefill expert-set flip at batch size ${bStr}`,
      'prompts',
    );
    metrics[`b${bStr}_mean_censored_onset`] = fixed(
      cRow.mean_censored_onset_tokens,
      1,
      `Mean censored onset token across 8 prompts at batch size ${bStr}`,
      'tokens',
    );
    metrics[`b${bStr}_mean_step1_ulp`] = fixed(
      cRow.mean_step1_logit_diff_ulp,
      2,
      `Mean step-1 prefill logit drift in bfloat16 ulps at batch size ${bStr}`,
      'ulps',
    );
    metrics[`b${bStr}_max_step1_ulp`] = fixed(
      cRow.max_step1_logit_diff_ulp,
      2,
      `Maximum step-1 prefill logit drift in bfloat16 ulps at batch size ${bStr}`,
      'ulps',
    );
    metrics[`b${bStr}_median_flip_margin_ulp`] = fixed(
      median(bMargins),
      2,
      `Median flipped B=1 candidate margin in bfloat16 ulps across diverging prompts at batch size ${bStr}`,
      'ulps',
    );
    metrics[`b${bStr}_max_flip_margin_ulp`] = fixed(
      Math.max(...bMargins),
      1,
      `Maximum flipped B=1 candidate margin in bfloat16 ulps across diverging prompts at batch size ${bStr}`,
      'ulps',
    );
  }

  for (const [pid, pRow] of Object.entries(prompts)) {
    const short = pid.toLowerCase();
    const pMargins = Object.values(pRow.batches)
      .filter((bd) => bd.diverged)
      .map((bd) => bd.b1_margin_ulp_at_onset);

    metrics[`${short}_diverging_batches`] = integer(
      pRow.n_diverging_batch_sizes,
      `Multi-request batch sizes (out of 13) diverging from B=1 for ${pid}`,
      'batches',
    );
    metrics[`${short}_unique_completions`] = integer(
      pRow.n_unique_completions_across_14_batches,
      `Distinct 256-token completions across the 14 batch sizes for ${pid}`,
      'completions',
    );
    metrics[`${short}_prefill_flip_batches`] = integer(
      pRow.n_prefill_expert_flip_batches,
      `Multi-request batch sizes (out of 13) with a prefill expert-set flip for ${pid}`,
      'batches',
    );
    metrics[`${short}_min_onset`] = integer(
      pRow.min_onset_token,
      `Earliest divergence token across B >= 2 for ${pid}`,
      'token',
    );
    metrics[`${short}_max_uncensored_onset`] = integer(
      pRow.max_onset_token_uncensored,
      `Latest uncensored divergence token across B >= 2 for ${pid}`,
      'token',
    );
    metrics[`${short}_max_step1_ulp`] = fixed(
      pRow.max_step1_logit_diff_ulp,
      2,
      `Maximum step-1 prefill logit drift in bfloat16 ulps for ${pid}`,
      'ulps',
    );
    metrics[`${short}_max_flip_margin_ulp`] = fixed(
      Math.max(...pMargins),
      1,
      `Maximum flipped B=1 candidate margin in bfloat16 ulps for ${pid}`,
      'ulps',
    );
    metrics[`${short}_spearman_rho`] = fixed(
      pRow.spearman_rho_batch_vs_censored_onset,
      2,
      `Spearman rank correlation between batch size and censored onset token for ${pid}`,
    );
  }

  const feynman65Count = Object.values(prompts.P1_feynman.batches)
    .filter((b) => b.onset_token_1indexed === 65).length;
  metrics.p1_feynman_modal_onset_token = integer(
    65,
    'Modal divergence onset token on the Richard Feynman prompt in OLMoE-1B-7B',
    'token',
  );
  metrics.p1_feynman_modal_onset_batch_count = integer(
    feynman65Count,
    'Multi-request batch sizes (out of 13) diverging at token 65 on P1_feynman',
    'batches',
  );
  metrics.p1_feynman_b6_onset = integer(
    prompts.P1_feynman.batches['6'].onset_token_1indexed,
    'Divergence onset token on P1_feynman at B=6 and B=16',
    'token',
  );
  metrics.p1_feynman_b32_onset = integer(
    prompts.P1_feynman.batches['32'].onset_token_1indexed,
    'Divergence onset token on P1_feynman at B=32',
    'token',
  );
  metrics.p4_turing_b8_onset = integer(
    prompts.P4_turing.batches['8'].onset_token_1indexed,
    'Divergence onset token on P4_turing at B=8, 16, and 96 (where the 7.0-ulp maximum flipped margin occurred)',
    'token',
  );
  metrics.p4_turing_b8_margin_raw = fixed(
    prompts.P4_turing.batches['8'].b1_margin_raw_at_onset,
    4,
    'Raw B=1 top-two logit margin at the 7.0-ulp onset on P4_turing (B=8, 16, 96)',
    'logit units',
  );
  const gt4Margins = Object.values(prompts)
    .flatMap((p) => Object.values(p.batches))
    .filter((bd) => bd.diverged && bd.b1_margin_ulp_at_onset > 4.0)
    .map((bd) => bd.b1_margin_ulp_at_onset);
  metrics.min_gt_4ulp_flip_margin_ulp = fixed(
    Math.min(...gt4Margins),
    1,
    'Minimum flipped B=1 margin in ulps among cells exceeding the 4.0-ulp dense ceiling',
    'ulps',
  );

  return {
    schema_version: 1,
    experiment: 'moe-routing-amplification',
    provenance: {
      generated_at: generatedAt,
      generator: relative(root, fileURLToPath(import.meta.url)),
      inputs: inputPaths.map((path) => ({ path, sha256: sha256(path) })),
    },
    metrics,
  };
}

const existing = existsSync(outputPath)
  ? JSON.parse(readFileSync(outputPath, 'utf8'))
  : null;
const generatedAt = checkOnly && existing?.provenance?.generated_at
  ? existing.provenance.generated_at
  : new Date().toISOString().replace(/\.\d{3}Z$/, 'Z');
const expected = `${JSON.stringify(build(generatedAt), null, 2)}\n`;

if (checkOnly) {
  if (!existing || readFileSync(outputPath, 'utf8') !== expected) {
    console.error(`${relative(root, outputPath)} is missing or stale`);
    process.exit(1);
  }
} else {
  writeFileSync(outputPath, expected);
}
