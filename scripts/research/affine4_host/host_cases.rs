#![allow(dead_code)]
#[path = "../../../crates/mlx-native-affine/src/bin/qualify/ffi.rs"]
mod ffi;
#[path = "../../../crates/mlx-expert-mlp/src/full_flash/graph.rs"]
mod graph;
#[path = "../../../crates/mlx-native-affine/src/bin/qualify/native.rs"]
mod native;
mod provider {
    include!("../../../crates/mlx-expert-mlp/src/full_flash/provider.rs");
    pub(super) fn host_case(
        ctx: NativeContext,
        name: &str,
    ) -> (
        R<Vec<f32>>,
        R<serde_json::Value>,
        R<(Vec<f32>, serde_json::Value)>,
        i32,
    ) {
        let mut actual = match name {
            "non_affine_primary" | "strict_non_affine" | "non_affine_and_shutdown" => {
                // This is the same native import used for the packed-U32 weight of the 8-bit path.
                ctx.import(Dtype::U32, &[1], &[0; 4])
                    .map(|_| vec![])
                    .map_err(err)
            }
            "unrelated_pending" => {
                unsafe {
                    crate::mock_stale_message();
                    crate::mock_stale_message();
                }
                Err("original unrelated operation refused".into())
            }
            _ => copied_tile(&ctx, 64, 4, 1, &[0; 32], &[0; 2], &[0; 2], Some(&[0.0; 64])),
        };
        if name == "permanent_pending" {
            assert!(ctx.has_deferred_release());
            let second = copied_tile(&ctx, 64, 4, 1, &[0; 32], &[0; 2], &[0; 2], Some(&[0.0; 64]));
            assert!(second
                .unwrap_err()
                .contains("unconfirmed prior affine4 stream completion"));
        }
        let live = unsafe { crate::mock_live() };
        if name == "strict_success_rejects_count" || name == "strict_non_affine" {
            assert!(actual.is_err());
            actual = Ok(vec![]);
        }
        let source = if name == "source_failure" {
            Err("fabricated changed source".into())
        } else {
            Ok((42, 1))
        };
        let close = finish_context(ctx, source, actual.is_err());
        let combined = combine(actual.clone(), close.clone());
        (actual, close, combined, live)
    }
}
extern "C" {
    fn mock_stale_message();
    fn mock_init(f: i32);
    fn mock_live() -> i32;
    fn mock_doubles() -> i32;
    fn mock_syncs() -> i32;
    fn mock_evals() -> i32;
    fn mock_submitted() -> i32;
    fn mock_readbacks() -> i32;
}
fn main() {
    let name = std::env::args().nth(1).unwrap();
    let flags = match name.as_str() {
        "normal" | "drop_failure" | "source_failure" | "stale_message" | "unrelated_pending" => 0,
        "eval_failure" | "strict_success_rejects_count" => 1,
        "eval_and_shutdown_failures" => 1 | 2 | 4 | 8 | 128,
        "sync_failure" => 64,
        "constructor_failure" => 16,
        "pre_submit_failure" => 32,
        "non_affine_primary" | "strict_non_affine" | "non_affine_and_shutdown" => 16,
        "permanent_pending" => 1 | 1024,
        "drop_drains" => 1 | 2048,
        "status_only" => 256,
        "message_only" => 512,
        "cleanup_only" => 4,
        "void_free_only" => 8,
        _ => panic!("unknown case"),
    };
    unsafe { mock_init(flags) };
    let ctx = native::NativeContext::new(native::DeviceKind::Gpu).unwrap(); // local mock, no linked Metal
    if name == "stale_message" {
        unsafe { mock_stale_message() };
    }
    if name == "drop_failure" || name == "non_affine_and_shutdown" {
        native::inject_teardown_sync_failure();
    }
    let (op, close, combined, after_tile) = provider::host_case(ctx, &name);
    let msg = op.as_ref().err().cloned().unwrap_or_default();
    let teardown = close.as_ref().err().cloned().unwrap_or_default();
    let composite = combined.as_ref().err().cloned().unwrap_or_default();
    let detail = native::cleanup_errors();
    let pre = flags & (16 | 32) != 0 || name == "stale_message" || name == "unrelated_pending";
    let failed_free = flags & 4 != 0;
    let (remaining, doubles, syncs, evals, submitted, readbacks) = unsafe {
        (
            mock_live(),
            mock_doubles(),
            mock_syncs(),
            mock_evals(),
            mock_submitted(),
            mock_readbacks(),
        )
    };
    let deferred = matches!(
        name.as_str(),
        "sync_failure" | "eval_and_shutdown_failures" | "permanent_pending" | "drop_drains"
    );
    if deferred {
        assert_eq!(after_tile, 14);
    } else {
        assert_eq!(after_tile, 2 + failed_free as i32);
    }
    if name == "permanent_pending" {
        assert_eq!(remaining, after_tile);
    } else {
        assert_eq!(remaining, failed_free as i32);
    }
    assert_eq!(doubles, 0);
    assert_eq!(syncs, if pre { 2 } else { 3 });
    assert_eq!(evals, if pre { 0 } else { 1 });
    assert_eq!(submitted, if pre { 0 } else { 1 });
    if flags & (1 | 16 | 32 | 64 | 256 | 512) != 0 || pre {
        assert_eq!(readbacks, 0)
    } else {
        assert_eq!(readbacks, 1)
    }
    match name.as_str() {
        "normal" => {
            assert_eq!(op.as_ref().unwrap(), &[1.0]);
            assert_eq!(close.as_ref().unwrap()["native_allocator_peak"], 17);
            assert!(detail.is_empty());
        }
        "eval_failure" | "message_only" => {
            assert!(
                msg.contains("mlx_array_eval(bits)")
                    && msg.contains("mock kernel compilation failure")
            );
            assert!(close.is_ok() && detail.is_empty());
        }
        "eval_and_shutdown_failures" => {
            assert!(msg.contains("mlx_array_eval(bits) status 17: mock kernel compilation failure"));
            for text in [
                "error drain",
                "mock synchronization",
                "mock array free rejection",
                "mock void release error",
                "allocator query",
            ] {
                assert!(teardown.contains(text), "{text}: {teardown}");
            }
            assert_eq!(detail.len(), 3);
        }
        "sync_failure" => {
            assert!(msg.contains("mlx_synchronize(s)") && msg.contains("mock synchronization"));
            assert!(close.is_ok() && detail.is_empty());
        }
        "constructor_failure" => {
            assert!(msg.contains("new_data(packed)") && msg.contains("owned handle and error"));
            assert!(close.is_ok() && detail.is_empty());
        }
        "pre_submit_failure" => {
            assert!(msg.contains("set_grid") && msg.contains("grid rejection"));
            assert!(close.is_ok() && detail.is_empty());
        }
        "status_only" => {
            assert!(msg.contains("mlx_array_eval(bits) status 37"));
            assert!(close.is_ok() && detail.is_empty());
        }
        "cleanup_only" => {
            assert!(
                msg.contains("release/drain") && teardown.contains("mock array free rejection")
            );
            assert_eq!(composite, teardown);
            assert_eq!(composite.matches("mock array free rejection").count(), 1);
        }
        "void_free_only" => {
            assert!(msg.contains("release/drain") && teardown.contains("mock void release error"));
            assert_eq!(composite, teardown);
            assert_eq!(composite.matches("mock void release error").count(), 1);
        }
        "stale_message" => {
            assert!(msg.contains("before affine4 bridge") && msg.contains("unrelated prior error"));
            assert!(teardown
                .contains("unattributed handler callbacks: total=1, consumed at specific calls=0"));
            assert!(detail.is_empty());
        }
        "drop_failure" => {
            assert!(op.is_ok() && teardown.contains("test fault cleanup-sync"));
        }
        "source_failure" => {
            assert!(op.is_ok() && teardown.contains("changed source"));
        }
        "strict_success_rejects_count" => {
            assert!(
                op.is_ok() && teardown.contains("successful forward with nonzero handler count: 1")
            );
        }
        "non_affine_primary" => {
            assert!(msg.contains("mlx_array_new_data") && msg.contains("owned handle and error"));
            assert!(close.is_ok());
            assert_eq!(composite, msg);
        }
        "strict_non_affine" => {
            assert!(op.is_ok());
            assert!(teardown.contains("successful forward with nonzero handler count"));
            assert_eq!(composite, teardown);
        }
        "non_affine_and_shutdown" => {
            assert!(msg.contains("mlx_array_new_data"));
            assert!(teardown.contains("test fault cleanup-sync"));
            assert!(!teardown.contains("handler"));
            assert_eq!(composite, format!("{msg} | shutdown: {teardown}"));
        }
        "unrelated_pending" => {
            assert!(composite.starts_with("original unrelated operation refused | shutdown:"));
            assert!(teardown.contains("unconsumed callback at shutdown entry"));
            assert!(teardown.contains("total=2, consumed at specific calls=0"));
            assert!(!teardown.contains("shutdown synchronization"));
        }
        "permanent_pending" => {
            assert!(msg.contains("mock kernel compilation failure"));
            assert!(teardown.contains("retained until process exit"));
            assert_eq!(composite, format!("{msg} | shutdown: {teardown}"));
            assert_eq!(submitted, 1);
        }
        "drop_drains" => {
            assert!(msg.contains("mock kernel compilation failure"));
            assert!(
                teardown.contains("error drain") && teardown.contains("shutdown synchronization")
            );
            assert!(!teardown.contains("retained until process exit"));
            assert_eq!(remaining, 0);
        }
        _ => unreachable!(),
    }
    if name == "eval_and_shutdown_failures" {
        assert_eq!(composite, format!("{msg} | shutdown: {teardown}"));
        assert_eq!(
            composite.matches("mock kernel compilation failure").count(),
            1
        );
    }
    println!(
        "{}",
        serde_json::json!({"case":name,"operation_error":msg,"shutdown_error":teardown,"composed_error":composite,"separately_observed_mock_live_after_tile":after_tile,"mock_live_final":remaining,"mock_double_releases":doubles,"syncs_including_context":syncs,"array_evals":evals,"submissions_to_mock":submitted,"readbacks":readbacks,"pass":true})
    );
}
