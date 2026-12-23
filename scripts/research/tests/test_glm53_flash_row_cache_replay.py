"""Offline checks of the RowCache replay (no model, no mlx, standard library only).

The call order and the counters are also pinned to the Rust code itself: REAL_CALLS and REAL_COUNTERS were logged on
2026-12-23 at 74608245 by building an unmodified graph.rs against a recording provider, and RowCache::project copied
verbatim over stub storage. Its routes follow `formula` below."""
import contextlib
import copy
import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "glm53_flash/dogfood/replay_row_cache.py"
TEXT = SOURCE.read_text(encoding="utf-8")


def load(text=TEXT):
    module = types.ModuleType("replay_row_cache_under_test")
    module.__file__ = str(SOURCE)
    exec(compile(text, str(SOURCE), "exec"), module.__dict__)
    return module


TOOL = load()

# (prefill rows, decode steps, SHA-256 of the ordered `linear` and `prefill_key` calls) for the production shape.
REAL_CALLS = (3, 2, "e76c915b5640852a7d675dbe3107e8182c4a77e2c7804b419676d40c7df83fe4")
# A small shape with several blocks per matrix and ragged last blocks, and what the real RowCache counted on it.
SMALL = dict(d=128, vocab=10000, layers=9, dense_layers=3, dense_ff=8256, expert_ff=4160, experts=40, select=3,
             kda_h=70, kda_d=64, sparse_h=5, sparse_d=64, qrank=192, latent=256, index_h=3, index_d=64)
REAL_LIMIT = 100_000_000
# prefill of 5 rows, then 11 steps: blocks, misses, miss_bytes, cache_bytes, tile read calls
REAL_COUNTERS = [
    (775, 485, 87806080, 87806080, 36369),
    (274, 184, 43299920, 99960528, 14964),
    (274, 90, 16174080, 99960528, 7128),
    (274, 85, 15275520, 99960528, 6732),
] + [(274, 90, 16174080, 99960528, 7128)] * 8


def formula(shape, positions):
    """Fixed routes: collisions step forward, order is provider order and is not sorted."""
    out = []
    for t in range(positions):
        table = []
        for layer in range(shape.layers - shape.dense_layers):
            ids = []
            for k in range(shape.select):
                v = (37 * t + 11 * layer + 53 * k * (1 + t % 3)) % shape.experts
                while v in ids:
                    v = (v + 1) % shape.experts
                ids.append(v)
            table.append(ids)
        out.append(table)
    return out


def split(routes, prefill):
    return [routes[:prefill]] + [[table] for table in routes[prefill:]]


def reference(entries, limit):
    """A second cache in the shape of the Rust code: an unordered list, explicit stamps and a minimum scan."""
    cache, clock, out = [], 0, []
    for blocks in entries:
        count = [0, 0, 0]
        for block in blocks:
            clock += 1
            count[0] += 1
            hit = next((line for line in cache if line[1] == block.key), None)
            if hit is None:
                while sum(line[2] for line in cache) + block.bytes > limit:
                    cache.remove(min(cache, key=lambda line: line[0]))
                hit = [clock, block.key, block.bytes]
                cache.append(hit)
                count[1] += 1
                count[2] += block.bytes
            hit[0] = clock
        out.append((*count, sum(line[2] for line in cache)))
    return out


