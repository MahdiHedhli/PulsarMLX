# G3 on the M1 Ultra · 19 December 2026

**WEAK PASS on measured D-C gates, independently accepted in this scope.** Packed classified 62/384 positions (16.15%) as near-ties at the pre-existing T=10. This exceeds 10%. Rust chose the first token 376 times and the permitted second token eight times. Only three of six free continuations matched throughout. This is an in-sample comparison. It establishes neither mathematical equivalence nor a separate qualification or production deployment.

| Required result, one default executable H | Observed | Exact routing ties |
|---|---|---:|
| G1 cold starts | 8/8 winners, including Hello 314 | 1 |
| G2 teacher A | 322/322 clear and 62/62 near | 5 |
| G2 free B and loop C | 6/6 each, same 64-token stop and successful cleanup | 4 |
| Long A | 4/4 prefix heads, 8/8 continuations, 11 outright winners | 10 over 2,800 inputs |
| Cooperative reset | Both dirty operations refused, 33 input records and 137 payloads reproduced | 0 after reset |
| S native decode | 192 completions in 1,131.630 s, **0.16967 tokens/s** | 1 per trial |

## What improved and what got worse

| Prompt | Clear / near | Winner + runner-up | First free difference¹ | Max lead error | Exact ties teacher / free | Mean absolute logit error, old → H |
|---|---:|---:|---:|---:|---:|---:|
| Code | 59 / 5 | 64 + 0 | none | 4 | 0 / 0 | .10368 → .10189 |
| Reason | 58 / 6 | 64 + 0 | none | 11 | 0 / 0 | .12385 → .12032 |
| Technical | 49 / 15 | 62 + 2 | 24 | 8 | 3 / 2 | .13762 → .12914 |
| Sustained | 48 / 16 | 62 + 2 | 52 | 8 | 1 / 1 | .10062 → .10829 |
| S | 64 / 0 | 64 + 0 | none | 12 | 1 / 1 | .14595 → .13134 |
| M | 44 / 20 | 60 + 4 | 32 | 15 | 0 / 0 | .21014 → .20447 |

¹ One-based. First differences chose packed's second token at leads 7, 2 and 3 respectively. Later free histories differ. All numerical deltas above use identical teacher histories and all 154,880 logits. Greedy runs used the frozen low template and glm5-eos-v1. The original packed repeat and references were reused. T comes from the [original lead errors](g3-default-recurrence.md), without recalibration. Lead 10 is clear.

Against the [previous default](g3-default-gates-20261218.md), mean logit error fell from .13698 to .13258. Mean absolute lead error fell from 2.411 to 2.307 BF16 steps, maximum 18 to 15, and errors ≥10 from eight to five. Expert-set differences fell from 4,970 to 4,956 of 16,128 layer-positions. At least one layer differed on every teacher row. **Runner-up uses rose from six to eight**, with M accounting for four instead of one. Technical first diverged at 24 instead of 12, M at 32 instead of 1. Exact free agreement stayed 3/6. G1's cutoff tie at cold input 59190, position zero, layer 30 kept provider choice 89 over 166. Every event records the full tied group, selected members and ordered provider IDs.

## What the dense warm append isolated

The earlier CLEAR miss at 2,047 precedes sparse selection. On the 94-row append after 1,953, the original carry convolution matched while the incoming recurrent state already differed by up to 4.32e−6. Layer-0 embeddings, collapsed inputs, attention normalization, mixed projection, forget and beta agreed. The first local normalized Q and K differences were at zero-based positions 1,974 and 1,992. One post-activation convolution lane differed at 2,018. Starting with packed carry and update operands, retaining the Rust decay computation, reduced unequal readouts from 1,117 to 53 and peak state error from 3.36e−6 to 4.47e−8. Residuals remain.

On identical packed operands, projecting KDA outputs one row at a time differed in 157,145/385,024 values. Projecting the actual append as a matrix matched all of them. Dense up, gate and down projections similarly went from 365,113, 242,152 and 121,419 differences to zero. All four matrix checks also matched on 2,051→2,083. Layer-1 collapse still had 144 differences on matched streams in the first append. The controls isolate local arithmetic and dispatch effects without attributing either full-network token to one operation.

