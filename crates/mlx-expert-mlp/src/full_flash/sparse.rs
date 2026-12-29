//! Causal pooled index selection for one unpadded GLM-5.3-Flash stream.
use super::{bf, bvec, dot, finite, param, proj, Provider, Shape, R};

pub(super) const TOPK: usize = 2048;
const POOL: usize = 4;

#[derive(Default)]
pub(super) struct PoolCache {
    ape: Vec<f32>,
    keys: Vec<f32>,
    visible: usize,
}

impl PoolCache {
    pub(super) fn select(
        &mut self,
        p: &mut impl Provider,
        ix: &str,
        x: &[f32],
        query: &[f32],
        packed: &[f32],
        s: Shape,
    ) -> R<Vec<usize>> {
        if self.ape.is_empty() {
            let key = "index_kpool_compress_ape";
            self.ape = bvec(param(p, ix, key, POOL * s.index_d)?, key)?;
        }
        let weights = proj(p, ix, "weights_proj", None, x, s.index_h)?;
        self.append(packed, s.index_d)?;
        self.rank(query, &weights, s.index_d)
    }

    fn append(&mut self, packed: &[f32], width: usize) -> R<()> {
        let stride = 2 * width + 1;
        if width == 0
            || self.ape.len() != POOL * width
            || packed.len() % stride != 0
            || self.keys.len() != self.visible / POOL * width
        {
            return Err("invalid pooled indexer geometry".into());
        }
        let visible = packed.len() / stride;
        if visible == 0 || visible < self.visible {
            return Err("invalid pooled indexer position".into());
        }
        // Short calls retain packed rows without running the indexer. The first
        // sparse row builds their complete pools. Later rows add complete pools
        // from the old tail, without reading the prefix again.
        let start = self.visible / POOL * POOL * stride;
        let end = visible / POOL * POOL * stride;
        let suffix = &packed[start..];
        if suffix
            .chunks_exact(stride)
            .any(|row| row[2 * width] != 1.0 || row.iter().any(|lane| !lane.is_finite()))
        {
            return Err("invalid unpadded indexer row".into());
        }
        if start < end {
            let mut keys = Vec::with_capacity((end - start) / (POOL * stride) * width);
            for rows in packed[start..end].chunks_exact(POOL * stride) {
                for d in 0..width {
                    let gate = std::array::from_fn(|j| {
                        bf(rows[j * stride + width + d] + self.ape[j * width + d])
                    });
                    finite(&gate, "index pool logits")?;
                    let max = gate.iter().copied().fold(f32::NEG_INFINITY, f32::max);
                    let exp: [f32; POOL] = gate.map(|v| (v - max).exp());
                    let denom = exp.iter().sum::<f32>();
                    let key = exp
                        .iter()
                        .enumerate()
                        .map(|(j, &v)| bf(bf(v / denom) * rows[j * stride + d]))
                        .sum::<f32>();
                    keys.push(bf(key));
                }
            }
            finite(&keys, "index pool keys")?;
            self.keys.extend(keys);
        }
        self.visible = visible;
        Ok(())
    }

