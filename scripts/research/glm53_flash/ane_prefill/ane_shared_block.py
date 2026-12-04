#!/usr/bin/env python3
"""Compare one complete layer-3 shared expert on Core ML and original packed MLX.

python ane_shared_block.py --flash-checkpoint /path/to/model --tokens 128
"""
import argparse
import hashlib
import json
import platform
import subprocess
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

import numpy as np

from ane_probe import compute_plan, numerical_check, timed


def build_package(ct, x, weights, limit, path):
    from coremltools.converters.mil import Builder as mb
    from coremltools.converters.mil.mil import types

    @mb.program(input_specs=[mb.TensorSpec(shape=x.shape, dtype=types.fp16)],
                opset_version=ct.target.iOS16)
    def expert(x):
        gate = mb.conv(x=x, weight=weights["gate"][:, :, None, None], name="gate_projection")
        up = mb.conv(x=x, weight=weights["up"][:, :, None, None], name="up_projection")
        g = mb.minimum(x=gate, y=np.float16(limit), name="upper_gate_clamp")
        u = mb.clip(x=up, alpha=np.float16(-limit), beta=np.float16(limit), name="up_clamp")
        silu = mb.mul(x=g, y=mb.sigmoid(x=g), name="clamped_silu")
        hidden = mb.mul(x=silu, y=u, name="activated_product")
        return mb.conv(x=hidden, weight=weights["down"][:, :, None, None], name="y")

    model = ct.convert(expert, source="milinternal", convert_to="mlprogram",
                       minimum_deployment_target=ct.target.iOS16, skip_model_load=True)
    model.save(str(path))
    return model.get_spec().description.output[0].name


def dense_reference(x, weights, limit):
    rows = x[0, :, 0, :].astype(np.float32)
    raw_gate = weights["gate"].astype(np.float32) @ rows
    raw_up = weights["up"].astype(np.float32) @ rows
    g = np.minimum(raw_gate, limit)
    u = np.clip(raw_up, -limit, limit)
    # Stable sigmoid avoids overflow for very negative, deliberately unclipped gates.
    e = np.exp(-np.abs(g))
    sigmoid = np.where(g >= 0, 1 / (1 + e), e / (1 + e))
    y = weights["down"].astype(np.float32) @ ((g * sigmoid) * u)
    return y[None, :, None, :], {
        "gate_above_limit": int(np.count_nonzero(raw_gate > limit)),
        "gate_below_negative_limit_unclamped": int(np.count_nonzero(raw_gate < -limit)),
        "up_outside_limits": int(np.count_nonzero(np.abs(raw_up) > limit)),
    }


def compare(output, baseline, atol, rtol):
    result = numerical_check(output, baseline, atol, rtol)
    if result.get("reason"):
        return result
    errors = np.abs(output - baseline)
    bad = errors > atol + rtol * np.abs(baseline)
    result["token_positions_outside_tolerance"] = int(np.count_nonzero(bad.any(axis=(0, 1, 2))))
    worst = tuple(int(i) for i in np.unravel_index(np.argmax(errors), errors.shape))
    result["max_abs_location_b_c_h_s"] = list(worst)
    result["value_at_max_abs"] = float(output[worst])
    result["reference_at_max_abs"] = float(baseline[worst])
    return result


