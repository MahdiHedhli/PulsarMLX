"""Local checkpoint adapter for the single GLM-5.3 Flash shared gate probe."""

import hashlib
import json
import math
import os
from pathlib import Path

import numpy as np


MODULE = "language_model.model.layers.3.mlp.shared_experts.gate_proj"
OUT_FEATURES = 2048
IN_FEATURES = 4096
GROUP_SIZE = 64


def _geometry(projection):
    if projection in ("gate", "up"):
        return OUT_FEATURES, IN_FEATURES
    if projection == "down":
        return IN_FEATURES, OUT_FEATURES
    raise ValueError(f"unknown shared projection: {projection}")


def _unique_dict(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _checked_config(config, module):
    quant = config.get("quantization", config.get("quantization_config"))
    if not isinstance(quant, dict) or config.get("quantization_config", quant) != quant:
        raise ValueError("missing or conflicting quantization metadata")
    override = quant.get(module)
    if (not isinstance(override, dict) or override.get("bits") != 8
            or override.get("group_size") != GROUP_SIZE
            or override.get("mode", quant.get("mode", "affine")) != "affine"):
        raise ValueError(f"expected explicit 8-bit group-64 affine override for {module}")
    text = config.get("text_config", {})
    if (text.get("model_type") != "glm5_next_text"
            or text.get("hidden_size") != IN_FEATURES
            or text.get("moe_intermediate_size") != OUT_FEATURES
            or text.get("n_shared_experts") != 1 or text.get("n_routed_experts") != 288):
        raise ValueError("config does not match the expected Flash architecture")


def _read_triplet(root, projection="gate"):
    outputs, inputs = _geometry(projection)
    module = f"{MODULE.rsplit('.', 1)[0]}.{projection}_proj"
    tensors = {
        "weight": ("U32", "<u4", (outputs, inputs // 4)),
        "scales": ("BF16", "<u2", (outputs, inputs // GROUP_SIZE)),
        "biases": ("BF16", "<u2", (outputs, inputs // GROUP_SIZE)),
    }
    config_bytes = (root / "config.json").read_bytes()
    index_bytes = (root / "model.safetensors.index.json").read_bytes()
    config = json.loads(config_bytes, object_pairs_hook=_unique_dict)
    _checked_config(config, module)
    weight_map = json.loads(index_bytes, object_pairs_hook=_unique_dict)["weight_map"]
    shards = {}
    for part in tensors:
        name = f"{module}.{part}"
        shard = weight_map.get(name)
        if not isinstance(shard, str) or Path(shard).name != shard or not shard.endswith(".safetensors"):
            raise ValueError(f"invalid shard entry for {name}")
        shards.setdefault(shard, []).append(part)

    arrays = {}
    info = {
        "weight_source": f"flash-layer3-shared-{projection}-mlx-affine8-g64",
        "module": module, "bits": 8, "group_size": GROUP_SIZE,
        "config_sha256": _sha(config_bytes), "index_sha256": _sha(index_bytes),
        "tensors": {}, "shard_header_sha256": {},
    }
    if "swiglu_limit" in config["text_config"]:
        info["swiglu_limit"] = config["text_config"]["swiglu_limit"]
    for shard, parts in shards.items():
        with (root / shard).open("rb", buffering=0) as handle:
            size = os.fstat(handle.fileno()).st_size
            prefix = handle.read(8)
            length = int.from_bytes(prefix, "little")
            if len(prefix) != 8 or not 2 <= length <= min(size - 8, 100_000_000):
                raise ValueError(f"invalid safetensors header length in {shard}")
            header_bytes = handle.read(length)
            if len(header_bytes) != length:
                raise ValueError(f"incomplete header in {shard}")
            header = json.loads(header_bytes, object_pairs_hook=_unique_dict)
            info["shard_header_sha256"][shard] = _sha(header_bytes)
            ranges = []
            for part in parts:
                name = f"{module}.{part}"
                entry = header[name]
                dtype_name, dtype, shape = tensors[part]
                if entry.get("dtype") != dtype_name or entry.get("shape") != list(shape):
                    raise ValueError(f"unexpected tensor dtype or geometry for {name}")
                start, end = entry["data_offsets"]
                amount = math.prod(shape) * np.dtype(dtype).itemsize
                if (type(start) is not int or type(end) is not int
                        or not 0 <= start <= end <= size - 8 - length or end - start != amount):
                    raise ValueError(f"invalid data range for {name}")
                if any(start < other_end and other_start < end for other_start, other_end in ranges):
                    raise ValueError(f"overlapping selected tensor range for {name}")
                ranges.append((start, end))
                handle.seek(8 + length + start)
                payload = handle.read(amount)
                if len(payload) != amount:
                    raise ValueError(f"short read of {name}")
                arrays[part] = np.frombuffer(payload, dtype=dtype).reshape(shape)
                info["tensors"][part] = {
                    "name": name, "shard": shard, "dtype": dtype_name, "shape": list(shape),
                    "bytes": amount, "sha256": _sha(payload),
                }
    return arrays, info


def _bf16_to_f32(words):
    return (words.astype(np.uint32) << 16).view(np.float32)


def load_flash_projection(checkpoint, projection):
    """Return the dense weight, source record and lazy packed row operation."""
    import mlx.core as mx

    outputs, inputs = _geometry(projection)
    arrays, info = _read_triplet(Path(checkpoint), projection)
    scale = _bf16_to_f32(arrays["scales"])
    bias = _bf16_to_f32(arrays["biases"])
    if not np.isfinite(scale).all() or not np.isfinite(bias).all():
        raise ValueError("nonfinite source affine metadata")
    # MLX uses low byte first within each U32. The stored stream is little-endian.
    codes = arrays["weight"].view(np.uint8).reshape(outputs, -1, GROUP_SIZE)
    weight_f32 = (codes * scale[:, :, None] + bias[:, :, None]).reshape(outputs, inputs)
    packed = mx.array(arrays["weight"])
    scales_bf16 = mx.array(scale).astype(mx.bfloat16)
    biases_bf16 = mx.array(bias).astype(mx.bfloat16)
    mx.eval(packed, scales_bf16, biases_bf16)
    # Widen exact BF16 values first to isolate unpacking and affine arithmetic.
    # MLX computes the CPU cross-check as F32, independent of the NumPy byte view.
    mlx_full = mx.dequantize(
        packed, scales_bf16.astype(mx.float32), biases_bf16.astype(mx.float32),
        group_size=GROUP_SIZE, bits=8, stream=mx.cpu,
    )
    if not np.array_equal(np.asarray(mlx_full), weight_f32):
        raise ValueError("MLX and NumPy disagree on the F32 affine expansion")
    dense = weight_f32.astype(np.float16)
    if not np.isfinite(dense).all():
        raise ValueError("affine expansion overflows FP16")
    delta = dense.astype(np.float32) - weight_f32
    info.update({
        "source_payload_bytes": sum(item["bytes"] for item in info["tensors"].values()),
        "dense_fp16_bytes": dense.nbytes, "dense_fp16_sha256": _sha(dense),
        "numpy_mlx_f32_dequant_exact": True,
        "fp16_rounding_changed_weights": int(np.count_nonzero(delta)),
        "fp16_rounding_max_abs": float(np.abs(delta).max()),
        "fp16_rounding_rmse": float(np.sqrt(np.mean(np.square(delta, dtype=np.float64)))),
        "packed_compute": "MLX GPU quantized_matmul, original U32/BF16 triplet, BF16 activations",
    })

    def project(rows):
        return mx.quantized_matmul(
            rows, packed, scales_bf16, biases_bf16, transpose=True,
            group_size=GROUP_SIZE, bits=8, stream=mx.gpu,
        )

    return dense, info, project


def load_flash_gate(checkpoint):
    """Return dense FP16 weights, JSON metadata and a packed MLX GPU predictor."""
    import mlx.core as mx

    dense, info, project = load_flash_projection(checkpoint, "gate")

    def predict(x):
        shape = tuple(x.shape)
        if len(shape) != 4 or shape[:3] != (1, IN_FEATURES, 1) or shape[3] < 1:
            raise ValueError(f"unexpected packed predictor input shape: {shape}")
        rows = mx.array(x)[0, :, 0, :].T.astype(mx.bfloat16)
        y = project(rows)
        # F32 preserves BF16 values exactly when the caller takes a NumPy copy.
        y = y.T[None, :, None, :].astype(mx.float32)
        mx.eval(y)
        return y

    return dense, info, predict
