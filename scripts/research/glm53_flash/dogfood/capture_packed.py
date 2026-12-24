"""Cold and incremental packed GLM diagnostics. No weight files are modified.

Instrument source-pinned methods in this process only. Return the internal
router scores and FFN values as extra compiled outputs. Hold lazy references
and write raw values after the ordinary final projection has been evaluated.
"""
import ast
import hashlib
import json
import os
from pathlib import Path
import sys
import time
import traceback

PINS = {
    "language": "6de479b6eafc0731e5e965f01f28797a58eecb606e7d5d5657db13642c230196",
    "delta": "e15cd83bfc0bfff3de7a9563aa6978f7e39e0e248cc8a55ca9482f1ce18f54d8",
    "gate": "cd210c73ce3e569ab5270a47a92941cd5ec1450c6ff7b55b8be57c51263f4cb6",
    "loader": "705455fe1c4a2706d72fd937fcc9a3a1f30b3545611fe33cc7f753a1b69b8e5a",
}


def checked(module, key):
    data = Path(module.__file__).read_bytes()
    if hashlib.sha256(data).hexdigest() != PINS[key]:
        raise ValueError("source mismatch " + key)
    return data.decode()


def install(model, mx, rows, steps, *, router_only=False, context=False):
    from glm53_flash_mlx.glm5_next import language as lang
    from mlx_vlm.models import gated_delta as delta
    bindings = {"language": lang, "delta": delta, "gate": lang._dsv32}
    texts = {k: checked(m, k) for k, m in bindings.items()}
    layers = {id(layer): i for i, layer in enumerate(model.model.layers)}
    assert len(layers) == 45
    i = 10 if router_only else -1

    def start(layer):
        nonlocal i
        i = (i + 1) % len(layers)
        assert layers[id(layer)] == i

    def retain(tag, *values):
        if context and tag not in ("kda.conv_state", "kda.recurrent_state", "mla.indexer",
                                  "mla.latent", "mla.selected", "route.ids"):
            return values[0]
        layer = 0 if tag == "input.embedding" else 45 if tag == "final.norm" else i
        key = f"{layer:02}.{tag}"
        if key in rows:
            raise ValueError("duplicate observation " + key)
        rows[key] = values
        return values[0]

    def returned(tup):
        streams, branch, post, comb, operand = tup
        if i >= 3:
            retain("moe.input", operand)
        retain("mhc.ffn", post, comb)
        retain("ffn.output", branch)
        return retain("layer.streams", streams)

    def route(tup):
        ids, weights, corrected = tup
        retain("moe.corrected", corrected)
        retain("route.ids", ids)
        retain("route.weights", weights)
        return ids, weights

    def step(n):
        expected = position + 1 if i % 4 == 3 else width
        assert int(n) == expected and i not in steps
        steps[i] = position + 1

    position = -1

    width = 1

    def begin(pos, absolute=None, size=1):
        nonlocal position, width
        width = size
        assert i in (-1, 44) and (absolute is not None or position + 1 == pos)
        position = pos if absolute is None else absolute
        rows.clear()
        steps.clear()

    def edit(key, cls, method, changes):
        src = texts[key]
        scope = bindings[key]
        tree = ast.parse(src)
        owner = scope
        if cls:
            tree = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == cls)
            owner = getattr(scope, cls)
        node = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == method)
        body = ast.unparse(node)
        for a, b in changes:
            if body.count(a) != 1:
                raise ValueError("source anchor " + method + " " + a)
            body = body.replace(a, b)
        env = dict(vars(scope), observe=retain, enter=start, finish_ffn=returned,
                   take_route=route, record_step=step)
        exec(compile(body, key + "." + method, "exec"), env)
        setattr(owner, method, env[method])

    edit("gate", None, "group_expert_select", [
        ("inds = mx.argpartition", "corrected = scores\n    inds = mx.argpartition"),
        ("return (inds, scores)", "return (inds, scores, corrected)")])
    edit("language", "Glm5NextMoEGate", "__call__", [
        ("return _dsv32.group_expert_select(", "r = _dsv32.group_expert_select("),
        ("self.norm_topk_prob)", "self.norm_topk_prob)\n    return take_route(r)")])
    if router_only:
        return
    edit("language", "Glm5NextMoE", "__call__", [
        ("if self.config.n_shared_experts", "observe('moe.routed', y)\n    if self.config.n_shared_experts"),
        ("y + self.shared_experts(x)", "y + observe('moe.shared', self.shared_experts(x))")])
    edit("delta", None, "gated_delta_update", [
        ("if state is None:", "observe('kda.qkv_beta', q, k, v, beta)\n    observe('kda.decay', g)\n    if state is None:")])
    lang.gated_delta_update = delta.gated_delta_update
    edit("language", "Glm5NextLinearAttention", "__call__", [
        ("cache.advance(S)", "cache.advance(S)\n        observe('kda.conv_state', cache[0])\n"
         "        observe('kda.recurrent_state', cache[1])\n        record_step(S)")])
    edit("language", "Glm5NextIndexer", "__call__", [
        ("T = packed_full.shape[1]", "T = packed_full.shape[1]\n    observe('mla.indexer', packed_full)\n    record_step(T)")])
    edit("language", "Glm5NextSparseAttention", "__call__", [
        ("Kv = kv_latent.shape[2]", "observe('mla.selected', topk_indices)\n        Kv = kv_latent.shape[2]"),
        ("topk_indices = self.indexer(", "observe('mla.latent', kv_latent)\n    topk_indices = self.indexer(")])
    edit("language", "Glm5NextDecoderLayer", "_ffn_block", [
        ("m = self.mlp(self.post_attention_layernorm(xc))",
         "operand = self.post_attention_layernorm(xc)\n    m = self.mlp(operand)"),
        ("return hc_expand(m, residual, post, comb)",
         "return hc_expand(m, residual, post, comb), m, post, comb, operand")])
    edit("language", "Glm5NextDecoderLayer", "__call__", [
        ("residual = x", "enter(self)\n    residual = x"),
        ("r = self.self_attn(", "observe('mhc.attn', post, comb)\n    r = self.self_attn("),
        ("x = hc_expand(", "observe('attention.output', r)\n    x = hc_expand("),
        ("return self._ffn_c(x)", "return finish_ffn(self._ffn_c(x))"),
        ("return self._ffn_block(x)", "return finish_ffn(self._ffn_block(x))")])
    edit("language", "Glm5NextModel", "__call__", [
        ("fa_cache = cache[", "observe('input.embedding', h)\n    fa_cache = cache["),
        ("return self.norm(h)", "return observe('final.norm', self.norm(h))")])


    return begin