    fn rank(&self, query: &[f32], weights: &[f32], width: usize) -> R<Vec<usize>> {
        if self.visible == 0 || width == 0 || query.len() != weights.len() * width {
            return Err("invalid index score geometry".into());
        }
        finite(query, "index query")?;
        finite(weights, "index weights")?;
        let score_scale = bf((width as f32).sqrt().recip());
        let weight_scale = bf((weights.len() as f32).sqrt().recip());
        let weights: Vec<_> = weights.iter().map(|&v| bf(v * weight_scale)).collect();
        let mut scores = Vec::with_capacity(self.visible / POOL);
        for (pool, key) in self.keys.chunks_exact(width).enumerate() {
            let score = query
                .chunks_exact(width)
                .zip(&weights)
                .map(|(head, &weight)| {
                    let score = bf(bf(dot(head, key)) * score_scale);
                    let clipped = if score < 0.0 { 0.0 } else { score };
                    bf(weight * clipped)
                })
                .sum::<f32>();
            let score = bf(score);
            if !score.is_finite() {
                return Err("nonfinite index score".into());
            }
            scores.push((pool, score));
        }
        // Stable sort keeps the earlier pool first on equal scores, including
        // when all scores are zero. Each chosen pool keeps its internal order.
        scores.sort_by(|a, b| b.1.partial_cmp(&a.1).expect("finite index scores"));
        let mut positions = Vec::with_capacity(TOPK.min(self.visible) + self.visible % POOL);
        for (pool, _) in scores.into_iter().take(TOPK / POOL) {
            positions.extend(pool * POOL..(pool + 1) * POOL);
        }
        // An incomplete pool never enters the ranking. Its visible positions
        // follow the ranked pools even when their keys have low scores.
        let tail_start = self.visible / POOL * POOL;
        positions.extend(tail_start..self.visible);
        Ok(positions)
    }
}

#[cfg(test)]
mod tests {
    use super::super::{mla, LayerCache, Witness, FLASH};
    use super::*;

    fn pools(ape: Vec<f32>) -> PoolCache {
        PoolCache {
            ape,
            ..PoolCache::default()
        }
    }

    #[test]
    fn pool_softmax_uses_gate_and_ape_per_channel() {
        let mut cache = pools(vec![8., 0., 0., 0., 0., 0., 0., 0.]);
        let packed = [
            2., 2., 0., 0., 1., // APE favors the first channel of token 0.
            4., 4., 0., 0., 1., 8., 8., 0., 0., 1., 16., 16., 0., 8.,
            1., // Gate favors the second channel of token 3.
        ];
        cache.append(&packed, 2).unwrap();
        assert_eq!(cache.keys, [2.015625, 16.]);
    }

    #[test]
    fn pool_append_reuses_complete_keys_and_ranks_the_tail_causally() {
        let mut packed = Vec::new();
        for j in 0..11 {
            packed.extend([j as f32, 0., 1.]);
        }
        let mut warm = pools(vec![0.; POOL]);
        let want = [
            vec![0, 1, 2],
            vec![0, 1, 2, 3, 4],
            vec![4, 5, 6, 7, 0, 1, 2, 3],
            vec![4, 5, 6, 7, 0, 1, 2, 3, 8, 9, 10],
        ];
        for (visible, want) in [3, 5, 8, 11].into_iter().zip(want) {
            let previous = warm.keys.clone();
            let prefix = &packed[..visible * 3];
            warm.append(prefix, 1).unwrap();
            assert_eq!(warm.keys[..previous.len()], previous);
            assert_eq!(warm.keys.len(), visible / POOL);
            let mut cold = pools(vec![0.; POOL]);
            cold.append(prefix, 1).unwrap();
            assert_eq!(warm.keys, cold.keys);
            assert_eq!(warm.rank(&[1.], &[1.], 1).unwrap(), want);
            assert_eq!(warm.rank(&[1.], &[1.], 1), cold.rank(&[1.], &[1.], 1));
        }
    }

    #[test]
    fn rank_clips_per_head_preserves_signed_weights_and_breaks_cutoff_ties() {
        let mut packed = Vec::new();
        for pool in 0..514 {
            let key = match pool {
                0 => [1., 8.],     // Negative weighted score.
                513 => [-24., 0.], // Clipped score of zero.
                _ => [0., 0.],
            };
            for _ in 0..POOL {
                packed.extend([key[0], key[1], 0., 0., 1.]);
            }
        }
        packed.extend([-16., 16., 0., 0., 1.]);
        let mut cache = pools(vec![0.; POOL * 2]);
        cache.append(&packed, 2).unwrap();
        // If either the negative weight or clipping is removed, one of the
        // two losing groups incorrectly displaces a tied zero-score group.
        let selected = cache.rank(&[1., 0., 0., 1.], &[1., -1.], 2).unwrap();
        let want: Vec<_> = (4..2052).chain([2056]).collect();
        assert_eq!(selected, want);
        let selected = cache.rank(&[1., 0., 0., 1.], &[-1., -1.], 2).unwrap();
        assert_eq!(selected, want);
    }

