#!/usr/bin/env python3
"""Measure a synthetic, fixed-shape prefill projection through public Apple APIs.

On an Apple Silicon Mac with numpy and coremltools, run:
    python ane_probe.py --tokens 128 --mlx > report.json

For the local Flash checkpoint, set --flash-checkpoint PATH. This requires MLX
and the sibling ane_flash_fixture.py loader. The original packed affine MLX
baseline and dense MLX GPU control both run. Each invocation benchmarks one
sequence length. Inputs and output are host-visible for each prediction.
"""
import argparse
import hashlib
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path
from time import perf_counter_ns

import numpy as np


def timed(call):
    start = perf_counter_ns()
    value = call()
    return value, (perf_counter_ns() - start) / 1_000_000


def fixture(inputs, outputs, tokens, seed):
    rng = np.random.default_rng(seed)
    x = rng.standard_normal((1, inputs, 1, tokens)).astype(np.float16)
    # Unit-scale outputs keep the predeclared error budget interpretable.
    w = (rng.standard_normal((outputs, inputs)) / np.sqrt(inputs)).astype(np.float16)
    ref = (w.astype(np.float32) @ x[0, :, 0, :].astype(np.float32))[None, :, None, :]
    return x, w, ref


def numerical_check(output, reference, atol, rtol):
    value = np.asarray(output, dtype=np.float32)
    if value.shape != reference.shape:
        return {"passed": False, "shape": list(value.shape), "reason": "shape mismatch"}
    if not (np.isfinite(value).all() and np.isfinite(reference).all()):
        return {"passed": False, "reason": "nonfinite value"}
    error = np.abs(value - reference)
    bad = int(np.count_nonzero(error > atol + rtol * np.abs(reference)))
    return {"passed": bad == 0, "elements_outside_tolerance": bad,
            "max_abs_error": float(error.max()), "mean_abs_error": float(error.mean())}


def build_package(ct, x, w, destination):
    from coremltools.converters.mil import Builder as mb
    from coremltools.converters.mil.mil import types

    @mb.program(input_specs=[mb.TensorSpec(shape=x.shape, dtype=types.fp16)],
                opset_version=ct.target.iOS16)
    def projection(x):
        return mb.conv(x=x, weight=w[:, :, None, None], name="y")

    model = ct.convert(projection, source="milinternal", convert_to="mlprogram",
                       minimum_deployment_target=ct.target.iOS16, skip_model_load=True)
    model.save(str(destination))
    return model.get_spec().description.output[0].name


def compute_plan(path, units):
    # Planning is separate from timing. It does not measure device execution.
    try:
        from coremltools.models.compute_plan import MLComputePlan
        plan = MLComputePlan.load_from_path(path, compute_units=units)
        block = plan.model_structure.program.functions["main"].block
        operations = []
        for operation in block.operations:
            if operation.operator_name == "const":
                continue
            usage = plan.get_compute_device_usage_for_mlprogram_operation(operation)
            operations.append({
                "op": operation.operator_name,
                "preferred": type(usage.preferred_compute_device).__name__ if usage else None,
                "supported": [type(d).__name__ for d in usage.supported_compute_devices]
                             if usage else [],
            })
        return {"operations": operations, "evidence": "compiler plan"}
    except Exception as exc:
        return {"operations": [], "evidence": "unknown", "reason": str(exc)}


def mlx_predictor(x, w):
    import mlx.core as mx
    mx.set_default_device(mx.gpu)
    weight = mx.array(w)
    mx.eval(weight)

    def predict():
        rows = mx.array(x[0, :, 0, :])
        y = weight @ rows
        mx.eval(y)
        return np.array(y, dtype=np.float32, copy=True)[None, :, None, :]

    return predict