def main():
    os.umask(0o077)
    parity = sys.argv[1] == "--g1"
    sequence = sys.argv[1] == "--decode"
    g2 = sys.argv[1] in ("--regression", "--g2", "--router-pair", "--context")
    token, dest, loader, upstream, site, pack = sys.argv[2 if parity or sequence or g2 else 1:]
    tokens = json.loads(Path(token).read_bytes()) if sequence or g2 else [int(token)]
    dest = Path(dest)
    assert sys.flags.isolated and sys.flags.no_site and not sys.flags.optimize
    assert 0 < len(tokens) <= 2048 and not any(dest.iterdir())
    if not g2:
        assert all(type(t) is int and 0 <= t < 154880 for t in tokens)
    sys.path[:0] = [loader, upstream, site]
    import mlx.core as mx
    try:
        if g2:
            return generate(mx, sys.argv[1], tokens, dest, site, pack)
        return capture(mx, parity, tokens, dest, site, pack, sequence)
    finally:
        # Flush in this process on success and on Python exceptions, after
        # releasing the local graph. Preserve the original failure if both fail.
        failed = sys.exc_info()[0] is not None
        try:
            try:
                mx.synchronize()
            finally:
                mx.clear_cache()
        except Exception:
            if not failed:
                raise
            print("MLX teardown failed after capture failure", file=sys.stderr)


CASES = [
    ("r2-perf-code-short", 25), ("r2-perf-reason-short", 47),
    ("r2-perf-tech-medium", 159), ("r2-perf-sustained", 61), ("S", 25), ("M", 149),
]


def isolated_gate(lm, mx, np, plan, dest):
    """Two independent one-row calls with the existing layer-10 gate."""
    pair = Path(plan["pair"])
    assert not pair.is_symlink() and pair.is_file()
    with pair.open("rb") as f:
        data = f.read(16385)
    assert len(data) == 16384 and hashlib.sha256(data).hexdigest() == plan["sha256"]
    words = np.frombuffer(data, "<u2").reshape(2, 4096)
    assert not ((words & 0x7f80) == 0x7f80).any()
    rows = {}
    install(lm, mx, rows, {}, router_only=True)
    gate = lm.model.layers[10].mlp.gate
    files = {}
    for name, raw in zip(("packed", "rust"), words):
        rows.clear()
        x = mx.array(raw.copy(), dtype=mx.uint16).view(mx.bfloat16).reshape(1, 1, 4096)
        ids, weights = gate(x)
        corrected, = rows["10.moe.corrected"]
        mx.eval(ids, weights, corrected)
        for k, a, n, dt in (("corrected.f32", corrected, 288, "<f4"),
                            ("weights.f32", weights, 8, "<f4"),
                            ("ids.u32", ids, 8, "<u4")):
            v = np.asarray(a)
            assert v.size == n and v.dtype == np.dtype(dt) and np.isfinite(v).all()
            buf = v.tobytes()
            key = f"{name}.{k}"
            with (dest / key).open("xb") as out:
                out.write(buf)
            files[key] = {"bytes": len(buf), "sha256": hashlib.sha256(buf).hexdigest()}
    mx.synchronize()
    with (dest / "index.json").open("x") as out:
        json.dump(dict(inputs=plan["sha256"], files=files, layer=10), out, sort_keys=True)