def run(args):
    import coremltools as ct
    from ane_shared_weights import load_shared_expert

    (w, source, packed_predict), loader_ms = timed(lambda: load_shared_expert(args.flash_checkpoint))
    limit = source["swiglu_limit"]
    if not np.isfinite(limit) or limit != 10.0:
        raise ValueError(f"unsupported Flash shared-expert SwiGLU limit: {limit}")
    if (w["gate"].shape != (2048, 4096) or w["up"].shape != (2048, 4096)
            or w["down"].shape != (4096, 2048)):
        raise ValueError("unexpected Flash layer-3 shared expert weight geometry")
    rng = np.random.default_rng(args.seed)
    values = rng.standard_normal((1, 4096, 1, args.tokens)).clip(-4, 4)
    x = (np.rint(values * 32) / 32).astype(np.float16)
    report = {
        "scope": "GLM-5.3 Flash layer 3 shared expert only, synthetic hidden states",
        "chip": subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip(),
        "macos": platform.mac_ver()[0], "python": platform.python_version(),
        "numpy": np.__version__, "coremltools": ct.__version__, "mlx": version("mlx"),
        "source": source, "loader_ms": loader_ms, "seed": args.seed,
        "input_shape_b_c_h_s": list(x.shape), "input_sha256": hashlib.sha256(x.tobytes()).hexdigest(),
        "input_grid": "clipped standard normal [-4,4] rounded to 1/32, equal in BF16/FP16",
        "atol": args.atol, "rtol": args.rtol, "warmups_after_first": args.warmups,
        "repeats": args.repeats, "fp16_weight_bytes": sum(t.nbytes for t in w.values()),
        "boundary": "one shared expert, host FP16 input to materialized host FP32 output",
        "runtime_ane_execution": "unverified; compiler placement is recorded separately",
        "backends": {},
    }
    with tempfile.TemporaryDirectory(prefix="pulsar-ane-block-") as tmp:
        package = Path(tmp) / "expert.mlpackage"
        output_key, report["coreml_build_and_save_ms"] = timed(
            lambda: build_package(ct, x, w, limit, package))
        path, report["coreml_compile_ms"] = timed(lambda: ct.models.utils.compile_model(
            str(package), destination_path=str(Path(tmp) / "expert.mlmodelc")))
        units = ct.ComputeUnit.CPU_AND_NE
        model, report["coreml_load_ms"] = timed(
            lambda: ct.models.CompiledMLModel(path, compute_units=units))
        methods = {
            "coreml_cpu_ne": lambda: np.array(
                model.predict({"x": x})[output_key], dtype=np.float32, copy=True),
            "mlx_packed_gpu": lambda: np.array(packed_predict(x), dtype=np.float32, copy=True),
        }
        names = tuple(methods)
        samples = {name: [] for name in names}
        first = {}
        for name, predict in methods.items():
            first[name], elapsed = timed(predict)
            report["backends"][name] = {"first_prediction_ms": elapsed}
            for _ in range(args.warmups):
                predict()
        first_diff = compare(first[names[0]], first[names[1]], args.atol, args.rtol)
        failed = 0
        max_affected_tokens = 0
        for repeat in range(args.repeats):
            pair = {}
            for name in (names if repeat % 2 == 0 else names[::-1]):
                pair[name], elapsed = timed(methods[name])
                samples[name].append(elapsed)
            diff = compare(pair[names[0]], pair[names[1]], args.atol, args.rtol)
            failed += int(not diff["passed"])
            max_affected_tokens = max(max_affected_tokens,
                                      diff.get("token_positions_outside_tolerance", args.tokens))
        for name, times in samples.items():
            p50, p95 = np.percentile(times, [50, 95]).tolist()
            report["backends"][name].update(warm_p50_ms=p50, warm_p95_ms=p95,
                                             warm_samples_ms=times)
        report["first_coreml_vs_native_packed"] = first_diff
        report["failed_paired_timed_calls"] = failed
        report["max_timed_token_positions_outside_tolerance"] = max_affected_tokens
        report["numerics_passed"] = first_diff["passed"] and failed == 0
        report["backends"][names[0]]["planned_placement"] = compute_plan(path, units)
        if args.dense_oracle:
            (oracle, clamps), elapsed = timed(lambda: dense_reference(x, w, limit))
            report["diagnostic_dense_fp32_oracle"] = {
                "reference": "expanded FP16 weights with FP32 accumulation and activations",
                "oracle_ms": elapsed, "clamp_counts": clamps,
                "first_vs_oracle": {name: compare(output, oracle, args.atol, args.rtol)
                                    for name, output in first.items()},
            }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flash-checkpoint", type=Path, required=True)
    parser.add_argument("--tokens", type=int, default=128)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=15)
    parser.add_argument("--atol", type=float, default=0.01)
    parser.add_argument("--rtol", type=float, default=0.01)
    parser.add_argument("--dense-oracle", action="store_true",
                        help="also compare with expanded weights and FP32 arithmetic")
    args = parser.parse_args()
    if (min(args.tokens, args.repeats) < 1 or min(args.warmups, args.seed) < 0
            or not all(np.isfinite(v) and v >= 0 for v in (args.atol, args.rtol))):
        parser.error("invalid dimensions, repeat count, seed, warmups, or tolerances")
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("native execution requires macOS and arm64 Python")
    report = run(args)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["numerics_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