class Model(unittest.TestCase):
    """The sequence and the cache. Mutants re-runs this class against changed copies of the tool."""
    tool = TOOL

    def short(self, calls):
        return " ".join(c.path.replace("language_model.model.layers.", "").replace("language_model.", "")
                        .replace(".self_attn", "").replace(".mlp", "").replace("_proj", "")
                        + ("" if c.group is None else f":{c.group}") for c in calls)

    def totals(self, entries, limit, policy="lru"):
        return [tuple(self.tool.entry_total(e)[k] for k in self.tool.COUNTERS)
                for e in self.tool.replay(entries, limit, policy)]

    def pattern(self, touches, limit, policy="lru"):
        """One letter per touch: miss or hit. Touches are (name, bytes) or name, one byte each; E... is an expert."""
        blocks = []
        for item in touches:
            name, size = item if isinstance(item, tuple) else (item, 1)
            blocks.append(self.tool.Block((name, None, 0), "expert" if name[0] == "E" else "dense", size, 0, 0))
        out = self.totals([[b] for b in blocks], limit, policy)
        return "".join("m" if row[1] else "h" for row in out), [row[3] for row in out]

    # 1. geometry
    def test_production_geometry(self):
        flash = self.tool.FLASH
        routes = formula(flash, 1)
        step = self.tool.replay([self.tool.entry_blocks(flash, routes)], 1 << 60)[0]
        self.assertEqual({c: (v["blocks"], v["miss_bytes"]) for c, v in step.items()},
                         dict(dense=(760, 8506245120), head=(1408, 196083712), expert=(1008, 4756340736)))
        total = self.tool.entry_total(step)
        self.assertEqual((total["blocks"], total["miss_bytes"]), (3176, 13458669568))
        for rows in (2, 24):
            self.assertEqual(len(self.tool.entry_blocks(flash, routes * rows)), 2679 * rows)
        expert, = self.tool.blocks_of(self.tool.Call("x.mlp.switch_mlp.gate_proj", 3, 2048, 4096))
        self.assertEqual((expert.bytes, expert.tile_reads, expert.block_reads), (4718592, 96, 3))
        wide = self.tool.blocks_of(self.tool.Call("x.o_proj", None, 4096, 16384))
        self.assertEqual([(b.tile_reads, b.block_reads) for b in wide], [(192, 18)])
        ragged = self.tool.blocks_of(self.tool.Call("language_model.lm_head", None, 154880, 4096))
        self.assertEqual((len(ragged), ragged[-1].key[2], ragged[-1].tile_reads), (38, 151552, 156))

    # The Rust graph's own call log
    def test_calls_match_the_real_graph(self):
        prefill, decode, digest = REAL_CALLS
        flash = self.tool.FLASH
        log = hashlib.sha256()
        for e, rows in enumerate(split(formula(flash, prefill + decode), prefill)):
            log.update(f"# {e}\n".encode())
            for c in self.tool.entry_calls(flash, rows):
                log.update(f"{c.path} {'-' if c.group is None else c.group} {c.rows} {c.cols}\n".encode())
        self.assertEqual(log.hexdigest(), digest)

    def test_counters_match_the_real_row_cache(self):
        small = self.tool.Shape(**SMALL)
        entries = [self.tool.entry_blocks(small, rows) for rows in split(formula(small, 16), 5)]
        got = [tuple(self.tool.entry_total(e)[k] for k in (*self.tool.COUNTERS, "tile_reads"))
               for e in self.tool.replay(entries, REAL_LIMIT)]
        self.assertEqual(got, REAL_COUNTERS)

    # 2. hand-worked small cases
    def tiny(self, **change):
        return self.tool.Shape(**{**dict(d=64, vocab=128, layers=1, dense_layers=0, dense_ff=64, expert_ff=64,
                                         experts=9, select=1, kda_h=1, kda_d=64, sparse_h=1, sparse_d=64, qrank=64,
                                         latent=64, index_h=1, index_d=64), **change})

    def test_hand_written_order(self):
        s = self.tiny(layers=4, dense_layers=3, select=2, sparse_h=2)
        kda = "{0}.q {0}.k {0}.v {0}.forget_gate.f_a {0}.forget_gate.f_b {0}.g_a {0}.g_b {0}.b {0}.o "
        ffn = "{0}.gate {0}.up {0}.down "
        mla = ("3.q_a 3.q_b 3.kv_a_with_mqa 3.indexer.wq_b 3.indexer.wk "
               "3.embed_q:0 3.unembed_out:0 3.embed_q:1 3.unembed_out:1 3.o ")
        moe = ("3.switch_mlp.gate:{0} 3.switch_mlp.up:{0} 3.switch_mlp.down:{0} "
               "3.switch_mlp.gate:{1} 3.switch_mlp.up:{1} 3.switch_mlp.down:{1} "
               "3.shared_experts.gate 3.shared_experts.up 3.shared_experts.down ")
        self.assertEqual(self.short(self.tool.entry_calls(s, [[[7, 2]]])),
                         "".join((kda + ffn).format(i) for i in range(3)) + mla + moe.format(7, 2) + "lm_head")
        self.assertEqual(self.short(self.tool.entry_calls(s, [[[7, 2]], [[5, 8]]])),
                         mla + moe.format(7, 2) + mla + moe.format(5, 8) + "lm_head lm_head")

    def test_hand_worked_cache(self):
        # In units of 256 bytes: expert blocks 9, shared blocks 17, lm_head 34. Two prefills of two rows.
        s = self.tiny()
        entries = [self.tool.entry_blocks(s, [[[a]], [[b]]]) for a, b in ((0, 1), (2, 1))]
        self.assertEqual([b.bytes // 256 for b in entries[0]], [9, 9, 9, 17, 17, 17] * 2 + [34, 34])
        steps = self.totals([[b] for blocks in entries for b in blocks], 105 * 256)
        # Row 1 of the first entry fills the cache to exactly 105 with no eviction. lm_head then needs four victims.
        self.assertEqual("".join("m" if r[1] else "h" for r in steps),
                         "mmm mmm mmm hhh mh".replace(" ", "") + "mmm mmm mmm hhh mh".replace(" ", ""))
        self.assertEqual([r[3] // 256 for r in steps],
                         [9, 18, 27, 44, 61, 78, 87, 96, 105, 105, 105, 105, 103, 103,
                          103, 103, 95, 95, 95, 78, 87, 96, 105, 105, 105, 105, 103, 103])

    def test_two_victims_and_exact_fit(self):
        a, b, c, d = ("A", 4), ("B", 3), ("C", 5), ("D", 6)
        # C: total 7 == 12 - 5, nothing leaves. D: 12 > 6, A leaves (8), C leaves (3). A: D leaves.
        self.assertEqual(self.pattern([a, b, c, b, d, b, a, b, c], 12),
                         ("mmmhmhmhm", [4, 7, 12, 12, 9, 9, 7, 7, 12]))
        with self.assertRaises(self.tool.Refused):
            self.pattern([("A", 13)], 12)

    # 3. differential
    def test_second_implementation_agrees(self):
        small = self.tool.Shape(**SMALL)
        entries = [self.tool.entry_blocks(small, rows) for rows in split(formula(small, 13), 5)]
        for limit in (45_000_000, 70_000_000, 100_000_000):
            self.assertEqual(self.totals(entries, limit), reference(entries, limit))

    # 4. every-step blocks at the real shape and limit
    def test_every_step_blocks_stay_after_the_first_step(self):
        flash = self.tool.FLASH
        entries = [self.tool.entry_blocks(flash, rows) for rows in split(formula(flash, 36), 24)]
        out = self.tool.replay(entries, self.tool.LIMIT)
        self.assertGreaterEqual(out[1]["dense"]["misses"], 497)     # KDA and dense FFN were never cached
        for entry in out[2:]:
            self.assertEqual((entry["dense"]["misses"], entry["head"]["misses"]), (0, 0))
            self.assertGreater(entry["expert"]["misses"], 0)

    # 7. policies
    def test_min_is_never_worse_on_equal_blocks(self):
        for names in ([f"E{(i * i * i + 5 * i) % 29}" for i in range(400)], [f"E{i % 10}" for i in range(100)]):
            for limit in range(1, 30):
                low, lru = (self.pattern(names, limit, p)[0].count("m") for p in ("min", "lru"))
                self.assertLessEqual(low, lru)
        self.assertLess(self.pattern(names, 8, "min")[0].count("m"), self.pattern(names, 8)[0].count("m"))

    def test_min_by_hand(self):
        self.assertEqual(self.pattern("ABCABC", 2, "min")[0], "mmmhmh")
        # Neither A nor B returns: the one touched longer ago leaves.
        self.assertEqual(self.pattern([("A", 2), ("B", 1), ("C", 1)], 3, "min")[1], [2, 3, 2])

    def test_lru2_by_hand(self):
        # C: B was touched once and leaves before A. D: B is back with its earlier touch remembered, so A (2nd most
        # recent touch 2) leaves before B (3). A: D was touched once and leaves.
        self.assertEqual(self.pattern("AABCABDAB", 2, "lru2")[0], "mhmmhmmmh")
        self.assertEqual(self.pattern("AABCABDAB", 2, "lru")[0], "mhmmmmmmm")

    def test_lfu_decay_by_hand(self):
        # D is dense: never a victim. E2 comes back with its count of 1 remembered, so E1 (2) ties it and is older.
        names = ["D", "E1", "E1", "E2", "E3", "D", "E2", "E3", "D", "E2", "E1"]
        self.assertEqual(self.pattern(names, 3, "lfu-decay")[0], "mmhmmhmmhhm")
        with patch.object(self.tool, "LFU_DECAY_EVERY", 2):
            # Four early touches of E1 decay to 0.75, two later ones of E2 to 1.
            self.assertEqual(self.pattern(["E1"] * 4 + ["E2"] * 2 + ["E3", "E2"], 2, "lfu-decay")[0], "mhhhmhmh")
        self.assertEqual(self.tool.LFU_DECAY_EVERY, 12288)
        with self.assertRaisesRegex(self.tool.Refused, "no evictable block"):
            self.pattern("AB", 1, "lfu-decay")


# 5. (what changes, exact source text, replacement, a test that must notice)
EVICT = '''                while total > room:
                    evicted = resident.pop(engine.victim())
                    total -= evicted.bytes
                    held[evicted.cls] -= evicted.bytes
'''
INSERT = '''                resident[block.key] = block
                total += block.bytes
                held[block.cls] += block.bytes
'''
ROUTED = '''    for expert in ids:
        yield from mlp_calls(s, f"{base}.switch_mlp", expert, s.expert_ff)
'''
SHARED = '''    yield from mlp_calls(s, f"{base}.shared_experts", None, s.expert_ff)
'''
MUTANTS = {
    "shared experts before routed": (ROUTED + SHARED, SHARED + ROUTED, "test_hand_written_order"),
    "lm_head omitted in prefill": ("    for _ in rows:\n        yield from head_calls(s)",
                                   "    if not batched:\n        yield from head_calls(s)",
                                   "test_production_geometry"),
    "eviction after insert": (EVICT + INSERT, INSERT + EVICT, "test_two_victims_and_exact_fit"),
    ">= in the eviction test": ("while total > room:", "while total >= room:", "test_two_victims_and_exact_fit"),
    "routes sorted": ("for expert in ids:", "for expert in sorted(ids):", "test_hand_written_order"),
    "KDA blocks added to prefill": ("            elif not batched:\n                yield from kda_calls",
                                    "            else:\n                yield from kda_calls",
                                    "test_production_geometry"),
}


def failing(tool):
    """Names of the Model tests that fail against `tool`."""
    case = type("Model", (Model,), dict(tool=tool))
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(case).run(result)
    assert result.testsRun
    return {test.id().rsplit(".", 1)[1] for test, _ in result.failures + result.errors}


class Mutants(unittest.TestCase):
    def test_unchanged_copy_passes(self):
        self.assertEqual(failing(load()), set())

    def test_each_mutant_is_noticed(self):
        for name, (old, new, expected) in MUTANTS.items():
            with self.subTest(name):
                self.assertEqual(TEXT.count(old), 1)
                self.assertIn(expected, failing(load(TEXT.replace(old, new))))

    def test_eviction_after_insert_with_the_limit_rewritten_is_the_same_lru(self):
        """Moving the loop and also testing `total > limit` changes nothing under lru, because the new block is the
        newest. It matters for a policy that could pick the block it has just admitted."""
        moved = INSERT + "                engine.touch(block, clock)\n" + EVICT.replace("total > room", "total > limit")
        moved = load(TEXT.replace(EVICT + INSERT, moved))
        tool = Model()
        tool.tool = moved
        small = moved.Shape(**SMALL)
        entries = [moved.entry_blocks(small, rows) for rows in split(formula(small, 13), 5)]
        self.assertEqual(tool.totals(entries, 100_000_000), Model().totals(entries, 100_000_000))
        self.assertNotEqual(tool.pattern("AABBCC", 2, "lru2"), Model().pattern("AABBCC", 2, "lru2"))


class Inputs(unittest.TestCase):
    """Retained-file handling and the gate, on a small shape written to disk."""
    PREFILL, POSITIONS = 4, 16
    SHAPE = TOOL.Shape(**{**SMALL, "layers": 5, "vocab": 5000})
    LIMIT = 60_000_000
    TOKENS = [100003 + 1009 * i for i in range(POSITIONS + 1)]     # long enough to search for in the output

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.routes = formula(self.SHAPE, self.POSITIONS)
        entries = [TOOL.entry_blocks(self.SHAPE, r) for r in split(self.routes, self.PREFILL)]
        self.expected = reference(entries, self.LIMIT)
        decode = self.expected[1:]
        published = {("decode", "blocks"): sum(r[0] for r in decode), ("decode", "misses"): sum(r[1] for r in decode),
                     ("decode_1_8", "misses"): sum(r[1] for r in decode[:8]),
                     ("decode_9_on", "misses"): sum(r[1] for r in decode[8:])}
        for name, value in dict(FLASH=self.SHAPE, LIMIT=self.LIMIT, PUBLISHED_G0=published,
                                S_POSITIONS=self.POSITIONS, S_PREFILL=self.PREFILL).items():
            patcher = patch.object(TOOL, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        prompt = json.dumps(self.TOKENS[:self.PREFILL + 1], separators=(",", ":"))
        self.prompt_id = hashlib.sha256(prompt.encode()).hexdigest()
        self.tie = dict(input=self.prompt_id, position=6, layer=3, tied_ids=[1, 2], selected_tied=[1],
                        provider_ids=list(self.routes[6][0]))
        self.index = [self.position(i) for i in range(self.POSITIONS)]
        self.timing = [self.entry(e) for e in range(1 + self.POSITIONS - self.PREFILL)]

    def winner(self, i):
        return self.TOKENS[i + 1].to_bytes(4, "little")

    def position(self, i):
        ties = [self.tie] if i == 6 else []
        out = dict(mode="native", exact_tie_count=len(ties), exact_ties=ties, prompt_id=self.prompt_id, position=i,
                   input_id=self.TOKENS[i], shutdown_ok=True, complete=True, routes=self.routes[i],
                   files={"winner.u32": dict(bytes=4, sha256=hashlib.sha256(self.winner(i)).hexdigest())})
        if i < self.PREFILL:
            out["prefill_rows"] = self.PREFILL
        return copy.deepcopy(out)

    def entry(self, e):
        start, count = (0, self.PREFILL) if e == 0 else (self.PREFILL + e - 1, 1)
        ties = [self.tie] if start <= 6 < start + count else []
        return copy.deepcopy(dict(
            start=start, count=count, input=self.TOKENS[start:start + count],
            winners=self.TOKENS[start + 1:start + count + 1], prompt_id=self.prompt_id, exact_tie_count=len(ties),
            exact_ties=ties, stages=dict(zip(TOOL.COUNTERS, self.expected[e]), block_ns=1)))

    def write(self, run="run", inside=""):
        root = self.dir / run / inside
        for i, index in enumerate(self.index):
            if index is not None:
                (root / f"p{i:04}").mkdir(parents=True)
                (root / f"p{i:04}/index.json").write_text(json.dumps(index))
                (root / f"p{i:04}/winner.u32").write_bytes(self.winner(i))
        (self.dir / "timing.json").write_text(json.dumps(self.timing))
        return self.dir / run

    def call(self, command, rows, *more):
        out = self.dir / f"{command}.json"
        streams = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(streams[0]), contextlib.redirect_stderr(streams[1]):
            code = TOOL.main([command, "--rows", str(rows), "--timing", str(self.dir / "timing.json"),
                              "--out", str(out), *more])
        text = [s.getvalue() for s in streams] + ([out.read_text()] if out.exists() else [])
        for private in (*self.TOKENS, self.prompt_id):
            self.assertFalse(any(str(private) in t for t in text), "private value in the output")
        return code, json.loads(text[2]) if len(text) == 3 else None, text[0], text[1]

    def refused(self, pattern, rows=None):
        code, record, _, stderr = self.call("anchor", rows or self.write())
        self.assertEqual((code, record), (2, None))
        self.assertRegex(stderr, pattern)
        self.assertNotIn("Traceback", stderr)

    def test_mlx_not_imported(self):
        self.assertNotIn("mlx", sys.modules)

    def test_anchor_passes_and_records_inputs(self):
        for inside in ("", "rows"):
            code, record, stdout, _ = self.call("anchor", self.write("run" + inside, inside))
            (self.dir / "anchor.json").unlink()
            self.assertEqual(code, 0)
            self.assertIn("G0 PASS", stdout)
            self.assertEqual((record["anchor"]["passed"], record["anchor"]["mismatches"]), (True, []))
            self.assertEqual(record["anchor"]["compared"], 4 * len(self.timing) + 9 + 4)
            self.assertNotIn("pricing", record)
            files = record["inputs"]["rows"]["files"]
            self.assertEqual(record["inputs"]["rows"]["layout"], "rows/" if inside else "direct")
            self.assertEqual(set(files), {f"p{i:04}/index.json" for i in range(self.POSITIONS)})
            self.assertEqual(files["p0003/index.json"],
                             hashlib.sha256(json.dumps(self.index[3]).encode()).hexdigest())
            self.assertEqual(record["inputs"]["timing"]["sha256"],
                             hashlib.sha256((self.dir / "timing.json").read_bytes()).hexdigest())
            for entry, expected in zip(record["lru"]["entries"], self.expected):
                self.assertEqual(tuple(entry["total"][k] for k in TOOL.COUNTERS), expected)
                self.assertEqual(sum(entry[c]["misses"] for c in TOOL.CLASSES), expected[1])

    def test_every_mismatch_is_listed_and_blocks_pricing(self):
        self.timing[3]["stages"]["misses"] += 1
        self.timing[11]["stages"]["cache_bytes"] -= 1
        rows = self.write()
        real, used = TOOL.replay, []
        with patch.object(TOOL, "replay", lambda e, limit, p="lru": used.append(p) or real(e, limit, p)):
            code, record, stdout, _ = self.call("price", rows)
        self.assertEqual((code, used), (1, ["lru"]))
        listed = {(m["entry"], m["field"]): m["expected"] - m["replayed"] for m in record["anchor"]["mismatches"]}
        self.assertEqual(listed, {(3, "misses"): 1, (11, "cache_bytes"): -1, ("decode", "misses"): 1,
                                  ("decode_1_8", "misses"): 1})
        self.assertIn("refused", record["pricing"])
        self.assertNotIn("policies", record)
        self.assertIn("G0 FAIL", stdout)

    def test_published_totals_are_part_of_the_gate(self):
        TOOL.PUBLISHED_G0["decode", "misses"] += 1
        code, record, _, _ = self.call("anchor", self.write())
        self.assertEqual(code, 1)
        self.assertEqual([(m["entry"], m["field"]) for m in record["anchor"]["mismatches"]],
                         [("decode", "misses (published)")])

    def test_pricing_records_the_anchor_and_every_policy(self):
        rows = self.write()
        code, record, stdout, _ = self.call("price", rows, "--unanchored-rows", f"Code={rows}")
        self.assertEqual(code, 0)
        self.assertTrue(record["anchor"]["passed"])
        self.assertRegex(record["policies"]["min"], "bound that uses the future.*not byte-optimal")
        self.assertIn("min: bound that uses the future", stdout)
        self.assertEqual([record["pricing"][n]["anchored"] for n in ("anchored", "Code")], [True, False])
        for name, row in record["pricing"].items():
            self.assertEqual(set(row["policies"]), {"lru", "min", "lru2", "lfu-decay"})
            self.assertEqual(row["policies"]["lru"], record["lru"])
            saved = row["decode_9_on_expert_misses"]["min"]
            self.assertGreater(saved["removed"], 0)
            self.assertEqual({k: 2 * v for k, v in saved.items()}, record["pooled_decode_9_on_expert_misses"]["min"])

    # 6. refusals
    def test_missing_position(self):
        self.index[5] = None
        self.refused("missing position p0005")

    def test_duplicate_route_id(self):
        self.index[7]["routes"][1][2] = self.index[7]["routes"][1][0]
        self.refused("p0007/index.json: layer 4 is not 3 distinct expert ids below 40")

    def test_expert_id_out_of_range(self):
        self.index[7]["routes"][1][2] = 40
        self.refused("layer 4 is not")

    def test_one_layer_short(self):
        self.index[7]["routes"].pop()
        self.refused("p0007/index.json: expected 2 route lists")

    def test_production_row_with_41_layers(self):
        with self.assertRaisesRegex(TOOL.Refused, "expected 42 route lists"):
            flash = TOOL.Shape(**{**SMALL, "layers": 45, "experts": 288, "select": 8})
            TOOL.check_routes(formula(flash, 1)[0][:41], flash, "p0000")

    def test_wrong_prefill_rows(self):
        self.index[2]["prefill_rows"] = 3
        self.refused("prefill_rows must be")

    def test_prefill_rows_on_a_decode_position(self):
        self.index[4]["prefill_rows"] = 4
        self.refused("prefill_rows must be")

    def test_tie_event_that_disagrees(self):
        self.timing[3]["exact_ties"][0]["provider_ids"].reverse()
        self.refused("timing.json entry 3: tie event at position 6, layer 3 disagrees")

    def test_input_that_is_not_the_previous_winner(self):
        self.index[9]["input_id"] += 1
        self.refused("input of position 9 is not the previous winner")

    def test_incomplete_or_diagnostic_run(self):
        self.index[15]["complete"] = False
        self.refused("p0015/index.json: incomplete run")
        self.index[15].update(complete=True, mode="diagnostic")
        self.refused("mode is not native", self.write("second"))

    def test_winner_receipt(self):
        self.index[8]["files"]["winner.u32"]["sha256"] = "0" * 64
        self.refused("p0008/winner.u32 does not match")

    def test_timing_from_another_request(self):
        rows = self.write()
        for name, value in (("winners", [1]), ("input", [1]), ("prompt_id", "0" * 64), ("start", 9)):
            with self.subTest(name):
                changed = copy.deepcopy(self.timing)
                changed[2][name] = value
                (self.dir / "timing.json").write_text(json.dumps(changed))
                self.refused("timing.json entry 2", rows)

    def test_wrong_timing_file(self):
        rows = self.write()
        for timing, message in (({"returncode": 0}, "not a list .the harness writes its own.*13 entries"),
                                (self.timing[:-1], "has 12 entries; expected .* 13 entries"),
                                ([dict(t, stages=None) for t in self.timing], "no stages.*--profile")):
            with self.subTest(message):
                (self.dir / "timing.json").write_text(json.dumps(timing))
                self.refused(message, rows)

    def test_counters_must_be_integers(self):
        self.timing[1]["stages"]["misses"] = float(self.timing[1]["stages"]["misses"])
        self.refused("entry 1 stages: 'misses' is not int")

    def test_recorded_timing_routes_must_agree(self):
        for e, entry in enumerate(self.timing):
            entry["routes"] = copy.deepcopy(split(self.routes, self.PREFILL)[e])
        code, record, _, _ = self.call("anchor", self.write())
        self.assertEqual((code, record["inputs"]["timing"]["routes"]), (0, "equal"))
        (self.dir / "anchor.json").unlink()
        self.timing[5]["routes"][0][1].reverse()
        self.refused("entry 5: its routes differ", self.write("second"))

    def test_layout_is_explained(self):
        (self.dir / "empty").mkdir()
        self.refused("no position directories .*expected the directory the greedy run wrote.*rows/", self.dir / "empty")
        self.refused("not a directory", self.dir / "absent")
        self.write("both")
        self.refused("both in", self.write("both", "rows"))

    def test_existing_output_is_kept(self):
        rows = self.write()
        (self.dir / "anchor.json").write_text("{}")
        self.assertEqual(self.call("anchor", rows)[:2], (2, {}))


if __name__ == "__main__":
    unittest.main()