def focus_control(lm, mx, np, tokens, dest, carry):
    """Isolate the observed head-31 key edge and the first layer-0 input jump."""
    from glm53_flash_mlx.glm5_next import language as lang
    checked(lang, "language")
    layer = lm.model.layers[0]
    assert len(tokens) == 211 and layer.is_linear
    def witness(pos):
        raw = read_bytes(pos)
        a = np.frombuffer(raw, "<f4")
        assert a.size == 1163328 and np.isfinite(a).all()
        return a
    checks = dict(line.split() for line in (carry / "stdout.jsonl").read_text().splitlines()
                  if len(line.split()) == 2 and line.split()[0].isdigit())
    def read_bytes(pos):
        raw = (carry / "rows" / f"{pos}.f32").read_bytes()
        assert hashlib.sha256(raw).hexdigest() == checks[str(pos)]
        return raw
    def save(name, arr):
        x = np.asarray(arr.astype(mx.float32), dtype="<f4").reshape(-1)
        assert np.isfinite(x).all()
        raw = x.tobytes()
        with (dest / (name + ".f32")).open("xb") as f:
            f.write(raw)
        print(name, hashlib.sha256(raw).hexdigest(), flush=True)
        return x

    h = lm.model.embed_tokens(mx.array([[tokens[202]]], dtype=mx.int32))
    x = mx.contiguous(mx.broadcast_to(h[:, :, None, :], (1, 1, 4, 4096)))
    xc, post, comb = layer.attn_hc(x)
    y = layer.input_layernorm(xc)
    mx.eval(h, xc, post, comb, y)
    assert np.array_equal(save("normalized", y), witness(202)[:4096])
    save("collapsed", xc)
    save("embedding", h)
    save("post", post)
    save("comb", comb)

    prev, row = witness(166), witness(167)
    # Three stored history taps, then the newest raw projection.
    raw = np.concatenate([prev[4096:77824], row[53248:77824]])
    z = mx.array(raw.reshape(1, 4, 24576), dtype=mx.bfloat16)
    pre = layer.self_attn.conv1d(z)
    k = lang.nn.silu(pre)[..., 8192:16384].reshape(1, 1, 64, 128)
    kk = lang._l2norm(k.astype(mx.float32)).astype(mx.bfloat16)
    mx.eval(pre, k, kk)
    assert np.array_equal(save("k", kk), row[86016:94208])
    save("raw_k", pre[..., 8192:16384])
    save("silu_k", k)


def carry_control(lm, mx, np, tokens, dest):
    """Only layer-zero KDA on the existing M history. No logits or grading."""
    from glm53_flash_mlx.glm5_next import language as lang
    from mlx_vlm.models import gated_delta as delta
    checked(lang, "language")
    checked(delta, "delta")
    layer = lm.model.layers[0]
    assert layer.is_linear and layer.self_attn.fuse_in and len(tokens) == 211
    cache = lm.make_cache()[0]
    emb = lm.model.embed_tokens
    current = {}
    original = delta.gated_delta_kernel
    counts = []
    def capture(q, k, v, g, beta, state, *rest, **kw):
        counts.append(q.shape[1])
        if q.shape[1] == 1:
            current.update(q=q, k=k, v=v, decay=g, beta=beta)
        return original(q, k, v, g, beta, state, *rest, **kw)
    delta.gated_delta_kernel = capture
    try:
        for j in range(147, 211):
            # The first packed embedding call takes all 149 real prompt IDs.
            h = emb(mx.array([tokens[:149] if j == 147 else [tokens[j]]], dtype=mx.int32))
            if j == 147:
                h = h[:, :148]
            x = mx.contiguous(mx.broadcast_to(h[:, :, None, :], (1, h.shape[1], 4, 4096)))
            inp = layer.input_layernorm(layer.attn_hc(x)[0])
            current.clear()
            y = layer.self_attn(inp, lang.create_ssm_mask(h, cache), cache)
            mx.eval(cache.state, y)
            if j == 147:
                continue
            assert counts[-1] == 1 and len(current) == 5
            values = [inp, cache[0], current["q"], current["k"], current["v"],
                      current["beta"], current["decay"], cache[1], y]
            assert [a.size for a in values] == [4096,73728,8192,8192,8192,64,8192,1048576,4096]
            assert all(a.dtype == (mx.float32 if k in (6,7) else mx.bfloat16)
                       for k,a in enumerate(values))
            data = b"".join(np.asarray(a.astype(mx.float32),dtype="<f4").tobytes() for a in values)
            assert np.isfinite(np.frombuffer(data, "<f4")).all()
            with (dest / f"{j}.f32").open("xb") as fp:
                fp.write(data)
            print(j, hashlib.sha256(data).hexdigest(), flush=True)
        assert counts == [148] + [1] * 63
    finally:
        delta.gated_delta_kernel = original


