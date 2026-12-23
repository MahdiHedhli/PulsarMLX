#![cfg(feature = "studio017")]
mod support;
use mlx_expert_ranges::{
    flash_tiles::{FlashRows, Matrix, MAX_ROWS},
    BoundedSource,
};
use serde_json::Value;
use std::{fs, os::unix::fs::FileExt, path::Path, time::UNIX_EPOCH};
#[test]
fn binds_descriptor_and_plane_before_copy_and_refuses_mutated_source() {
    let f = support::language_model(support::fixture(64, 128, 3, false, 0, true));
    let root = f.root.clone();
    let shard = root.join("model.safetensors");
    let src = BoundedSource::open(&root).unwrap();
    let witness = support::witness(&root);
    assert!(FlashRows::new(&root, "wrong", &witness).is_err());
    let mut bad = witness.clone();
    bad["model.safetensors"][1] = Value::from(0);
    assert!(FlashRows::new(&root, src.metadata_snapshot(), &bad).is_err());
    // An internally consistent toy file must still fail real text-model metadata admission.
    assert!(FlashRows::new_checked_text(&root, src.metadata_snapshot(), &witness).is_err());
    let reader = FlashRows::new(&root, src.metadata_snapshot(), &witness).unwrap();
    assert!(reader.matrix("vision_model.fixture.gate", Some(2)).is_err());
    assert!(reader
        .matrix("language_model.fixture.gate", Some(3))
        .is_err());
    let m = reader
        .matrix("language_model.fixture.gate", Some(2))
        .unwrap();
    assert!(reader.tile(&m, 0, 65).is_err() && reader.tile(&m, 127, 2).is_err());
    assert_eq!(reader.finish().unwrap(), (0, 0));
    let parts = reader.tile(&m, 17, 3).unwrap();
    for (i, b) in parts.iter().enumerate() {
        assert!(b.iter().all(|&v| v == 15 + i as u8))
    }
    let fd = fs::OpenOptions::new().write(true).open(&shard).unwrap();
    fd.set_len(fd.metadata().unwrap().len() - 1).unwrap();
    fd.write_at(&[0], 8).unwrap();
    assert!(reader.tile(&m, 20, 3).is_err());
    assert!(reader.finish().is_err());
}

fn open(root: &Path) -> FlashRows {
    let source = BoundedSource::open(root).unwrap();
    FlashRows::new(root, source.metadata_snapshot(), &support::witness(root)).unwrap()
}
fn tiles(reader: &FlashRows, m: &Matrix, row: usize, n: usize) -> [Vec<u8>; 3] {
    let mut out = [Vec::new(), Vec::new(), Vec::new()];
    for off in (0..n).step_by(MAX_ROWS) {
        let tile = reader.tile(m, row + off, MAX_ROWS.min(n - off)).unwrap();
        for (dst, src) in out.iter_mut().zip(tile) {
            dst.extend(src);
        }
    }
    out
}

#[test]
fn block_equals_tiles_for_every_row_range() {
    let f = support::positional(64, 128, 2);
    let (by_tile, by_block) = (open(&f.root), open(&f.root));
    let (mut bytes, mut tile_reads, mut block_reads) = (0, 0, 0);
    // 8-bit 128 x 64, 4-bit 128 x 64 and 8-bit 64 x 128, on the second expert.
    for (role, row_bytes) in [("gate", 68), ("up", 36), ("down", 136)] {
        let path = format!("language_model.fixture.{role}");
        let m = by_tile.matrix(&path, Some(1)).unwrap();
        for row in 0..m.rows {
            for n in 1..=m.rows - row {
                let expected = tiles(&by_tile, &m, row, n);
                assert!(by_block.block(&m, row, n).unwrap() == expected);
                bytes += (n * row_bytes) as u64;
                tile_reads += 3 * n.div_ceil(MAX_ROWS) as u64;
                block_reads += 3;
            }
        }
    }
    assert_eq!(by_tile.finish().unwrap(), (bytes, tile_reads));
    assert_eq!(by_block.finish().unwrap(), (bytes, block_reads));
}

#[test]
fn block_reads_are_split_only_at_the_read_limit() {
    let f = support::positional(2048, 4160, 1);
    // Weight bytes per block: 8 MiB, 128 KiB, 4 MiB, 64 KiB and 8 MiB + 128 KiB.
    assert_eq!(
        tiles_and_blocks(&f.root),
        [(192, 4), (3, 3), (192, 3), (3, 3), (96, 5)]
    );
}
fn tiles_and_blocks(root: &Path) -> Vec<(u64, u64)> {
    let mut reads = Vec::new();
    for (role, row, n) in [
        ("gate", 0, 4096),
        ("gate", 4096, 64),
        ("up", 0, 4096),
        ("up", 4096, 64),
        ("down", 0, 2048),
    ] {
        let (by_tile, by_block) = (open(root), open(root));
        let path = format!("language_model.fixture.{role}");
        let m = by_tile.matrix(&path, Some(0)).unwrap();
        assert!(by_block.block(&m, row, n).unwrap() == tiles(&by_tile, &m, row, n));
        let (tile, block) = (by_tile.finish().unwrap(), by_block.finish().unwrap());
        assert_eq!(tile.0, block.0);
        reads.push((tile.1, block.1));
    }
    reads
}

#[test]
fn block_refuses_bad_rows_without_a_read() {
    let f = support::positional(64, 4160, 1);
    let reader = open(&f.root);
    let m = reader
        .matrix("language_model.fixture.gate", Some(0))
        .unwrap();
    for (row, n) in [(0, 0), (0, 4097), (4159, 2), (4160, 1), (usize::MAX, 1)] {
        assert_eq!(reader.block(&m, row, n).unwrap_err().phase, "BUDGET");
    }
    assert_eq!(reader.finish().unwrap(), (0, 0));
}

#[test]
fn block_refuses_a_mutated_or_truncated_shard() {
    for truncate in [false, true] {
        let f = support::positional(64, 128, 1);
        let reader = open(&f.root);
        let m = reader
            .matrix("language_model.fixture.gate", Some(0))
            .unwrap();
        reader.block(&m, 0, 128).unwrap();
        let shard = fs::OpenOptions::new()
            .write(true)
            .open(f.root.join("model.safetensors"))
            .unwrap();
        if truncate {
            shard.set_len(shard.metadata().unwrap().len() - 1).unwrap();
        } else {
            shard.write_at(&[0], 8).unwrap();
            // The write alone can fall in the same clock tick as the fixture.
            shard.set_modified(UNIX_EPOCH).unwrap();
        }
        assert_eq!(reader.block(&m, 0, 128).unwrap_err().phase, "MUTATION");
        assert_eq!(reader.finish().unwrap_err().phase, "MUTATION");
    }
}
