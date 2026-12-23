# Cheaper cache misses in native GLM decode · 23 December 2026

**Implemented, tested on Linux, not measured.** A missed row block is now read once per plane instead of in 64-row tiles, behind new timing modes. Every existing mode keeps the tiles. The rules below were fixed before any run. All figures describe the S prompt, 64 decode steps and one host, from [the G3 profile](g3-corrections-20261219.md).

## Why the cost of a miss, not the count

| Window of the 369.66 s profile | Seconds | Share |
|---|---:|---:|
| Block acquisition | 157.47 | 42.6% |
| ... tile reads (nested) | 150.28 | 40.7% |
| ... assembly copy (nested) | 5.25 | 1.4% |
| Dense projections | 83.58 | 22.6% |
| Expert projections (affine setup 32.70 and apply/wait 43.62 nested) | 77.62 | 21.0% |
| Head projections | 29.43 | 8.0% |
| Partition and router auxiliary | 5.62 | 1.5% |
| Not attributed | 15.93 | 4.3% |

8-bit imports (54.45 s) are nested in the dense and head projections.

One decode step touches 3,176 blocks, 13.46 GB. The call order in `graph.rs` and the 4,096-row rule in `RowCache::project` give:

| Class | Blocks per step | Bytes per step |
|---|---:|---:|
| Dense, shared experts and `lm_head` | 760 | 8,506,245,120 |
| MLA heads | 1,408 | 196,083,712 |
| Routed experts, 4,718,592 B each | 1,008 | 4,756,340,736 |

- **Policy has little to win at first.** The dense and head blocks take 8.10 of the 32 GiB and never miss after the first step under LRU, so protecting them removes nothing. The later 56 steps miss 52.6% of expert-block touches, and all their misses are expert blocks: 29,709 × 4,718,592 B is the reported 140.18 GB. Avoiding 10% of all read time saves at most 15.0 s.
- **Each miss is expensive.** One expert block takes 96 positional reads, each with a fresh buffer and two descriptor checks. The profile paid about 4.3 ms per block, 1.10 GB/s. The Python path paid 2.99 ms per 14.2 MB expert inside a run, 4.74 GB/s, from a repacked expert-contiguous store. Both figures include page-cache hits.

## What it could recover

| Case for the 155.53 s of reads and assembly | Recovered seconds |
|---|---:|
| Every missed byte already in the page cache | 139 to 150 |
| At the Python path's in-run rate | 121 |
| Every missed byte cold, 5.1 to 5.9 GB/s plus an assumed 0.3 to 0.5 ms for each extra range | 76 to 100 |
| Reads already limited by the device at 1.1 GB/s | about 5 |

The modelled range is 76 to 150 s of 369.66 s, 0.218 to 0.292 tokens/s against 0.173 on that sample. This is a sensitivity range, not a target or a prediction. The page-cache share was never measured, and the last row cannot be excluded.

## The change

- `mlx-expert-ranges/src/block_plan.rs`: the three plane ranges of a block and a fill in reads of at most 4 MiB. Standard library only.
- `flash_tiles.rs`: `FlashRows::block`. Each read keeps both descriptor checks and counts against the same traffic limit. An expert block goes from 96 reads to 3.
- `provider.rs`: `RowCache` takes a `Transport`. Only the miss branch differs. Eviction order, keys, limit, bytes, provider order and block lifetime are the same.
- `sequence.rs`: `--timed-block`, `--profile-block` and `--greedy-block`. Timed records also hold the 42 ordered routes per position and the transport. One executable carries both arms.
- `scripts/research/glm53_flash/dogfood/replay_row_cache.py`: the offline replay below.

## Gate G0: offline replay

`RowCache` is deterministic given the routes that the S greedy rows retain. The tool rebuilds the block sequence and must match the profiled `timing.json` exactly on `blocks`, `misses`, `miss_bytes` and `cache_bytes` in all 65 entries, and on 203,264 touches, 34,914 misses, and 5,205 and 29,709 by window. There is no tolerance. The committed tests pin its sequence to a call log of the unmodified `graph.rs` at production shape for a 3-row prefill and 2 steps (13,675 calls), and its counters to the real `RowCache` on a small shape at one limit. The same comparison was run once, outside the repository, over a full 24-row prefill and 64 steps (249,752 calls) and at eight limits. All of it used formula routes.