def forget_control(lm, mx, np, prompt, dest):
    """Isolate one prefill projection. Do not grade the resulting state."""
    from glm53_flash_mlx.glm5_next import language as lang
    from mlx_vlm.models import gated_delta as delta
    checked(lang, "language")
    checked(delta, "delta")
    layer = lm.model.layers[0]
    att = layer.self_attn
    assert layer.is_linear and att.fuse_in and len(prompt) == 149
    proj = att.forget_gate.f_b_proj
    assert (proj.bits, proj.group_size) == (8, 64) and not hasattr(proj, "bias")
    assert proj.weight.shape == (8192, 32)
    observations = []
    original = lang.gated_delta_update
    assert original is delta.gated_delta_update

    def record(*args, **kw):
        observations.append((args, kw))
        return original(*args, **kw)

    cache = lm.make_cache()[0]
    emb = lm.model.embed_tokens
    lang.gated_delta_update = record
    try:
        for h in (emb(mx.array([prompt], dtype=mx.int32))[:, :148],
                  emb(mx.array([[prompt[148]]], dtype=mx.int32))):
            mask = lang.create_ssm_mask(h, cache)
            x = mx.contiguous(mx.broadcast_to(h[:, :, None, :], (1, h.shape[1], 4, 4096)))
            inp = layer.input_layernorm(layer.attn_hc(x)[0])
            if h.shape[1] == 148:
                pre = inp
            att(inp, mask, cache)
            mx.eval(cache.state)
    finally:
        lang.gated_delta_update = original
    (a, kw), (last, last_kw) = observations
    assert kw["state"] is None and a[3].shape == (1, 148, 64, 128)
    fa = att._fused_in_proj(pre)[3]
    assert fa.dtype == mx.bfloat16 and fa.shape == (1, 148, 128)
    batch = proj(fa).reshape(a[3].shape)
    assert bool(mx.array_equal(batch, a[3]).item())
    # Same packed projection. Vary only dispatch from [148,128] to the
    # candidate's one row and two 4096-output tiles.
    def tile(i, j):
        s = slice(j, j+4096)
        return mx.quantized_matmul(mx.contiguous(fa[0, i:i+1]), proj.weight[s],
                                   proj.scales[s], proj.biases[s], transpose=True,
                                   group_size=64, bits=8)

    single = mx.concatenate([mx.concatenate([tile(i, j) for j in (0, 4096)], axis=1)
                             for i in range(148)], axis=0).reshape(batch.shape)
    alternate = original(*a[:3], single, *a[4:], **kw)[1]
    changed = original(*last, **dict(last_kw, state=alternate))[1]
    packed = cache[1]
    mx.eval(batch, single, packed, changed)
    files = {}
    for key, state in (("batch", packed), ("single", changed)):
        raw = np.asarray(state)
        assert raw.shape == (1, 64, 128, 128) and raw.dtype == np.float32 and np.isfinite(raw).all()
        data = raw.tobytes()
        with (dest / (key + ".f32")).open("xb") as f:
            f.write(data)
        files[key] = hashlib.sha256(data).hexdigest()
    x, y = (np.asarray(z.astype(mx.float32)) for z in (batch, single))
    assert np.isfinite(x).all() and np.isfinite(y).all()
    mx.synchronize()
    with (dest / "index.json").open("x") as f:
        json.dump(dict(layer=0, position=148, total=x.size, unequal=int((x != y).sum()),
                       max_abs=float(np.max(np.abs(x-y))), files=files), f)


