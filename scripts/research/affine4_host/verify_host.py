"""Run the 20 mock shutdown cases on macOS using a fresh Rust dependency directory.

From the repository root, with the lockfile dependencies available locally:
cargo build --offline --locked --release -p mlx-native-affine -p mlx-expert-ranges -p backend --features mlx-expert-ranges/studio017 --lib
python3 scripts/research/affine4_host/verify_host.py target/release/deps
No MLX library or device is needed. This tests lifecycle behavior only.
"""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CASES = """normal eval_failure eval_and_shutdown_failures sync_failure constructor_failure
pre_submit_failure status_only message_only cleanup_only void_free_only drop_failure
source_failure stale_message strict_success_rejects_count non_affine_primary
strict_non_affine non_affine_and_shutdown unrelated_pending permanent_pending drop_drains""".split()


def run(*args):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, text=True, timeout=120).stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("deps", type=Path)
    deps = parser.parse_args().deps.resolve()
    clang = run("xcrun", "--find", "clang").strip()
    sdk = run("xcrun", "--sdk", "macosx", "--show-sdk-path").strip()
    with tempfile.TemporaryDirectory() as tmp:
        binary = Path(tmp) / "mock-tests"
        args = ["rustc", "--edition=2021", "--crate-name", "verify_cleanup_host_only",
                "-C", "lto=fat", "-C", "embed-bitcode=yes", "-C", "opt-level=3",
                "-C", "linker=" + clang, "-L", "dependency=" + str(deps)]
        for dep in ("mlx_native_affine", "mlx_expert_ranges", "serde_json", "libc", "backend"):
            libs = list(deps.glob(f"lib{dep}-*.rlib"))
            if len(libs) != 1:
                raise SystemExit(f"Expected one release rlib for {dep}, found {len(libs)}")
            args.extend(["--extern", f"{dep}={libs[0]}"])
        for src in (HERE / "mock_mlx.c", ROOT / "crates/mlx-expert-mlp/src/full_flash/affine4.c"):
            obj = Path(tmp) / (src.stem + ".o")
            run(clang, "-std=c11", "-O2", "-Wall", "-Werror", "-isysroot", sdk,
                "-I", HERE / "include", "-c", src, "-o", obj)
            args.extend(["-C", "link-arg=" + str(obj)])
        run(*args, "-C", "link-arg=-isysroot", "-C", "link-arg=" + sdk,
            HERE / "host_cases.rs", "-o", binary)
        libraries = {line.strip().split(" (")[0] for line in run("/usr/bin/otool", "-L", binary).splitlines()[1:]}
        if not libraries or libraries - {"/usr/lib/libSystem.B.dylib", "/usr/lib/libiconv.2.dylib"}:
            raise SystemExit(f"Unexpected dependencies: {libraries}")
        for name in CASES:
            result = json.loads(run("/usr/bin/sandbox-exec", "-p",
                                    "(version 1)(allow default)(deny network*)(deny iokit-open)", binary, name))
            if result.get("case") != name or result.get("pass") is not True:
                raise SystemExit(f"Rejected result for {name}")
        print(f"{len(CASES)} host-only mock cases passed")


if __name__ == "__main__":
    main()
