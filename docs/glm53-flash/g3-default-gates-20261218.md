# G3 default GLM-5.3 Flash · 18 December 2026

**FAIL — STOP at N5b.** H failed the same two clear heads in the cutover probe and in the complete teacher replay. All 12 requested long-context rows were scored. **G2 alone is a weak pass**, with 62/384 near-ties (16.15%). No G3 pass, independent disposition or steady-state throughput claim.

| Stage | Result | Exact router ties |
|---|---|---:|
| N3b G1 | 8/8 greedy matches, Hello 314 | 1 |
| N3b G2 | 384/384 A, 6/6 B, 6/6 C, 378 exact teacher winners | 7 teacher, 6 free |
| N5a cutover | 2/4 heads acceptable | 8 across 2,083 inputs |
| N5b full | 2/4 heads and 8/8 subsequent rows acceptable | 9 across 2,800 inputs |
| N5b reset | 33/33 input records and 137 payloads matched | 0 on replay |

## Frozen short-context comparisons

| Prompt | Clear / near | A winner + second | B first difference (1-based) | C | Peak lead error | Positions with route differences | Exact ties teacher / free |
|---|---:|---:|---|---|---:|---:|---:|
| Code | 59 / 5 | 64 + 0 | identical | pass | 5 | 64 | 0 / 0 |
| Reason | 58 / 6 | 64 + 0 | identical | pass | 10 | 63 | 1 / 1 |
| Technical | 49 / 15 | 61 + 3 | 12 | pass | 18 | 64 | 3 / 2 |
| Sustained | 48 / 16 | 62 + 2 | 52 | pass | 8 | 64 | 2 / 2 |
| S | 64 / 0 | 64 + 0 | identical | pass | 15 | 64 | 0 / 0 |
| M | 44 / 20 | 63 + 1 | 1 | pass | 13 | 64 | 1 / 1 |

The original packed references, six prompts, low template, glm5-eos-v1 stop policy and T=10 are unchanged. The original packed repeat agrees. All runs reached 64 generated positions. Only **3/6** free sequences matched exactly. Each first difference chose the allowed second token. Later positions are different histories. Teacher forcing used the packed inputs throughout. G1's tie at input 59190, position 0, layer 30 preserved 89 over 166. Each row records every tied ID, selected member and provider order, including empty event lists.

## Frozen long-context comparison