def output_control(lm, mx, np, prompt, dest):
    """Hold prefill layer input fixed. Replace one matrix call at a time."""
    from glm53_flash_mlx.glm5_next import language as lang
    checked(lang, "language")
    layer = lm.model.layers[0]
    att = layer.self_attn
    assert layer.is_linear and att.fuse_in and len(prompt) == 149
    emb = lm.model.embed_tokens(mx.array([prompt], dtype=mx.int32))[:, :148]
    x = mx.contiguous(mx.broadcast_to(emb[:, :, None, :], (1, 148, 4, 4096)))
    inp, post, comb = layer.attn_hc(x)
    inp = layer.input_layernorm(inp)
    mx.eval(inp, post, comb)
    cls = type(att.o_proj)
    original = cls.__call__
    targets = dict(gate=att.g_b_proj, output=att.o_proj)
    originals = {}

    def tiled(proj, z):
        assert (proj.bits, proj.group_size) == (8, 64) and not hasattr(proj, "bias")
        assert z.shape[:2] == (1, 148) and z.dtype == mx.bfloat16
        tiles = []
        for i in range(0, proj.weight.shape[0], 4096):
            s = slice(i, i + 4096)
            w, sc, b = proj.weight[s], proj.scales[s], proj.biases[s]
            tiles.append(mx.concatenate([
                mx.quantized_matmul(mx.contiguous(z[0, j:j+1]), w, sc, b,
                                    transpose=True, group_size=64, bits=8)
                for j in range(148)], axis=0))
        return mx.concatenate(tiles, axis=-1)[None, :, :]

    def call(proj, z):
        for name, target in targets.items():
            if proj is target:
                if selected is None:
                    value = original(proj, z)
                    originals[name] = (z, value)
                    return value
                if selected == name:
                    assert bool(mx.array_equal(z, originals[name][0]).item()) and not changed
                    changed.append(tiled(proj, z))
                    return changed[0]
        return original(proj, z)

    def stats(p, r):
        assert p.shape == r.shape and p.dtype == r.dtype == mx.bfloat16
        a, b = [np.asarray(y.astype(mx.float32)) for y in (p, r)]
        assert np.isfinite(a).all() and np.isfinite(b).all()
        d = np.abs(a - b)
        return dict(n=a.size, unequal=int((d != 0).sum()), max_abs=float(d.max()),
                    sum_abs=float(d.sum(dtype=np.float64)))

    results = {}
    cls.__call__ = call
    try:
        for selected in (None, "gate", "output"):
            changed = []
            cache = lm.make_cache()[0]
            branch = att(inp, lang.create_ssm_mask(emb, cache), cache)
            merged = lang.hc_expand(branch, x, post, comb)
            streams = layer._ffn_block(merged)
            mx.eval(branch, streams)
            if selected is None:
                baseline = (branch, streams)
                assert set(originals) == set(targets)
            else:
                results[selected] = dict(projection=stats(originals[selected][1], changed[0]),
                                         attention=stats(baseline[0], branch),
                                         streams=stats(baseline[1], streams))
    finally:
        cls.__call__ = original
    mx.synchronize()
    with (dest / "index.json").open("x") as f:
        json.dump(results, f, allow_nan=False)


# The complete, previously frozen real-generation-v1 long-synthesis user turn.
# A single-stream causal append. Heads end real chunks, never peek into later input.
CONTEXT_HASH = "8670dce17efd1a418e3c049d9e6482e4ac7f74a4dd500e6e727e85cce500615d"
HEADS = (33, 2047, 2051, 2083)
ENDS = (33, *range(273, 1954, 240), 2047, 2051, 2083, 2319, 2555, 2791, 2792)


