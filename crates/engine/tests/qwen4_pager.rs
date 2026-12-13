//! Admission checks that require no checkpoint rows, metadata or GPU.
use engine::qwen4_pager::Pager;
use std::fs;
use std::path::{Path, PathBuf};

struct TempDir(PathBuf);
impl TempDir {
    fn new(case: &str) -> Self {
        let path = std::env::temp_dir().join(format!("pulsar-pager-{case}-{}", std::process::id()));
        fs::create_dir(&path).unwrap();
        Self(path)
    }
}
impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn invalid_capacity_precedes_file_access() {
    let missing = Path::new("");
    for slots in [0, 3, usize::MAX] {
        assert_eq!(
            Pager::open(missing, missing, slots).err().as_deref(),
            Some("only one/two slots per head admitted")
        );
    }
}

#[test]
fn reject_short_and_oversized_files_before_reading_row_directory() {
    let dir = TempDir::new("length");
    let path = dir.0.join("rows");
    for bytes in [0, 2303, 2305] {
        fs::write(&path, vec![0u8; bytes]).unwrap();
        assert_eq!(
            Pager::open(&path, &dir.0.join("absent"), 1)
                .err()
                .as_deref(),
            Some("fixture length mismatch")
        );
    }
}

#[test]
fn reject_correct_length_with_wrong_content_for_both_cache_sizes() {
    let dir = TempDir::new("hash");
    let path = dir.0.join("rows");
    fs::write(&path, [0u8; 2304]).unwrap();
    for slots in [1, 2] {
        assert_eq!(
            Pager::open(&path, &dir.0.join("absent"), slots)
                .err()
                .as_deref(),
            Some("sealed compact fixture identity mismatch")
        );
    }
}
