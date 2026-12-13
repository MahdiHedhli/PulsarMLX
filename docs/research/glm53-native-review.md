# GLM-5.3 Flash Rust review

Start at [Studio020](https://github.com/MahdiHedhli/PulsarMLX/commit/267556bd4b00b3ae0d29aa78cee8516a74807b56). This branch keeps that native history intact. The [first commit](https://github.com/MahdiHedhli/PulsarMLX/commit/611bbb1e22eed39a9308045d5d65047ec1d7bdcd) contains the four-file lifetime and error-handling patch. The follow-up adds the shutdown callback from the ordinary single-token experiment, a host test harness and this guide. The work does not change the graph arithmetic or establish a correct golden token.

## Where to look

| File | Review question |
|---|---|
| [affine4.c](../../crates/mlx-expert-mlp/src/full_flash/affine4.c) | Which handles are still reachable if evaluation or synchronization fails? |
| [provider.rs](../../crates/mlx-expert-mlp/src/full_flash/provider.rs) | Does `finish_with_closeout` report teardown separately and keep the primary failure? |
| [native.rs](../../crates/mlx-native-affine/src/bin/qualify/native.rs) | Can a callback from a prior operation be charged to this one? What if a drain never completes? |
| [child.rs](../../crates/mlx-expert-mlp/src/full_flash/child.rs) | Does shutdown run even when the graph returns an error? The qualification input is still 154820. |
| [graph.rs](../../crates/mlx-expert-mlp/src/full_flash/graph.rs) | Compare `dot`, `hyper`, BF16 rounding boundaries and the first dense KDA projections. The 32-lane FMA reduction order is intentional. |

## How to read the numerical evidence

The ordinary Hello experiment used input 9703 and a separate research entry point. Its graph, provider, affine4 implementation, FFI, native context, ABI check and extra operations match the seven archived source files by SHA-256. The machine-bound entry point is excluded here. The following excerpt from its progress sink explains which data survived.

```rust
#[derive(Default)]
struct Progress {
    layers: usize,
    routes: usize,
}

impl graph::Witness for Progress {
    fn vector(&mut self, layer: usize, name: &str, _: &[f32]) -> R<()> {
        if name == "layer.streams" {
            if layer != self.layers {
                return Err("layer order changed".into());
            }
            self.layers += 1;
        }
        Ok(())
    }

    fn route(&mut self, layer: usize, _: &[usize], _: &[f32], _: f32) -> R<()> {
        if layer != self.routes + 3 {
            return Err("route order changed".into());
        }
        self.routes += 1;
        Ok(())
    }
}
```

The callback arguments holding vectors, selected expert IDs, weights and gaps are discarded. Completed callbacks only establish coverage. The original Hello comparison retained final scores and disagreed on the winner. No offline per-layer diff of that pair is possible. Later isolated reconstructions do not restore its historical activations.

The partial comparison at input 154820 has layer witnesses but no native final scores or selected expert IDs. Its early stream disagreement predates expert routing. Preserve the distinction between the first unequal bit, the first failed tolerance and the first causal error. A change in one returned sigmoid coefficient cannot distinguish reduction order, affine contraction or downstream math. No outcome from the fixed input is a paired measurement of Hello.

## Host reproduction

Tested on arm64 macOS 26.7.3 with Rust and Cargo 1.95.0 and Python 3.14.6. Run in a fresh checkout with cached dependencies, the macOS toolchain and no MLX prefix overrides. Use an empty target directory to avoid stale or ambiguous artifacts.

```sh
export CARGO_TARGET_DIR="$(mktemp -d)"
cargo build --offline --locked --release -p mlx-native-affine -p mlx-expert-ranges -p backend --features mlx-expert-ranges/studio017 --lib
python3 -BIS scripts/research/affine4_host/verify_host.py "$CARGO_TARGET_DIR/release/deps"
rustc --edition=2021 --test crates/mlx-expert-mlp/src/full_flash/graph.rs -o "$CARGO_TARGET_DIR/graph-host"
"$CARGO_TARGET_DIR/graph-host"
cargo check --offline --locked --workspace --exclude f017-native --all-targets
cargo test --offline --locked --workspace --exclude f017-native --no-fail-fast
```

All 20 [mock cases](../../scripts/research/affine4_host/host_cases.rs) and nine graph tests passed. The general workspace baseline passed with 789 tests and three ignored. Some checks overlap. The mock links a local C test double, checks the linked libraries and runs each case separately with network and IOKit access denied. It cannot test real Metal completion or allocator behavior.

The unrestricted workspace check and test could not compile the native-only stream interfaces used by `f017-native` without the dedicated MLX setup. The [macOS workflow](../../.github/workflows/macos.yml) separates that job. Supplying a nonexistent MLX prefix also makes the expert build reject the configuration. Removing the override restored the intended host baseline. Native-disabled, unused-item and dead-code warnings remain.

**Constitution check.** The production changes are limited to resource ownership and error reporting. This snapshot preserves the recorded implementation and its formatting. The test double is confined to the research harness. No credentials, private paths, model weights, inference payloads or binaries are included. No experiment authorization, tolerances or qualification criteria changed.
