# Core ML prefill experiments on GLM-5.3 Flash

## Layer 3 shared gate projection

The experiment reads one resident projection from the unpruned mixed-4/8-bit checkpoint. It compares public Core ML configured for CPU and Neural Engine with the original packed MLX GPU operation. Run it as a standalone Python research tool. PulsarMLX serving and native qualification have separate entry points.

The projection maps 4,096 channels to 2,048. Its 8-bit affine weights and BF16 scales and biases occupy 8.5 MiB in the checkpoint. The probe reads the three indexed tensor ranges, expands the values in FP32, verifies all 8,388,608 coefficients against MLX dequantization, and rounds them to 16 MiB of FP16 weights for Core ML. Rounding changed 3,792,398 coefficient values. The maximum absolute weight change was 0.00006103515625. Both machines read the same tensor digests. Only the digests are retained.

### Observations on December 4, 2026

Median milliseconds per call from a host input through a materialized FP32 host output. Each cell contains 30 warm observations. The Studio had 128 GiB and the MacBook Pro had 64 GiB. These were live systems; background activity was uncontrolled.

| Positions | M1 Ultra, Core ML CPU + NE | M1 Ultra, MLX packed GPU | M2 Max, Core ML CPU + NE | M2 Max, MLX packed GPU |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 0.885 | 0.329 | 1.070 | 0.382 |
| 32 | 1.482 | 0.505 | 1.258 | 0.591 |
| 128 | 2.419 | 0.985 | 2.417 | 1.547 |
| 256 | 10.646 | 1.825 | 3.939 | 2.490 |

The Core ML plan preferred the Neural Engine for the convolution in all eight runs. This records compiler preference. The timings cover dispatch, host-visible input and output, and synchronization. The helper records package building, compilation and model loading separately. At 256 positions, the Studio's Core ML p95 was 60.1 ms, so the magnitude of its slowdown varied. These measurements provide no end-to-end prompt latency, decode throughput or energy result.

The activations are seeded, clipped and rounded synthetic inputs whose values are exactly representable in FP16 and BF16. They were not captured from a prompt. The dense reference multiplies the rounded FP16 weight matrix in FP32. The packed MLX comparator consumes the original checkpoint triplet and BF16 activations. Every backend is compared with the reference using the pointwise bound `abs(error) <= 0.01 + 0.01 * abs(reference)`. The same formula also checks the Core ML candidate against the packed GPU's first output. This is a screening tolerance chosen for this experiment.

On both Macs, the CPU + Neural Engine candidate passed against the dense FP32 reference at all four lengths. Against the packed path there were 0, 1, 1, and 3 elements outside tolerance at lengths 1, 32, 128, and 256. At 128 positions the comparison covered 262,144 values. The combined numerical screen returned failure at 32, 128, and 256. This retains the effects of different representations and accumulation. It leaves token identity, route identity, and the source of each discrepancy open.

[Projection and full-block JSON reports](evidence/) includes timings for each call, p50 and p95, CPU-only and dense MLX controls, compiler placement per operation, error counts, runtime versions, source tensor hashes and input hashes.

### Reproduction

Use an Apple Silicon Mac and a local copy of the unpruned `pipenetwork/GLM-5.3-Flash-MLX-mixed-4_8bit` checkpoint. The recorded versions were Python 3.11.15, coremltools 9.0, MLX 0.32.5 and NumPy 1.26.4. macOS versions were 27.2.1 (M1 Ultra) and 26.6.2 (M2 Max). From this folder, set `FLASH_ROOT` to the local checkpoint directory and run with those packages in an isolated environment.

```sh
python -m unittest -v test_ane_probe
for positions in 1 32 128 256
do
    VECLIB_MAXIMUM_THREADS=2 python ane_probe.py --flash-checkpoint "$FLASH_ROOT" \
        --tokens "$positions" --seed 42 --warmups 3 --repeats 30 > "gate-$positions.json"
done
```

A numerical failure writes a report and returns status 1. Each shape starts a separate process. After first prediction and three warm-ups per backend, backend call order rotates. Core ML uses a channel-first 1×1 convolution. Both GPU controls retain weights for the timed section. Output transfer is deliberately host-visible on every path. A native serving implementation with resident device buffers would have a different cost.

For a smaller synthetic placement check, run `python ane_probe.py --tokens 128 --mlx`. The reference loader tests require only Python and NumPy.

[Apple's transformer layout guidance](https://machinelearning.apple.com/research/neural-engine-transformers) · [Core ML compute units](https://developer.apple.com/documentation/coreml/mlcomputeunits/cpuandneuralengine) · [Flash serving profile](../../../../docs/glm53-flash/persistent-serving-results.md) · [Project MoE oracle](../decoder_moe/oracle.py)

## Complete shared expert

The full-block experiment presents both input projections, the clamped activation and the down projection to Core ML in one prediction. Its comparator keeps all intermediate activations on the MLX GPU. The checkpoint sets the upper gate clamp to 10 and clips the up branch to [-10, 10]. These operations occur before SiLU and the elementwise product. The three source projections together occupy 25.5 MiB packed and 48 MiB expanded to FP16. All tests use the same nine source tensor ranges on both machines.

| Positions | M1 Ultra, Core ML CPU + NE | M1 Ultra, packed MLX | M2 Max, Core ML CPU + NE | M2 Max, packed MLX | Values outside tolerance, either host |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 32 | 1.980 ms | 0.913 ms | 2.180 ms | 2.003 ms | 428 / 131,072 |
| 128 | 3.184 ms | 2.101 ms | 4.838 ms | 3.216 ms | 1,561 / 524,288 |
| 256 | 15.871 ms | 3.850 ms | 6.509 ms | 4.370 ms | 3,020 / 1,048,576 |

Values are warm medians over 30 alternating pairs. The last column compares Core ML outputs against native packed GPU outputs for the first prediction. Every timed pair also failed the same tolerance. At 128 positions, each input position had at least one discrepancy and the maximum absolute difference was 0.019043. The largest difference across the three lengths was 0.021973 at 32 positions. A separate dense FP32 calculation found 462 Core ML values and two packed GPU values outside the same tolerance at that length. The synthetic inputs rarely exercised the clamp. The dense diagnostic counted one clipped value at 32 positions, one at 128 and zero at 256. The component experiments leave the effect of weight expansion, activation rounding and backend arithmetic on each discrepancy unresolved.

Core ML preferred the Neural Engine for all seven planned operations on both hosts. A separate Instruments attempt on the projection returned no attributable execution intervals from the selected tables. The results identify requested units and compiler preference; hardware execution remains unverified. The Studio's 256-position Core ML p95 was 65.2 ms. These single-session comparisons describe the tested host-visible path. Token identity, time to first token, overlapped execution with routed experts and whole-machine energy are open.

The measured configuration is an experiment. Keep the shipping path on packed MLX. Any follow-on targeting latency should track output error at each internal boundary, exercise recorded prompt activations, and measure time from shared input through the join with the routed branch. The same comparison should include the cost of duplicate resident weights and their effect on expert cache misses.

```sh
for positions in 32 128 256
do
    VECLIB_MAXIMUM_THREADS=2 python ane_shared_block.py --flash-checkpoint "$FLASH_ROOT" \
        --tokens "$positions" --seed 42 --warmups 3 --repeats 30 --dense-oracle > "block-$positions.json"
done
```

[Recorded source for the projection-only runs](https://github.com/MahdiHedhli/PulsarMLX/commit/bee7ef1c7411fe97bd6500fbb7bec5d9f7052957) · [Checkpoint activation order](../recurrent_dispatch/upstream-language.txt)