| Revision and single change | G1 wins / ties | Focused M A / outright wins / ties (63 rows) | M42 / M63 winners |
|---|---:|---:|---:|
| 1307ecfc · dense FFN append matrices | 8 / 1 | 63 / 60 / 2 | 17026 / 3681 |
| e268c4c4 · KDA Q/K reduction | 8 / 1 | 62 / 59 / 0 | 17026 / 1156 |
| a516236d · weighted 4,096-wide RMS | 8 / 1 | 62 / 58 / 0 | 17026 / 1156 |
| 016d71e4 · KDA output matrix on corrected operands | 8 / 1 | 63 / 59 / 0 | 17026 / 3681 |

Contiguous fours, adjacent reduction and a single F32 rounding of the higher-precision inverse removed 44/6,602,752 Q/K mismatches and 129/4,956,160 weighted RMS mismatches on the matched controls, including the earlier 167 and 202 discriminators tested separately or within those sets. The 167 key slice went from six errors to zero and the 202 weighted slice from 41 to zero. The [four-tap carry probe](g3-default-recurrence.md) explains persistence after one update. These examples do not prove emitted instruction order. The two reductions are shared code, so the historical cold entry uses them too. Its earlier receipts predate this arithmetic and it has not been requalified. The earlier KDA-only rejection remains recorded. Its changed operands justified the later matrix comparison.

At M63 the focused final arithmetic reduced layer-0 state peak error from 4.10e−5 to 5.96e−8. The layer-1 convolution mismatch count fell from 33,094 to 20,128. Layer 10 still chose 183 over 178 with a 0.00007439 gap against packed's opposite choice at 0.00014353. Previous shared-input agreement supports upstream drift. The winner stayed 3681 but lead error rose from three to seven. All 211 input IDs, ordered route lists and logit rows matched between that probe and H on the common prefix. This checks the recorded outputs, without assuming identical unobserved state. Intermediate probe state metrics are diagnostic only.

## Long results

The same 2,792-token [frozen input and append schedule](g3-default-gates-20261218.md) were used. The prompt's last prediction supplies the next input. Only the four specified heads and the eight subsequent predictions count. Signed leads compare scores at packed's top two IDs. The last column counts layers with unequal route and sparse **sets**. Ordered selections, full logits and per-layer state deltas are retained.

| Length / index | Packed top two | H | Leads packed / H | Error | Max absolute logit error | Route / sparse |
|---|---|---:|---:|---:|---:|---:|
| 33 / 32 | 1128, 279 | 1128 | 7 / 10 | 3 | .93750 | 17 / dense |
| 2047 / 2046 | 5175, 553 | 5175 | 10 / 16 | 6 | 3.06250 | 26 / dense |
| 2051 / 2050 | 29253, 70112 | 29253 | 15 / 14 | 1 | 1.53125 | 17 / 0 |
| 2083 / 2082 | 88003, 26085 | 88003 | 43 / 13 | 30 | 2.59766 | 26 / 7 |
| 2793 / 2792 | 63141, 264 | 63141 | 10 / 10 | 0 | .75000 | 7 / 11 |
| 2794 / 2793 | 10911, 15437 | 10911 | 1 / 1 | 0 | .90625 | 14 / 10 |
| 2795 / 2794 | 15437, 12120 | 15437 | 65 / 60 | 5 | 1.00000 | 16 / 11 |
| 2796 / 2795 | 1212, 11 | 1212 | 11 / 11 | 0 | 1.25000 | 9 / 10 |
| 2797 / 2796 | 220, 3968 | 220 | 96 / 100 | 4 | 1.03125 | 6 / 10 |
| 2798 / 2797 | 100840, 102259 | 100840 | 81 / 83 | 2 | .99219 | 19 / 11 |
| 2799 / 2798 | 4244, 5761 | 4244 | 109 / 104 | 5 | 1.14600 | 14 / 11 |
| 2800 / 2799 | 11, 13 | 13 | 2 / −1 | 3 | 1.50000 | 14 / 11 |

