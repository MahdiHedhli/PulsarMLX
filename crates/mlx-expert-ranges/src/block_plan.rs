//! Byte ranges of one cached row block. Std only, so `rustc --test` runs this file alone.

pub const TILE_ROWS: usize = 64;
pub const BLOCK_ROWS: usize = 4096;
pub const MAX_READ: usize = 4 * 1024 * 1024;

/// A range inside the plane's own byte slice, not inside the shard.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Plane {
    pub offset: u64,
    pub len: usize,
}

/// Bytes per row of [weight, scales, biases] for group-64 BF16 affine planes.
pub fn strides(cols: usize, bits: u32) -> Option<[usize; 3]> {
    if !matches!(bits, 4 | 8) || cols == 0 || cols % 64 != 0 {
        return None;
    }
    let coefficients = cols / 64 * 2;
    Some([
        cols.checked_mul(bits as usize)? / 8,
        coefficients,
        coefficients,
    ])
}

/// The three contiguous ranges that hold rows `row..row + n`.
pub fn planes(rows: usize, cols: usize, bits: u32, row: usize, n: usize) -> Option<[Plane; 3]> {
    if n == 0 || n > BLOCK_ROWS || row.checked_add(n).is_none_or(|end| end > rows) {
        return None;
    }
    let stride = strides(cols, bits)?;
    // The weight row is the widest, so this bounds every product below.
    rows.checked_mul(stride[0])?;
    Some(stride.map(|bytes| Plane {
        offset: (row * bytes) as u64,
        len: n * bytes,
    }))
}

/// Read each plane straight into its own buffer, in ascending bounded chunks.
/// `read` receives the plane index, the offset in that plane and the destination.
pub fn fill<E>(
    planes: &[Plane; 3],
    mut read: impl FnMut(usize, u64, &mut [u8]) -> Result<(), E>,
) -> Result<[Vec<u8>; 3], E> {
    let mut buffers = planes.map(|plane| vec![0u8; plane.len]);
    for (i, (plane, buffer)) in planes.iter().zip(&mut buffers).enumerate() {
        let mut offset = plane.offset;
        for chunk in buffer.chunks_mut(MAX_READ) {
            read(i, offset, chunk)?;
            offset += chunk.len() as u64;
        }
    }
    Ok(buffers)
}

#[cfg(test)]
mod tests {
    use super::*;

    // Every matrix the row cache holds: (rows, cols, bits).
    const SHAPES: [(usize, usize, u32); 21] = [
        (8192, 4096, 8),    // KDA q, k, v
        (128, 4096, 8),     // KDA f_a, g_a; MLA indexer.wk
        (8192, 128, 8),     // KDA f_b, g_b
        (64, 4096, 8),      // KDA b
        (4096, 8192, 8),    // KDA o
        (1536, 4096, 8),    // MLA q_a
        (16384, 1536, 8),   // MLA q_b
        (512, 4096, 8),     // MLA kv_a
        (4096, 1536, 8),    // MLA indexer.wq_b
        (512, 256, 8),      // MLA embed_q head
        (256, 512, 8),      // MLA unembed_out head
        (4096, 16384, 8),   // MLA o
        (12288, 4096, 8),   // dense gate, up
        (4096, 12288, 8),   // dense down
        (2048, 4096, 8),    // shared gate, up
        (4096, 2048, 8),    // shared down
        (2048, 4096, 4),    // expert gate, up
        (4096, 2048, 4),    // expert down
        (154880, 4096, 8),  // lm_head
        (8191, 128, 8),     // ragged last block
        (4096 + 65, 64, 4), // ragged last tile
    ];

    fn blocks(rows: usize) -> impl Iterator<Item = (usize, usize)> {
        (0..rows)
            .step_by(BLOCK_ROWS)
            .map(move |row| (row, BLOCK_ROWS.min(rows - row)))
    }
    // The expression in FlashRows::tile, restated rather than shared.
    fn tile_strides(cols: usize, bits: u32) -> [usize; 3] {
        [cols * bits as usize / 8, cols / 64 * 2, cols / 64 * 2]
    }
    /// Three planes of any size whose bytes depend on plane and position. The
    /// prime period keeps any misplaced row, tile or chunk visible.
    struct Stored(Vec<u8>);
    impl Stored {
        const PERIOD: usize = 65_537;
        fn new() -> Self {
            let mix = |i: usize| (i.wrapping_mul(0x9E37_79B1) >> 13) as u8;
            Self((0..Self::PERIOD).map(mix).collect())
        }
        fn read(&self, plane: usize, offset: u64, mut dst: &mut [u8]) {
            let mut at = (offset as usize + 1000 * plane) % Self::PERIOD;
            while !dst.is_empty() {
                let n = dst.len().min(Self::PERIOD - at);
                let (now, rest) = dst.split_at_mut(n);
                now.copy_from_slice(&self.0[at..at + n]);
                (dst, at) = (rest, 0);
            }
        }
        fn tiles(&self, cols: usize, bits: u32, row: usize, n: usize) -> [Vec<u8>; 3] {
            let mut out = [Vec::new(), Vec::new(), Vec::new()];
            for off in (0..n).step_by(TILE_ROWS) {
                let count = TILE_ROWS.min(n - off);
                for (i, stride) in tile_strides(cols, bits).into_iter().enumerate() {
                    let mut tile = vec![0; count * stride];
                    self.read(i, ((row + off) * stride) as u64, &mut tile);
                    out[i].extend(tile);
                }
            }
            out
        }
        fn block(&self, planes: &[Plane; 3]) -> [Vec<u8>; 3] {
            fill(planes, |i, at, dst| {
                self.read(i, at, dst);
                Ok::<_, ()>(())
            })
            .unwrap()
        }
    }