def capture_context(lm, store, mx, np, prompt, dest, terminal):
    assert len(prompt) == 2792 and all(type(x) is int and 0 <= x < 154880 for x in prompt)
    assert hashlib.sha256(np.array(prompt, "<u4").tobytes()).hexdigest() == CONTEXT_HASH
    rows, steps = {}, {}
    cache = lm.make_cache()
    begin = install(lm, mx, rows, steps, context=True)
    tokens, forced = list(prompt), []
    start = 0
    for end in (*ENDS, *range(2793, 2801)):
        if start >= 2792:
            assert winner not in terminal
            forced.append(winner)
            tokens.append(winner)
        assert 1 <= end - start <= 255 and len(tokens) >= end
        begin(end - 1, end - 1, end - start)
        ids = mx.array([tokens[start:end]], dtype=mx.int32)
        print("context append", start, end, flush=True)
        logits = lm(inputs=ids, cache=cache, num_logits_to_keep=1).logits
        assert logits.shape == (1, 1, 154880) and len(steps) == 45
        top = mx.argmax(logits[0, -1])
        mx.eval(logits, top, [c.state for c in cache])
        winner = int(top.item())
        if end in HEADS or end >= 2792:
            folder = dest / f"p{end-1:04}"
            folder.mkdir(mode=0o700)
            files, routes = {}, []

            def floats(name, arr):
                name += ".f32"
                assert arr.size and np.isfinite(arr).all() and name not in files
                raw = arr.astype("<f4", copy=False).tobytes()
                with (folder / name).open("xb") as f:
                    f.write(raw)
                files[name] = dict(shape=list(arr.shape), bytes=len(raw),
                                   sha256=hashlib.sha256(raw).hexdigest())

            values = np.asarray(logits[0, -1].astype(mx.float32))
            assert winner == np.argmax(values)
            floats("logits", values)
            for i in range(45):
                def get(tag):
                    a, = rows[f"{i:02}.{tag}"]
                    return np.asarray(a.astype(mx.float32))
                if i >= 3:
                    experts = get("route.ids").reshape(end-start, 8)[-1]
                    assert len(set(experts)) == 8 and (experts >= 0).all() and (experts < 288).all()
                    routes.append([int(v) for v in experts])
                for tag in (("mla.latent", "mla.indexer") if i % 4 == 3 else
                            ("kda.conv_state", "kda.recurrent_state")):
                    a = get(tag)
                    if tag.startswith("mla."):
                        assert a.size == end * (512 if tag.endswith("latent") else 257)
                    floats(f"{i:02}.{tag}", a)
                if i % 4 == 3 and end > 2048:
                    idx = get("mla.selected").reshape(end-start, -1)[-1]
                    assert (idx >= -1).all() and (idx < end).all()
                    valid = idx[idx >= 0]
                    assert len(set(valid)) == len(valid) == 2048 + end % 4
                    assert set(range(end-end % 4, end)) <= set(valid)
                    floats(f"{i:02}.mla.selected", valid)
                assert steps[i] == end
                floats(f"{i:02}.state.offset", np.asarray([end]))
            with (folder / "index.json").open("x") as f:
                json.dump(dict(position=end-1, input_id=tokens[end-1], winner=winner, routes=routes,
                               files=files, start=start, end=end), f, sort_keys=True, allow_nan=False)
        print("context position", end-1, "winner", winner, flush=True)
        start = end
    mx.synchronize()
    stats = store.stats()
    assert not stats.get("fill_failures") and not stats.get("poisoned")
    assert store.prefill_mode == "stream" and stats["stream_waves"] > 0
    print("context streaming", store.capacity, stats["stream_waves"], flush=True)
    with (dest / "context.json").open("x") as f:
        json.dump(dict(prompt=prompt, forced=forced, ends=ENDS, heads=HEADS, input_sha256=CONTEXT_HASH),
                  f, allow_nan=False)


