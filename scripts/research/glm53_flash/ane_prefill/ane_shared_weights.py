"""Load the fixed shared expert from layer 3 of the unpruned Flash checkpoint."""

from ane_flash_fixture import IN_FEATURES, load_flash_projection


def load_shared_expert(checkpoint):
    """Return dense gate/up/down weights, provenance and a packed GPU predictor."""
    import mlx.core as mx
    from mlx import nn

    dense, projections, operations = {}, {}, {}
    for role in ("gate", "up", "down"):
        dense[role], projections[role], operations[role] = load_flash_projection(checkpoint, role)
    if len({p["config_sha256"] for p in projections.values()}) != 1:
        raise ValueError("checkpoint config changed between projection reads")
    if len({p["index_sha256"] for p in projections.values()}) != 1:
        raise ValueError("checkpoint index changed between projection reads")
    limit = projections["gate"].get("swiglu_limit")
    if limit != 10.0:
        raise ValueError(f"expected the Flash config's swiglu_limit of 10, found {limit!r}")
    source = {
        "weight_source": "flash-layer3-shared-expert-mlx-affine8-g64",
        "swiglu_limit": limit,
        "projections": projections,
        "source_payload_bytes": sum(p["source_payload_bytes"] for p in projections.values()),
        "dense_fp16_bytes": sum(w.nbytes for w in dense.values()),
        "packed_compute": "three affine8 GPU projections with BF16 activations and native MLX SiLU",
    }

    def predict(x):
        shape = tuple(x.shape)
        if len(shape) != 4 or shape[:3] != (1, IN_FEATURES, 1) or shape[3] < 1:
            raise ValueError(f"unexpected shared expert input shape: {shape}")
        rows = mx.array(x)[0, :, 0, :].T.astype(mx.bfloat16)
        gate = mx.minimum(operations["gate"](rows), limit)
        up = mx.clip(operations["up"](rows), -limit, limit)
        y = operations["down"](nn.silu(gate) * up)
        output = y.T[None, :, None, :].astype(mx.float32)
        mx.eval(output)
        return output

    return dense, source, predict