The original errors at 2,047 and 2,083 fell from 35 and 68 steps to 6 and 30. Errors grew at 2,795 (2 to 5), 2,797 (1 to 4) and 2,799 (1 to 5), and unequal route layers over the 12 rows went from 181 to 185. Layer-1 convolution differences fell from 38,049 to 23,303 and from 47,679 to 34,165. At 2,083, distinct pooled IDs remain on seven layers despite winner agreement. No sparse-only cause was established. Interrupting prefill at layer 1 attention output poisoned both append and decode. In-process reset, on a new device context with an empty tile cache, reproduced all 154,369,636 prefix payload bytes and all 33 manifests except elapsed timing.

## S decode on H

| Trial | Tokens | Decode s | Tokens/s | p50 / p95 s | First 8 / later 56 tokens/s |
|---|---:|---:|---:|---:|---:|
| 1 | 64 | 384.059 | .16664 | 5.978 / 6.945 | .16310 / .16716 |
| 2 | 64 | 371.722 | .17217 | 5.745 / 6.769 | .17151 / .17227 |
| 3 | 64 | 375.849 | .17028 | 5.824 / 6.912 | .16611 / .17089 |
| Pooled | 192 | 1131.630 | .16967 | 5.825 / 6.913 | .16684 / .17008 |
| Profile only | 64 | 369.657 | .17313 | 5.718 / 6.742 | .17337 / .17310 |

Each process began with an empty application cache. No OS flush. Completion intervals exclude initial load and 24-token prefill, include the last prompt token's forward and all per-step setup and close. Percentiles are across token intervals. The three unprofiled runs and one paired profile matched S's full token sequence and length stop. Some offline reads of retained results overlapped trial 2. The profiled elapsed time was 2.00% below the unprofiled mean, so noise prevents identifying a positive profiling penalty. This is a short window on one prompt.

Tile reads occupied 150.278 s inside 157.466 s of block acquisition. Assembly took 5.252 s. There were 34,914 misses in 203,264 blocks, 165.53 GB logical miss payload. Expert, dense and head projection windows were 77.621, 83.584 and 29.432 s. Affine setup (32.702 s), apply/wait (43.615 s) and 8-bit imports (54.453 s) are nested. Partition and router auxiliary windows were 2.091 and 3.529 s. No GPU-only breakdown or sum of overlapping intervals is implied.

## Evidence and decision

