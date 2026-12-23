# Optimization roadmap

**Updated 2026-12-12 (America/New_York).** Start with [the current priorities](#tensorfold-priorities-for-12-december-2026). The September register and December 8 decisions retain their original scope.

## TensorFold priorities for 12 December 2026

**The next milestone is one independently qualified golden token from the native Rust GLM-5.3 Flash path on the M1 Ultra.** Establish repeatability, resource stability and cleanup before measuring performance. Keep the unpruned mixed 4/8 checkpoint and the independent numerical reference. A matching token ID alone cannot qualify the result.

This order replaces the December 8 backlog order. It uses the existing work packages. Source review and analysis of eligible saved evidence can proceed alongside correctness work. Live experiments keep their existing owners, admission criteria and stop conditions.

| Priority | Work | Decision or deliverable |
| --- | --- | --- |
| P0 | F020 and OPT-01, first divergence | Reduce the earliest observed mismatch to a small replay. Preserve inputs, expected words, shape, arithmetic order and build identity. Check a known-good case and a deliberately corrupted control. Report the first differing operation and value. |
| P0 | OPT-01/03/05, GPU and storage handoff | Map Metal shared events, route visibility, buffer ownership and direct slot fills onto the synchronous Rust path. Estimate avoidable synchronization and copies separately. Use that analysis to choose one change to measure after qualification. |
| P0 | OPT-02, cache allocation | Bound the value of sharing capacity between layers at fixed total bytes. Compare fixed and shared hindsight bounds before investing in a new online policy. |
| P1 | OPT-02/03, prefill and early decode | Test retention of the last prompt routes, then larger prefill windows independently. Charge warming to request time and report the first eight decode steps separately. |
| P1 | OPT-01/03/06, split execution | Compute stable resident experts while actual misses load. Preserve the original top-k reduction order. Qualify all-hit, all-miss, mixed, eviction and cancellation cases. |
| P2 | OPT-03/06, prediction and acceleration | Consider confidence-ranked read-ahead only if demand still stalls. Profile eligible kernels per device. Treat long-prompt resident Core ML projections as a separate question. |
| P3 | Alternative precision and devices | Defer 2-bit experts and mobile deployment. A different quantization needs a separate quality comparison. |

### Why these changes come first

The [M1 Ultra Python/MLX diagnostic](https://github.com/MahdiHedhli/PulsarMLX/blob/db43100cb1c01fa51386a8a9b06c4d954b529cf1/docs/glm53-flash/persistent-serving-results.md#L109-L149) measured 266.7 ms of cold reads, 57.0 ms of route synchronization, 34.6 ms of materialization and 35.0 ms of expert compute in a 404 ms instrumented step. Moving from 60 to 70 decimal GB reduced misses by 16.4% and improved sustained decode by 13.4% across 18 token-identical pairs. These measurements justify reducing misses and measuring the handoff before tuning arithmetic.

**GPU handoff.** Start with the [GLM recipe](https://github.com/ashhart/TensorFold/blob/17ce68f0f26b607c2b1e5e9f41703bcbd438192c/docs/recipes/glm-5.3-flash.md#L176-L202) and the historical Python 0.6.6 [shared event and positional reads](https://github.com/ashhart/TensorFold/blob/cb2ebf0540f42604e2759b2ddef497861e928248/src/tensorfold/streaming/hostsync/hostsync.cpp#L19-L80), [worker and pool](https://github.com/ashhart/TensorFold/blob/cb2ebf0540f42604e2759b2ddef497861e928248/src/tensorfold/streaming/pool.py#L83-L205) and [slotted MoE kernels](https://github.com/ashhart/TensorFold/blob/cb2ebf0540f42604e2759b2ddef497861e928248/src/tensorfold/kernels/glm/flash/v1/stream_moe.py#L42-L115). Upstream reports 8.9 to 10.5 tok/s on a memory-limited M3 Ultra with a 64 GiB pool and different weights. The [native Zig binary](https://github.com/ashhart/TensorFold/blob/17ce68f0f26b607c2b1e5e9f41703bcbd438192c/docs/recipes/glm-5.3-flash.md#L3-L12) rejects that SSD option. Keep copied staging as the control. Verify exclusive ownership, generation checks, completion fences and failure cleanup before changing buffer lifetime. Measure event signaling separately from direct reads.

**Residency.** Compare 117 slots per layer across 42 layers with a shared budget of 4,914 equal-size slots. Account for metadata and staging. Protect the full simultaneous demand. First measure the allocation effect with identical policy, then vary [demand decay](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/families/qwen4/expert_env.zig#L4-L15) and [distance to the next layer visit](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/core/fsr/cache.zig#L201-L219) separately. Distance cannot distinguish victims within one layer. Hindsight uses future information and only bounds potential savings.

**Prefill and decode.** The [phone comparison](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/docs/ios-phone.md#reading-long-prompts) cut a 163-token prompt from 24.3 to 13.7 seconds against 16-token windows. [PulsarMLX already deduplicates](https://github.com/MahdiHedhli/PulsarMLX/blob/db43100cb1c01fa51386a8a9b06c4d954b529cf1/scripts/research/glm53_flash/dogfood/pulsar_slot_store.py#L742-L759) inside 256-token chunks. On longer prompts, compare 256, 512 and 1,024 tokens while retaining bounded waves. In a separate trial, favor experts from the [final prompt row](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/families/qwen4/prefill_layer_major.zig#L484-L508) without issuing extra reads. Preserve kernel selection on short final waves and [the previous failure](https://github.com/MahdiHedhli/PulsarMLX/blob/db43100cb1c01fa51386a8a9b06c4d954b529cf1/docs/glm53-flash/persistent-serving-results.md#L166-L173). Test the [split execution command-buffer boundary](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/families/qwen4/expert_split.zig#L1-L20) for stale data.

### Controls for interpreting results

- Count demanded, issued, returned, useful, late, cancelled and wasted reads. Separate logical payload from physical storage traffic. Measure exposed wait, time to first visible answer, p50/p95 decode, successful completion time, memory pressure and swap. Compare identical tokens, stops, weights and initial state with drafting off. Keep forced workloads separate from free generation.
- The [app pin](https://github.com/ThinkOffApp/tensorfold-iphone/blob/062cc60acd3b6079c9c17ba644f9cf6bb7349fd6/ENGINE_PINS.json) identifies the [phone engine](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/docs/ios-phone.md). Its faster runs combine [lossy expert conversion](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/families/qwen4/expert_q2.zig#L1-L16), lower resident precision, larger caches and new kernels. If every selected expert misses the cache, the routed payload is about 540 MiB/token for Qwen4 NVFP4, 300 MiB for Q2 and 4,536 MiB for our GLM. These are [calculated payloads](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/tools/ios/decode_bytes.py#L101-L112) using [GLM slot sizes](https://github.com/MahdiHedhli/PulsarMLX/blob/db43100cb1c01fa51386a8a9b06c4d954b529cf1/docs/glm53-flash/persistent-serving-results.md#L158-L161). Phone speeds do not predict Mac performance.
- Keep Qwen4 embedding residency isolated on the M2 Max. Reuse the [PLE gate regression](https://github.com/ashhart/TensorFold/issues/7371) as a test design. Preserve Feature 021, the separate Qwen3.8 combined paging work, and existing numerical exclusions. Count [Core ML work](https://github.com/ThinkOffApp/TensorFold/blob/dfc9e456ce80a58ead9449ee56116dc331431ce5/zig/src/families/qwen4/metal_gpu.zig#L166-L195) as ANE execution only with device evidence.
- Use the [llm.asm Qwen4 reference](LLM_ASM_REFERENCE.md) to check Hyper-Connection projections, embedding history across graph setup and reset, and full logits on incomplete prompts. Keep drafting off for baseline parity. The upstream measurements are separate from PulsarMLX evidence.
- Study the Apache-2.0 engines separately from the [AGPL-3.0-only application](https://github.com/ThinkOffApp/tensorfold-iphone/blob/062cc60acd3b6079c9c17ba644f9cf6bb7349fd6/README.md#licences). Record the source revision and applicable notices for any reused code.

## September 2026 baseline

This register captures the concrete optimization ideas from the latest project
feedback discussion: routing-trace-driven hot/cold residency, cache-capacity
curves, double-buffered Safetensors staging, deterministic expert-contiguous
repacking, and token-time decomposition before choosing an optimization. It
makes the broader [strategy](PULSARMLX_STRATEGY.md) actionable without expanding
F020 Slice 2B or converting suggestions into verified performance claims.

## Targets and the active boundary

The first practical native target is the unpruned
`pipenetwork/GLM-5.3-Flash-MLX-mixed-4_8bit` on the **owned M1 Ultra Mac Studio
with 128 GB unified memory**. The M2 Max MacBook Pro with 64 GB remains an
important subsequent, separately admitted lower-memory target.
`pipenetwork/GLM-5.3-MLX-mixed-4_8bit` remains the full-scale second architecture
target. Neither a larger Mac purchase nor a speculative memory-capacity floor
is a prerequisite for progress. Admission and useful performance must be
measured on each actual host and storage configuration.

The mainline baseline at `1a05cf4f` includes F020 Slice 1's model-neutral
Safetensors catalog/admission and MLX affine representation/decoder, qualified
on synthetic fixtures only ([status](../architecture/f020-native-safetensors-status.md)).
The [Slice 2 preparation at `9bf6a810`](https://github.com/MahdiHedhli/PulsarMLX/blob/9bf6a810622b7ef1156b750dd0f3140f8c0ca211/specs/020-mlx-safetensors-affine/slice2b-plan.md)
is a separately committed census and reviewed primitive contract, not proof of
implemented or qualified native model execution.

**The current Slice 2B implementation authorization is unchanged:** synthetic
qualification of packed-U32 and metadata import, metadata widening,
dequantization, and `transpose=true` f32 quantized matmul, with required native
CI. It does not authorize real-checkpoint payload reads, production-geometry
qualification, model graphs, residency, streaming, serving or benchmarks.
The frozen contract, fixture population and source pins are not amended here.

R1 remains the independent mathematical correctness reference. Pinned upstream
Python/MLX and the existing Flash research path provide compatibility and
behavioral comparisons, not an independent correctness oracle for native MLX.
R3 is the native candidate. Quantized-checkpoint fidelity and retained quality
against a higher-precision original model remain different evaluation questions.

## Dependency order

```text
F020 synthetic native packed-weight primitives (current bounded slice)
  -> separately authorized real-payload and production-shape qualification
  -> one projection, selected expert plane, expert, block and fixed-prefix graph
  -> retained-state and composition correctness
  -> instrumented native baseline and routing traces
  -> trace-driven residency, staging and layout experiments (one factor at a time)
  -> resident/streamed equivalence before streamed generation and serving
  -> longer contexts, broader workloads and separate 64 GB qualification
```

Flash leads the real-weight/native integration ladder; full GLM-5.3 follows
with independent architecture qualification. Instrumentation is designed with
the baseline, before optimizing it. Correctness of cache/state and streaming
composition is a prerequisite to accepting results, not a performance phase
that may be skipped. Future work needs its own bounded authorization.

## Concrete work register

Every row below is **planned native work**, not a new task inside Slice 2B.
Research precedents do not transfer their qualification to the native runtime.

| ID | Work item | Dependency and acceptance question |
| --- | --- | --- |
| OPT-01 | Token-time and bytes/token decomposition | After the relevant native boundary works, attribute routing, cache lookup, reads, packed decoding/materialization, array construction/copies, compute, synchronization/dispatch and attention/residual work. Which component actually limits the complete operation or token? |
| OPT-02 | Routing-trace-driven hot/cold residency and capacity curves | Use authentic traces from a qualified baseline. Measure expert reuse, reuse distance and per-layer demand; compare cache budgets and allocation policies. Does avoiding misses reduce requested bytes and end-to-end latency without unsafe memory pressure? |
| OPT-03 | Double-buffered Safetensors staging and bounded prefetch | After safe storage ownership and a synchronous baseline, overlap current compute with reads for the next known expert wave using fixed staging buffers. Does actual overlap hide unavoidable read latency, after accounting for added memory and synchronization? |
| OPT-04 | Deterministic expert-contiguous repacking | Start with direct bounded checkpoint access. Use traces and offset metadata to evaluate larger contiguous reads and less scatter. Does a lossless derived layout improve useful I/O and complete-token latency enough to justify its storage/build cost? |
| OPT-05 | Remove avoidable copies, decoding and allocation | Preserve packed U32 weights into quantized matmul; widen only required metadata. Reuse stable buffers and reduce array construction or transient f32 materialization where profiling justifies it. Is the benefit visible beyond an isolated primitive? |
| OPT-06 | Profile-selected native kernels, fusion and dispatch | Build on independently qualified primitives. Revisit the existing F018 direction only when the dominant format/operation is measured; candidates include fused expert projections/activation and fewer dispatches. Preserve model semantics and qualify changed numerical ordering separately. |
| OPT-07 | KV/prefix and hybrid-state optimization | After baseline retained-state correctness, measure state cost versus expert-cache demand. Qualify prefix reuse/invalidation and the full KV, sparse-attention, recurrent and convolution state as appropriate. Never assume KV alone describes Flash state. |
| OPT-08 | Persistent serving and hardware-specific tuning | After native generation and streaming equivalence, evaluate warm residency, request isolation, cancellation, bounded queues and soak behavior. Re-admit budgets on each host; research server results are comparisons, not native product claims. |

### OPT-01: measure the bottleneck before choosing the fix

Record both stage timings and end-to-end wall time. When work overlaps, label
inclusive/overlapped time and do not sum it as if every stage were serial.
Separate cold startup, identity verification, prefill, time to first token and
decode. Attribute counters to the measured request rather than mixing lifetime
server counters with per-request timings.

The primary storage measures are **expert bytes requested per token** and
**physical storage bytes per token where independently observable**. Keep
logical tensor bytes, issued/read bytes and physical device traffic separate;
mark physical traffic unknown when the instrumentation cannot measure it.
Include cache misses, read latency, copy/allocation cost, GPU execution and
synchronization, peak MLX/wired memory, compressor/swap behavior and tail latency.

Do not assume an I/O optimization is the priority because the checkpoint is
large. The [GLM-5.2 reference profile](PULSARMLX_STRATEGY.md#current-verified-boundary)
and [Flash decode research](../glm53-flash/persistent-serving-results.md) have
different execution paths and bottlenecks. Re-profile the native path rather
than transferring either conclusion unconditionally.

### OPT-02: avoid reading bytes before trying to move them faster

Capture expert IDs and order, token/layer position, hit/miss outcomes and the
bytes required by each projection. Traces are observations of actual routing,
not permission to change routing or prune experts. Sanitize public artifacts;
private prompts and user content do not belong in routing evidence.

Use trace replay to estimate per-layer hot/cold sets and cache-capacity curves,
then confirm promising policies in the actual runtime on held-out workloads.
Distinguish simulated hit-rate gains from measured latency gains. Compare a
simple fixed policy with any adaptive policy before accepting added complexity.
Keep resident non-expert weights, state, expert slots and staging allocations
inside one explicit unified-memory budget.

The existing [Flash research](../glm53-flash/persistent-serving-results.md)
admits a 70e9-byte expert-cache ceiling on its specified 128 GB configuration;
80e9 is not admitted there. Neither value is a native default, a spare-memory
allowance for double buffering, nor a budget transferable to the 64 GB host.

#### G3 measurement on 19 December 2026

The seven-trace OPT-02 replay (research commit `18980a8a`, which is not in this repository) recovered historical
macro means of 75.918 and 63.700 decode misses/token at 100 and 117 slots/layer.
Across 1,273 decode steps, fixed and shared 4,914-slot LFU-decay had 64.24 and
61.80 misses/token. Fixed and shared hindsight reached 32.04 and 26.59.
Sharing saved 3.8% at LFU but increased first-eight misses from 84.98 to
87.59 per token. Hindsight assumes future knowledge. The traces use complete
expert slots with 69,561,483,264 payload bytes, distinct from the native tile
cache. These gaps cannot predict native speedup.

In the [G3 S run](../glm53-flash/g3-corrections-20261219.md), native decode
delivered 0.16967 tokens/s across 192 unprofiled steps. A separate 64-step
profile spent 150.28 of 369.66 s in tile reads. The first eight steps missed
5,205 blocks (25.35 GB logical), the later 56 missed 29,709 (140.18 GB).
A miss can hit the OS file cache. Holding everything else fixed, avoiding
10% of that read time would save at most 15.03 s, about 0.235 s/token.
If all of that time were on the critical path with zero replacement cost,
that is about 1.042× on the profiled sample. This is a sensitivity calculation.

Next compare one admission policy that protects reused blocks against the
current tile LRU at the same 32 GiB host payload limit. Keep provider order,
the complete live set and last-use fences. Check token and route identity,
logical bytes, completed latency, memory and cleanup in both decode windows.
The current path synchronizes partition results to the host, reads and
assembles owned tiles and waits for projection output. TensorFold's shared
events and direct slot fills address distinct costs. Test them separately
only after isolating miss costs. No runtime optimization was applied here.

The [read-cost design](../glm53-flash/cache-read-design-20261223.md) of 23 December
takes the cost of each miss first, and prices eviction policies offline before any
policy is built.

### OPT-03: double buffering is an experiment, not an automatic speedup

Use a deterministic shard/tensor/plane offset index, checked positional reads,
fixed bounded staging buffers and an explicit ownership lifecycle. Read the
next known expert wave while current work computes. Preserve exact expert
selection and ordered aggregation; predictions are optional later experiments,
never evidence that the next layer's route is already known.

Account for staging within the same unified memory used by CPU and GPU.
Fence GPU completion before buffer reuse, eviction or reload. Cover errors,
short reads, cancellation and cross-request isolation. Prove that overlapped
and synchronous execution agree at the contracted intermediate/state boundaries.
Prefill and decode need separate schedules and measurements.

Evaluate useful read sizes, bounded concurrency and coalescing from traces,
not by maximizing sequential disk throughput. Report achieved overlap,
read amplification, wasted prefetch bytes, stalls and complete-token latency.
A Python sketch is pseudocode until implemented and qualified. Neither mmap,
unified memory, asynchronous reads nor a two-buffer design proves zero-copy
GPU consumption or a particular speedup.

### OPT-04: repack placement, not model meaning

Preserve the source checkpoint and its quantized representation. A derived
store should make `(layer, expert, projection)` independently addressable,
retaining packed weights, scales, biases, logical shapes and original expert
identity. Expert-contiguous, page-aligned spans and larger contiguous reads
are candidate layouts, not reasons to requantize, prune or renumber routing.

Publish deterministic layout metadata and source-to-derived identity receipts
with explicit checkpoint revisions, source ranges, transformation version and
hash bindings. Verify byte equivalence under any recorded permutation and
numerical equivalence at the execution boundary. Support resumable offline
construction and reject partial/unverified derived stores.

Compare with direct checkpoint access before requiring a second checkpoint-sized
copy. Include build time, extra disk space, read amplification and cold/warm
performance. Preserve the accepted direct-access path as rollback.

## Controls, retained negatives and stop rules

The [unpruned Flash results](../glm53-flash/persistent-serving-results.md)
retain failed streaming-prefill, union/speculative batching and request-batching
experiments. The rejected streaming-prefill path also exposed a kernel-selection
identity failure. OPT-03 does not reactivate that path or make its results pass.
A different native staging design needs its own correctness comparison and
measured benefit; previous evidence remains unchanged.

Use the same checkpoint, quantization, token prefixes, stop policy, context and
host budget for paired comparisons. Keep MTP off for the retained Flash baseline;
no pruning, altered routing or reduced precision is authorized by this roadmap.
For native comparisons, preserve R1 correctness checks and separately label
upstream compatibility, checkpoint fidelity and higher-precision quality results.

Change one factor per comparison. Screen a bounded number of candidates and
promote only a reproducible end-to-end gain that meets prospectively frozen
correctness and resource criteria. Keep no-gain and failure records. If cache
hits, fewer reads or faster microbenchmarks do not improve the intended runtime
boundary, re-profile rather than expanding the mechanism.

Before accepting streamed generation or serving, cover cached versus recomputed
state, chunked versus unchunked prefill, resident versus streamed weights,
eviction/reload with GPU fencing, reset and cancellation isolation. Keep these
composition gates distinct from throughput benchmarking.

## December 2026 research priorities

**Historical order recorded 2026-12-08.** The [December 12 priorities](#tensorfold-priorities-for-12-december-2026) govern new scheduling. GLM-5.3 Flash remains the first native Rust target on the 128 GB M1 Ultra. The 64 GB M2 Max has two complementary Qwen experiments. Qwen4-35B-A3B isolates embedding-table access with the backbone resident. The larger pinned Qwen3.8-Flash-Next tests embedding and expert paging together. These are planner backlog entries. The active native qualification and the separate ANE experiment retain their own scope.

| Order | Existing work | Planner deliverable | Decision it supports |
| --- | --- | --- | --- |
| 1 | OPT-01/02, GLM cache replay | A fixture-tested, per-layer hindsight-optimal eviction bound alongside the current decayed-frequency policy. Record whether the original traces can be admitted. | At a fixed byte budget, how many demand misses could better eviction possibly avoid? A small gap favors earlier routing and overlap. A large gap justifies testing a practical policy on held-out requests. |
| 2 | OPT-01/03/04, Qwen4 on M2 Max | Compare resident and file-backed embedding rows from one pinned text-only MLX affine checkpoint, with the backbone resident in both arms. | Can early, exact row reads release memory at an acceptable cost to cold prefill and warm decode? |
| 3 | Feature 021 and OPT-02/03/04, Qwen3.8 on M2 Max | Extend the existing page catalog and demand-first pager with an independently checked token-to-row hash. Compare demand-only dual paging with early reads of known embedding rows. | Does the larger-than-memory checkpoint benefit once embedding reads and routed-expert misses share one SSD and memory budget? |
| Next eligible serving benchmark | OPT-08, then OPT-07 for prefix reuse | Record time to first visible answer or first valid tool call, cap hits before an answer, task success, retries and time to completion. Split cold prompt processing from a reused prefix. | Does a faster token stream actually deliver a useful answer or completed tool task sooner? |

### Why GLM comes first

On the unpruned mixed-4/8-bit checkpoint, an instrumented M1 Ultra Python/MLX decode step spent **266.7 ms/token in cold expert reads** and **57.0 ms/token in host routing synchronization**. The diagnostic averaged 89.3 misses per token at about 14.2 MB per expert. The 20 tok/s target allows 50 ms for the whole step. The separate paired 60/70 decimal GB comparison cut misses by 16.4%, improved mean sustained decode by 13.4%, and preserved token identity in all 18 pairs. The forced diagnostic timings and logical read counters do not establish physical SSD throughput or native Rust performance. [GLM measurements and retained failures](../glm53-flash/persistent-serving-results.md) · [Evidence manifest](../glm53-flash/persistent-serving-manifest.json)

The seven historical inputs are a provenance dependency. The published aggregate curve is sufficient to check a reproduction but cannot supply the raw events. Start with synthetic fixtures for the replay algorithm. A real replay requires admitted original inputs, capture provenance, initial cache state, ordered complete calls and verified decode denominators. Reproduce the historical method and its 100/117-slot anchors (75.9/63.7 misses per token) before reporting the separate call-aware bound. Preserve simultaneous top-8 demand, pinned slots and per-layer budgets. Report misses and requested bytes by layer and separately for prefill, early decode and sustained decode. Elapsed time, physical reads and throughput need an independently measured run. [Historical capacity curve](../glm53-flash/persistent-serving-results.md) · [MoE-Infinity offline simulator](https://github.com/EfficientMoE/MoE-Infinity/blob/main/docs/benchmarking.md)

Strata's controlled 32 GB M4 experiment used a fixed 12 GB expert arena. One contiguous read per expert reduced SSD wait from 46.6 to 31.5 ms/token and raised decode from 7.37 to 8.62 tok/s, with identical output in ten runs. PulsarMLX already has an expert-contiguous layout, range coalescing and overread counters. Measure the remaining exposed wait against that implementation. oMLX's next-layer predictor covered 59% of misses at 10% residency and slowed decode by 2–15% through demand contention. Track wasted reads and demand stalls before investing in predicted experts. [Strata Mac measurements](https://github.com/Niko1221/Strata/blob/main/docs/MAC.md) · [PulsarMLX slot store](../../scripts/research/glm53_flash/dogfood/pulsar_slot_store.py) · [oMLX expert offload](https://github.com/jundot/omlx/blob/main/docs/experimental/MoE_Expert_Offload.md)

### Why the Qwen experiments are separate

Qwen4 derives embedding indices from eight bigram and eight trigram lookups. In Unsloth's 23.4 GB IQ2_XXS GGUF, the 11.5 GB IQ4_NL table contains 160,003,584 padded rows of 128 values. Sixteen 72-byte rows yield **1,152 logical bytes per token**. The remaining 11.9 GB includes 9.5 GB of MoE weights. File-backed pages, readahead and cache hits determine actual storage traffic and resident footprint. These sizes describe this GGUF. Derive row geometry again for the chosen MLX checkpoint. The operator's 32.3 tok/s short decode and 304 tok/s prompt ingestion were separate measurements. [Video that prompted the review](https://www.youtube.com/watch?v=QFWxR4Hcczc) · [Qwen model and configuration](https://huggingface.co/Qwen/Qwen4-35B-A3B/blob/main/config.json) · [Unsloth table format](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF/blob/main/engram/README.md) · [Unsloth weight breakdown and llama.cpp settings](https://unsloth.ai/docs/models/qwen4) · [Original operator benchmark](https://x.com/BlockInsight214/status/2128845637957615618)

Use identical token IDs and quantized weights across residency modes. Verify row IDs, affine components, numerical outputs and greedy tokens, including chunk boundaries and repeated versus diverse prompts. Compare a resident table with bounded scattered and coalesced reads. oMLX cut cold 4K/10K time to first token from 1.603/3.378 s to 1.048/2.260 s on an M5 Max. Rapid-MLX found that parallel unique-row reads and overlap with layer 0 helped most on non-repeating text. The embedding indices are known from the input tokens. Routed experts still come from the actual router. [oMLX cold row batching](https://github.com/jundot/omlx/pull/6021) · [oMLX host-side row hash](https://github.com/jundot/omlx/pull/6065) · [Rapid-MLX prefill overlap](https://github.com/raullenchai/Rapid-MLX/pull/6065)

Feature 021 already catalogs 24,576 Qwen3.8 expert pages and 39,168 embedding pages. Its 8,192-row full block is 819,200 logical bytes. Validate the pinned port's seed of 1234 when absent from its config, then replay identical row IDs against full blocks and smaller aligned ranges. The 106.2 GB checkpoint still has roughly 74.2 GB after excluding its approximately 32 GB table, before runtime state or macOS. Both paging paths matter on the 64 GiB host. Reconcile the later unreviewed snapshot before extending the pager. [Feature 021 design](https://github.com/MahdiHedhli/PulsarMLX/blob/d2d77047cef93095a251cf1378f4ec16b2fc4c6d/specs/021-qwen38-io-prefetch-spike/plan.md) · [Checkpoint admission](https://github.com/MahdiHedhli/PulsarMLX/blob/d2d77047cef93095a251cf1378f4ec16b2fc4c6d/specs/021-qwen38-io-prefetch-spike/checkpoint-admission.md) · [Later snapshot](https://github.com/MahdiHedhli/PulsarMLX/commit/0f68cfc7679082845a6b994ad9d5e6d853c9854b)

### Conditions for accepting a result

- **Memory and timing.** Record three states separately: empty application cache and cold file pages, empty application cache and warm file pages, then both warm. Verify or label the observed OS cache state. Record useful, issued and returned bytes, physical SSD bytes where attributable, exposed demand wait, TTFT, median/p95 decode time, resident expert slots, row cache, recurrent/KV/indexer state, staging, process footprint and swap change. Apple's recommended GPU working set is a device estimate. Splash 1.7.7 through oMLX demonstrated why admission should charge a bounded row cache: about 216 MiB for this checkpoint, with a 255,635-token end-needle result at 16.95 GiB process peak. This was a specific backend, quant and retrieval test. [Metal working-set definition](https://developer.apple.com/documentation/metal/mtldevice/recommendedmaxworkingsetsize) · [oMLX/Splash admission and test](https://github.com/jundot/omlx/pull/6069)
- **Serving and quality.** One retained 149-token GLM prompt returned zero visible answers in 89 requests because all hit the 128-token cap during reasoning. Include a cold agent prompt and a follow-up with a reusable prefix. Keep reasoning settings, cap, tool schema and success criteria fixed. Evaluate quantization quality on a separate task suite. Pager qualification compares the same weights and deterministic inputs. [PulsarMLX soak and usable-answer results](../glm53-flash/persistent-serving-results.md) · [Qwen reasoning settings](https://huggingface.co/Qwen/Qwen4-35B-A3B)
- **Native correctness.** Once the independent Rust reference and native model path qualify, use Mference's same-checkpoint resident versus 16-slot protocol as a regression design. Compare full logits at positions 33, 2,047, 2,051 and 2,083, eight continuation rows, greedy selections, and cancellation followed by reset. Establish the local reference independently. The existing short-final-wave GLM prefill regression also belongs in this comparison. [Mference pinned procedure](https://github.com/NeelM0906/Mference/blob/049bdcd74f3f43fd858a5e7cd88a9e134b4cc701/docs/families/GLM53_FLASH.md) · [PulsarMLX prefill regression](../glm53-flash/persistent-serving-results.md)
- **Profile-selected fusion (OPT-06).** Rapid-MLX's 58 to 78 tok/s was a seven-change release result on a 48 GB M4 Pro. The isolated eight-to-three-launch change saved roughly 3% of step time. Expose actual route IDs in time to start reads, then evaluate fusion on ready slots and qualify dispatch per host. Promote a speed change only for repeatable end-to-end benefit with matching outputs and the agreed tail-latency and memory budget. For table offload, freeze the desired memory saving and acceptable latency cost before comparing arms. [Rapid-MLX v1.1.5](https://github.com/raullenchai/Rapid-MLX/releases/tag/v1.1.5) · [Isolated MoE fusion](https://github.com/raullenchai/Rapid-MLX/pull/6049) · [Device-specific dispatch result](https://github.com/raullenchai/Rapid-MLX/pull/6099)

## Traceability

| Source | What this roadmap takes from it |
| --- | --- |
| Latest project feedback discussion, 2026-09-23 local date | Owned-hardware/Flash-first priority; routing traces, hot/cold residency, double buffering, deterministic repacking and full token-time profiling. Discussion examples and performance figures are hypotheses, not measurements. |
| [F020 current status](../architecture/f020-native-safetensors-status.md) | The qualified Slice 1 boundary and independent-reference roles. |
| [Reviewed Slice 2B plan, `9bf6a810`](https://github.com/MahdiHedhli/PulsarMLX/blob/9bf6a810622b7ef1156b750dd0f3140f8c0ca211/specs/020-mlx-safetensors-affine/slice2b-plan.md) | Packed-weight primitive scope, separate operation domains and exclusions; no new permission for optimization work. |
| [Flash persistent-serving results](../glm53-flash/persistent-serving-results.md) | Measured research precedents, cache-budget limits, reference-arm limitations and negative results. |
| [Strategy](PULSARMLX_STRATEGY.md) and [model targets](MODEL_TARGETS.md) | Existing native-runtime/F018 direction, hardware roles and independent model qualification. |

This document is a mutable planning register. It changes no frozen contract,
fixture, historical evidence, implementation or CI gate.
