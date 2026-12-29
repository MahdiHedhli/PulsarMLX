//! Cold one-token qualification. Production entry is usable only by the live supervised child.
#[cfg(all(pulsar_native_mlx, not(test), pulsar_diagnostic))]
#[path = "../full_flash/sequence.rs"]
mod child;
#[cfg(all(pulsar_native_mlx, not(test), not(pulsar_diagnostic)))]
#[path = "../full_flash/child.rs"]
mod child;
#[cfg(pulsar_native_mlx)]
#[path = "../../../mlx-native-affine/src/bin/qualify/ffi.rs"]
mod ffi;
#[path = "../full_flash/graph.rs"]
mod graph;
#[cfg(pulsar_native_mlx)]
#[path = "../../../mlx-native-affine/src/bin/qualify/native.rs"]
mod native;
#[cfg(all(pulsar_native_mlx, not(test)))]
#[path = "../full_flash/native_images.rs"]
mod native_images;
#[cfg(pulsar_native_mlx)]
#[path = "../full_flash/provider.rs"]
mod provider;
#[cfg(pulsar_native_mlx)]
const SEQUENCE_ENTRY: bool = cfg!(pulsar_diagnostic);
fn main() {
    #[cfg(all(pulsar_native_mlx, not(test)))]
    if let Err(e) = child::run() {
        eprintln!("cold forward refused: {e}");
        std::process::exit(1)
    }
    #[cfg(not(pulsar_native_mlx))]
    {
        eprintln!("pinned native MLX is required");
        std::process::exit(1)
    }
}