def generate(mx, mode, plan, dest, site, pack):
    import numpy as np
    import run_offload
    import stop_policy
    import pulsar_slot_store
    from mlx_vlm.prompt_utils import apply_chat_template
    checked(run_offload, "loader")
    assert Path(mx.__file__).resolve().is_relative_to(Path(site).resolve())
    for mod, expected in [(stop_policy, "9b7712c37e305c881bacdcc732cadaf6a601aabe8ce251feae792a547f1febf4"),
                          (pulsar_slot_store, "8118887894e6c4dd70b6b73bdbc0fc12f51bbdd54b834b8de6bf311c827128a1")]:
        assert hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest() == expected
    model, processor, config, store, eager = run_offload.load_offloaded(
        pack, 60., lazy=True, store_policy="slot", warm_start=False, wire=False,
        coalesce_gap_experts=0, write_mode="per-expert",
        # Transient expert stacks for multirow long-prefill waves only.
        # Preserve slot capacity, wave boundaries, precision and decode.
        prefill_mode="stream" if mode == "--context" else "store")
    try:
        assert store.num_experts == 288 and eager == 42
        policy = stop_policy.build(pack, processor.tokenizer, version="glm5-eos-v1")
        stop_policy.apply(processor, policy)
        terminal = policy["terminal_ids"]
        assert set(terminal) == {154820, 154827, 154829}
        if mode == "--context":
            return capture_context(model.language_model, store, mx, np, plan["prompt"], dest, terminal)
        if mode == "--router-pair":
            return isolated_gate(model.language_model, mx, np, plan, dest)
        regression = mode == "--regression"
        if regression:
            prompt = plan
            assert prompt == [9703,785,10229,59190,16,750,2514,0]
            case, limit = None, 1
        else:
            case, limit = plan["case"], plan["count"]
            assert 0 <= case < 6 and limit in (32,64)
            pid, length = CASES[case]
            collection = "perf_sm_r3.json" if case >= 4 else "perf_heldout_r2.json"
            raw = (Path(plan["inputs"]) / collection).read_bytes()
            digest = ("62a0b1b1bd4e759a77cd39d6f720c69b19160d8fa97794e37d711494d1bd0336" if case >= 4
                      else "c76dd5cdb2fc8d513d9522ca7c124fad479e2572d8202b7918895e63e7dacc55")
            assert hashlib.sha256(raw).hexdigest() == digest
            item, = (p for p in json.loads(raw)["prompts"] if p["id"] == pid)
            rendered = apply_chat_template(processor, config, item["text"], num_images=0, reasoning_effort="low")
            prompt = processor.tokenizer.encode(rendered)
            assert len(prompt) == length
        # Diagnostic only. Replay the saved reference prefix rather than
        # feeding predictions back into the next step. There is no grade.
        probe = not regression and "m63_history" in plan
        if probe:
            raw = Path(plan["m63_history"]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == "6af4496b49bebb4c39d0e2aab852597dc25c4d1fa0f13956e461c3147837986e"
            history = json.loads(raw)
            assert case == history["case"] == 5 and prompt == history["prompt"]
            assert history["count"] == limit == len(history["tokens"]) == 64
            assert plan["serving_prefill"] and history["prefill"] == len(prompt)-1 == 148
            assert not set(terminal).intersection(history["tokens"][:62])
        lm = model.language_model
        if probe and plan.get("focus_carry"):
            return focus_control(lm, mx, np, prompt + history["tokens"][:62], dest,
                                 Path(plan["focus_carry"]))
        if probe and plan.get("carry_control"):
            return carry_control(lm, mx, np, prompt + history["tokens"][:62], dest)
        if probe and plan.get('forget_control'):
            return forget_control(lm, mx, np, prompt, dest)
        if probe and plan.get('output_control'):
            return output_control(lm, mx, np, prompt, dest)
        rows, steps = {}, {}
        cache = None
        generated, summaries = [], []
        start = time.monotonic_ns()
        prefill = len(prompt)-1 if not regression and plan.get("serving_prefill", False) else 0
        if prefill:
            # The serving loop consumes all but the last prompt token as a
            # single chunk (these six prompts are shorter than 256 tokens).
            assert 0 < prefill < 256
            cache = lm.make_cache()
            ids = mx.array([prompt], dtype=mx.int32)
            embeds = lm.model.embed_tokens(ids)
            print("serving prefill start", prefill, flush=True)
            lm(inputs=ids[:, :prefill], inputs_embeds=embeds[:, :prefill],
               cache=cache, n_to_process=prefill)
            mx.eval([c.state for c in cache])
            print("prefill populated", prefill, flush=True)
        begin = install(lm, mx, rows, steps)
        for pos in range(prefill, len(prompt)+limit-1):
            if pos == 0 or regression:
                cache = lm.make_cache()
            token = prompt[pos] if pos < len(prompt) else (
                history["tokens"][pos-len(prompt)] if probe else generated[-1])
            full = probe and pos == 210
            begin(pos, 0 if regression else pos)
            location = dest / f"p{pos:04}"
            location.mkdir(mode=0o700)
            result = save_position(mx, np, lm, cache, False, pos, token, location,
                                   rows, steps, compact=not full, states=case == 0,
                                   prefix_probe=probe and pos in (148, 209))
            if regression or pos >= len(prompt)-1:
                summaries.append(result)
                generated.append(result["ids"][0])
                if full or (not probe and not regression and generated[-1] in terminal):
                    break
            if (pos+1)%8 == 0:
                print("packed positions",pos+1,flush=True)
        mx.synchronize()
        elapsed = time.monotonic_ns()-start
        stats = store.stats()
        assert not stats.get("fill_failures") and not stats.get("poisoned")
        reason = ("m63-diagnostic" if probe else "regression" if regression else
                  "terminal" if generated[-1] in terminal else "length")
        with (dest / "sequence.json").open("x") as f:
            json.dump(dict(case=case, prompt=prompt, count=limit, tokens=generated, top=summaries,
                           reason=reason, elapsed_ns=elapsed, terminal=terminal, prefill=prefill),f,allow_nan=False)
        print("packed finished",len(generated),reason,flush=True)
    finally:
        store._pool.shutdown(wait=True)


def capture(mx, parity, tokens, dest, site, pack, sequence):
    token = tokens[0]
    import numpy as np
    import run_offload
    checked(run_offload, "loader")
    assert Path(mx.__file__).resolve().is_relative_to(Path(site).resolve())
    model, processor, _, store, eager = run_offload.load_offloaded(
        pack, 8.0, lazy=True, store_policy="lru", warm_start=False, wire=False)
    assert store.num_experts == 288 and eager == 42
    tokenizer = getattr(processor, "tokenizer", processor)
    if parity:
        declared = json.loads(Path(__file__).with_name("g1_inputs.json").read_bytes())
        literals = {v: k for k, v in declared["primary"] + declared["reserve"]}
        assert tokenizer.encode(literals[token], add_special_tokens=False) == [token]
    elif token == 9703:
        assert tokenizer.encode("Hello", add_special_tokens=False) == [9703]
    lm = model.language_model
    rows, steps = {}, {}
    if not parity:
        begin = install(lm, mx, rows, steps)
    cache = lm.make_cache()
    for pos, token in enumerate(tokens):
        if not parity:
            begin(pos)
        target = dest
        if sequence:
            target = dest / f"p{pos:04}"
            target.mkdir(mode=0o700)
        save_position(mx, np, lm, cache, parity, pos, token, target, rows, steps)


def save_position(mx, np, lm, cache, parity, pos, token, dest, rows, steps, compact=False, states=False, prefix_probe=False):
    index = {}
    t = time.monotonic_ns()
    logits = lm(mx.array([[token]], dtype=mx.int32), cache=cache).logits
    assert logits.shape == (1, 1, 154880)
    winner = mx.argmax(logits[0, -1, :], axis=-1)
    mx.eval(logits, winner)
    elapsed = time.monotonic_ns() - t
    if not compact:
        print("diagnostic winner", int(winner.item()), flush=True)

    def store_row(name, pieces):
        assert name not in index
        dims, raw = [], bytearray()
        for shape, typ, data in pieces:
            dims.append([list(shape), typ, len(data)])
            raw.extend(data)
        with (dest / (name + ".bin")).open("xb") as f:
            f.write(raw)
        index[name] = [dims, hashlib.sha256(raw).hexdigest()]

    def cpu(a):
        if a.dtype == mx.bfloat16:
            raw = np.asarray(a.view(mx.uint16), dtype="<u2")
            if ((raw & 0x7f80) == 0x7f80).any():
                raise ArithmeticError("nonfinite BF16")
            return a.shape, "bf16", raw.tobytes()
        x = np.asarray(a)
        assert x.dtype.kind in "fiu" and np.isfinite(x).all()
        return a.shape, x.dtype.str, x.tobytes()

    store_row("logits", [cpu(logits)])
    if parity:
        mx.synchronize()
        with (dest / "index.json").open("x") as f:
            json.dump(dict(mode="g1", input_id=token, winner=int(winner.item()),
                           elapsed_ns=elapsed, files=index), f, sort_keys=True)
        return
    if compact:
        assert len(steps) == 45 and all(z == (pos+1 if states else next(iter(steps.values()))) for z in steps.values())
        groups = [rows[f"{i:02}.route.ids"][0] for i in range(3,45)]
        mx.eval(*groups)
        routes = [np.asarray(a).reshape(-1).tolist() for a in groups]
        assert all(len(r) == len(set(r)) == 8 and min(r) >= 0 and max(r)<288 for r in routes)
        if prefix_probe:
            for name, group in rows.items():
                if name.startswith("00.kda."):
                    mx.eval(*group)
                    store_row(name, [cpu(x) for x in group])
        if states:
            for name, group in rows.items():
                if name[3:] in ("kda.conv_state","kda.recurrent_state","mla.latent","mla.indexer"):
                    mx.eval(*group)
                    store_row(name, [cpu(x) for x in group])
        row = np.asarray(logits[0,-1,:].astype(mx.float32))
        best = np.argsort(-row, kind="stable")[:2]
        assert int(best[0]) == int(winner.item())
        summary = dict(ids=best.tolist(), values=row[best].tolist())
        with (dest / "index.json").open("x") as f:
            json.dump(dict(position=pos, input_id=token, elapsed_ns=elapsed, files=index,
                           routes=routes, offsets=steps, top=summary),f,sort_keys=True,allow_nan=False)
        return summary
    for name, group in rows.items():
        mx.eval(*group)
        store_row(name, [cpu(x) for x in group])
    assert len(steps) == 45
    for i, offset in steps.items():
        # ArraysCache.advance consumes a length. It has no public cold offset.
        store_row(f"{i:02}.state.offset", [([1], "<i4", np.array([offset], "<i4").tobytes())])
    for i in range(3, 45):
        ids = np.asarray(rows[f"{i:02}.route.ids"][0]).reshape(-1)
        c = np.asarray(rows[f"{i:02}.moe.corrected"][0]).reshape(-1)
        assert len(set(ids.tolist())) == 8 and len(c) == 288
        gap = c[ids].min() - np.delete(c, ids).max()
        store_row(f"{i:02}.route.gap", [([1], "<f4", np.array([gap], "<f4").tobytes())])
    mx.synchronize()
    with (dest / "index.json").open("x") as f:
        json.dump(dict(mode="diagnostic", position=pos, input_id=token, winner=int(winner.item()),
                       elapsed_ns=elapsed, files=index), f, sort_keys=True)
    row = np.asarray(logits[0, -1, :].astype(mx.float32))
    best = np.argsort(-row, kind="stable")[:2]
    assert int(best[0]) == int(winner.item())
    return dict(ids=best.tolist(), values=row[best].tolist())


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(type(error).__name__, [(f.name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-8:]],
              str(error)[:120] if isinstance(error, ValueError) and str(error).startswith("source") else "",
              file=sys.stderr)
        sys.exit(1)