    #[test]
    fn rejects_bad_unpadded_rows_and_scores() {
        let mut cache = pools(vec![0.; POOL]);
        let mut packed = [1., 0., 1.].repeat(5);
        cache.append(&packed[..3 * POOL], 1).unwrap();
        packed[14] = 0.;
        assert!(cache.append(&packed, 1).is_err());
        packed[14] = 1.;
        packed[13] = f32::NAN;
        assert!(cache.append(&packed, 1).is_err());
        assert!(cache.append(&packed[..8], 1).is_err());
        assert!(cache.append(&packed[..9], 1).is_err());
        assert!(cache.append(&packed[..12], 2).is_err());
        assert_eq!(cache.visible, 4);
        assert_eq!(cache.keys, [1.]);
        assert!(cache.rank(&[], &[1.], 1).is_err());
        assert!(cache.rank(&[1.], &[f32::INFINITY], 1).is_err());
        assert!(cache.rank(&[f32::NAN], &[1.], 1).is_err());
    }

    const TEST_SHAPE: Shape = Shape {
        d: 4,
        sparse_h: 1,
        sparse_d: 3,
        qrank: 3,
        latent: 2,
        index_h: 2,
        index_d: 2,
        ..FLASH
    };
    const X: [f32; 4] = [1., 2., 3., 4.];

    #[derive(Default)]
    struct Fixture {
        ape_reads: usize,
        weight_projections: usize,
    }

    impl Provider for Fixture {
        fn linear(&mut self, path: &str, _: Option<usize>, x: &[f32]) -> R<Vec<f32>> {
            Ok(match path.rsplit('.').next().unwrap() {
                "q_a_proj" => vec![1., 0., 0.],
                "q_b_proj" => vec![0.; 3],
                "kv_a_proj_with_mqa" | "wk" | "embed_q" => vec![0.; 2],
                "wq_b" => {
                    assert_eq!(x, [bf(3f32.sqrt()), 0., 0.]);
                    vec![1., 0., 0., 1.]
                }
                "weights_proj" => {
                    assert_eq!(x, X);
                    self.weight_projections += 1;
                    vec![1., -0.25]
                }
                "unembed_out" => vec![x[0], x[1], 0.],
                "o_proj" => vec![x[0], x[1], x[2], 0.],
                _ => return Err(path.into()),
            })
        }

        fn tensor(&mut self, path: &str) -> R<Vec<f32>> {
            Ok(match path {
                "att.q_a_layernorm.weight" => vec![1.; 3],
                "att.kv_a_layernorm.weight" | "att.indexer.k_norm.weight" => vec![1.; 2],
                "att.indexer.k_norm.bias" => vec![0.; 2],
                "att.indexer.index_kpool_compress_gate" => vec![0.; 8],
                "att.indexer.index_kpool_compress_ape" => {
                    self.ape_reads += 1;
                    vec![0.; 8]
                }
                _ => return Err(path.into()),
            })
        }

        fn prefill_key(&mut self, _: &str, _: usize, _: &[f32]) -> R<Vec<f32>> {
            Ok(vec![0.; 3])
        }

        fn embedding(&mut self, _: &str, _: usize) -> R<Vec<f32>> {
            unreachable!()
        }

        fn partition(&mut self, _: &[f32], _: usize) -> R<Vec<usize>> {
            unreachable!()
        }
    }

    #[derive(Default)]
    struct Capture {
        selected: Option<Vec<usize>>,
    }

    impl Witness for Capture {
        fn vector(&mut self, _: usize, name: &str, x: &[f32]) -> R<()> {
            if name == "mla.selected" {
                assert!(x.iter().all(|&id| id >= 0.0 && id.fract() == 0.0));
                self.selected = Some(x.iter().map(|&id| id as usize).collect());
            }
            Ok(())
        }