    #[test]
    fn tile_ranges_cover_each_plane_without_a_gap() {
        for (rows, cols, bits) in SHAPES {
            for (row, n) in blocks(rows) {
                let planes = planes(rows, cols, bits, row, n).unwrap();
                for (plane, stride) in planes.iter().zip(tile_strides(cols, bits)) {
                    let mut at = plane.offset;
                    for off in (0..n).step_by(TILE_ROWS) {
                        assert_eq!(((row + off) * stride) as u64, at);
                        at += (TILE_ROWS.min(n - off) * stride) as u64;
                    }
                    assert_eq!(at, plane.offset + plane.len as u64);
                }
            }
        }
    }

    #[test]
    fn filled_blocks_equal_concatenated_tiles() {
        let stored = Stored::new();
        for (rows, cols, bits) in SHAPES {
            for (row, n) in blocks(rows) {
                let planes = planes(rows, cols, bits, row, n).unwrap();
                assert!(stored.block(&planes) == stored.tiles(cols, bits, row, n));
            }
        }
        for n in [1, 63, 64, 65, 4095, 4096] {
            for row in [0, 1, 8192 - n] {
                let planes = planes(8192, 128, 8, row, n).unwrap();
                assert!(stored.block(&planes) == stored.tiles(128, 8, row, n));
            }
        }
    }

    #[test]
    fn reads_are_bounded_ordered_and_counted() {
        for (rows, cols, bits) in SHAPES {
            for (row, n) in blocks(rows) {
                let planes = planes(rows, cols, bits, row, n).unwrap();
                let mut calls = Vec::new();
                fill(&planes, |i, at, dst| {
                    calls.push((i, at, dst.len()));
                    Ok::<_, ()>(())
                })
                .unwrap();
                let mut expected = Vec::new();
                for (i, plane) in planes.iter().enumerate() {
                    let end = plane.offset + plane.len as u64;
                    let mut at = plane.offset;
                    while at < end {
                        let len = (end - at).min(4 << 20) as usize;
                        expected.push((i, at, len));
                        at += len as u64;
                    }
                }
                assert_eq!(calls, expected);
            }
        }
        let count = |rows, cols, bits| {
            let mut calls = 0;
            let planes = planes(rows, cols, bits, 0, rows).unwrap();
            fill(&planes, |_, _, _| {
                calls += 1;
                Ok::<_, ()>(())
            })
            .unwrap();
            calls
        };
        assert_eq!(count(2048, 4096, 4), 3);
        assert_eq!(count(4096, 2048, 4), 3);
        assert_eq!(count(4096, 4096, 8), 6);
        assert_eq!(count(4096, 16384, 8), 18);
    }

    #[test]
    fn first_reader_error_stops_the_fill() {
        let planes = planes(4096, 4096, 8, 0, 4096).unwrap();
        for failing in 0..6 {
            let mut calls = 0;
            let result = fill(&planes, |_, _, _| {
                calls += 1;
                if calls == failing + 1 {
                    Err(failing)
                } else {
                    Ok(())
                }
            });
            assert_eq!((result.unwrap_err(), calls), (failing, failing + 1));
        }
    }

    #[test]
    fn unsupported_geometry_is_refused() {
        assert!(planes(8192, 128, 8, 0, 0).is_none());
        assert!(planes(8192, 128, 8, 0, 4097).is_none());
        assert!(planes(8192, 128, 8, 4097, 4096).is_none());
        assert!(planes(8192, 128, 8, 8192, 1).is_none());
        assert!(planes(8192, 128, 8, usize::MAX, 1).is_none());
        for (cols, bits) in [(0, 8), (63, 8), (96, 8), (128, 0), (128, 2), (128, 16)] {
            assert!(strides(cols, bits).is_none());
            assert!(planes(8192, cols, bits, 0, 1).is_none());
        }
        let wide = usize::MAX / 64 * 64;
        assert!(strides(wide, 8).is_none());
        assert!(planes(1, wide, 8, 0, 1).is_none());
        assert!(planes(usize::MAX, 128, 8, usize::MAX - 1, 1).is_none());
        assert_eq!(strides(4096, 4), Some([2048, 128, 128]));
        assert_eq!(strides(4096, 8), Some([4096, 128, 128]));
    }
}
