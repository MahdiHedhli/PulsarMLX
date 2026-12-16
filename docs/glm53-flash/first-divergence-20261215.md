# GLM-5.3 Flash · First greedy token · 15 December 2026

**G1 generated · H2 8/8, H1 7/8.** Independent review follows the commit. Each candidate used the same predeclared single IDs and four ordered reserves. Cold native Rust and packed MLX each evaluated 45 layers at position zero on mixed 4/8 revision `d43ea8b407ce4e9c25e6ac9baec3feab70d9f5f3`. Packed ran without intermediate hooks for G1. All 154,880 finite logits were checked per row. Greedy IDs determine parity. Replace an input only for a packed lead under two BF16 steps. No substitutions.

## Localization and controls

- **Hello (9703)** went from Rust 154822 vs packed 314 to 314/314. Embeddings matched. The first raw difference was layer 0 attention HC post/mix (18/20, max 1.78814e−7, zero BF16 steps). First over one step was layer 0 KDA convolution state (11,337/73,728, max absolute 0.015625, max 29,601 steps, sensitive to crossings near zero). Layer 14 first changed the top eight, with Rust 253 replacing 11. Layers are zero-based.
- **H1** rounded normalized BF16 values before applying RMS gain. Convolution matched, then layer 0 recurrent state differed (601,189/1,048,576, max 0.000249587, six steps). Paris alone still missed. **H1b** (apply its patch to H1), the original cast order with an Arm reciprocal-square-root estimate and two refinements, left all 684 Hello file hashes unchanged. This is a CPU inverse control.
- **H2** kept H1 and rounded the exponential, denominator, reciprocal and output of the BF16 sigmoid used by SiLU and KDA beta. FP32 gates stayed intact. Paris matched at 1892. Layer 0 recurrent state and Q/K/V/beta matched on Hello and Paris. Paris first exceeded one step at layer 0 streams (3/16,384, max 9.537e−7, eight steps). Hello still had 144,799 unequal logits and four differing route sets. Eleven graph tests passed.

## Fresh G1 pairs

Δ is Rust minus packed at the packed winner and runner-up. Lead is in BF16 steps.

| Input · ID | H1 | H2 | Packed top two | Lead | H1 Δ | H2 Δ |
|---|---:|---:|---:|---:|---:|---:|
| Hello · 9703 | 314 | 314 | 314/364 | 24 | 0/0 | 0.0625/0.03125 |
| The · 785 | 154822 | 154822 | 154822/1815 | 119 | 0.125/-0.0625 | 0.0625/-0.03125 |
| Why · 10229 | 154822 | 154822 | 154822/1815 | 40 | 0.125/-0.1875 | -0.9375/-0.4375 |
| Paris · 59190 | 38267 | 1892 | 1892/83 | 8 | -0.46875/-0.53125 | 0.125/-0.125 |
| 1 · 16 | 314 | 314 | 314/1815 | 4 | 0/0 | 0.0625/0 |
| def · 750 | 4352 | 4352 | 4352/1779 | 3 | -0.0625/-0.0625 | 0/0 |
| True · 2514 | 154822 | 154822 | 154822/272 | 18 | 0.15625/-0.125 | 0.03125/0.03125 |
| ! · 0 | 220 | 220 | 220/314 | 9 | -1.125/-0.625 | -0.6875/-0.875 |

## Evidence and limits

Code `0073cdb0cb2ca3ac8ac5486b1b54745e72fe67fd` from `b1e64147916eebb7954a73d1dbed24c64ffef7b8`. Private Studio dumps under `LocalWorktrees/PulsarMLX-diagnostic-20261215/` relative to the login home. See `hello`, `h1`, `h1b`, `paris`, `h2`, `g1` and `g1-h2`. Plans are `g1_inputs.json` and `g1_h2.json` in `scripts/research/glm53_flash/dogfood`. The H2 executable SHA-256 is `fffd141d01356b03fa3842032c387c55f5112fd8f74391722160377c4c08a9ea`.

Studio elapsed process time totaled **1,465.09 s** across 50 monitored launches including builds, failures and tests. H2 G1 took 490.52 s. Its 16 children exited cleanly, with normal pressure, no swap growth and at least 17.739 GiB free. The original packed Hello diagnostic retained a missing-child shutdown alert despite exit 0. H1 packed 785 was killed at 17.678 GiB under the original 18 GiB floor. Its fresh run under the authorized 12 GiB floor used the completed Rust row. All H2 pairs ran fresh.

G1 covers these eight cold first tokens only. It leaves mathematical equivalence, populated-state continuation (G2), vision, stability and performance open.
