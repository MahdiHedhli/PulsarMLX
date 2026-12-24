# GLM-5.3 Flash on Studio · G3 integration and error analysis

**Scope.** D-C engineering record. No final H, long-context result, rate, or G3 verdict. The previous reviewed G2 pass remains a weak pass. CI and the probes below do not count as final runs.

## Native integration

Mahdi merged the native chain in #9 (`8735b8d1`, both parents retained) then the independent serve changes in #8 (`085005ad`). The [combined main checks](https://github.com/MahdiHedhli/PulsarMLX/actions/runs/50213017654) passed. This work descends from that second merge. `pulsar-glm` uses `glm-native` and the Apple native MLX backend without `pulsar_diagnostic`. The historical cold entry retains its separate admission, membership refusal and witness inventory. It shares the later normalization changes in the [corrections report](g3-corrections-20261219.md).

The Studio smoke build used source `d043968102890d14f6c7b631b6735ac0928ba397` (tree `c6f5a6464a3fe67cc5ceffec688b4057c78c3f6b`), Rust 1.95.0 (59807616e), edition 2021, opt-level 3, fat LTO, clang 21.0.0, arm64. The first test link sent LLVM 22 bitcode to Apple LLVM 21 and failed. Rust LTO linked both test and executable on attempt 2. Static signature check passed. Retained dependencies matched the original F020 runtime. SHA-256 identities follow.

| File | SHA-256 |
|---|---|
| pulsar-glm | `f2ebbd71201182d7deb659d4fa22630461b6c7c1521e137870bc33a980cb101c` |
| libmlx | `db0f6d414aef667483423794bf26eef410e8de925a007a528f4c3d4fda031f71` |
| libmlxc | `1d3acd2511fc9b46bcc80d5be68026041413f0974b8ff49d10bb4724755313f0` |
| libjaccl | `a0c893078afd3f9d305b6a458f0c256a42c19fac904a5b7a8b5918df90f6e176` |
| mlx.metallib | `7d2e5f44dac2de9327cf0c93e280795abd13c6cdf10035ec4a4acc95deeac413` |

The Studio test binary passed 18/18. A four-way cutoff at IDs 6, 7, 9 and 12 kept 12 then 9 in the provider's original eight-ID order. The same selection under the historical rule refused. Local target suites passed 18/18 and 17/17, including after the separate cold-entry and compatibility changes. The smoke hash predates those edits. All runs below use the mixed 4/8 checkpoint at revision `d43ea8b407ce4e9c25e6ac9baec3feab70d9f5f3`.

| Probe | All logit rows and ordered routes identical to G2 Rust | Packed comparisons | Exact ties | Child seconds |
|---|---:|---|---:|---:|
| n3a-g1-01 | 8/8 | 8/8 winners | 1 | 70.255 |
| n3a-S-01 | 26/26 | ranks 1, 1 | 0 | 153.784 |
| n3a-M-01 | 150/150 | ranks 2, 1 | 1 | 574.131 |

The S and M probes used the original prompt minus its last token in one batch, then that token and the first packed answer as two incremental inputs. M's first lead was 6, below T=10. Its second was 39. G1's exact tie was at token 59190, position 0, layer 30, IDs 89 and 166, provider choice 89. M's was at position 7, layer 35, IDs 23 and 56, choice 23. Every index retains the event count and complete group plus selected and provider-ordered IDs. The smoke runs exited cleanly, were reaped, removed their scratch and had no settled growth above 1 GiB. Original rows, timing, commands and decisions remain on Studio under volume-relative `PulsarMLX-G3-20261217`.

## M recurrence and the frozen distribution

The six packed references set the near share. Frozen lead errors 0, 2, 1, 8, 1, 0, 0, 3 gave T=10 before the first G2 evaluation. At leads 0 through 9 the population counts were 3, 9, 6, 7, 7, 6, 7, 7, 4, 6. These sum to **62/384 (16.15%)**. The five rows at exactly 10 were clear. Rechecking both original grade series showed identical references. Before the two batched gate corrections, teacher forcing used five allowed seconds and rejected M63. Afterwards it used six allowed seconds with no rejection. The first free-running change moved from M33 to M1, appeared at technical prompt 12 and stayed at sustained prompt 52. Only the first mismatch on each free path has matched history. These are historical comparisons, not a second grading of the original result.

### Where execution order differs

The M template supplies 149 tokens. Both engines prefill the first 148 together and consume token 148 alone before 62 packed continuations. Row 210 therefore predicts answer 63. Source anchors are the pinned packed `glm5_next/language.py` (6de479b6), `gated_delta.py` (e15cd83b), `deepseek_v4/hyper_connection.py` (141fbe47) and `deepseek_v32/language.py` (cd210c73). Rust line numbers refer to the smoke revision in `crates/mlx-expert-mlp/src/full_flash`.

