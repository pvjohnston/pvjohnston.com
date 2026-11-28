#!/usr/bin/env python3
"""Deterministic local analysis of MoE top-k routing amplification vs. batch size.

Runs in pure Python + NumPy (no PyTorch, transformers, or GPU required) from
committed per-prompt JSON artifacts in `runs/<prompt_id>.json`.

Usage:
    python3 research/moe-routing-amplification/analyze_moe_divergence.py --preflight
    python3 research/moe-routing-amplification/analyze_moe_divergence.py --self-test
    python3 research/moe-routing-amplification/analyze_moe_divergence.py --analyze
    python3 research/moe-routing-amplification/analyze_moe_divergence.py --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import numpy as np


HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
INPUTS_PATH = HERE / "inputs.json"
PREREG_PATH = HERE / "PREREGISTRATION.md"
RESULTS_PATH = HERE / "results.json"
RUNS_DIR = HERE / "runs"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def repository_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.name


def bf16_ulp(value: float) -> float:
    """IEEE-754 bfloat16 (7-bit explicit significand) unit in the last place."""
    ax = abs(float(value))
    if ax == 0.0 or not math.isfinite(ax):
        return 2.0 ** -133
    _, exp = math.frexp(ax)
    return math.ldexp(1.0, max(exp - 8, -133))


def load_inputs() -> dict:
    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    batch_sizes = inputs["conditions"]["batch_sizes"]
    if (
        batch_sizes[0] != 1
        or sorted(batch_sizes) != batch_sizes
        or len(set(batch_sizes)) != len(batch_sizes)
    ):
        raise ValueError("batch_sizes must start at 1 and be strictly increasing")
    if len(inputs["prompts"]) != 8:
        raise ValueError("expected 8 preregistered prompts")
    return inputs


def rankdata_average_ties(values: np.ndarray) -> np.ndarray:
    order = np.argsort(values, kind="mergesort")
    ranks = np.empty(len(values), dtype=float)
    i = 0
    while i < len(values):
        j = i
        while j + 1 < len(values) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg_rank = 0.5 * (i + j) + 1.0
        ranks[order[i : j + 1]] = avg_rank
        i = j + 1
    return ranks


def spearman_rho(x: list[float], y: list[float]) -> float:
    xa = np.asarray(x, dtype=float)
    ya = np.asarray(y, dtype=float)
    if np.all(xa == xa[0]) or np.all(ya == ya[0]):
        return 0.0
    rx = rankdata_average_ties(xa)
    ry = rankdata_average_ties(ya)
    rx -= rx.mean()
    ry -= ry.mean()
    denom = float(np.sqrt(np.sum(rx ** 2) * np.sum(ry ** 2)))
    return float(np.sum(rx * ry) / denom) if denom > 0.0 else 0.0


def two_way_variance_decomposition(matrix: np.ndarray) -> dict:
    grand_mean = float(matrix.mean())
    prompt_means = matrix.mean(axis=1)
    batch_means = matrix.mean(axis=0)
    var_prompt = float(np.mean((prompt_means - grand_mean) ** 2))
    var_batch = float(np.mean((batch_means - grand_mean) ** 2))
    fitted = prompt_means[:, None] + batch_means[None, :] - grand_mean
    residual = matrix - fitted
    var_residual = float(np.mean(residual ** 2))
    var_total = float(np.mean((matrix - grand_mean) ** 2))
    ratio = (
        (var_batch / var_prompt)
        if var_prompt > 0.0
        else (float("inf") if var_batch > 0.0 else 0.0)
    )
    return {
        "grand_mean_tokens": grand_mean,
        "var_prompt_main_effect": var_prompt,
        "var_batch_main_effect": var_batch,
        "var_interaction_residual": var_residual,
        "var_total": var_total,
        "prompt_share_of_total": (var_prompt / var_total) if var_total > 0.0 else 0.0,
        "batch_share_of_total": (var_batch / var_total) if var_total > 0.0 else 0.0,
        "residual_share_of_total": (var_residual / var_total) if var_total > 0.0 else 0.0,
        "batch_to_prompt_variance_ratio": ratio,
    }


def preflight_check(inputs: dict) -> dict:
    batch_sizes = inputs["conditions"]["batch_sizes"]
    multi_b = [b for b in batch_sizes if b >= 2]
    prompt_ids = [p["id"] for p in inputs["prompts"]]
    if len(set(prompt_ids)) != len(prompt_ids):
        raise ValueError("duplicate prompt IDs")
    return {
        "experiment": inputs["experiment"],
        "model_id": inputs["conditions"]["model_id"],
        "dtype": inputs["conditions"]["dtype"],
        "expected_architecture": {
            "num_layers": inputs["conditions"]["expected_num_layers"],
            "num_experts": inputs["conditions"]["expected_num_experts"],
            "top_k": inputs["conditions"]["expected_top_k"],
        },
        "max_new_tokens": inputs["conditions"]["max_new_tokens"],
        "n_prompts": len(prompt_ids),
        "n_batch_sizes_total": len(batch_sizes),
        "n_multi_batch_sizes": len(multi_b),
        "n_cells_multi_batch": len(prompt_ids) * len(multi_b),
        "dense_reference": inputs["dense_reference"],
        "decision": inputs["decision"],
    }


def first_mismatch_1indexed(seq_a: list[int], seq_b: list[int]) -> int | None:
    for idx, (ta, tb) in enumerate(zip(seq_a, seq_b, strict=True)):
        if ta != tb:
            return idx + 1
    return None


def build_results(inputs: dict, generated_at: str, runs_dir: Path = RUNS_DIR) -> dict:
    conditions = inputs["conditions"]
    decision = inputs["decision"]
    batch_sizes = conditions["batch_sizes"]
    multi_batches = [b for b in batch_sizes if b >= 2]
    max_tokens = int(conditions["max_new_tokens"])
    censored_val = int(conditions["censored_onset_value"])
    amp_ulp_thr = float(decision["amplification_ulp_threshold"])
    min_pref_ratio = float(decision["min_prefill_flip_vs_noflip_median_ratio"])
    min_pref_delta = float(decision["min_prefill_flip_vs_noflip_median_delta_ulp"])

    smoke_path = runs_dir / "smoke_and_mm_check.json"
    if not smoke_path.is_file():
        raise FileNotFoundError(f"missing {smoke_path}")
    smoke_data = json.loads(smoke_path.read_text(encoding="utf-8"))
    run_artifacts = [{"path": repository_path(smoke_path), "sha256": sha256(smoke_path)}]

    env_path = runs_dir / "environment_colab.json"
    if env_path.is_file():
        run_artifacts.append({"path": repository_path(env_path), "sha256": sha256(env_path)})

    prompt_summaries = {}
    onset_matrix_rows = []
    within_prompt_censored_ranges_diverging = []
    within_prompt_uncensored_ranges_diverging = []

    all_step1_raw: list[float] = []
    all_step1_ulp: list[float] = []
    prefill_flip_step1_ulp: list[float] = []
    prefill_noflip_step1_ulp: list[float] = []

    diverged_flip_margins_raw: list[float] = []
    diverged_flip_margins_ulp: list[float] = []
    diverged_with_prefix_flip_margins_ulp: list[float] = []
    diverged_without_prefix_flip_margins_ulp: list[float] = []
    wide_margin_flip_cells: list[dict] = []

    unique_flip_steps_margins_raw: list[float] = []
    unique_flip_steps_margins_ulp: list[float] = []
    nonflip_prompt_median_margins_raw: list[float] = []
    nonflip_prompt_median_margins_ulp: list[float] = []

    b1_prefill_median_m89_all: list[float] = []
    b1_prefill_median_w8_all: list[float] = []
    flipped_prefill_site_max_m89: list[float] = []
    flipped_prefill_site_med_m89: list[float] = []
    flipped_decode_site_max_m89: list[float] = []
    flipped_decode_site_med_m89: list[float] = []

    n_prefill_flip_cells = 0
    n_prefix_flip_cells = 0
    n_diverged_cells = 0
    n_diverged_cells_with_prefix_flip = 0
    n_diverged_cells_with_onset_step_flip = 0
    total_prefill_set_flip_sites = 0
    total_prefill_rank_only_sites = 0
    total_shared_decode_set_flip_sites = 0
    total_shared_decode_rank_only_sites = 0

    step1_raw_by_b: dict[str, list[float]] = {str(b): [] for b in multi_batches}
    step1_ulp_by_b: dict[str, list[float]] = {str(b): [] for b in multi_batches}
    prefill_flip_count_by_b: dict[str, int] = {str(b): 0 for b in multi_batches}
    prefix_flip_count_by_b: dict[str, int] = {str(b): 0 for b in multi_batches}

    all_intra_batch_identical = True
    all_run_to_run_exact = True
    anchor_neighbor_control = None

    for p_spec in inputs["prompts"]:
        pid = p_spec["id"]
        p_path = runs_dir / f"{pid}.json"
        if not p_path.is_file():
            raise FileNotFoundError(f"missing prompt run file: {p_path}")
        run_artifacts.append({"path": repository_path(p_path), "sha256": sha256(p_path)})
        pdata = json.loads(p_path.read_text(encoding="utf-8"))

        det = pdata["determinism_checks"]
        p_det_ok = all(
            item["token_mismatches"] == 0
            and item["step1_logit_max_abs_diff"] == 0.0
            and bool(item["router_indices_exact_match"])
            for item in det.values()
        )
        if not p_det_ok:
            all_run_to_run_exact = False

        b1_entry = pdata["batches"]["1"]
        b1_tokens = b1_entry["slot0_token_ids"]
        if len(b1_tokens) != max_tokens:
            raise ValueError(f"{pid} B=1 generated {len(b1_tokens)} tokens, expected {max_tokens}")

        u1_vocab = bf16_ulp(float(b1_entry["b1_step1_max_abs_logit"]))
        t1_logits = [float(x) for x in b1_entry["slot0_top1_logits"]]
        t2_logits = [float(x) for x in b1_entry["slot0_top2_logits"]]
        b1_margins_raw = [t1 - t2 for t1, t2 in zip(t1_logits, t2_logits, strict=True)]
        b1_top_ulps = [bf16_ulp(max(abs(t1), abs(t2))) for t1, t2 in zip(t1_logits, t2_logits, strict=True)]
        b1_margins_ulp = [m / u for m, u in zip(b1_margins_raw, b1_top_ulps, strict=True)]

        b1_rsum = b1_entry["b1_router_summary"]
        b1_prefill_median_m89_all.append(float(b1_rsum["prefill_median_margin_8_9"]))
        b1_prefill_median_w8_all.append(float(b1_rsum["prefill_median_weight_8"]))

        unique_sequences = {tuple(b1_tokens): [1]}
        per_b = {}
        row_censored = []
        uncensored_onsets = []
        flip_steps_set = set()
        p_prefill_flip_batches = 0
        p_prefix_flip_batches = 0
        p_max_step1_ulp = 0.0

        for b in multi_batches:
            b_str = str(b)
            b_entry = pdata["batches"][b_str]
            b_tokens = b_entry["slot0_token_ids"]
            if len(b_tokens) != max_tokens:
                raise ValueError(f"{pid} B={b} generated {len(b_tokens)} tokens")
            unique_sequences.setdefault(tuple(b_tokens), []).append(b)

            if b_entry["intra_batch_unique_sequences"] != 1:
                all_intra_batch_identical = False

            onset = first_mismatch_1indexed(b1_tokens, b_tokens)
            if onset != b_entry["onset_token_1indexed"]:
                raise ValueError(f"{pid} B={b} onset mismatch: {onset} vs {b_entry['onset_token_1indexed']}")
            censored_onset = onset if onset is not None else censored_val
            row_censored.append(float(censored_onset))

            s1_raw = float(b_entry["step1_logit_max_abs_diff_vs_b1"])
            s1_ulp = s1_raw / u1_vocab
            p_max_step1_ulp = max(p_max_step1_ulp, s1_ulp)
            all_step1_raw.append(s1_raw)
            all_step1_ulp.append(s1_ulp)
            step1_raw_by_b[b_str].append(s1_raw)
            step1_ulp_by_b[b_str].append(s1_ulp)

            rv = b_entry["router_vs_b1"]
            f_prefill = bool(rv["prefill_any_expert_set_flip"])
            f_prefix = bool(rv["prefix_any_expert_set_flip"])
            onset_layer_flips = rv["onset_step_set_flip_layers"]

            total_prefill_set_flip_sites += int(rv["prefill_unordered_set_flip_sites"])
            total_prefill_rank_only_sites += int(rv["prefill_rank_only_swap_sites"])
            total_shared_decode_set_flip_sites += int(rv["shared_decode_unordered_set_flip_sites"])
            total_shared_decode_rank_only_sites += int(rv["shared_decode_rank_only_swap_sites"])

            if f_prefill:
                n_prefill_flip_cells += 1
                p_prefill_flip_batches += 1
                prefill_flip_count_by_b[b_str] += 1
                prefill_flip_step1_ulp.append(s1_ulp)
                if rv["prefill_flipped_sites_max_b1_margin_8_9"] is not None:
                    flipped_prefill_site_max_m89.append(float(rv["prefill_flipped_sites_max_b1_margin_8_9"]))
                    flipped_prefill_site_med_m89.append(float(rv["prefill_flipped_sites_median_b1_margin_8_9"]))
            else:
                prefill_noflip_step1_ulp.append(s1_ulp)

            if rv["decode_flipped_sites_max_b1_margin_8_9"] is not None:
                flipped_decode_site_max_m89.append(float(rv["decode_flipped_sites_max_b1_margin_8_9"]))
                flipped_decode_site_med_m89.append(float(rv["decode_flipped_sites_median_b1_margin_8_9"]))

            if f_prefix:
                n_prefix_flip_cells += 1
                p_prefix_flip_batches += 1
                prefix_flip_count_by_b[b_str] += 1

            margin_raw_at_onset = None
            margin_ulp_at_onset = None
            if onset is not None:
                n_diverged_cells += 1
                uncensored_onsets.append(onset)
                flip_steps_set.add(onset)
                margin_raw_at_onset = float(b1_margins_raw[onset - 1])
                margin_ulp_at_onset = float(b1_margins_ulp[onset - 1])
                diverged_flip_margins_raw.append(margin_raw_at_onset)
                diverged_flip_margins_ulp.append(margin_ulp_at_onset)
                if f_prefix:
                    n_diverged_cells_with_prefix_flip += 1
                    diverged_with_prefix_flip_margins_ulp.append(margin_ulp_at_onset)
                else:
                    diverged_without_prefix_flip_margins_ulp.append(margin_ulp_at_onset)
                if len(onset_layer_flips) > 0:
                    n_diverged_cells_with_onset_step_flip += 1
                if margin_ulp_at_onset > amp_ulp_thr:
                    wide_margin_flip_cells.append(
                        {
                            "prompt_id": pid,
                            "batch_size": b,
                            "onset_token_1indexed": onset,
                            "b1_margin_raw": margin_raw_at_onset,
                            "b1_margin_ulp": margin_ulp_at_onset,
                            "prefix_any_expert_set_flip": f_prefix,
                            "onset_step_set_flip_layers": onset_layer_flips,
                        }
                    )

            per_b[b_str] = {
                "diverged": onset is not None,
                "onset_token_1indexed": onset,
                "censored_onset_token": censored_onset,
                "step1_logit_max_abs_diff_vs_b1": s1_raw,
                "step1_logit_diff_ulp_vs_b1": s1_ulp,
                "step1_top16_logit_max_abs_diff_vs_b1": float(
                    b_entry["step1_top16_logit_max_abs_diff_vs_b1"]
                ),
                "b1_margin_raw_at_onset": margin_raw_at_onset,
                "b1_margin_ulp_at_onset": margin_ulp_at_onset,
                "prefill_any_expert_set_flip": f_prefill,
                "prefill_unordered_set_flip_sites": int(rv["prefill_unordered_set_flip_sites"]),
                "shared_decode_unordered_set_flip_sites": int(
                    rv["shared_decode_unordered_set_flip_sites"]
                ),
                "prefix_any_expert_set_flip": f_prefix,
                "onset_step_set_flip_layers": onset_layer_flips,
                "intra_batch_unique_sequences": int(b_entry["intra_batch_unique_sequences"]),
                "divergence_snippet": b_entry.get("divergence_snippet"),
            }

        onset_matrix_rows.append(row_censored)
        diverged_any = len(uncensored_onsets) > 0
        for step_1idx in sorted(flip_steps_set):
            unique_flip_steps_margins_raw.append(b1_margins_raw[step_1idx - 1])
            unique_flip_steps_margins_ulp.append(b1_margins_ulp[step_1idx - 1])

        nonflip_raw = [
            b1_margins_raw[idx] for idx in range(max_tokens) if (idx + 1) not in flip_steps_set
        ]
        nonflip_ulp = [
            b1_margins_ulp[idx] for idx in range(max_tokens) if (idx + 1) not in flip_steps_set
        ]
        if nonflip_raw:
            nonflip_prompt_median_margins_raw.append(float(np.median(nonflip_raw)))
            nonflip_prompt_median_margins_ulp.append(float(np.median(nonflip_ulp)))

        censored_range = float(max(row_censored) - min(row_censored))
        uncensored_range = (
            float(max(uncensored_onsets) - min(uncensored_onsets))
            if uncensored_onsets
            else 0.0
        )
        if diverged_any:
            within_prompt_censored_ranges_diverging.append(censored_range)
            within_prompt_uncensored_ranges_diverging.append(uncensored_range)

        if p_spec.get("source_anchor") and pdata.get("neighbor_content_control") is not None:
            anchor_neighbor_control = pdata["neighbor_content_control"]

        prompt_summaries[pid] = {
            "label": p_spec["label"],
            "prompt_text": p_spec["text"],
            "prompt_token_length": int(pdata["prompt_token_length"]),
            "determinism_passed": p_det_ok,
            "b1_step1_max_abs_logit": float(b1_entry["b1_step1_max_abs_logit"]),
            "b1_step1_vocab_ulp": u1_vocab,
            "diverged_at_any_b": diverged_any,
            "n_diverging_batch_sizes": len(uncensored_onsets),
            "n_unique_completions_across_14_batches": len(unique_sequences),
            "n_prefill_expert_flip_batches": p_prefill_flip_batches,
            "n_prefix_expert_flip_batches": p_prefix_flip_batches,
            "max_step1_logit_diff_ulp": p_max_step1_ulp,
            "min_onset_token": min(uncensored_onsets) if uncensored_onsets else None,
            "max_onset_token_uncensored": max(uncensored_onsets) if uncensored_onsets else None,
            "within_prompt_censored_onset_range_tokens": censored_range,
            "within_prompt_uncensored_onset_range_tokens": uncensored_range,
            "spearman_rho_batch_vs_censored_onset": spearman_rho(
                [float(b) for b in multi_batches], row_censored
            ),
            "b1_median_margin_raw": float(np.median(b1_margins_raw)),
            "b1_median_margin_ulp": float(np.median(b1_margins_ulp)),
            "neighbor_content_control": pdata.get("neighbor_content_control"),
            "batches": per_b,
        }

    # Fidelity checks
    n_diverging_prompts = len(within_prompt_censored_ranges_diverging)
    arch = smoke_data.get("model_architecture", {})
    hw_arch_ok = bool(
        int(smoke_data.get("gpu_compute_major", 0)) >= int(conditions["min_gpu_compute_capability_major"])
        and int(arch.get("num_hidden_layers", 0)) == int(conditions["expected_num_layers"])
        and int(arch.get("num_experts", 0)) == int(conditions["expected_num_experts"])
        and int(arch.get("num_experts_per_tok", 0)) == int(conditions["expected_top_k"])
    )
    hook_ok = bool(
        smoke_data.get("hook_noninterference_verified", False)
        and smoke_data.get("kv_loop_matches_hf_generate", False)
    )
    mm_ok = bool(
        float(smoke_data["torch_mm_fp32_max_abs_diff"]) > 0.0
        and float(smoke_data["torch_mm_bf16_max_abs_diff"]) > 0.0
    )
    signal_ok = n_diverging_prompts >= int(decision["min_diverging_prompts"])
    fidelity_passed = bool(hw_arch_ok and hook_ok and all_run_to_run_exact and mm_ok and signal_ok)

    # Primary hypothesis gates G1, G2 (G2a / G2b), G3 (G3a / G3b)
    n_cells_total = len(inputs["prompts"]) * len(multi_batches)
    n_prefill_noflip_cells = n_cells_total - n_prefill_flip_cells

    max_step1_raw = float(max(all_step1_raw))
    max_step1_ulp = float(max(all_step1_ulp))
    median_step1_ulp = float(np.median(all_step1_ulp))
    max_flip_margin_raw = float(max(diverged_flip_margins_raw)) if diverged_flip_margins_raw else 0.0
    max_flip_margin_ulp = float(max(diverged_flip_margins_ulp)) if diverged_flip_margins_ulp else 0.0
    median_flip_margin_raw = (
        float(np.median(diverged_flip_margins_raw)) if diverged_flip_margins_raw else 0.0
    )
    median_flip_margin_ulp = (
        float(np.median(diverged_flip_margins_ulp)) if diverged_flip_margins_ulp else 0.0
    )

    med_pref_flip_s1_ulp = (
        float(np.median(prefill_flip_step1_ulp)) if prefill_flip_step1_ulp else None
    )
    med_pref_noflip_s1_ulp = (
        float(np.median(prefill_noflip_step1_ulp)) if prefill_noflip_step1_ulp else None
    )

    g1_active_flips = n_prefix_flip_cells >= 1
    g2a_step1_amp = max_step1_ulp > amp_ulp_thr
    g2b_margin_amp = max_flip_margin_ulp > amp_ulp_thr
    g2_macroscopic_amp = bool(g2a_step1_amp or g2b_margin_amp)

    if not g2a_step1_amp or n_prefill_flip_cells == 0:
        g3a_prefill_attr = False
    elif n_prefill_noflip_cells == 0:
        g3a_prefill_attr = bool(med_pref_flip_s1_ulp is not None and med_pref_flip_s1_ulp > amp_ulp_thr)
    else:
        assert med_pref_flip_s1_ulp is not None and med_pref_noflip_s1_ulp is not None
        g3a_prefill_attr = bool(
            med_pref_flip_s1_ulp >= min_pref_ratio * med_pref_noflip_s1_ulp
            and (med_pref_flip_s1_ulp - med_pref_noflip_s1_ulp) >= min_pref_delta
        )

    n_wide_flips = len(wide_margin_flip_cells)
    n_wide_flips_with_prefix_flip = sum(
        1 for c in wide_margin_flip_cells if c["prefix_any_expert_set_flip"]
    )
    g3b_onset_attr = bool(
        g2b_margin_amp and n_wide_flips >= 1 and n_wide_flips_with_prefix_flip == n_wide_flips
    )
    g3_causal_attr = bool(g3a_prefill_attr or g3b_onset_attr)

    if not fidelity_passed:
        verdict = "inconclusive"
        reason = "method-fidelity or minimum-signal gate failed"
    elif g1_active_flips and g2_macroscopic_amp and g3_causal_attr:
        verdict = "supported"
        reason = (
            "internal MoE top-8 expert-set flips occurred on identical prefixes and amplified "
            "logit drift / flipped margins above 8.0 bfloat16 ulps (>2x the dense ceiling) "
            "with positive internal-control attribution"
        )
    else:
        verdict = "falsified"
        failed = []
        if not g1_active_flips:
            failed.append("G1 failed (zero prefix expert-set flips across all 104 cells)")
        if not g2_macroscopic_amp:
            failed.append(
                f"G2 failed (max step-1 drift {max_step1_ulp:.2f} ulps and max flipped margin "
                f"{max_flip_margin_ulp:.2f} ulps both stayed <= {amp_ulp_thr:.1f} ulps)"
            )
        if g1_active_flips and g2_macroscopic_amp and not g3_causal_attr:
            failed.append("G3 failed (>8.0-ulp drift was not attributable to prefix expert-set flips)")
        reason = "; ".join(failed)

    full_matrix = np.asarray(onset_matrix_rows, dtype=float)
    anova_all = two_way_variance_decomposition(full_matrix)

    batch_curve = {}
    for col_idx, b in enumerate(multi_batches):
        b_str = str(b)
        col = full_matrix[:, col_idx]
        uncens = [float(v) for v in col if v <= max_tokens]
        s1_r = step1_raw_by_b[b_str]
        s1_u = step1_ulp_by_b[b_str]
        batch_curve[b_str] = {
            "n_prompts_diverged": len(uncens),
            "mean_censored_onset_tokens": float(np.mean(col)),
            "median_censored_onset_tokens": float(np.median(col)),
            "n_prompts_prefill_expert_flip": prefill_flip_count_by_b[b_str],
            "n_prompts_prefix_expert_flip": prefix_flip_count_by_b[b_str],
            "mean_step1_logit_diff_raw": float(np.mean(s1_r)),
            "max_step1_logit_diff_raw": float(np.max(s1_r)),
            "mean_step1_logit_diff_ulp": float(np.mean(s1_u)),
            "max_step1_logit_diff_ulp": float(np.max(s1_u)),
        }

    unique_counts = [
        p["n_unique_completions_across_14_batches"] for p in prompt_summaries.values()
    ]

    return {
        "schema_version": 1,
        "experiment": inputs["experiment"],
        "generated_at": generated_at,
        "provenance": {
            "inputs": {"path": repository_path(INPUTS_PATH), "sha256": sha256(INPUTS_PATH)},
            "preregistration": {"path": repository_path(PREREG_PATH), "sha256": sha256(PREREG_PATH)},
            "run_artifacts": run_artifacts,
        },
        "protocol": {
            "conditions": conditions,
            "dense_reference": inputs["dense_reference"],
            "decision": decision,
        },
        "smoke_and_mm_check": smoke_data,
        "summary": {
            "n_prompts_total": len(inputs["prompts"]),
            "n_cells_multi_batch": n_cells_total,
            "n_diverging_prompts": n_diverging_prompts,
            "n_diverged_cells": n_diverged_cells,
            "n_prefill_expert_flip_cells": n_prefill_flip_cells,
            "n_prefill_expert_noflip_cells": n_prefill_noflip_cells,
            "n_prefix_expert_flip_cells": n_prefix_flip_cells,
            "n_diverged_cells_with_prefix_expert_flip": n_diverged_cells_with_prefix_flip,
            "n_diverged_cells_with_onset_step_expert_flip": n_diverged_cells_with_onset_step_flip,
            "total_prefill_unordered_set_flip_sites": total_prefill_set_flip_sites,
            "total_prefill_rank_only_swap_sites": total_prefill_rank_only_sites,
            "total_shared_decode_unordered_set_flip_sites": total_shared_decode_set_flip_sites,
            "total_shared_decode_rank_only_swap_sites": total_shared_decode_rank_only_sites,
            "max_step1_logit_diff_raw": max_step1_raw,
            "max_step1_logit_diff_ulp": max_step1_ulp,
            "median_step1_logit_diff_ulp": median_step1_ulp,
            "median_prefill_flip_step1_ulp": med_pref_flip_s1_ulp,
            "median_prefill_noflip_step1_ulp": med_pref_noflip_s1_ulp,
            "max_b1_margin_at_diverged_cells_raw": max_flip_margin_raw,
            "max_b1_margin_at_diverged_cells_ulp": max_flip_margin_ulp,
            "median_b1_margin_at_diverged_cells_raw": median_flip_margin_raw,
            "median_b1_margin_at_diverged_cells_ulp": median_flip_margin_ulp,
            "median_diverged_margin_ulp_with_prefix_flip": (
                float(np.median(diverged_with_prefix_flip_margins_ulp))
                if diverged_with_prefix_flip_margins_ulp
                else None
            ),
            "median_diverged_margin_ulp_without_prefix_flip": (
                float(np.median(diverged_without_prefix_flip_margins_ulp))
                if diverged_without_prefix_flip_margins_ulp
                else None
            ),
            "max_b1_margin_unique_flip_steps_raw": (
                float(max(unique_flip_steps_margins_raw)) if unique_flip_steps_margins_raw else 0.0
            ),
            "max_b1_margin_unique_flip_steps_ulp": (
                float(max(unique_flip_steps_margins_ulp)) if unique_flip_steps_margins_ulp else 0.0
            ),
            "median_b1_margin_nonflip_steps_raw": (
                float(np.median(nonflip_prompt_median_margins_raw))
                if nonflip_prompt_median_margins_raw
                else None
            ),
            "median_b1_margin_nonflip_steps_ulp": (
                float(np.median(nonflip_prompt_median_margins_ulp))
                if nonflip_prompt_median_margins_ulp
                else None
            ),
            "n_wide_margin_flips_gt_8ulp": n_wide_flips,
            "n_wide_margin_flips_with_prefix_expert_flip": n_wide_flips_with_prefix_flip,
            "wide_margin_flip_cells": wide_margin_flip_cells,
            "router_boundary_anatomy": {
                "b1_prefill_median_margin_8_9": float(np.median(b1_prefill_median_m89_all)),
                "b1_prefill_median_weight_8": float(np.median(b1_prefill_median_w8_all)),
                "flipped_prefill_sites_max_b1_margin_8_9": (
                    float(max(flipped_prefill_site_max_m89))
                    if flipped_prefill_site_max_m89
                    else None
                ),
                "flipped_prefill_sites_median_b1_margin_8_9": (
                    float(np.median(flipped_prefill_site_med_m89))
                    if flipped_prefill_site_med_m89
                    else None
                ),
                "flipped_decode_sites_max_b1_margin_8_9": (
                    float(max(flipped_decode_site_max_m89))
                    if flipped_decode_site_max_m89
                    else None
                ),
                "flipped_decode_sites_median_b1_margin_8_9": (
                    float(np.median(flipped_decode_site_med_m89))
                    if flipped_decode_site_med_m89
                    else None
                ),
            },
            "median_within_prompt_censored_range_tokens": (
                float(np.median(within_prompt_censored_ranges_diverging))
                if within_prompt_censored_ranges_diverging
                else 0.0
            ),
            "median_within_prompt_uncensored_range_tokens": (
                float(np.median(within_prompt_uncensored_ranges_diverging))
                if within_prompt_uncensored_ranges_diverging
                else 0.0
            ),
            "min_unique_completions_per_prompt": int(min(unique_counts)),
            "max_unique_completions_per_prompt": int(max(unique_counts)),
            "median_unique_completions_per_prompt": float(np.median(unique_counts)),
            "all_intra_batch_rows_identical": all_intra_batch_identical,
            "two_way_anova_all_prompts": anova_all,
            "anchor_neighbor_content_control": anchor_neighbor_control,
            "gates": {
                "g1_active_prefix_expert_flips": g1_active_flips,
                "g2a_step1_ulp_gt_8": g2a_step1_amp,
                "g2b_flip_margin_ulp_gt_8": g2b_margin_amp,
                "g2_macroscopic_amplification": g2_macroscopic_amp,
                "g3a_prefill_internal_control": g3a_prefill_attr,
                "g3b_onset_internal_control": g3b_onset_attr,
                "g3_causal_attribution": g3_causal_attr,
            },
        },
        "batch_size_curve": batch_curve,
        "prompts": prompt_summaries,
        "fidelity": {
            "hardware_and_architecture_verified": hw_arch_ok,
            "hook_noninterference_and_kv_equivalence_verified": hook_ok,
            "all_run_to_run_deterministic": all_run_to_run_exact,
            "matmul_noninvariance_verified": mm_ok,
            "minimum_signal_prompts_met": signal_ok,
            "passed": fidelity_passed,
        },
        "verdict": {
            "value": verdict,
            "reason": reason,
            "hypothesis_supported": verdict == "supported",
            "hypothesis_falsified": verdict == "falsified",
            "result_inconclusive": verdict == "inconclusive",
        },
    }


def rounded(value, significant: int = 10):
    if isinstance(value, bool) or not isinstance(value, float):
        if isinstance(value, dict):
            return {k: rounded(v, significant) for k, v in value.items()}
        if isinstance(value, list):
            return [rounded(v, significant) for v in value]
        return value
    if value == 0.0 or not math.isfinite(value):
        return value
    if abs(value) < 1.0e-12:
        return 0.0
    return float(f"{value:.{significant}g}")


def serialized(payload: dict) -> str:
    return json.dumps(rounded(payload), indent=2, sort_keys=False, allow_nan=False) + "\n"


def run_self_test(inputs: dict) -> None:
    """Verify ULP math and all verdict branches (supported, falsified, inconclusive) on synthetic runs."""
    assert bf16_ulp(16.0) == 0.125
    assert bf16_ulp(31.875) == 0.125
    assert bf16_ulp(32.0) == 0.25
    assert bf16_ulp(8.5) == 0.0625

    conditions = inputs["conditions"]
    max_tokens = int(conditions["max_new_tokens"])
    batch_sizes = conditions["batch_sizes"]

    def write_synthetic_scenario(
        tmp_runs: Path,
        step1_flip_diff: float,
        step1_noflip_diff: float,
        flip_margin: float,
        has_expert_flips: bool,
        hook_ok: bool = True,
    ) -> dict:
        tmp_runs.mkdir(parents=True, exist_ok=True)
        smoke = {
            "gpu_name": "Synthetic L4",
            "gpu_compute_major": 8,
            "model_architecture": {
                "num_hidden_layers": 16,
                "num_experts": 64,
                "num_experts_per_tok": 8,
            },
            "torch_mm_fp32_max_abs_diff": 100.0,
            "torch_mm_bf16_max_abs_diff": 1024.0,
            "hook_noninterference_verified": hook_ok,
            "kv_loop_matches_hf_generate": True,
        }
        (tmp_runs / "smoke_and_mm_check.json").write_text(json.dumps(smoke), encoding="utf-8")

        base_tokens = [100 + (i % 50) for i in range(max_tokens)]
        for p_idx, p_spec in enumerate(inputs["prompts"]):
            t1_logits = [20.0] * max_tokens  # ulp(20.0) = 0.125
            t2_logits = [14.0] * max_tokens
            onset_step = 20 + p_idx
            t2_logits[onset_step - 1] = 20.0 - flip_margin

            batches = {
                "1": {
                    "batch_size": 1,
                    "intra_batch_unique_sequences": 1,
                    "step1_logit_max_abs_diff_vs_b1": 0.0,
                    "step1_top16_logit_max_abs_diff_vs_b1": 0.0,
                    "onset_token_1indexed": None,
                    "slot0_token_ids": base_tokens,
                    "b1_step1_max_abs_logit": 20.0,
                    "slot0_top1_logits": t1_logits,
                    "slot0_top2_logits": t2_logits,
                    "b1_router_summary": {
                        "prefill_median_margin_8_9": 0.5,
                        "prefill_median_weight_8": 0.05,
                    },
                }
            }
            for b in batch_sizes[1:]:
                is_flip_cell = has_expert_flips and (b % 3 == 0)
                toks = list(base_tokens)
                toks[onset_step - 1] = 999
                batches[str(b)] = {
                    "batch_size": b,
                    "intra_batch_unique_sequences": 1,
                    "step1_logit_max_abs_diff_vs_b1": (
                        step1_flip_diff if is_flip_cell else step1_noflip_diff
                    ),
                    "step1_top16_logit_max_abs_diff_vs_b1": 0.25,
                    "onset_token_1indexed": onset_step,
                    "slot0_token_ids": toks,
                    "router_vs_b1": {
                        "prefill_any_expert_set_flip": is_flip_cell,
                        "prefill_unordered_set_flip_sites": 2 if is_flip_cell else 0,
                        "prefill_rank_only_swap_sites": 0,
                        "prefill_flipped_sites_max_b1_margin_8_9": 0.125 if is_flip_cell else None,
                        "prefill_flipped_sites_median_b1_margin_8_9": 0.125 if is_flip_cell else None,
                        "shared_decode_unordered_set_flip_sites": 1 if has_expert_flips else 0,
                        "shared_decode_rank_only_swap_sites": 0,
                        "decode_flipped_sites_max_b1_margin_8_9": 0.125 if has_expert_flips else None,
                        "decode_flipped_sites_median_b1_margin_8_9": 0.125 if has_expert_flips else None,
                        "onset_step_set_flip_layers": [3] if has_expert_flips else [],
                        "prefix_any_expert_set_flip": has_expert_flips,
                    },
                }
            pdata = {
                "prompt_id": p_spec["id"],
                "prompt_token_length": 15,
                "determinism_checks": {
                    "1": {"token_mismatches": 0, "step1_logit_max_abs_diff": 0.0, "router_indices_exact_match": True},
                    "32": {"token_mismatches": 0, "step1_logit_max_abs_diff": 0.0, "router_indices_exact_match": True},
                },
                "neighbor_content_control": None,
                "batches": batches,
            }
            (tmp_runs / f"{p_spec['id']}.json").write_text(json.dumps(pdata), encoding="utf-8")
        return build_results(inputs, "2026-11-28T00:00:00Z", runs_dir=tmp_runs)

    with tempfile.TemporaryDirectory() as tmp:
        root_tmp = Path(tmp)
        # 1. Supported via prefill amplification (16 ulps vs 2 ulps)
        r_sup = write_synthetic_scenario(
            root_tmp / "sup",
            step1_flip_diff=2.0,    # 16 ulps at ulp=0.125
            step1_noflip_diff=0.25, # 2 ulps
            flip_margin=0.25,       # 2 ulps
            has_expert_flips=True,
        )
        assert r_sup["verdict"]["value"] == "supported", r_sup["verdict"]

        # 2. Falsified when drift stays <= 8 ulps (dense regime) even with expert flips
        r_fal = write_synthetic_scenario(
            root_tmp / "fal",
            step1_flip_diff=0.5,    # 4 ulps
            step1_noflip_diff=0.25, # 2 ulps
            flip_margin=0.5,        # 4 ulps
            has_expert_flips=True,
        )
        assert r_fal["verdict"]["value"] == "falsified", r_fal["verdict"]

        # 3. Falsified when >8 ulp drift occurs with zero expert flips (G1/G3 fail)
        r_noattr = write_synthetic_scenario(
            root_tmp / "noattr",
            step1_flip_diff=2.0,
            step1_noflip_diff=2.0,  # 16 ulps with no expert flips!
            flip_margin=0.25,
            has_expert_flips=False,
        )
        assert r_noattr["verdict"]["value"] == "falsified", r_noattr["verdict"]

        # 4. Inconclusive when hook non-interference fails
        r_inc = write_synthetic_scenario(
            root_tmp / "inc",
            step1_flip_diff=2.0,
            step1_noflip_diff=0.25,
            flip_margin=0.25,
            has_expert_flips=True,
            hook_ok=False,
        )
        assert r_inc["verdict"]["value"] == "inconclusive", r_inc["verdict"]

        # 5. Serialization idempotence check
        s1 = serialized(r_sup)
        s2 = serialized(json.loads(s1))
        assert s1 == s2

    print("Self-test passed: ULP math, G1/G2/G3 gates, and JSON canonicalization verified.")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--preflight", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--analyze", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if sum((args.preflight, args.self_test, args.analyze, args.check)) > 1:
        parser.error("--preflight, --self-test, --analyze, and --check are mutually exclusive")

    inputs = load_inputs()
    if args.preflight:
        print(serialized(preflight_check(inputs)), end="")
        return 0

    if args.self_test:
        run_self_test(inputs)
        return 0

    if args.check:
        if not RESULTS_PATH.is_file():
            raise FileNotFoundError(f"{RESULTS_PATH} does not exist yet")
        existing = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        expected = serialized(build_results(inputs, existing["generated_at"]))
        actual = RESULTS_PATH.read_text(encoding="utf-8")
        if expected != actual:
            print(f"{repository_path(RESULTS_PATH)} is stale", file=sys.stderr)
            return 1
        print(f"{repository_path(RESULTS_PATH)} is internally consistent")
        return 0

    generated_at = (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
    RESULTS_PATH.write_text(
        serialized(build_results(inputs, generated_at)), encoding="utf-8"
    )
    print(f"wrote {repository_path(RESULTS_PATH)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
