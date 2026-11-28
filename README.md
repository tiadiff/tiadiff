# Hi, I'm Mattia (`tiadiff`)

I build performance-focused tooling, emulators, GPU/audio software, and low-level optimizations across Rust, C/C++, Python, and Windows/macOS.

## Featured Project

### [VIctory-NVIDIA-LowStutter](https://github.com/tiadiff/VIctory-NVIDIA-LowStutter)
[![Release](https://img.shields.io/github/v/release/tiadiff/VIctory-NVIDIA-LowStutter?label=release)](https://github.com/tiadiff/VIctory-NVIDIA-LowStutter/releases/latest)
[![Stars](https://img.shields.io/github/stars/tiadiff/VIctory-NVIDIA-LowStutter?style=flat)](https://github.com/tiadiff/VIctory-NVIDIA-LowStutter/stargazers)
[![Fork CI](https://github.com/tiadiff/VIctory-NVIDIA-LowStutter/actions/workflows/fork-ci.yml/badge.svg)](https://github.com/tiadiff/VIctory-NVIDIA-LowStutter/actions/workflows/fork-ci.yml)

Low-stutter, FPS-focused fork of `VIctory-NVIDIA` (open-source Xbox Series / Scarlett D3D12 compatibility layer & GFX10-to-DXIL shader recompiler) tuned for NVIDIA RTX 20/30/40/50 GPUs:
- Packed `u64` bitset dynamic descriptor allocator (`32 KiB` L1-resident)
- Dense 16-bucket `HeapRanges` (`3.0x` faster span pass: `0.41 ms` vs `1.23 ms`)
- Single-wait slow PSO budgeting (`VICTORY_PIPELINE_WAIT_ONCE=1`) & hot-path allocation cleanup
- Shape-based Wave32 waterfall shader prover + 6-mode one-click launcher (`PLAY_FRAMEGEN.cmd`)

## Other Projects

- **[FrameInterpolation-macOS](https://github.com/tiadiff/FrameInterpolation-macOS)** — Frame interpolation tooling for macOS
- **[GameBoy-Emulator](https://github.com/tiadiff/GameBoy-Emulator)** & **[Nintendo-DS-Emulator](https://github.com/tiadiff/Nintendo-DS-Emulator)** — Console emulation projects
- **[Guitar-NeurAmpli](https://github.com/tiadiff/Guitar-NeurAmpli)** — Neural guitar amp modeling
- **[Creality-SparkX-PenPlotter](https://github.com/tiadiff/Creality-SparkX-PenPlotter)** & **[Creality-SparkX-Optimizer](https://github.com/tiadiff/Creality-SparkX-Optimizer)** — 3D printer tooling and optimization