| Boundary | Rust and packed execution |
|---|---|
| Input and mixing | Rust graph 156–176, 203–292 uses F32 strided partial sums and explicit multiply-adds, reciprocal of sqrt, 20 Sinkhorn iterations and BF16 collapse. Packed hyper_connection 44–104, 232–261 uses F32 fast RMS, matmul, fast exp and SIMD reductions for four streams. Compare observable post/comb, excluding four hidden pre coefficients. The first recorded F32 difference does not identify an instruction. |
| KDA projections | Packed language 209–304 joins Q,K,V,forget-A,gate-A,beta. Rust provider 413–500 and graph 816–859 join the same [148,4096] by [24896,4096] affine8 group-64 projection. Both now project [148,128] to 8192 together for each B matrix. The earlier Rust path processed one row in two output tiles. Decode uses individual rows. |
| Carry | Graph 534–606 uses three cached taps plus the current one, BF16 rounding before SiLU, F32 L2 normalization with epsilon 1e−6, scaled Q, BF16 Q/K/V and sigmoid beta. Packed language 132–133 and 263–304 uses convolution, SiLU, rsqrt and the same shape/cast boundaries. Safe decay is F32 exp(−5 sigmoid(exp(A_log) (a + bias))). CPU and Metal transcendentals need not agree. |
| Update | Gated_delta 38–104, 190–217, 280–300 uses vector decay, 32 SIMD lanes of four keys, a sum for memory, a delta update and a sum for the readout. Graph 422–465 uses F32 fused multiply-add and an adjacent pair reduction. State stays F32 [64,128,128]. Output rounds to BF16. Language 91–105 and graph 591–610 then normalize in F32, multiply gain and sigmoid gate and cast once. |
| Downstream | The Rust output projection is row-wise, unlike the packed prefill matrix. With packed operands fixed, changing that projection alone changed 245,452/606,208 attention values. It cannot affect the preceding layer-0 state update. Packed compiles only single-row FFN (language 664–690). The two paths may propagate small changes through later layers. |

The earlier single-variable gate-B intervention changed 321,877/1,212,416 projection lanes and 166,177/606,208 attention outputs on the packed layer-0 input. In the full Rust M63 probes, changing forget B alone moved the two logits from 22.75/23 to 22.875/23.25, still wrong. Batching gate B as well gave 23.375/22.5. This establishes a dispatch-sensitive numerical effect. A unique causal chain from a particular rounded scalar to the final winner has not been established.

### What the controlled replay establishes

The default M probe `n4-M63-01` took 942.287 seconds. It matched the reviewed Rust run at all 211 complete logit rows and ordered expert sets, including one exact tie (M position 7 above). The first differing witness at 210 was the layer-0 attention HC post/combination tensor (16 of 20 F32 values, max 1.1921e−7, zero BF16 steps after projection). The 4,096 collapsed values agreed. At the same position 659 attention lanes and 4,427 stream lanes differed.

| Layer-0 recurrent state at 210 vs packed | Unequal / 1,048,576 | Max absolute | Max projected BF16 steps |
|---|---:|---:|---:|
| Before batched gates | 1,006,768 | 4.08993e−5 | 27,475 |
| Selected default | 1,002,396 | 4.09742e−5 | 27,539 |

These states are F32. Projecting them to BF16 for reporting can produce large step counts near zero. Neither metric is a gate. At position 148 the original Rust state was within 1.0431e−7 of packed single-row evaluation but 4.77089e−5 from packed batch evaluation. The selected Rust state is within 1.00583e−7 of packed batch and 4.77070e−5 from packed single-row. This isolates the benefit of matching the dispatch and also shows that later updates introduce new differences.

Starting from each side's own 148 state, the layer-0 arithmetic replay matched both original state sequences at all 62 updates. This required single-round F32 multiply-add on exact midpoint cases missed by an initial double-precision simulation. At 167 the key convolution and SiLU agreed but six normalized key lanes on head 31 differed. Substituting only the packed QKV terms there reduced the peak state error from 4.956e−6 to 7.08e−8.

At 201 the state maximum was 5.355e−8. At 202 identical collapsed inputs gave 41 different attention-input RMSNorm lanes (max 0.001953125, two steps). The Rust strided reduction yielded sum 0.485581398 and inverse bits `42b065e5`. Grouping contiguous fours before an adjacent tree gave 0.485581458 and `42b065e4`, matching all 4,096 packed outputs with the actual gain. Changing only the reciprocal-square-root rounding did not change the result. This is a discriminating reduction example, not evidence of the exact emitted Metal instruction order.

Feeding the packed normalized operand to the same Rust layer with its own previous state reduced convolution mismatches from 5,238 to zero, QKV/beta from 2,221 to zero and attention from 1,934 to zero. Peak state error fell from 5.92442e−5 to 5.30854e−8. Four-tap history carries this error beyond one update. Replacing the measured update terms at 202 alone left 4.09754e−5 at 210. Replacing them at 202–205 left 3.74028e−7. The original update and isolated probes are retained separately.

At router 10, 3,540/4,096 inputs differed (max 0.01416015625) and 287/288 corrected scores differed (max 0.00328922). Both included 143, 261, 196, 144, 141, 263 and 162. Packed chose 178 over 183 (6.645553589 vs 6.645410061, gap 0.000143528). Rust chose 183 over 178 (6.645109177 vs 6.644738674, gap 0.000370502). The historical DEFECT classification stands, with a positive packed interval margin of 0.000010364. Earlier crossed controls agreed on membership at a shared input. This supports inherited drift, without establishing that the flip caused the winner.

Both chose 3681. For 3681 and 1156 the packed scores were 23.75 and 22.5, Rust 23.375 and 22.5. Packed lead 10 is CLEAR. Rust lead 7 gives error 3. Retain the reviewed batched gates. The isolated example alone does not justify changing all normalizations. Raw attribution digest `95043275b27ae8dc484130771bd00cf09e0537de8eed6c0567febc0daf86a100`, carry comparison `d9f779099fc695466478499b1be98c43e2b660bb5d704beaf33bd079cad69d04`.