def run(args):
    import coremltools as ct
    packed_predict = None
    source = {"weight_source": "deterministic synthetic FP16 matrix"}
    if args.flash_checkpoint:
        from ane_flash_fixture import load_flash_gate
        (w, source, packed_predict), weight_setup_ms = timed(
            lambda: load_flash_gate(args.flash_checkpoint))
        if ((args.channels is not None and args.channels != w.shape[1]) or
                (args.out_channels is not None and args.out_channels != w.shape[0])):
            raise ValueError(f"checkpoint projection shape is {w.shape} (output, input)")
        rng = np.random.default_rng(args.seed)
        # These dyadic inputs have identical values in FP16 and BF16; the deployed
        # packed comparator consumes BF16, while the Core ML probe consumes FP16.
        values = rng.standard_normal((1, w.shape[1], 1, args.tokens)).clip(-4, 4)
        x = (np.rint(values * 32) / 32).astype(np.float16)
        reference = (w.astype(np.float32) @ x[0, :, 0, :].astype(np.float32))[None, :, None, :]
        workload = "Flash layer 3 shared gate projection, seeded synthetic activation"
    else:
        (x, w, reference), weight_setup_ms = timed(
            lambda: fixture(args.channels or 512, args.out_channels or 512, args.tokens, args.seed))
        workload = "synthetic resident FP16 1x1 projection"
    report = {
        "workload": workload, "source": source, "fixture_or_weight_setup_ms": weight_setup_ms,
        "input_sha256": hashlib.sha256(x.tobytes()).hexdigest(),
        "fp16_weight_bytes": w.nbytes,
        "shape_b_c_h_s": list(x.shape), "output_channels": w.shape[0],
        "seed": args.seed, "warmups_after_first": args.warmups, "repeats": args.repeats,
        "atol": args.atol, "rtol": args.rtol, "reference": "expanded FP16 weights and inputs with NumPy float32 accumulator",
        "input_distribution": ("seeded normal clipped to [-4,4], rounded to 1/32"
                               if packed_predict is not None else "seeded normal rounded to FP16"),
        "chip": subprocess.check_output(["sysctl", "-n", "machdep.cpu.brand_string"], text=True).strip(),
        "macos": platform.mac_ver()[0], "python": platform.python_version(),
        "numpy": np.__version__, "coremltools": ct.__version__,
        "prediction_boundary": "host FP16 input to materialized host FP32 output, including dispatch and synchronization",
        "runtime_ane_execution": "unverified; preferred placement is a compiler estimate",
        "backends": {},
    }
    with tempfile.TemporaryDirectory(prefix="pulsar-ane-") as tmp:
        package = Path(tmp) / "projection.mlpackage"
        output_name, report["build_save_ms"] = timed(lambda: build_package(ct, x, w, package))
        path, report["compile_ms"] = timed(lambda: ct.models.utils.compile_model(
            str(package), destination_path=str(Path(tmp) / "projection.mlmodelc")))
        methods = {}
        configurations = {"coreml_cpu": ct.ComputeUnit.CPU_ONLY,
                          "coreml_cpu_ne": ct.ComputeUnit.CPU_AND_NE}
        for name, units in configurations.items():
            model, elapsed = timed(lambda: ct.models.CompiledMLModel(path, compute_units=units))
            methods[name] = lambda model=model: np.array(
                model.predict({"x": x})[output_name], dtype=np.float32, copy=True)
            report["backends"][name] = {"load_ms": elapsed}
        if args.mlx or packed_predict is not None:
            from importlib.metadata import version
            report["mlx"] = version("mlx")
            methods["mlx_gpu"], elapsed = timed(lambda: mlx_predictor(x, w))
            report["backends"]["mlx_gpu"] = {"import_and_upload_weights_ms": elapsed}
        if packed_predict is not None:
            methods["mlx_packed_gpu"] = lambda: np.array(packed_predict(x), dtype=np.float32, copy=True)
            report["backends"]["mlx_packed_gpu"] = {
                "weight_format": "original packed affine checkpoint with native BF16 scales and biases",
                "activations": "BF16 using the same exact input values as the FP16 control",
                "setup_boundary": "prepared during fixture setup before model build",
            }
        samples = {name: [] for name in methods}
        first_outputs = {}
        for name, predict in methods.items():
            output, elapsed = timed(predict)
            first_outputs[name] = output
            row = report["backends"][name]
            row["first_prediction_ms"] = elapsed
            row["first_vs_reference"] = numerical_check(output, reference, args.atol, args.rtol)
            row["failed_timed_calls"] = 0
            for _ in range(args.warmups):
                predict()
        names = list(methods)
        for step in range(args.repeats):
            offset = step % len(names)
            for name in names[offset:] + names[:offset]:
                output, elapsed = timed(methods[name])
                samples[name].append(elapsed)
                if not numerical_check(output, reference, args.atol, args.rtol)["passed"]:
                    report["backends"][name]["failed_timed_calls"] += 1
        for name, durations in samples.items():
            row = report["backends"][name]
            row["warm_p50_ms"], row["warm_p95_ms"] = np.percentile(durations, [50, 95]).tolist()
            row["warm_samples_ms"] = durations
            if name in configurations:
                row["planned_placement"] = compute_plan(path, configurations[name])
            if name != "coreml_cpu":
                row["first_vs_coreml_cpu"] = numerical_check(
                    first_outputs[name], first_outputs["coreml_cpu"].astype(np.float32),
                    args.atol, args.rtol)
            if packed_predict is not None and name != "mlx_packed_gpu":
                row["first_vs_mlx_packed_gpu"] = numerical_check(
                    first_outputs[name], first_outputs["mlx_packed_gpu"].astype(np.float32),
                    args.atol, args.rtol)
    report["numerics_passed"] = all(row["first_vs_reference"]["passed"] and
                                    row["failed_timed_calls"] == 0 and
                                    row.get("first_vs_mlx_packed_gpu", {"passed": True})["passed"]
                                    for row in report["backends"].values())
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channels", type=int, help="synthetic input width (default 512)")
    parser.add_argument("--out-channels", type=int, help="synthetic output width (default 512)")
    parser.add_argument("--tokens", type=int, default=128)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--warmups", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=15)
    parser.add_argument("--atol", type=float, default=0.01)
    parser.add_argument("--rtol", type=float, default=0.01)
    parser.add_argument("--mlx", action="store_true", help="also measure MLX GPU matmul")
    parser.add_argument("--flash-checkpoint", type=Path,
                        help="read layer 3 shared gate from a local Flash checkpoint")
    args = parser.parse_args()
    if any(n is not None and n < 1 for n in (
        args.channels, args.out_channels, args.tokens, args.repeats
    )):
        parser.error("dimensions and repeats must be positive")
    if min(args.seed, args.warmups) < 0 or not all(
        np.isfinite(t) and t >= 0 for t in (args.atol, args.rtol)
    ):
        parser.error("seed, warmups and finite tolerances must be nonnegative")
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        parser.error("native prediction requires an Apple Silicon Mac and arm64 Python")
    report = run(args)
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["numerics_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