        fn route(&mut self, _: usize, _: &[usize], _: &[f32], _: f32, _: &[f32]) -> R<()> {
            unreachable!()
        }
    }

    fn seeded(visible: usize, prefill: usize) -> LayerCache {
        let mut cache = LayerCache {
            offset: visible,
            prefill,
            ..LayerCache::default()
        };
        let mut values = Vec::new();
        for j in 0..visible {
            let key = match j {
                0..=3 => [0., 4.],
                TOPK.. => [8., 0.],
                _ => [1., 1.],
            };
            cache.indexer.extend([key[0], key[1], 0., 0., 1.]);
            let value = match j {
                0 => 1024.,
                4 => 1.,
                TOPK => 33_554_432.,
                2049 => -33_554_432.,
                _ => 0.,
            };
            cache.latent.extend([value, 0.]);
            values.extend([value, 0., 0.]);
        }
        if prefill > 0 {
            cache.heads.push((vec![0.; visible * 3], values));
        }
        cache
    }

    fn run_row(
        provider: &mut Fixture,
        capture: &mut Capture,
        cache: &mut LayerCache,
        batch_end: usize,
    ) -> Vec<f32> {
        mla(
            provider, capture, 3, "att", &X, cache, TEST_SHAPE, batch_end,
        )
        .unwrap()
    }

    #[test]
    fn cutover_at_2049_keeps_short_calls_dense_and_uses_the_pad_free_tail() {
        let mut provider = Fixture::default();
        let mut capture = Capture::default();
        let mut cache = seeded(TOPK - 1, 0);
        let short = run_row(&mut provider, &mut capture, &mut cache, TOPK);
        assert_eq!(short[0], bf(1025. / TOPK as f32));
        assert_eq!(capture.selected, None);
        assert_eq!((provider.ape_reads, provider.weight_projections), (0, 0));
        let sparse = run_row(&mut provider, &mut capture, &mut cache, TOPK + 1);
        assert_eq!(sparse[0], bf(1025. / (TOPK + 1) as f32));
        let want: Vec<_> = (4..TOPK).chain(0..4).chain([TOPK]).collect();
        assert_eq!(capture.selected, Some(want));
        assert_eq!((provider.ape_reads, provider.weight_projections), (1, 1));
        run_row(&mut provider, &mut capture, &mut cache, TOPK + 2);
        assert_eq!((provider.ape_reads, provider.weight_projections), (1, 2));
    }

    #[test]
    fn long_prefill_selects_even_for_the_first_causal_row() {
        let mut provider = Fixture::default();
        let mut capture = Capture::default();
        let mut cache = LayerCache {
            prefill: TOPK + 4,
            ..LayerCache::default()
        };
        let mut short = LayerCache {
            prefill: 2,
            ..LayerCache::default()
        };
        let want = run_row(&mut provider, &mut Capture::default(), &mut short, 2);
        let got = run_row(&mut provider, &mut capture, &mut cache, TOPK + 4);
        assert_eq!(got, want);
        assert_eq!(capture.selected, Some(vec![0]));
    }

    #[test]
    fn prefill_masks_in_time_order_and_decode_gathers_in_score_order() {
        let mut provider = Fixture::default();
        let mut capture = Capture::default();
        let end = TOPK + 4;
        let mut prefill = seeded(end - 1, end);
        let mut decode = seeded(end - 1, 0);
        let want: Vec<_> = (TOPK..end).chain(4..TOPK).collect();
        let a = run_row(&mut provider, &mut capture, &mut prefill, end);
        assert_eq!(capture.selected.as_ref(), Some(&want));
        let b = run_row(&mut provider, &mut capture, &mut decode, end);
        assert_eq!(capture.selected, Some(want));
        // The omitted group contains 1024. Among selected rows, the unit
        // contribution is lost before large cancelling terms in time order.
        assert_eq!(a[0], 0.);
        assert_eq!(b[0], 1. / TOPK as f32);
    }
}
