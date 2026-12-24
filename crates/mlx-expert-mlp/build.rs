use std::path::PathBuf;

fn main() {
    println!("cargo:rustc-check-cfg=cfg(pulsar_native_mlx)");
    println!("cargo:rerun-if-env-changed=MLX_C_PREFIX");
    println!("cargo:rerun-if-env-changed=MLX_PREFIX");
    println!("cargo:rerun-if-changed=src/activation.cpp");
    println!("cargo:rerun-if-changed=../mlx-native-affine/src/abi_check.c");
    println!("cargo:rerun-if-changed=../../scripts/research/f020_fused_swiglu_cpu_guard_v2_4.h");
    let compiler = if std::env::var_os("CARGO_FEATURE_FULL_FLASH_GOLDEN").is_some() {
        println!("cargo:rerun-if-env-changed=RUSTC");
        std::env::var_os("RUSTC").expect("Cargo must identify the compiler for the Studio017 build")
    } else {
        std::ffi::OsString::from("rustc")
    };
    let rustc = std::process::Command::new(compiler)
        .arg("-V")
        .output()
        .expect("rustc");
    println!(
        "cargo:rustc-env=F020_RUSTC_VERSION={}",
        String::from_utf8_lossy(&rustc.stdout).trim()
    );
    println!(
        "cargo:rustc-env=F020_BUILD_PROFILE={}",
        std::env::var("PROFILE").unwrap()
    );
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("macos") {
        return;
    }
    let (Ok(c), Ok(m)) = (std::env::var("MLX_C_PREFIX"), std::env::var("MLX_PREFIX")) else {
        return;
    };
    let c = PathBuf::from(c);
    let m = PathBuf::from(m);
    for p in [
        c.join("include/mlx/c/mlx.h"),
        c.join("lib/libmlxc.dylib"),
        m.join("lib/libmlx.dylib"),
    ] {
        assert!(
            p.is_file(),
            "missing explicitly supplied pinned native dependency"
        );
    }
    cc::Build::new()
        .file("../mlx-native-affine/src/abi_check.c")
        .include(c.join("include"))
        .flag("-std=c11")
        .flag("-Wall")
        .flag("-Werror")
        .cargo_metadata(false)
        .compile("expert_mlp_abi");
    cc::Build::new()
        .cpp(true)
        .file("src/activation.cpp")
        .include(c.join("include"))
        .include("../../scripts/research")
        .flag("-std=c++17")
        .flag("-fno-fast-math")
        .flag("-ffp-contract=off")
        .flag("-Wall")
        .flag("-Werror")
        .cargo_metadata(false)
        .compile("expert_mlp_activation");
    let out = PathBuf::from(std::env::var("OUT_DIR").unwrap());
    let mut bins = vec!["qualify-expert-mlp"];
    if std::env::var_os("CARGO_FEATURE_RESIDENT_NATIVE").is_some() {
        bins.push("qualify-resident-mlp");
    }
    if std::env::var_os("CARGO_FEATURE_WEIGHTED_NATIVE").is_some() {
        bins.push("qualify-weighted-mlp");
    }
    if std::env::var_os("CARGO_FEATURE_STAGED_WEIGHTED_NATIVE").is_some() {
        bins.push("qualify-staged-weighted-mlp");
    }
    if std::env::var_os("CARGO_FEATURE_STAGED_POLICY_NATIVE").is_some() {
        bins.push("qualify-staged-policy-mlp");
    }
    if std::env::var_os("CARGO_FEATURE_REAL_FLASH_EXPERT").is_some() {
        println!("cargo:rerun-if-changed=src/activation_selected.cpp");
        cc::Build::new()
            .cpp(true)
            .file("src/activation_selected.cpp")
            .include(c.join("include"))
            .include("../../scripts/research")
            .flag("-std=c++17")
            .flag("-fno-fast-math")
            .flag("-ffp-contract=off")
            .flag("-Wall")
            .flag("-Werror")
            .cargo_metadata(false)
            .compile("studio016_activation");
        println!(
            "cargo:rustc-link-arg-bin=qualify-real-flash-expert={}",
            out.join("libstudio016_activation.a").display()
        );
        bins.push("qualify-real-flash-expert");
    }
    let golden = std::env::var_os("CARGO_FEATURE_FULL_FLASH_GOLDEN").is_some();
    let glm = std::env::var_os("CARGO_FEATURE_GLM_NATIVE").is_some();
    if golden || glm {
        println!("cargo:rerun-if-changed=src/full_flash/extra_ops.c");
        println!("cargo:rerun-if-changed=src/full_flash/sigmoid_control.c");
        println!("cargo:rerun-if-changed=src/full_flash/affine4.c");
        for (enabled, name, archive) in [
            (golden, "qualify-full-flash", "studio017_ops"),
            (glm, "pulsar-glm", "glm_ops"),
        ] {
            if !enabled {
                continue;
            }
            let mut build = cc::Build::new();
            if name == "pulsar-glm" {
                build.define("PULSAR_GLM_SEQUENCE", None);
            }
            build
                .file("src/full_flash/extra_ops.c")
                .file("src/full_flash/sigmoid_control.c")
                .file("src/full_flash/affine4.c")
                .include(c.join("include"))
                .flag("-std=c11")
                .flag("-Wall")
                .flag("-Werror")
                .cargo_metadata(false)
                .compile(archive);
            println!(
                "cargo:rustc-link-arg-bin={name}={}",
                out.join(format!("lib{archive}.a")).display()
            );
            bins.push(name);
        }
    }
    for bin in bins {
        for lib in ["expert_mlp_abi", "expert_mlp_activation"] {
            println!(
                "cargo:rustc-link-arg-bin={bin}={}",
                out.join(format!("lib{lib}.a")).display()
            );
        }
        for prefix in [&c, &m] {
            println!(
                "cargo:rustc-link-arg-bin={bin}=-L{}",
                prefix.join("lib").display()
            );
            println!(
                "cargo:rustc-link-arg-bin={bin}=-Wl,-rpath,{}",
                prefix.join("lib").display()
            );
        }
        for lib in ["mlxc", "mlx", "c++"] {
            println!("cargo:rustc-link-arg-bin={bin}=-l{lib}");
        }
    }
    println!("cargo:rustc-cfg=pulsar_native_mlx");
}