- H `2341849655607a8ac9b1b440dff0557a3b7bc424387b3cd2bc733c4a3208522f`, [source 51b0edab](https://github.com/MahdiHedhli/PulsarMLX/commit/51b0edab7846f5e4ebe2be3724693fe41d2721fd), tree `c9de986e9f1da0a96ea563b840c36eab638da3a3`, source manifest SHA-256 `78dc4a5c39d382210d974c50fca87d950b8b0e1274720928449eafbc5405751c`. Native pulsar-glm, glm-native, pulsar_native_mlx, no diagnostic cfg, Rust 1.95.0 optimized fat LTO. Studio 30/30 host-logic tests, which pass without MLX as well. The four ignored native controls are not in that count. Same [runtime digests and mixed 4/8 checkpoint](g3-default-recurrence.md). [Workspace CI](https://github.com/MahdiHedhli/PulsarMLX/actions/runs/50451716134) passed at this commit. It did not build `pulsar-glm` or run its tests, which need a feature no job enabled. The separate [serve repair](https://github.com/MahdiHedhli/PulsarMLX/pull/8) was merged independently and makes no inference claim.
- C14's cutover stopped at 4,301,455,360 bytes compressor growth. H reduces the long-context host tile payload limit from 32 to 8 GiB. Short runs retain 32 GiB. By block geometry, not measured, one long single-token step touches about 13.5 GB of distinct tiles, 8.70 GB of them outside the experts. The 8 GiB (8.59 GB) limit should therefore leave nothing to reuse from one such step to the next. H's full context took 9,979.209 s, pressure 1 with no swap or compressor growth. All 19 H runs exited zero, reaped with empty groups and removed their scratch. Across H, the maximum swap and compressor increases were 5,963,776 and 2,314,797,056 bytes. After ten seconds the Code and Reason teacher runs and the context run showed host footprint increases of 1,702,182,912, 2,229,403,648 and 1,404,977,152 bytes. These leak findings do not identify an owner. The earlier findings, including C11 G1 (+1,176,272,896) and C14 focused M (+1,838,268,416), remain recorded.
- Private Studio evidence under volume-relative `PulsarMLX-G3-20261217/` includes `c11-warm-split-01.json`, `c11-l2-split.json`, `c13-rms-split-01`, `c14-m63`, and `c14m-{build-01,g1,teacher-*,greedy-*,case-*,context,reset,S-*}`. Long score SHA-256 `54d654ff3bcc12126ae6690c8f146983e87cdd208fe47ae259b16d5c8d94826f`. Timing and cleanup digest `c1c156a7d736a2bcc816c13e01cfa00f059d11d8d82263b374b282314008ca7e`. Packed reuse manifest `23e631c5b8203714ca2fb4455902ead4628323cb644a0cfc6f3e33a4f8b907dd`. Original full arrays remain private on Studio.

## Independent disposition and owner checks

**ACCEPT as a weak pass only.** On 19 December the independent first-party Claude Fable 5.2 review (medium effort) examined [report 84d18e1b](https://github.com/MahdiHedhli/PulsarMLX/commit/84d18e1bed92a3b3c1b8a020f92daa8fdab52b98) and implementation 51b0edab. The reviewer received source, scorer, run summaries, original decisive score bytes and IDs from every scored position, exact router tie events, and the matched-input analysis. It checked all eight teacher exceptions, all three free first differences, the long decisions and timing arithmetic. The reviewer recounted near-ties fully on Code and M and sampled the other four prompts. It did not independently inspect the full arrays, executable, monitor streams, reset files, CI or every aggregation. This was a tool-free packet review. The raw data, request, original response and correction checks are retained privately. Response SHA-256 `e541c1441b07a11b7ab31b2edc0390136a0f09fb9b2c86828171447b8b01150b`.

### Additional checks after review

The owner rechecked all 384 teacher rows against both versions' full logits. The reviewer identified four exact **logit** ties at the maximum in H. They differ from the expert cutoff ties counted above. The lowest ID won in each case.

| Prompt, generated position (one-based) | Consumed index | H tied token IDs | Packed lead | H outcome |
|---|---:|---|---:|---|
| Technical 29 | 186 | 320, 504 | 1 | first |
| M32 | 179 | 11, 1959 | 3 | second, first free divergence |
| M41 | 188 | 6500, 20536 | 6 | first |
| M47 | 194 | 4237, 77186 | 2 | second |

Thus two of M's four runner-up uses reflect an index tie-break. Packed itself tied at Sustained 38 and 39 and M33. M63 was clear by exactly the threshold. H led by just three steps. The selection of corrections used these scored histories, so this comparison cannot estimate held-out reliability. All free runs reached the length limit. Their clean exits do not exercise early EOS.

The case summaries add descriptive fields after `score_g2.compare` returns. The original scorer supplies A/B/C. The extra fields do not affect the grade. The independent reviewer did not receive the aggregation script. The owner reproduced its numbers after review by validating the hashes and dimensions and recomputing both top-two lists from the full arrays. For each prompt, with the same 64 row histories, the calculation was equivalent to the following NumPy operations.

```python
# packed is BF16 decoded into float32. old and H contain float32 BF16 values.
exact = sum(int(np.argmax(x) == np.argmax(y)) for x, y in zip(packed, H, strict=True))
mae = [np.mean([np.abs(x - y).mean(dtype=np.float64)
                for x, y in zip(packed, candidate, strict=True)]) for candidate in (old, H)]
```

The excerpt extractor also calls `score_g2.read_row`. It reads the original records independently of grade JSON but shares ranking code. The separate owner check above sorted the raw scores directly. There was no numerical rerun or change to a gate.

The packed long reference was the existing streamed prefill capture `n5a-packed-context-02`. The original packed attempt hit the compressor guard. Only the 33 head's 136 files and routes and the 273 and 513 winners were compared in the overlap. The long results apply to the streamed reference. They do not establish equivalence to a full resident run.

## Next decision

Next investigate [cache misses](../roadmap/OPTIMIZATION_ROADMAP.md#opt-02-avoid-reading-bytes-before-trying-to-move-them-faster) under fixed bytes and token identity. No deployment, throughput target, long-context generalization or main merge follows from this comparison.
