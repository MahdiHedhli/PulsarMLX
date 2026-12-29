//! Native GLM-5.3 Flash sequence entry. No historical admission inputs.
#[cfg(pulsar_diagnostic)]
compile_error!("pulsar-glm must use the normal native build");
#[cfg(pulsar_native_mlx)]
#[path = "../../../mlx-native-affine/src/bin/qualify/ffi.rs"]
mod ffi;
#[path = "../full_flash/graph.rs"]
mod graph;
#[cfg(pulsar_native_mlx)]
#[path = "../../../mlx-native-affine/src/bin/qualify/native.rs"]
mod native;
#[cfg(pulsar_native_mlx)]
#[path = "../full_flash/provider.rs"]
mod provider;
#[cfg(pulsar_native_mlx)]
const SEQUENCE_ENTRY: bool = true;
#[cfg(any(test, pulsar_native_mlx))]
#[path = "../full_flash/sequence.rs"]
mod sequence;

fn main() {
    #[cfg(pulsar_native_mlx)]
    if let Err(e) = sequence::run() {
        eprintln!("GLM sequence failed: {e}");
        std::process::exit(1)
    }
    #[cfg(not(pulsar_native_mlx))]
    {
        eprintln!("pinned native MLX is required");
        std::process::exit(1)
    }
}