The [existing GLM benchmark input](https://github.com/NeelM0906/Mference/blob/049bdcd74f3f43fd858a5e7cd88a9e134b4cc701/docs/benchmark-prompts/real-generation-v1/long-synthesis.json) rendered to 2,792 tokens. Low template hash `34d5ee66b12fa6446cdae131c352b8f68cd85369e0e6fda115583805fada3891`, little-endian u32 token SHA-256 `8670dce17efd1a418e3c049d9e6482e4ac7f74a4dd500e6e727e85cce500615d`. Both engines appended the same causal chunks, ending at 33, 273, 513, 753, 993, 1,233, 1,473, 1,713, 1,953, 2,047, 2,051, 2,083, 2,319, 2,555, 2,791, then 2,792. The full prompt's last row supplies the first teacher token. Each of eight subsequent single-token appends supplies a scored row.

Leads are signed BF16 steps between scores at packed's first and second IDs. Only a packed lead **below** 10 permits second place. Route and sparse columns count layers with different sets. Deltas of all 154,880 logits, ordered selections and cache diagnostics are retained per row.

| Length / index | Packed first / second | H first | Leads packed / H | Error | Max absolute logit delta | Route / sparse | A |
|---|---|---:|---:|---:|---:|---:|---|
| 33 / 32 | 1128 / 279 | 1128 | 7 / 10 | 3 | 0.850586 | 16 / dense | pass |
| 2047 / 2046 | 5175 / 553 | 71800 | 10 / 45 | 35 | 4.25 | 19 / dense | **fail** |
| 2051 / 2050 | 29253 / 70112 | 29253 | 15 / 12 | 3 | 1.613281 | 22 / 0 | pass |
| 2083 / 2082 | 88003 / 26085 | 26085 | 43 / −25 | 68 | 4.6875 | 32 / 6 | **fail** |
| 2793 / 2792 | 63141 / 264 | 63141 | 10 / 12 | 2 | 0.6875 | 5 / 11 | pass |
| 2794 / 2793 | 10911 / 15437 | 10911 | 1 / 2 | 1 | 0.941406 | 12 / 11 | pass |
| 2795 / 2794 | 15437 / 12120 | 15437 | 65 / 63 | 2 | 0.984375 | 14 / 11 | pass |
| 2796 / 2795 | 1212 / 11 | 1212 | 11 / 11 | 0 | 1.125 | 7 / 11 | pass |
| 2797 / 2796 | 220 / 3968 | 220 | 96 / 97 | 1 | 1.140625 | 9 / 11 | pass |
| 2798 / 2797 | 100840 / 102259 | 100840 | 81 / 84 | 3 | 1.140625 | 22 / 11 | pass |
| 2799 / 2798 | 4244 / 5761 | 4244 | 109 / 108 | 1 | 1.0625 | 10 / 11 | pass |
| 2800 / 2799 | 11 / 13 | 13 | 2 / −3 | 5 | 1.171875 | 13 / 11 | pass |

The first rejection precedes the sparse switch. At 2,047, Rust scored 71800 at 20.125 versus packed 16.0. Both ranked 5175 above 553, so the two-ID lead alone misses the third competitor. Layer 0 convolution history matched exactly. Recurrent state already differed at 515,125/1,048,576 F32 lanes (max 3.36e−6). Layer 1 convolution history differed at 38,049/73,728 lanes (max 0.03125). Layer 22 had the first route-set mismatch at this head. This identifies where to compare next, without attributing the winner to a specific operation.

At 2,051 all 11 indexers selected the same sets. At 2,083 they selected 2,048 pooled positions and three tail positions per layer. Membership differed at layers 19, 27, 31, 35, 39 and 43. The first route-set mismatch there was at layer 5. The 2,083-token probe and the 2,800-input replay agree byte-for-byte across all retained H payloads at all four heads, including the two rejections. Exact route ties at those four rows were zero.

## Evidence and operations

- H is native `pulsar-glm`, SHA-256 `7798dfece9c23722bdf81561f320be773fc50289db3d49401afe6d5769d878cc`. Built at `b6e2e5fe8051389005581ff143c99230e9340b60`, tree `abb653cddcc239492e371803668d4835d6780205`, restored unchanged at `798463bcce113b94bc8c9629ee688a06da40d1c2`. Source manifest SHA-256 `103bedcfca9e70fa071e6a6a3deb03d686bd66df53ee78ef6087e2b54bd9b9cc`. The [N3a/N4 report](g3-default-recurrence.md) lists the same compiler/profile, runtime hashes, mixed-4/8 checkpoint, integration checks and attribution controls. Studio default tests 27/27, local targets 27 and 25 passes, six synthetic comparator tests. The combined main checks predate H.
- The one-variable alternative `46cfbedf` batched the KDA output projection as well. Iteration 10 passed G1 8/8 (one exact tie) and kept M63 at 3681, but M42 chose packed rank three, 8608, instead of 17026 or 37638 at a four-step lead. This 63-row probe had zero exact router ties. The alternative was rejected. No further correction was tried.
- The first packed run stopped during 513→753 on 4,900,175,872 bytes of compressor growth. Cleanup succeeded. The existing streamed prefill mode used transient expert waves with the same 100-slot capacity and precision, keeping single-token decode on slots. Across the overlap the 33-token head matched all 136 files and route records. Winners also matched at 273 and 513. No claim of unobserved full-run equivalence. The streamed run used 1,675 waves in 4,223.698 s.
- H interrupted prefill at layer 1 attention output, refused dirty append and decode, reset in process, and reproduced the clean 33-token input rows and 154,369,636 output bytes. Timing fields were excluded. The reset run took 177.583 s.
- The full H context run took 10,751.804 s. Pressure stayed 1. Peak swap growth was zero, compressor growth 3,696,525,312 bytes. After ten seconds the host footprint was 24,906,317,824 bytes against 23,069,786,112 before the run. **Leak finding +1,836,531,712 bytes.** This system-wide delta does not identify the owner. Packed's delta was +576,733,184 bytes with zero swap or compressor growth. Both exited zero, were reaped with empty groups and removed their own scratch. Maximum observed sample gaps were 0.181 s Rust and 1.618 s packed.
- Studio volume-relative root `PulsarMLX-G3-20261217/`. See `n3b-g1-01/g1-score.json`, `n3b-case-{0..5}.json`, `n5a-rust-cutover-01/context-heads.json`, `n5a-packed-context-02/rows`, `n5b-context-01/rows`, `n5b-reset-01/rows/reset.json`, role timing receipts and `n5b-score.json` (SHA-256 `e26925ed9536bd306b454b6db064eb8fbf0735bfcc16cca8f03a2ebe68f7e54a`). Captures remain local.

## Disposition

Repeated CLEAR misses stop this sequence. N7b and N8 were not entered. No throughput, independent G3 review, production deployment or separate qualification is claimed. Retain the previous reviewed G2 result in its original scope. The next discriminating comparison would hold the dense prefix fixed and isolate the 1,953→2,047 warm append at the layer-0 output and layer-1 input, comparing the same operand through both paths before investigating sparse selection. No change to the threshold or prompts is warranted.
