# Environment

The `bfloat16` greedy Mixture-of-Experts decoding sweep and router-hook capture
ran on Google Colab (`linux-x86_64`), while expert-flip verification, onset and
margin summaries, two-way variance decomposition, figure rendering, and
publication metric projection run deterministically in pure Python + NumPy
(`analyze_moe_divergence.py`, `make-figure.py`) and Node.js
(`generate-metrics.mjs`) on both `linux-x86_64` and `osx-arm64` without GPU or
PyTorch dependencies.

## GPU inference stage (Google Colab)

Executed `2026-11-28T23:14:39Z` to `2026-11-28T23:42:34Z` (~27.9 min GPU sweep
time across smoke test, determinism repeats, 8 × 14 batch sweep, and fixed-shape
neighbor-content controls) under commit `229741a` (`runs/environment_colab.json`):

- Operating system and kernel: `Linux-6.6.159+-x86_64-with-glibc2.39`
- CPU: Intel Xeon @ 2.20 GHz (`12` vCPUs)
- GPU: **NVIDIA L4** (`22563.1 MiB` VRAM, Ada Lovelace `SM 8.9`, `58` SMs,
  NVIDIA driver `580.82.07`, CUDA runtime `13.0`, cuDNN `92800`)
- Python version: `3.13.16`
- Packages:
  - `torch == 2.14.1+cu130` (`matmul_allow_tf32 = False`, `sdpa` Flash /
    Mem-Efficient / Math enabled)
  - `transformers == 5.24.1` (`attn_implementation = "sdpa"`,
    `experts_implementation = "grouped_mm"`)
  - `accelerate == 1.16.0`, `tokenizers == 0.23.3`, `safetensors == 0.8.0`,
    `numpy == 2.4.6`
- Model: `allenai/OLMoE-1B-7B-0125-Instruct` (`16` layers, `64` experts per
  layer, `top_k = 8`, `norm_topk_prob = False`, `hidden_size = 2048`,
  `intermediate_size = 1024`, `vocab_size = 50304`) in native `torch.bfloat16`
  (`eval()`, `torch.inference_mode()`, strict greedy `argmax` with
  `DynamicCache`)
- Router instrumentation: read-only forward hooks on `layer.mlp.gate` across all
  `16` layers; verified `0.0` step-1 logit difference and `0` token mismatches
  against hook-free runs at `B = 1` and `B = 4` (`runs/smoke_and_mm_check.json`)
- Random seeds and nondeterministic operations: none; back-to-back repeats at
  `B = 1` and `B = 32` returned `0.0` step-1 logit difference, `0` token
  mismatches, and exact `top-8` expert-index agreement across all eight prompts
- Required environment variables: none (ungated Apache-2.0 model; no secrets)

## Deterministic local analysis and figure stage

- Verified byte-identical on `osx-arm64` (`analyze_moe_divergence.py --check`,
  `generate-metrics.mjs --check`, `make-figure.py --check`).