After G0 passes it prices three more policies at the same limit: `min` (uses the future, a bound that is not byte-optimal because block sizes differ), `lru2` and `lfu-decay` with the Python store's constants. Touch history survives eviction in the last two. The other five prompts have no profile, so their rows are replayed unanchored and labelled so.

## Studio comparison

Arms: T `--timed`, B `--timed-block`, TP and BP the profiled pair, TG and BG the greedy pair. Same executable, checkpoint, S plan and guards as G3, a fresh process and empty application cache each time, no other load on the host.

1. G0 on retained data.
2. TG, BG: SHA-256 of `logits.f32` and `winner.u32` equal at all 88 positions.
3. One discarded T, then T B B T, B T T B, with no flush. Pairs are (1,2), (4,3), (6,5), (7,8), T first. TG, BG and the discarded T have just read the same ranges, so this is a page cache warmed by the same prompt.
4. TP BP BP TP.
5. Optional, needs the operator for `sudo purge`: T B, then B T, purged and rested 30 s before each. Without them the result holds only for a page cache already warmed by the same prompt, the best row of the table above.

Every run: H's 64 winners, length stop, exit zero, clean closeout. Routes equal across runs and equal to the retained greedy routes, with the one exact tie unchanged. T and B log equal logical bytes per entry, and their read counts differ by exactly the replay's prediction. TP and BP match the replay's counters.

Primary measure: decode seconds by H's definition, the sum of complete-to-complete intervals for the 64 tokens. Also tokens/s, p50 and p95, first 8 and later 56, prefill, physical bytes read where the host exposes them, footprint, swap and compressor.

## Rules fixed before any run

- **Stop, no claim:** G0 differs on any integer, any identity check fails, or a run exits non-zero, trips a guard or leaves processes. The replay is not adjusted to fit. H's profile recorded no routes, so a route difference cannot be told from a model error on the retained data. The operator may then authorize one TP run, whose record holds its routes, to anchor on the TG rows.
- **Pass:** B/T is at most 0.95 in each of the four pairs, and the 95th percentile of B's 256 intervals in those runs is at most 1.05 times T's. The block read becomes the candidate default. A mean recovery of at least 76 s is recorded as consistent with the model. Less is recorded as smaller than modelled, and the path is profiled again before more read work.
- **No gain:** not a pass, and the mean of the four ratios is above 0.95. Tiles stay the default, the result is kept as a negative, and no variant of this change is tried.
- **Not shown:** not a pass, with a mean ratio of 0.95 or less. Tiles stay the default and the ratios are reported. A repeat needs the operator. H's three trials spread by 1.7%, so a true gain near 26 s would pass only about half the time, while the modelled 76 s and more would pass almost surely.
- **Comparability:** a T run outside 358.3 to 396.1 s (5% around H's 377.21 s) is flagged. The paired comparison stands.
- **Cold pairs** are reported separately and gate nothing.
- **Policy next:** let r be the share of later-window expert misses a policy removes against LRU, pooled over the six prompts. Use miss bytes if any policy misses a dense or head block there. If r for `min` is below 0.15 the policy line closes at 32 GiB. Otherwise a runtime policy is designed only if the better of `lru2` and `lfu-decay` reaches 0.10 and r times the later-56 block seconds is at least 2% of the later-56 decode seconds, using the mean of the two BP runs after a pass and of the two TP runs otherwise. If the bound is large enough and neither policy qualifies, the question stays open with nothing recommended. A policy would be its own one-factor comparison.

One prompt, 64 tokens, one host, in sample. No throughput target, deployment, long-context claim or merge follows.

## Considered and left out

- **Pinning dense blocks, or caching prefill matrices:** no steady-state misses, or a one-time load of about 5 s that changes the prefill layout.
- **A larger limit, parallel or predictive reads, `F_NOCACHE`, repacking:** each is a second factor.
- **Existing readers in `read_into` and the aligned transport:** they hash every range.
- **Not miss costs, and larger than any likely policy gain:** every step imports the same 8.70 GB of dense and head blocks again (54.45 s), and affine setup with apply/wait covers 64,512 kernel builds and synchronisations (76.3 s). Each deserves its own design next.

## Not verified

The native path was type-checked on Linux and run against a stub that hashes its inputs. It has not run on macOS, Metal, MLX or the checkpoint. The descriptor check after each block read has no test that fails without it.
