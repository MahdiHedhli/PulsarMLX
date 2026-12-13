# Qwen4 Rust row pager review

[Review the six-file implementation](https://github.com/MahdiHedhli/PulsarMLX/compare/cdf59bf1d011286e0519458550b2b81eadd6a50c...d41505ea578edef4878eeea52a44319fa1e8aa0a) on top of the December 12 roadmap. This branch preserves the source of the CPU component test. It has no full-model comparison, generation path or speed claim.

## What to inspect

- [Pager](../../crates/engine/src/qwen4_pager.rs) opens a particular 2,304-byte compact fixture and 256-byte row directory. It accepts one or two slots per head. It derives 16 global row IDs from the current token and history, fetches three spans on each cache miss, then decodes affine 4-bit rows into BF16 lanes.
- [CLI](../../crates/mlx-backend/src/bin/pulsar-mlx.rs) exposes `qwen4-row-pager FIXTURE ROW_IDENTITIES SLOTS_PER_HEAD`. Commands are newline-delimited JSON. This is an offline research interface for trusted local fixtures. It can save and restore history on disk.
- [Admission tests](../../crates/engine/tests/qwen4_pager.rs) exercise capacity, short and oversized files, and same-length incorrect content without any real fixture.

## Questions for a second review

1. Does the EOS reset rule reproduce the intended mapping when a history checkpoint splits a chunk?
2. Can a later error leave a partially committed token or chunk? Distinguish the per-slot read guarantee from whole-request atomicity.
3. The fixture is hashed and subsequently reopened for positional reads. What binding and overflow checks are required before using mutable storage or arbitrary histories?

## Reproduce the host checks

On arm64 macOS 26.7.3 with Rust and Cargo 1.95.0 and locally cached dependencies, run from the repository root without native MLX prefixes.

```sh
cargo check --offline --locked -p mlx-backend --bin pulsar-mlx
cargo test --offline --locked -p mlx-backend --bin pulsar-mlx
cargo test --offline --locked -p engine --test qwen4_pager
cargo check --offline --locked --workspace --exclude f017-native --all-targets
cargo test --offline --locked --workspace --exclude f017-native --no-fail-fast
```

The CLI check passed, 39 CLI tests passed and three new rejection tests passed. The general workspace baseline passed with 640 tests and three ignored. The focused tests overlap the workspace suite. Dead-code and unused-item warnings remain. A check and test including `f017-native` failed to compile because its native-only stream interfaces were unavailable in this host build. The [macOS workflow](../../.github/workflows/macos.yml) separates that job from the general baseline.

The original component comparison reused 32 distinct rows across repeated requests. Its successful path needs the separately held fixture. Neither that fixture nor model files are provided here. These host checks alone cannot establish the accuracy of the successful path, model quality, memory headroom or relative performance of different quantizations.

**Constitution check.** The branch keeps the bounded CPU path separate from model execution, adds negative tests, preserves existing platform behavior outside the explicit command and excludes private inputs, weights, credentials and binaries. The source snapshot retains the original CLI formatting for comparison. No qualification criteria changed.
