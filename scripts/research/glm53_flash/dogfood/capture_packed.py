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


def install(model, mx, rows, steps):
    from glm53_flash_mlx.glm5_next import language as lang
    from mlx_vlm.models import gated_delta as delta
    bindings = {"language": lang, "delta": delta, "gate": lang._dsv32}
    texts = {k: checked(m, k) for k, m in bindings.items()}
    layers = {id(layer): i for i, layer in enumerate(model.model.layers)}
    assert len(layers) == 45
    i = -1

    def start(layer):
        nonlocal i
        i = (i + 1) % len(layers)
        assert layers[id(layer)] == i

    def retain(tag, *values):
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
        expected = position + 1 if i % 4 == 3 else 1
        assert int(n) == expected and i not in steps
        steps[i] = position + 1

    position = -1

    def begin(pos, absolute=None):
        nonlocal position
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
    g2 = sys.argv[1] in ("--regression", "--g2")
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
        coalesce_gap_experts=0, write_mode="per-expert")
    try:
        assert store.num_experts == 288 and eager == 42
        policy = stop_policy.build(pack, processor.tokenizer, version="glm5-eos-v1")
        stop_policy.apply(processor, policy)
        terminal = policy["terminal_ids"]
        assert set(terminal) == {154820, 154827, 154829}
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
        lm = model.language_model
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
            token = prompt[pos] if pos < len(prompt) else generated[-1]
            begin(pos, 0 if regression else pos)
            location = dest / f"p{pos:04}"
            location.mkdir(mode=0o700)
            result = save_position(mx, np, lm, cache, False, pos, token, location,
                                   rows, steps, compact=True, states=case == 0)
            if regression or pos >= len(prompt)-1:
                summaries.append(result)
                generated.append(result["ids"][0])
                if not regression and generated[-1] in terminal:
                    break
            if (pos+1)%8 == 0:
                print("packed positions",pos+1,flush=True)
        mx.synchronize()
        elapsed = time.monotonic_ns()-start
        stats = store.stats()
        assert not stats.get("fill_failures") and not stats.get("poisoned")
        reason = "regression" if regression else "terminal" if generated[-1] in terminal else "length"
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


def save_position(mx, np, lm, cache, parity, pos, token, dest, rows, steps, compact=False, states=False):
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


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(type(error).__name__, [(f.name, f.lineno) for f in traceback.extract_tb(error.__traceback__)[-8:]],
              str(error)[:120] if isinstance(error, ValueError) and str(error).startswith("source") else "",
              file=sys.stderr)
        sys.exit(1)
