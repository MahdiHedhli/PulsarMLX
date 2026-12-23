//! Descriptor-bound cold text forward. Only contiguous row tiles or blocks, one expert/head plane at a time.
use super::*;
use mlx_affine::module::ByteSlice;
pub const MAX_ROWS: usize = 64;
const MAX_READ: usize = 4 * 1024 * 1024;
const MAX_TRAFFIC: u64 = 14_500_000_000;
const _: () = assert!(block_plan::TILE_ROWS == MAX_ROWS && block_plan::MAX_READ == MAX_READ);
pub struct FlashRows {
    src: BoundedSource,
    traffic_limit: u64,
}
pub struct Matrix {
    pub rows: usize,
    pub cols: usize,
    pub bits: u32,
    slices: [ByteSlice; 3],
}
impl FlashRows {
    pub fn new(path: &Path, snapshot: &str, witness: &serde_json::Value) -> Result<Self> {
        if !path.is_absolute() || path.canonicalize().map_err(|e| refusal("PATH", e))? != path {
            return Err(refusal("PATH", "noncanonical root"));
        }
        let src = BoundedSource::open(path)?;
        if src.metadata_snapshot() != snapshot {
            return Err(refusal("CUSTODY", "metadata snapshot"));
        }
        for (k, f) in &src.held {
            let st = &f.stamp;
            let obs = serde_json::json!([
                st.dev,
                st.ino,
                st.len,
                st.mtime as i128 * 1_000_000_000 + st.mtime_ns as i128,
                st.ctime as i128 * 1_000_000_000 + st.ctime_ns as i128
            ]);
            if witness.get(k) != Some(&obs) {
                return Err(refusal("CUSTODY", k));
            }
            f.check()?;
        }
        Ok(Self {
            src,
            traffic_limit: MAX_TRAFFIC,
        })
    }
    /// Admit the full real text model while only immutable metadata has been read.
    pub fn new_checked_text(
        path: &Path,
        snapshot: &str,
        witness: &serde_json::Value,
    ) -> Result<Self> {
        let rows = Self::new(path, snapshot, witness)?;
        super::text_config::admit(&rows.src)?;
        Ok(rows)
    }
    /// A joined serving prefill reads multiple prompt positions
    /// through a single descriptor set. Preserve the same aggregate ceiling
    /// as those positions read separately. Never count future decode tokens.
    pub fn new_checked_prompt(
        path: &Path,
        snapshot: &str,
        witness: &serde_json::Value,
        positions: usize,
    ) -> Result<Self> {
        if !(2..=255).contains(&positions) {
            return Err(refusal("BUDGET", "prompt length"));
        }
        let mut rows = Self::new_checked_text(path, snapshot, witness)?;
        rows.traffic_limit = MAX_TRAFFIC * positions as u64;
        Ok(rows)
    }
    /// Every check and count that precedes one positional read of a slice.
    fn admit_read(&self, s: ByteSlice, off: u64, n: u64) -> Result<(&HeldFile, u64)> {
        if n == 0 || n > MAX_READ as u64 || off.checked_add(n).is_none_or(|e| e > s.len) {
            return Err(refusal("BUDGET", "row range"));
        }
        let name = self
            .src
            .checkpoint
            .shard_name(s.shard)
            .map_err(|e| refusal("RANGE", e))?;
        let h = &self.src.held[name];
        h.check()?;
        let start = s
            .begin
            .checked_add(off)
            .ok_or_else(|| refusal("OVERFLOW", "offset"))?;
        if start.checked_add(n).is_none_or(|e| e > h.stamp.len)
            || self
                .src
                .requested_payload_bytes()
                .checked_add(n)
                .is_none_or(|v| v > self.traffic_limit)
        {
            return Err(refusal("BUDGET", "range outside receipt"));
        }
        self.src
            .requested_payload_bytes
            .fetch_add(n, Ordering::Relaxed);
        self.src.payload_read_calls.fetch_add(1, Ordering::Relaxed);
        Ok((h, start))
    }
    fn fetch(&self, s: ByteSlice, off: u64, n: u64) -> Result<Vec<u8>> {
        let (h, start) = self.admit_read(s, off, n)?;
        let mut b = vec![0; n as usize];
        h.file
            .read_exact_at(&mut b, start)
            .map_err(|e| refusal("READ", e))?;
        h.check()?;
        Ok(b)
    }
    fn fetch_into(&self, s: ByteSlice, off: u64, dst: &mut [u8]) -> Result<()> {
        let (h, start) = self.admit_read(s, off, dst.len() as u64)?;
        h.file
            .read_exact_at(dst, start)
            .map_err(|e| refusal("READ", e))?;
        h.check()
    }
    pub fn raw(&self, k: &str) -> Result<(Vec<u64>, String, Vec<u8>)> {
        if !k.starts_with("language_model.") {
            return Err(refusal("ROLE", "only text"));
        }
        let m = self
            .src
            .checkpoint
            .catalog()
            .get(k)
            .ok_or_else(|| refusal("WEIGHT", k))?;
        if !matches!(m.dtype, Dtype::Bf16 | Dtype::F32)
            || k.ends_with(".scales")
            || k.ends_with(".biases")
        {
            return Err(refusal("ROLE", "expected small raw parameter"));
        }
        let b = self.fetch(
            ByteSlice {
                shard: m.shard,
                begin: m.data_begin,
                len: m.byte_len,
            },
            0,
            m.byte_len,
        )?;
        Ok((m.shape.clone(), m.dtype.as_str().to_owned(), b))
    }
    pub fn matrix(&self, k: &str, group: Option<usize>) -> Result<Matrix> {
        if !k.starts_with("language_model.") {
            return Err(refusal("ROLE", "only text"));
        }
        let kind = classify_module(self.src.checkpoint.catalog(), Some(&self.src.config), k)
            .map_err(|e| refusal("RECIPE", e))?;
        let ModuleKind::Quantized(t) = kind else {
            return Err(refusal("RECIPE", "packed affine required"));
        };
        let indices: Vec<_> = group.into_iter().map(|x| x as u64).collect();
        let sl = t.expert_slice(&indices).map_err(|e| refusal("RANGE", e))?;
        let bits = t.spec().bits.get();
        let rows = t.out_features();
        let cols = t.in_features();
        if t.spec().group_size.get() != 64
            || !matches!(bits, 4 | 8)
            || t.scales().dtype != Dtype::Bf16
            || t.biases().dtype != Dtype::Bf16
            || rows == 0
            || rows > 154880
            || cols == 0
            || cols > 24576
            || cols % 64 != 0
        {
            return Err(refusal("RECIPE", k));
        }
        Ok(Matrix {
            rows: rows as usize,
            cols: cols as usize,
            bits,
            slices: [sl.weight, sl.scales, sl.biases],
        })
    }
    pub fn tile(&self, m: &Matrix, row: usize, n: usize) -> Result<[Vec<u8>; 3]> {
        if n == 0 || n > MAX_ROWS || row.checked_add(n).is_none_or(|z| z > m.rows) {
            return Err(refusal("BUDGET", "tile rows"));
        }
        let stride = [
            m.cols * m.bits as usize / 8,
            m.cols / 64 * 2,
            m.cols / 64 * 2,
        ];
        let read = |i: usize| {
            if m.slices[i].len != m.rows as u64 * stride[i] as u64 {
                return Err(refusal("RANGE", "wrong row stride"));
            }
            self.fetch(
                m.slices[i],
                (row * stride[i]) as u64,
                (n * stride[i]) as u64,
            )
        };
        Ok([read(0)?, read(1)?, read(2)?])
    }
    /// The same bytes as consecutive tiles, read once per plane into the block's own buffers.
    pub fn block(&self, m: &Matrix, row: usize, n: usize) -> Result<[Vec<u8>; 3]> {
        let (Some(stride), Some(planes)) = (
            block_plan::strides(m.cols, m.bits),
            block_plan::planes(m.rows, m.cols, m.bits, row, n),
        ) else {
            return Err(refusal("BUDGET", "block rows"));
        };
        if (0..3).any(|i| m.slices[i].len != m.rows as u64 * stride[i] as u64) {
            return Err(refusal("RANGE", "wrong row stride"));
        }
        block_plan::fill(&planes, |i, off, dst| {
            self.fetch_into(m.slices[i], off, dst)
        })
    }
    pub fn finish(&self) -> Result<(u64, u64)> {
        for f in self.src.held.values() {
            f.check()?
        }
        Ok((
            self.src.requested_payload_bytes(),
            self.src.payload_read_calls(),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::test_support::{positional, witness};

    fn open(root: &Path, traffic_limit: u64) -> FlashRows {
        let source = BoundedSource::open(root).unwrap();
        let mut reader = FlashRows::new(root, source.metadata_snapshot(), &witness(root)).unwrap();
        reader.traffic_limit = traffic_limit;
        reader
    }

    #[test]
    fn block_and_tiles_spend_the_same_traffic_limit() {
        let f = positional(64, 128, 1);
        // 128 rows of 64 bytes, then two coefficient planes of 2 bytes per row.
        let (weight, coefficients) = (128 * 64, 128 * 2);
        let total = weight + 2 * coefficients;
        let gate = "language_model.fixture.gate";
        for (limit, admitted) in [
            (total, (total, 3)),
            (total - 1, (weight + coefficients, 2)),
            (weight - 1, (0, 0)),
        ] {
            let reader = open(&f.root, limit);
            let m = reader.matrix(gate, Some(0)).unwrap();
            let result = reader.block(&m, 0, 128);
            if limit == total {
                assert!(result.is_ok());
                assert_eq!(reader.block(&m, 0, 1).unwrap_err().phase, "BUDGET");
            } else {
                assert_eq!(result.unwrap_err().phase, "BUDGET");
            }
            assert_eq!(reader.finish().unwrap(), admitted);
        }
        let reader = open(&f.root, total);
        let m = reader.matrix(gate, Some(0)).unwrap();
        reader.tile(&m, 0, 64).unwrap();
        reader.block(&m, 64, 64).unwrap();
        assert_eq!(reader.tile(&m, 0, 1).unwrap_err().phase, "BUDGET");
        assert_eq!(reader.finish().unwrap(), (total, 6));
    }

    #[test]
    fn block_refuses_a_changed_descriptor_before_counting_a_read() {
        let f = positional(64, 128, 1);
        let reader = open(&f.root, MAX_TRAFFIC);
        let m = reader
            .matrix("language_model.fixture.gate", Some(0))
            .unwrap();
        let shard = File::options()
            .write(true)
            .open(f.root.join("model.safetensors"))
            .unwrap();
        shard.set_len(shard.metadata().unwrap().len() - 1).unwrap();
        assert_eq!(reader.block(&m, 0, 128).unwrap_err().phase, "MUTATION");
        assert_eq!(reader.src.requested_payload_bytes(), 0);
        assert_eq!(reader.src.payload_read_calls(), 0);
    }

    #[test]
    fn block_refuses_a_plane_that_is_not_rows_by_stride() {
        let f = positional(64, 128, 1);
        let reader = open(&f.root, MAX_TRAFFIC);
        for plane in 0..3 {
            let mut m = reader
                .matrix("language_model.fixture.gate", Some(0))
                .unwrap();
            m.slices[plane].len -= 2;
            assert_eq!(reader.block(&m, 0, 1).unwrap_err().phase, "RANGE");
        }
        assert_eq!(reader.finish().unwrap(), (0, 0));
    }
}
