#!/usr/bin/env python3
"""Google Colab GPU runner for MoE top-k routing amplification vs. batch size.

Sweeps `B in {1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128}` on sparse
`allenai/OLMoE-1B-7B-0125-Instruct` (16 layers, 64 experts, top-8 routing) in
native `bfloat16` across 8 prompts (256 greedy tokens), attaching read-only
forward hooks to every MoE router module (`layer.mlp.gate`) to record exact
expert-set flips and checkpointing each prompt immediately to Google Drive.

Usage on Colab:
    python3 research/moe-routing-amplification/run_colab_moe_divergence.py --smoke-test \
        --checkpoint-dir /content/drive/MyDrive/pvjohnston-colab/moe-routing-amplification
    python3 research/moe-routing-amplification/run_colab_moe_divergence.py \
        --checkpoint-dir /content/drive/MyDrive/pvjohnston-colab/moe-routing-amplification
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import importlib.metadata
import inspect
import json
import math
import platform
import shutil
import subprocess
import sys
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


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def bf16_ulp(value: float) -> float:
    ax = abs(float(value))
    if ax == 0.0 or not math.isfinite(ax):
        return 2.0 ** -133
    _, exp = math.frexp(ax)
    return math.ldexp(1.0, max(exp - 8, -133))


def shell_capture(cmd: list[str]) -> str:
    try:
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False
        )
        return res.stdout.strip()
    except Exception as exc:  # noqa: BLE001
        return f"unavailable: {exc}"


def pkg_ver(name: str) -> str:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return "not-installed"


class RouterRecorder:
    """Read-only PyTorch forward-hook recorder for slot 0 MoE routing across all layers."""

    def __init__(self, model, num_layers: int, num_experts: int, top_k: int, norm_topk_prob: bool):
        self.model = model
        self.num_layers = num_layers
        self.num_experts = num_experts
        self.top_k = top_k
        self.norm_topk_prob = norm_topk_prob
        self.handles: list = []
        self.recording: bool = False
        self.is_prefill: bool = False
        self.seq_len: int = 1
        self.batch_size: int = 1
        self.captured_native_router_logits: bool = False

        self._prefill_indices: list = []
        self._prefill_margins: list = []
        self._prefill_w8: list = []
        self._prefill_logits: list = []

        self._step_indices: list = []
        self._step_margins: list = []
        self._step_w8: list = []

        self._decode_indices_steps: list = []
        self._decode_margins_steps: list = []
        self._decode_w8_steps: list = []

    def _find_gate_module(self, layer):
        mlp = getattr(layer, "mlp", None) or getattr(layer, "block_sparse_moe", None)
        if mlp is None:
            raise RuntimeError(f"Could not find MoE MLP block on decoder layer {type(layer)}")
        gate = getattr(mlp, "gate", None) or getattr(mlp, "router", None)
        if gate is None:
            raise RuntimeError(f"Could not find router/gate module on {type(mlp)}")
        return gate

    def attach_hooks(self) -> None:
        if self.handles:
            return
        layers = self.model.model.layers
        if len(layers) != self.num_layers:
            raise RuntimeError(f"Expected {self.num_layers} layers, got {len(layers)}")
        for layer_idx, layer in enumerate(layers):
            gate = self._find_gate_module(layer)
            handle = gate.register_forward_hook(self._make_hook(layer_idx))
            self.handles.append(handle)

    def remove_hooks(self) -> None:
        for handle in self.handles:
            handle.remove()
        self.handles.clear()

    def start_run(self, batch_size: int, prompt_len: int) -> None:
        self.recording = True
        self.batch_size = batch_size
        self._prefill_indices = [None] * self.num_layers
        self._prefill_margins = [None] * self.num_layers
        self._prefill_w8 = [None] * self.num_layers
        self._prefill_logits = [None] * self.num_layers
        self._decode_indices_steps = []
        self._decode_margins_steps = []
        self._decode_w8_steps = []

    def begin_forward(self, is_prefill: bool, seq_len: int) -> None:
        self.is_prefill = is_prefill
        self.seq_len = seq_len
        if not is_prefill:
            self._step_indices = [None] * self.num_layers
            self._step_margins = [None] * self.num_layers
            self._step_w8 = [None] * self.num_layers

    def end_forward(self) -> None:
        import torch

        if not self.is_prefill:
            self._decode_indices_steps.append(torch.stack(self._step_indices, dim=0))
            self._decode_margins_steps.append(torch.stack(self._step_margins, dim=0))
            self._decode_w8_steps.append(torch.stack(self._step_w8, dim=0))

    def finish_run_cpu(self) -> dict[str, np.ndarray]:
        import torch

        self.recording = False
        prefill_indices = torch.stack(self._prefill_indices, dim=0).cpu().numpy()
        prefill_margins = torch.stack(self._prefill_margins, dim=0).cpu().numpy()
        prefill_w8 = torch.stack(self._prefill_w8, dim=0).cpu().numpy()
        prefill_logits = torch.stack(self._prefill_logits, dim=0).cpu().numpy()

        if self._decode_indices_steps:
            decode_indices = torch.stack(self._decode_indices_steps, dim=0).cpu().numpy()
            decode_margins = torch.stack(self._decode_margins_steps, dim=0).cpu().numpy()
            decode_w8 = torch.stack(self._decode_w8_steps, dim=0).cpu().numpy()
        else:
            decode_indices = np.zeros((0, self.num_layers, self.top_k), dtype=np.int16)
            decode_margins = np.zeros((0, self.num_layers), dtype=np.float32)
            decode_w8 = np.zeros((0, self.num_layers), dtype=np.float32)

        self._prefill_indices.clear()
        self._prefill_margins.clear()
        self._prefill_w8.clear()
        self._prefill_logits.clear()
        self._decode_indices_steps.clear()
        self._decode_margins_steps.clear()
        self._decode_w8_steps.clear()

        return {
            "prefill_indices": prefill_indices,
            "prefill_margins_8_9": prefill_margins,
            "prefill_weights_8": prefill_w8,
            "prefill_router_logits": prefill_logits,
            "decode_indices": decode_indices,
            "decode_margins_8_9": decode_margins,
            "decode_weights_8": decode_w8,
        }

    def _make_hook(self, layer_idx: int):
        import torch
        import torch.nn.functional as F

        def hook(module, args, output):
            if not self.recording:
                return
            expected_rows = self.batch_size * self.seq_len
            router_logits_t = None
            router_scores_t = None
            router_indices_t = None

            if isinstance(output, torch.Tensor):
                router_logits_t = output
                self.captured_native_router_logits = True
            elif isinstance(output, (tuple, list)):
                for item in output:
                    if not isinstance(item, torch.Tensor):
                        continue
                    if item.dtype in (torch.int64, torch.int32, torch.int16, torch.uint8):
                        if item.shape[-1] == self.top_k:
                            router_indices_t = item
                    elif item.is_floating_point():
                        if item.shape[-1] == self.num_experts and router_logits_t is None:
                            router_logits_t = item
                            self.captured_native_router_logits = True
                        elif item.shape[-1] == self.top_k and router_scores_t is None:
                            router_scores_t = item

            if router_logits_t is None:
                hidden_in = args[0].detach().reshape(-1, module.weight.shape[-1])
                router_logits_t = F.linear(hidden_in, module.weight.detach())

            if router_logits_t.shape[0] != expected_rows:
                raise RuntimeError(
                    f"Layer {layer_idx} router rows {router_logits_t.shape[0]} != expected {expected_rows}"
                )

            # Slice slot 0 rows [0 .. seq_len - 1] without touching computation graph
            s0_logits_f32 = router_logits_t.detach()[: self.seq_len].to(torch.float32)

            if router_indices_t is not None and router_scores_t is not None:
                s0_indices = router_indices_t.detach()[: self.seq_len].to(torch.int16)
                s0_scores = router_scores_t.detach()[: self.seq_len].to(torch.float32)
            else:
                probs = F.softmax(s0_logits_f32, dim=-1, dtype=torch.float32)
                s0_scores, s0_idx_i64 = torch.topk(probs, k=self.top_k, dim=-1)
                if self.norm_topk_prob:
                    s0_scores = s0_scores / s0_scores.sum(dim=-1, keepdim=True)
                s0_indices = (
                    router_indices_t.detach()[: self.seq_len].to(torch.int16)
                    if router_indices_t is not None
                    else s0_idx_i64.to(torch.int16)
                )

            top_kp1_vals, _ = torch.topk(s0_logits_f32, k=self.top_k + 1, dim=-1)
            margin_8_9 = top_kp1_vals[:, self.top_k - 1] - top_kp1_vals[:, self.top_k]
            weight_8 = s0_scores[:, self.top_k - 1]

            if self.is_prefill:
                self._prefill_indices[layer_idx] = s0_indices
                self._prefill_margins[layer_idx] = margin_8_9
                self._prefill_w8[layer_idx] = weight_8
                self._prefill_logits[layer_idx] = s0_logits_f32
            else:
                self._step_indices[layer_idx] = s0_indices[0]
                self._step_margins[layer_idx] = margin_8_9[0]
                self._step_w8[layer_idx] = weight_8[0]

        return hook


def verify_gpu_requirements(conditions: dict) -> dict:
    import torch

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA GPU is not available. Select an L4 or A100 GPU runtime in Colab.")
    props = torch.cuda.get_device_properties(0)
    total_mib = round(props.total_memory / (1024 * 1024), 1)
    min_major = int(conditions["min_gpu_compute_capability_major"])
    min_mib = float(conditions["min_gpu_memory_mib"])
    if props.major < min_major or total_mib < min_mib:
        raise RuntimeError(
            f"Detected GPU '{props.name}' (SM {props.major}.{props.minor}, {total_mib:.0f} MiB VRAM), "
            f"which does not meet requirements (SM >= {min_major}.0 for native bfloat16 Tensor Cores "
            f"and >= {min_mib:.0f} MiB VRAM for OLMoE-1B-7B at B=128). "
            f"Switch Colab runtime to L4 (24 GB) or A100."
        )
    return {
        "gpu_name": props.name,
        "gpu_compute_capability": f"{props.major}.{props.minor}",
        "gpu_compute_major": int(props.major),
        "gpu_multi_processor_count": int(props.multi_processor_count),
        "gpu_total_memory_mib": total_mib,
    }


def record_environment(
    model_id: str,
    model_commit: str | None,
    attn_impl: str | None,
    experts_impl: str | None,
    model_arch_info: dict,
    checkpoint_dir: Path | None,
) -> Path:
    import torch

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    props = torch.cuda.get_device_properties(0)
    env_info = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "machine": platform.machine(),
        "git_head": shell_capture(["git", "-C", str(ROOT), "rev-parse", "HEAD"]),
        "gpu_name": props.name,
        "gpu_compute_capability": f"{props.major}.{props.minor}",
        "gpu_multi_processor_count": int(props.multi_processor_count),
        "gpu_total_memory_mib": round(props.total_memory / (1024 * 1024), 1),
        "cuda_runtime_version": torch.version.cuda,
        "cudnn_version": torch.backends.cudnn.version(),
        "torch_backends": {
            "matmul_allow_tf32": bool(torch.backends.cuda.matmul.allow_tf32),
            "cudnn_allow_tf32": bool(torch.backends.cudnn.allow_tf32),
            "flash_sdp_enabled": bool(torch.backends.cuda.flash_sdp_enabled()),
            "mem_efficient_sdp_enabled": bool(torch.backends.cuda.mem_efficient_sdp_enabled()),
            "math_sdp_enabled": bool(torch.backends.cuda.math_sdp_enabled()),
        },
        "model_id": model_id,
        "model_hub_commit_sha": model_commit,
        "attn_implementation": attn_impl,
        "experts_implementation": experts_impl,
        "model_architecture": model_arch_info,
        "nvidia_smi": shell_capture(["nvidia-smi"]),
        "lscpu": shell_capture(["lscpu"]),
        "packages": {
            p: pkg_ver(p)
            for p in ("torch", "transformers", "accelerate", "tokenizers", "safetensors", "numpy")
        },
        "frozen_sha256": {
            "PREREGISTRATION.md": sha256(PREREG_PATH),
            "inputs.json": sha256(INPUTS_PATH),
            "run_colab_moe_divergence.py": sha256(Path(__file__).resolve()),
            "analyze_moe_divergence.py": sha256(HERE / "analyze_moe_divergence.py"),
        },
    }
    out_path = RUNS_DIR / "environment_colab.json"
    out_path.write_text(json.dumps(env_info, indent=2) + "\n", encoding="utf-8")
    if checkpoint_dir is not None:
        checkpoint_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(out_path, checkpoint_dir / "environment_colab.json")
    return out_path


def run_mm_noninvariance_check(b_dim: int, d_dim: int) -> dict:
    import torch

    res = {}
    for label, dtype in (("fp32", torch.float32), ("bf16", torch.bfloat16)):
        a = (
            torch.linspace(-1000.0, 1000.0, b_dim * d_dim, device="cuda", dtype=torch.float32)
            .reshape(b_dim, d_dim)
            .to(dtype)
        )
        b = (
            torch.linspace(-1000.0, 1000.0, d_dim * d_dim, device="cuda", dtype=torch.float32)
            .reshape(d_dim, d_dim)
            .to(dtype)
        )
        out1 = torch.mm(a[:1], b)
        out2 = torch.mm(a, b)[:1]
        out1_rep = torch.mm(a[:1], b)
        max_diff = float((out1.float() - out2.float()).abs().max().item())
        rep_diff = float((out1.float() - out1_rep.float()).abs().max().item())
        res[f"torch_mm_{label}_max_abs_diff"] = max_diff
        res[f"torch_mm_{label}_repeat_diff"] = rep_diff
        del a, b, out1, out2, out1_rep
    torch.cuda.empty_cache()
    return res


def load_model_and_tokenizer(model_id: str, conditions: dict):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(model_id)
    try:
        model = AutoModelForCausalLM.from_pretrained(
            model_id,
            dtype=torch.bfloat16,
            device_map="cuda",
        )
    except TypeError:
        model = AutoModelForCausalLM.from_pretrained(
            model_id,
            torch_dtype=torch.bfloat16,
            device_map="cuda",
        )
    model.eval()

    cfg = model.config
    num_layers = int(cfg.num_hidden_layers)
    num_experts = int(getattr(cfg, "num_experts", getattr(cfg, "num_local_experts", 0)))
    top_k = int(cfg.num_experts_per_tok)
    norm_topk_prob = bool(getattr(cfg, "norm_topk_prob", True))

    if (
        num_layers != int(conditions["expected_num_layers"])
        or num_experts != int(conditions["expected_num_experts"])
        or top_k != int(conditions["expected_top_k"])
    ):
        raise RuntimeError(
            f"Model architecture mismatch: got layers={num_layers}, experts={num_experts}, top_k={top_k}"
        )

    commit_sha = getattr(cfg, "_commit_hash", None)
    attn_impl = getattr(cfg, "_attn_implementation", None)
    experts_impl = getattr(cfg, "_experts_implementation", getattr(cfg, "experts_implementation", None))

    sig_params = inspect.signature(model.forward).parameters
    cache_kw_name = "cache" if "cache" in sig_params else "past_key_values"
    supports_cache_position = "cache_position" in sig_params
    if "logits_to_keep" in sig_params:
        logits_keep_kw = {"logits_to_keep": 1}
    elif "num_logits_to_keep" in sig_params:
        logits_keep_kw = {"num_logits_to_keep": 1}
    else:
        logits_keep_kw = {}

    decode_cfg = {
        "cache_kw_name": cache_kw_name,
        "supports_cache_position": supports_cache_position,
        "logits_keep_kw": logits_keep_kw,
    }

    arch_info = {
        "num_hidden_layers": num_layers,
        "num_experts": num_experts,
        "num_experts_per_tok": top_k,
        "norm_topk_prob": norm_topk_prob,
        "hidden_size": int(cfg.hidden_size),
        "intermediate_size": int(cfg.intermediate_size),
        "vocab_size": int(cfg.vocab_size),
    }

    recorder = RouterRecorder(
        model=model,
        num_layers=num_layers,
        num_experts=num_experts,
        top_k=top_k,
        norm_topk_prob=norm_topk_prob,
    )
    recorder.attach_hooks()
    return model, tokenizer, recorder, commit_sha, attn_impl, experts_impl, decode_cfg, arch_info


def greedy_decode_batch(
    model,
    input_ids,
    max_new_tokens: int,
    decode_cfg: dict,
    recorder: RouterRecorder | None = None,
    pass_ones_attention_mask: bool = False,
):
    import torch
    from transformers import DynamicCache

    cache_kw_name = decode_cfg["cache_kw_name"]
    supports_cache_position = decode_cfg["supports_cache_position"]
    logits_keep_kw = decode_cfg["logits_keep_kw"]

    with torch.inference_mode():
        b_size = int(input_ids.shape[0])
        prompt_len = int(input_ids.shape[1])
        generated = torch.empty((b_size, max_new_tokens), dtype=torch.long, device=input_ids.device)
        top2_vals_steps = []
        top2_idx_steps = []

        kv_cache = DynamicCache()
        fwd_kwargs = {"use_cache": True, cache_kw_name: kv_cache, **logits_keep_kw}
        if supports_cache_position:
            fwd_kwargs["cache_position"] = torch.arange(
                prompt_len, device=input_ids.device, dtype=torch.long
            )
        if pass_ones_attention_mask:
            fwd_kwargs["attention_mask"] = torch.ones(
                (b_size, prompt_len), device=input_ids.device, dtype=torch.long
            )

        if recorder is not None:
            recorder.start_run(batch_size=b_size, prompt_len=prompt_len)
            recorder.begin_forward(is_prefill=True, seq_len=prompt_len)

        out = model(input_ids=input_ids, **fwd_kwargs)
        if recorder is not None:
            recorder.end_forward()

        kv_cache = out["cache"] if "cache" in out else out.past_key_values
        next_logits = out.logits[:, -1, :]
        step1_slot0_f32 = next_logits[0].detach().to(torch.float32).cpu()

        t2_v, t2_i = torch.topk(next_logits[0], k=2, dim=-1)
        top2_vals_steps.append(t2_v)
        top2_idx_steps.append(t2_i)

        next_tokens = torch.argmax(next_logits, dim=-1, keepdim=True)
        generated[:, 0] = next_tokens[:, 0]

        for step in range(1, max_new_tokens):
            if recorder is not None:
                recorder.begin_forward(is_prefill=False, seq_len=1)
            step_kwargs = {"use_cache": True, cache_kw_name: kv_cache, **logits_keep_kw}
            if supports_cache_position:
                step_kwargs["cache_position"] = torch.tensor(
                    [prompt_len + step - 1], device=input_ids.device, dtype=torch.long
                )
            if pass_ones_attention_mask:
                step_kwargs["attention_mask"] = torch.ones(
                    (b_size, prompt_len + step), device=input_ids.device, dtype=torch.long
                )
            out = model(input_ids=next_tokens, **step_kwargs)
            if recorder is not None:
                recorder.end_forward()
            kv_cache = out["cache"] if "cache" in out else out.past_key_values
            next_logits = out.logits[:, -1, :]

            t2_v, t2_i = torch.topk(next_logits[0], k=2, dim=-1)
            top2_vals_steps.append(t2_v)
            top2_idx_steps.append(t2_i)

            next_tokens = torch.argmax(next_logits, dim=-1, keepdim=True)
            generated[:, step] = next_tokens[:, 0]

        gen_cpu = generated.cpu()
        top2_vals_cpu = torch.stack(top2_vals_steps, dim=0).to(torch.float32).cpu()
        top2_idx_cpu = torch.stack(top2_idx_steps, dim=0).cpu()
        router_trace = recorder.finish_run_cpu() if recorder is not None else None

        del kv_cache, out, next_logits, next_tokens, generated, top2_vals_steps, top2_idx_steps
    torch.cuda.synchronize()

    slot0_top1_logits = [float(x) for x in top2_vals_cpu[:, 0].tolist()]
    slot0_top2_logits = [float(x) for x in top2_vals_cpu[:, 1].tolist()]
    slot0_top2_ids = [[int(a), int(b)] for a, b in top2_idx_cpu.tolist()]
    return gen_cpu, step1_slot0_f32, slot0_top1_logits, slot0_top2_logits, slot0_top2_ids, router_trace


def traces_exact_match(trace_a: dict[str, np.ndarray], trace_b: dict[str, np.ndarray]) -> bool:
    return bool(
        np.array_equal(trace_a["prefill_indices"], trace_b["prefill_indices"])
        and np.array_equal(trace_a["decode_indices"], trace_b["decode_indices"])
    )


def summarize_b1_router(trace: dict[str, np.ndarray]) -> dict:
    p_m = trace["prefill_margins_8_9"]
    p_w = trace["prefill_weights_8"]
    d_m = trace["decode_margins_8_9"]
    d_w = trace["decode_weights_8"]

    # Step 1 corresponds to prefill last prompt token; steps 2..256 correspond to decode 0..254
    step_min_margin_8_9 = [float(np.min(p_m[:, -1]))] + [
        float(np.min(d_m[i, :])) for i in range(d_m.shape[0])
    ]
    step_median_weight_8 = [float(np.median(p_w[:, -1]))] + [
        float(np.median(d_w[i, :])) for i in range(d_w.shape[0])
    ]

    return {
        "prefill_total_sites": int(p_m.size),
        "prefill_min_margin_8_9": float(np.min(p_m)),
        "prefill_median_margin_8_9": float(np.median(p_m)),
        "prefill_min_weight_8": float(np.min(p_w)),
        "prefill_median_weight_8": float(np.median(p_w)),
        "decode_total_sites": int(d_m.size),
        "decode_min_margin_8_9": float(np.min(d_m)) if d_m.size else 0.0,
        "decode_median_margin_8_9": float(np.median(d_m)) if d_m.size else 0.0,
        "decode_min_weight_8": float(np.min(d_w)) if d_w.size else 0.0,
        "decode_median_weight_8": float(np.median(d_w)) if d_w.size else 0.0,
        "step_min_layer_margin_8_9": step_min_margin_8_9,
        "step_median_layer_weight_8": step_median_weight_8,
    }


def compare_router_vs_b1(
    b1_trace: dict[str, np.ndarray],
    b_trace: dict[str, np.ndarray],
    onset_1idx: int | None,
    max_tokens: int,
) -> dict:
    p_idx_1 = b1_trace["prefill_indices"]
    p_idx_b = b_trace["prefill_indices"]
    num_layers, prompt_len, _ = p_idx_1.shape

    p_ord_diff = np.any(p_idx_b != p_idx_1, axis=-1)
    p_set_diff = np.any(np.sort(p_idx_b, axis=-1) != np.sort(p_idx_1, axis=-1), axis=-1)

    prefill_set_flips = int(np.sum(p_set_diff))
    prefill_ord_flips = int(np.sum(p_ord_diff))
    prefill_last_tok_layers = [int(l) for l in range(num_layers) if p_set_diff[l, -1]]
    prefill_any_tok_layers = [int(l) for l in range(num_layers) if np.any(p_set_diff[l, :])]

    prefill_first_flip = None
    prefill_flip_max_m89 = None
    prefill_flip_med_m89 = None
    prefill_flip_med_w8 = None
    if prefill_set_flips > 0:
        coords = np.argwhere(p_set_diff)
        l0, pos0 = int(coords[0, 0]), int(coords[0, 1])
        s1 = {int(x) for x in p_idx_1[l0, pos0]}
        sb = {int(x) for x in p_idx_b[l0, pos0]}
        fm = b1_trace["prefill_margins_8_9"][p_set_diff]
        fw = b1_trace["prefill_weights_8"][p_set_diff]
        prefill_first_flip = {
            "layer": l0,
            "token_pos_0indexed": pos0,
            "b1_margin_8_9": float(b1_trace["prefill_margins_8_9"][l0, pos0]),
            "b1_weight_8": float(b1_trace["prefill_weights_8"][l0, pos0]),
            "entered_experts": sorted(sb - s1),
            "exited_experts": sorted(s1 - sb),
        }
        prefill_flip_max_m89 = float(np.max(fm))
        prefill_flip_med_m89 = float(np.median(fm))
        prefill_flip_med_w8 = float(np.median(fw))

    layer0_rlogit_diff = float(
        np.max(np.abs(b_trace["prefill_router_logits"][0] - b1_trace["prefill_router_logits"][0]))
    )
    all_layers_rlogit_diff = float(
        np.max(np.abs(b_trace["prefill_router_logits"] - b1_trace["prefill_router_logits"]))
    )

    # Shared-prefix decode comparison (steps t = 2 .. t_end where input tokens equal B=1)
    if onset_1idx == 1:
        n_shared_decode = 0
    else:
        t_end = max_tokens if onset_1idx is None else onset_1idx
        n_shared_decode = max(0, t_end - 1)

    if n_shared_decode > 0:
        d_idx_1 = b1_trace["decode_indices"][:n_shared_decode]
        d_idx_b = b_trace["decode_indices"][:n_shared_decode]
        d_ord_diff = np.any(d_idx_b != d_idx_1, axis=-1)
        d_set_diff = np.any(np.sort(d_idx_b, axis=-1) != np.sort(d_idx_1, axis=-1), axis=-1)
        decode_set_flip_sites = int(np.sum(d_set_diff))
        decode_ord_flip_sites = int(np.sum(d_ord_diff))
        decode_set_flip_steps = int(np.sum(np.any(d_set_diff, axis=1)))
    else:
        d_set_diff = np.zeros((0, num_layers), dtype=bool)
        decode_set_flip_sites = 0
        decode_ord_flip_sites = 0
        decode_set_flip_steps = 0

    first_decode_flip = None
    decode_flip_max_m89 = None
    decode_flip_med_m89 = None
    decode_flip_med_w8 = None
    if decode_set_flip_sites > 0:
        dcoords = np.argwhere(d_set_diff)
        d0, dl0 = int(dcoords[0, 0]), int(dcoords[0, 1])
        dm = b1_trace["decode_margins_8_9"][:n_shared_decode][d_set_diff]
        dw = b1_trace["decode_weights_8"][:n_shared_decode][d_set_diff]
        first_decode_flip = {
            "token_step_1indexed": d0 + 2,
            "layer": dl0,
            "b1_margin_8_9": float(b1_trace["decode_margins_8_9"][d0, dl0]),
            "b1_weight_8": float(b1_trace["decode_weights_8"][d0, dl0]),
        }
        decode_flip_max_m89 = float(np.max(dm))
        decode_flip_med_m89 = float(np.median(dm))
        decode_flip_med_w8 = float(np.median(dw))

    if onset_1idx is None:
        onset_step_flip_layers = []
    elif onset_1idx == 1:
        onset_step_flip_layers = prefill_last_tok_layers
    else:
        onset_d = onset_1idx - 2
        onset_step_flip_layers = [int(l) for l in range(num_layers) if d_set_diff[onset_d, l]]

    return {
        "prefill_total_sites": int(num_layers * prompt_len),
        "prefill_unordered_set_flip_sites": prefill_set_flips,
        "prefill_ordered_rank_flip_sites": prefill_ord_flips,
        "prefill_rank_only_swap_sites": prefill_ord_flips - prefill_set_flips,
        "prefill_any_expert_set_flip": prefill_set_flips > 0,
        "prefill_last_token_set_flip_layers": prefill_last_tok_layers,
        "prefill_any_token_set_flip_layers": prefill_any_tok_layers,
        "prefill_first_set_flip": prefill_first_flip,
        "prefill_flipped_sites_max_b1_margin_8_9": prefill_flip_max_m89,
        "prefill_flipped_sites_median_b1_margin_8_9": prefill_flip_med_m89,
        "prefill_flipped_sites_median_b1_weight_8": prefill_flip_med_w8,
        "prefill_layer0_max_router_logit_diff": layer0_rlogit_diff,
        "prefill_all_layers_max_router_logit_diff": all_layers_rlogit_diff,
        "shared_decode_steps_checked": n_shared_decode,
        "shared_decode_total_sites": int(n_shared_decode * num_layers),
        "shared_decode_unordered_set_flip_sites": decode_set_flip_sites,
        "shared_decode_ordered_rank_flip_sites": decode_ord_flip_sites,
        "shared_decode_rank_only_swap_sites": decode_ord_flip_sites - decode_set_flip_sites,
        "shared_decode_set_flip_step_count": decode_set_flip_steps,
        "first_decode_set_flip": first_decode_flip,
        "decode_flipped_sites_max_b1_margin_8_9": decode_flip_max_m89,
        "decode_flipped_sites_median_b1_margin_8_9": decode_flip_med_m89,
        "decode_flipped_sites_median_b1_weight_8": decode_flip_med_w8,
        "onset_step_set_flip_layers": onset_step_flip_layers,
        "prefix_any_expert_set_flip": bool(prefill_set_flips > 0 or decode_set_flip_sites > 0),
    }


def run_smoke_and_mm(
    model,
    tokenizer,
    recorder: RouterRecorder,
    decode_cfg: dict,
    conditions: dict,
    gpu_info: dict,
    arch_info: dict,
    checkpoint_dir: Path | None,
) -> dict:
    import copy
    import torch

    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    smoke_path = RUNS_DIR / "smoke_and_mm_check.json"

    t0 = time.time()
    mm_res = run_mm_noninvariance_check(
        int(conditions["mm_check_b"]), int(conditions["mm_check_d"])
    )

    toy_text = tokenizer.apply_chat_template(
        [{"role": "user", "content": "Count from one to five."}],
        tokenize=False,
        add_generation_prompt=True,
    )
    toy_ids = tokenizer(toy_text, return_tensors="pt").input_ids.to("cuda")

    # 1. Decode with hooks attached (B=1 and B=4)
    kv_gen_b1, s1_hook_b1, _, _, _, trace_b1 = greedy_decode_batch(
        model, toy_ids, 16, decode_cfg, recorder=recorder
    )
    toy_b4 = toy_ids.expand(4, -1).contiguous()
    kv_gen_b4, s1_hook_b4, _, _, _, _ = greedy_decode_batch(
        model, toy_b4, 16, decode_cfg, recorder=recorder
    )

    # 2. Remove hooks completely and verify bitwise non-interference at B=1 and B=4
    recorder.remove_hooks()
    try:
        nohook_gen_b1, s1_nohook_b1, _, _, _, _ = greedy_decode_batch(
            model, toy_ids, 16, decode_cfg, recorder=None
        )
        nohook_gen_b4, s1_nohook_b4, _, _, _, _ = greedy_decode_batch(
            model, toy_b4, 16, decode_cfg, recorder=None
        )
    finally:
        recorder.attach_hooks()

    hook_b1_logit_diff = float((s1_hook_b1 - s1_nohook_b1).abs().max().item())
    hook_b4_logit_diff = float((s1_hook_b4 - s1_nohook_b4).abs().max().item())
    hook_b1_mismatches = int((kv_gen_b1 != nohook_gen_b1).sum().item())
    hook_b4_mismatches = int((kv_gen_b4 != nohook_gen_b4).sum().item())
    hook_noninterference_ok = bool(
        hook_b1_logit_diff == 0.0
        and hook_b4_logit_diff == 0.0
        and hook_b1_mismatches == 0
        and hook_b4_mismatches == 0
    )
    if not hook_noninterference_ok:
        raise RuntimeError(
            f"Hook interference detected: b1_diff={hook_b1_logit_diff}, b4_diff={hook_b4_logit_diff}"
        )

    # 3. Verify step-1 prefill matches use_cache=False bitwise, and incremental DynamicCache
    #    decoding matches greedy model.generate (accounting for generate's synthesized 4D mask)
    with torch.inference_mode():
        nocache_s1 = (
            model(input_ids=toy_ids, use_cache=False, **decode_cfg["logits_keep_kw"])
            .logits[0, -1, :]
            .detach()
            .to(torch.float32)
            .cpu()
        )
    prefill_vs_nocache_diff = float((s1_hook_b1 - nocache_s1).abs().max().item())
    if prefill_vs_nocache_diff != 0.0:
        raise RuntimeError(f"Prefill vs use_cache=False diff {prefill_vs_nocache_diff} != 0.0")

    gen_cfg = copy.deepcopy(model.generation_config)
    gen_cfg.do_sample = False
    gen_cfg.max_new_tokens = 16
    for attr, val in (
        ("temperature", None),
        ("top_p", None),
        ("top_k", None),
        ("repetition_penalty", 1.0),
        ("no_repeat_ngram_size", 0),
        ("num_beams", 1),
    ):
        if hasattr(gen_cfg, attr):
            setattr(gen_cfg, attr, val)

    with torch.inference_mode():
        hf_res = model.generate(
            toy_ids,
            generation_config=gen_cfg,
            return_dict_in_generate=True,
            output_logits=True,
        )
    hf_gen = hf_res.sequences[:, toy_ids.shape[1] :].cpu()
    hf_s1 = hf_res.logits[0][0].detach().to(torch.float32).cpu()
    n_hf = int(hf_gen.shape[1])
    step1_diff_vs_hf = float((s1_hook_b1 - hf_s1).abs().max().item())

    kv_gen_b1_masked, s1_masked_b1, _, _, _, _ = greedy_decode_batch(
        model, toy_ids, 16, decode_cfg, recorder=None, pass_ones_attention_mask=True
    )
    masked_step1_diff_vs_hf = float((s1_masked_b1 - hf_s1).abs().max().item())

    exact_unmasked = bool(n_hf >= 1 and torch.equal(kv_gen_b1[:, :n_hf], hf_gen))
    exact_masked = bool(n_hf >= 1 and torch.equal(kv_gen_b1_masked[:, :n_hf], hf_gen))

    matched_prefix_tokens = 0
    for ta, tb in zip(kv_gen_b1[0, :n_hf].tolist(), hf_gen[0].tolist(), strict=True):
        if ta == tb:
            matched_prefix_tokens += 1
        else:
            break

    # Unambiguous single-word factual check (immune to phrasing near-ties)
    fact_text = tokenizer.apply_chat_template(
        [{"role": "user", "content": "What is the capital of France? Reply with one word only."}],
        tokenize=False,
        add_generation_prompt=True,
    )
    fact_ids = tokenizer(fact_text, return_tensors="pt").input_ids.to("cuda")
    kv_fact, _, _, _, _, _ = greedy_decode_batch(model, fact_ids, 8, decode_cfg, recorder=None)
    fact_cfg = copy.deepcopy(gen_cfg)
    fact_cfg.max_new_tokens = 8
    with torch.inference_mode():
        hf_fact_seq = model.generate(fact_ids, generation_config=fact_cfg)[:, fact_ids.shape[1] :].cpu()
    n_fact = int(hf_fact_seq.shape[1])
    factual_exact_match = bool(n_fact >= 1 and torch.equal(kv_fact[:, :n_fact], hf_fact_seq))

    kv_matches_hf = bool(
        prefill_vs_nocache_diff == 0.0
        and (
            exact_unmasked
            or exact_masked
            or (matched_prefix_tokens >= 3 and step1_diff_vs_hf < 1.0 and factual_exact_match)
        )
    )
    if not kv_matches_hf:
        raise RuntimeError(
            f"KV loop mismatch vs HF generate: unmasked={kv_gen_b1[:, :n_hf].tolist()}, "
            f"masked={kv_gen_b1_masked[:, :n_hf].tolist()}, hf={hf_gen.tolist()}, "
            f"step1_diff={step1_diff_vs_hf}, factual_match={factual_exact_match}"
        )

    # 4. Peak VRAM dry-run at B=128 (4 decode steps) to guarantee no OOM mid-sweep
    max_b = max(int(b) for b in conditions["batch_sizes"])
    torch.cuda.reset_peak_memory_stats()
    dry_bmax = toy_ids.expand(max_b, -1).contiguous()
    _, _, _, _, _, _ = greedy_decode_batch(model, dry_bmax, 4, decode_cfg, recorder=recorder)
    peak_bmax_mib = round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1)
    del dry_bmax, toy_b4, fact_ids
    gc.collect()
    torch.cuda.empty_cache()

    payload = {
        "completed_at": datetime.now(timezone.utc).isoformat(),
        **gpu_info,
        "model_architecture": arch_info,
        "captured_native_router_logits": bool(recorder.captured_native_router_logits),
        **mm_res,
        "hook_noninterference_verified": hook_noninterference_ok,
        "hook_vs_nohook_b1_step1_logit_diff": hook_b1_logit_diff,
        "hook_vs_nohook_b4_step1_logit_diff": hook_b4_logit_diff,
        "hook_vs_nohook_b1_token_mismatches": hook_b1_mismatches,
        "hook_vs_nohook_b4_token_mismatches": hook_b4_mismatches,
        "prefill_vs_nocache_step1_logit_diff": prefill_vs_nocache_diff,
        "kv_loop_matches_hf_generate": kv_matches_hf,
        "kv_vs_hf_exact_unmasked_match": exact_unmasked,
        "kv_vs_hf_exact_ones_mask_match": exact_masked,
        "kv_vs_hf_matched_prefix_tokens": matched_prefix_tokens,
        "kv_vs_hf_step1_logit_diff": step1_diff_vs_hf,
        "kv_masked_vs_hf_step1_logit_diff": masked_step1_diff_vs_hf,
        "kv_factual_oneword_matches_hf": factual_exact_match,
        "toy_b1_prefill_router_shape": list(trace_b1["prefill_indices"].shape),
        "toy_decoded_preview": tokenizer.decode(kv_gen_b1[0].tolist(), skip_special_tokens=False),
        "toy_hf_decoded_preview": tokenizer.decode(hf_gen[0].tolist(), skip_special_tokens=False),
        "b128_short_dryrun_peak_allocated_mib": peak_bmax_mib,
        "elapsed_seconds": round(time.time() - t0, 3),
    }
    smoke_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    if checkpoint_dir is not None:
        (checkpoint_dir / "runs").mkdir(parents=True, exist_ok=True)
        shutil.copy2(smoke_path, checkpoint_dir / "runs" / smoke_path.name)
    print(
        f"Smoke + router-hook + B=128 check passed in {payload['elapsed_seconds']:.1f}s | "
        f"GPU = {gpu_info['gpu_name']} ({gpu_info['gpu_total_memory_mib']:.0f} MiB, "
        f"B=128 dry-run peak {peak_bmax_mib:.0f} MiB) | "
        f"mm bf16 diff = {payload['torch_mm_bf16_max_abs_diff']:.1f} | "
        f"hook==nohook: {hook_noninterference_ok} | KV==HF: {kv_matches_hf}",
        flush=True,
    )
    return payload


def build_divergence_snippet(tokenizer, b1_ids: list[int], b_ids: list[int], onset_1idx: int) -> dict:
    idx0 = onset_1idx - 1
    ctx_start = max(0, idx0 - 8)
    shared_suffix = tokenizer.decode(b1_ids[ctx_start:idx0], skip_special_tokens=False)
    b1_cont = tokenizer.decode(b1_ids[idx0 : min(len(b1_ids), idx0 + 8)], skip_special_tokens=False)
    b_cont = tokenizer.decode(b_ids[idx0 : min(len(b_ids), idx0 + 8)], skip_special_tokens=False)
    return {
        "onset_token_1indexed": onset_1idx,
        "shared_context_tail": shared_suffix,
        "b1_token_id": b1_ids[idx0],
        "b1_token_str": tokenizer.decode([b1_ids[idx0]], skip_special_tokens=False),
        "b1_continuation": b1_cont,
        "b_token_id": b_ids[idx0],
        "b_token_str": tokenizer.decode([b_ids[idx0]], skip_special_tokens=False),
        "b_continuation": b_cont,
    }


def first_mismatch_1indexed(seq_a: list[int], seq_b: list[int]) -> int | None:
    for idx, (ta, tb) in enumerate(zip(seq_a, seq_b, strict=True)):
        if ta != tb:
            return idx + 1
    return None


def run_prompt_sweep(
    model,
    tokenizer,
    recorder: RouterRecorder,
    decode_cfg: dict,
    p_spec: dict,
    conditions: dict,
) -> dict:
    import torch

    t_prompt0 = time.time()
    max_tokens = int(conditions["max_new_tokens"])
    batch_sizes = conditions["batch_sizes"]

    formatted = tokenizer.apply_chat_template(
        [{"role": "user", "content": p_spec["text"]}],
        tokenize=False,
        add_generation_prompt=True,
    )
    base_ids = tokenizer(formatted, return_tensors="pt").input_ids.to("cuda")
    prompt_len = int(base_ids.shape[1])

    # 1. Run-to-run determinism checks at B=1 and B=32 (logits, tokens, and router selections)
    det_checks = {}
    b1_cached = None
    b32_cached = None
    for det_b in conditions["determinism_check_batch_sizes"]:
        det_b_int = int(det_b)
        batch_in = base_ids.expand(det_b_int, -1).contiguous()
        gen_a, s1_a, t1_a, t2_a, ids2_a, tr_a = greedy_decode_batch(
            model, batch_in, max_tokens, decode_cfg, recorder=recorder
        )
        gen_b, s1_b, _, _, _, tr_b = greedy_decode_batch(
            model, batch_in, max_tokens, decode_cfg, recorder=recorder
        )
        mismatches = int((gen_a != gen_b).sum().item())
        s1_diff = float((s1_a - s1_b).abs().max().item())
        router_exact = traces_exact_match(tr_a, tr_b)
        det_checks[str(det_b_int)] = {
            "batch_size": det_b_int,
            "token_mismatches": mismatches,
            "step1_logit_max_abs_diff": s1_diff,
            "router_indices_exact_match": router_exact,
        }
        if det_b_int == 1:
            b1_cached = (gen_a, s1_a, t1_a, t2_a, ids2_a, tr_a)
        elif det_b_int == 32:
            b32_cached = (gen_a, s1_a, t1_a, t2_a, ids2_a, tr_a)
        del batch_in
        gc.collect()
        torch.cuda.empty_cache()

    b1_gen, b1_s1, b1_t1, b1_t2, b1_ids2, b1_trace = b1_cached
    b1_slot0_list = b1_gen[0].tolist()
    b1_step1_max_abs_logit = float(b1_s1.abs().max().item())
    b1_step1_top16_idx = torch.topk(b1_s1, k=16, dim=-1).indices
    b1_router_summary = summarize_b1_router(b1_trace)

    # Cache homogeneous traces for neighbor-content control batch sizes (8, 32)
    control_b_set = {int(x) for x in conditions["neighbor_content_control_batch_sizes"]}
    hom_control_cache: dict[int, tuple] = {}

    batches_out = {}
    for b in batch_sizes:
        b_int = int(b)
        t_b0 = time.time()
        if b_int == 1:
            gen_cpu, s1_f32, t1_l, t2_l, ids2_l, b_trace = b1_cached
        elif b_int == 32 and b32_cached is not None:
            gen_cpu, s1_f32, t1_l, t2_l, ids2_l, b_trace = b32_cached
        else:
            batch_in = base_ids.expand(b_int, -1).contiguous()
            gen_cpu, s1_f32, t1_l, t2_l, ids2_l, b_trace = greedy_decode_batch(
                model, batch_in, max_tokens, decode_cfg, recorder=recorder
            )
            del batch_in
            gc.collect()
            torch.cuda.empty_cache()

        if p_spec.get("source_anchor") and b_int in control_b_set:
            hom_control_cache[b_int] = (gen_cpu[0].tolist(), s1_f32, b_trace)

        slot0_list = gen_cpu[0].tolist()
        unique_rows = len({tuple(row) for row in gen_cpu.tolist()})
        s1_diff_vs_b1 = float((s1_f32 - b1_s1).abs().max().item())
        s1_top16_diff_vs_b1 = float(
            (s1_f32[b1_step1_top16_idx] - b1_s1[b1_step1_top16_idx]).abs().max().item()
        )
        onset_1idx = first_mismatch_1indexed(b1_slot0_list, slot0_list)

        snippet = (
            build_divergence_snippet(tokenizer, b1_slot0_list, slot0_list, onset_1idx)
            if onset_1idx is not None
            else None
        )

        entry = {
            "batch_size": b_int,
            "elapsed_seconds": round(time.time() - t_b0, 3),
            "intra_batch_unique_sequences": unique_rows,
            "step1_logit_max_abs_diff_vs_b1": s1_diff_vs_b1,
            "step1_top16_logit_max_abs_diff_vs_b1": s1_top16_diff_vs_b1,
            "onset_token_1indexed": onset_1idx,
            "slot0_token_ids": slot0_list,
            "divergence_snippet": snippet,
        }
        if b_int == 1:
            entry["b1_step1_max_abs_logit"] = b1_step1_max_abs_logit
            entry["slot0_top1_logits"] = t1_l
            entry["slot0_top2_logits"] = t2_l
            entry["slot0_top2_token_ids"] = ids2_l
            entry["b1_router_summary"] = b1_router_summary
            entry["slot0_decoded_text"] = tokenizer.decode(slot0_list, skip_special_tokens=False)
        else:
            entry["router_vs_b1"] = compare_router_vs_b1(
                b1_trace, b_trace, onset_1idx=onset_1idx, max_tokens=max_tokens
            )
        batches_out[str(b_int)] = entry

    # Secondary control on P1_feynman: fixed-shape heterogeneous neighbor content (B=8, 32)
    neighbor_control = None
    if p_spec.get("source_anchor"):
        neighbor_control = {}
        vocab_base = 1000
        start_col = min(3, max(1, prompt_len // 4))
        end_col = max(start_col + 1, prompt_len - 3)
        for cb in conditions["neighbor_content_control_batch_sizes"]:
            cb_int = int(cb)
            het_ids = base_ids.expand(cb_int, -1).clone()
            for r in range(1, cb_int):
                for col in range(start_col, end_col):
                    het_ids[r, col] = int(vocab_base + ((r * 131 + col * 17) % 5000))

            het_gen, het_s1, _, _, _, het_trace = greedy_decode_batch(
                model, het_ids, max_tokens, decode_cfg, recorder=recorder
            )
            hom_tokens, hom_s1, hom_trace = hom_control_cache[cb_int]
            het_tokens = het_gen[0].tolist()
            mismatches_vs_hom = sum(
                1 for a, b in zip(hom_tokens, het_tokens, strict=True) if a != b
            )
            onset_vs_hom = first_mismatch_1indexed(hom_tokens, het_tokens)
            onset_vs_b1 = first_mismatch_1indexed(b1_slot0_list, het_tokens)
            s1_diff_vs_hom = float((het_s1 - hom_s1).abs().max().item())
            u1_vocab = bf16_ulp(b1_step1_max_abs_logit)
            router_vs_hom = compare_router_vs_b1(
                hom_trace, het_trace, onset_1idx=onset_vs_hom, max_tokens=max_tokens
            )
            neighbor_control[str(cb_int)] = {
                "batch_size": cb_int,
                "replaced_token_span_0indexed": [start_col, end_col],
                "token_mismatches_vs_homogeneous_same_b": mismatches_vs_hom,
                "onset_token_vs_homogeneous_same_b": onset_vs_hom,
                "onset_token_vs_b1": onset_vs_b1,
                "step1_logit_max_abs_diff_vs_homogeneous_same_b": s1_diff_vs_hom,
                "step1_logit_diff_ulp_vs_homogeneous_same_b": s1_diff_vs_hom / u1_vocab,
                "layer0_router_logit_max_abs_diff_vs_homogeneous_same_b": router_vs_hom[
                    "prefill_layer0_max_router_logit_diff"
                ],
                "all_layers_router_logit_max_abs_diff_vs_homogeneous_same_b": router_vs_hom[
                    "prefill_all_layers_max_router_logit_diff"
                ],
                "prefill_unordered_set_flip_sites_vs_homogeneous_same_b": router_vs_hom[
                    "prefill_unordered_set_flip_sites"
                ],
                "prefix_any_expert_set_flip_vs_homogeneous_same_b": router_vs_hom[
                    "prefix_any_expert_set_flip"
                ],
            }
            del het_ids
            gc.collect()
            torch.cuda.empty_cache()

    hom_control_cache.clear()
    return {
        "prompt_id": p_spec["id"],
        "label": p_spec["label"],
        "prompt_text": p_spec["text"],
        "prompt_token_length": prompt_len,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "total_elapsed_seconds": round(time.time() - t_prompt0, 3),
        "determinism_checks": det_checks,
        "neighbor_content_control": neighbor_control,
        "batches": batches_out,
    }


def sync_prompt_from_ckpt(pid: str, ckpt_dir: Path | None) -> bool:
    local_file = RUNS_DIR / f"{pid}.json"
    if local_file.is_file():
        return True
    if ckpt_dir is None:
        return False
    ckpt_file = ckpt_dir / "runs" / f"{pid}.json"
    if ckpt_file.is_file():
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ckpt_file, local_file)
        print(f"Restored completed prompt {pid} from {ckpt_file}", flush=True)
        return True
    return False


def sync_prompt_to_ckpt(pid: str, ckpt_dir: Path | None) -> None:
    if ckpt_dir is None:
        return
    (ckpt_dir / "runs").mkdir(parents=True, exist_ok=True)
    shutil.copy2(RUNS_DIR / f"{pid}.json", ckpt_dir / "runs" / f"{pid}.json")


def package_bundle(ckpt_dir: Path | None) -> Path:
    bundle_path = HERE / "moe_routing_amplification_colab_artifacts.tar.gz"
    with tarfile.open(bundle_path, "w:gz") as tar:
        if RUNS_DIR.is_dir():
            tar.add(RUNS_DIR, arcname="runs")
        results_json = HERE / "results.json"
        if results_json.is_file():
            tar.add(results_json, arcname="results.json")
    if ckpt_dir is not None:
        shutil.copy2(bundle_path, ckpt_dir / bundle_path.name)
        if (HERE / "results.json").is_file():
            shutil.copy2(HERE / "results.json", ckpt_dir / "results.json")
    return bundle_path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--prompt", action="append")
    parser.add_argument("--checkpoint-dir", type=Path, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    inputs = json.loads(INPUTS_PATH.read_text(encoding="utf-8"))
    conditions = inputs["conditions"]

    gpu_info = verify_gpu_requirements(conditions)
    (
        model,
        tokenizer,
        recorder,
        commit_sha,
        attn_impl,
        experts_impl,
        decode_cfg,
        arch_info,
    ) = load_model_and_tokenizer(conditions["model_id"], conditions)

    record_environment(
        conditions["model_id"],
        commit_sha,
        attn_impl,
        experts_impl,
        arch_info,
        args.checkpoint_dir,
    )
    run_smoke_and_mm(
        model,
        tokenizer,
        recorder,
        decode_cfg,
        conditions,
        gpu_info,
        arch_info,
        args.checkpoint_dir,
    )

    if args.smoke_test:
        return 0

    selected_ids = set(args.prompt) if args.prompt else {p["id"] for p in inputs["prompts"]}
    for p_spec in inputs["prompts"]:
        pid = p_spec["id"]
        if pid not in selected_ids:
            continue
        local_file = RUNS_DIR / f"{pid}.json"
        if not args.force and sync_prompt_from_ckpt(pid, args.checkpoint_dir):
            print(f"Skipping already-completed prompt {pid}", flush=True)
            continue

        print(f"\n=== Sweeping {pid} ({p_spec['text']!r}) across 14 batch sizes ===", flush=True)
        pdata = run_prompt_sweep(
            model, tokenizer, recorder, decode_cfg, p_spec, conditions
        )
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        local_file.write_text(json.dumps(pdata, indent=2) + "\n", encoding="utf-8")
        sync_prompt_to_ckpt(pid, args.checkpoint_dir)

        u1_vocab = bf16_ulp(pdata["batches"]["1"]["b1_step1_max_abs_logit"])
        max_s1_ulp = max(
            pdata["batches"][str(b)]["step1_logit_max_abs_diff_vs_b1"] / u1_vocab
            for b in conditions["batch_sizes"]
            if b >= 2
        )
        n_pref_flips = sum(
            1
            for b in conditions["batch_sizes"]
            if b >= 2 and pdata["batches"][str(b)]["router_vs_b1"]["prefill_any_expert_set_flip"]
        )
        onsets = {
            b: pdata["batches"][str(b)]["onset_token_1indexed"]
            for b in conditions["batch_sizes"]
            if b >= 2
        }
        print(
            f"Finished {pid} in {pdata['total_elapsed_seconds']:.1f}s | "
            f"max step1 ULP = {max_s1_ulp:.2f} | prefill-flip batches = {n_pref_flips}/13 | "
            f"onsets(B>=2) = {onsets}",
            flush=True,
        )

    if all((RUNS_DIR / f"{p['id']}.json").is_file() for p in inputs["prompts"]):
        subprocess.run(
            [sys.executable, str(HERE / "analyze_moe_divergence.py"), "--analyze"],
            check=True,
        )
        subprocess.run(
            [sys.executable, str(HERE / "analyze_moe_divergence.py"), "--check"],
            check=True,
        )
        bundle = package_bundle(args.checkpoint_dir)
        print(f"\nAll 8 prompts analyzed and packaged -> {bundle}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
