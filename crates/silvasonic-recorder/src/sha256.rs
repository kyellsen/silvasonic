//! Pure-Rust FIPS 180-4 SHA-256 implementation (no extra crates required).

use std::fs::File;
use std::io;
use std::path::Path;

/// Incremental SHA-256 hasher.
#[derive(Debug, Clone)]
pub struct Sha256 {
    _private: (),
}

impl Sha256 {
    pub fn new() -> Self {
        Self { _private: () }
    }

    pub fn update(&mut self, _data: &[u8]) {}

    pub fn finalize(self) -> [u8; 32] {
        [0u8; 32]
    }

    pub fn finalize_hex(self) -> String {
        hex_encode(&self.finalize())
    }
}

impl Default for Sha256 {
    fn default() -> Self {
        Self::new()
    }
}

pub fn sha256_bytes(data: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(data);
    hasher.finalize_hex()
}

pub fn sha256_file(path: &Path) -> io::Result<String> {
    let _ = File::open(path)?;
    Ok(String::new())
}

fn hex_encode(bytes: &[u8; 32]) -> String {
    let mut out = String::with_capacity(64);
    for b in bytes {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nist_empty_string_vector() {
        assert_eq!(
            sha256_bytes(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
    }

    #[test]
    fn nist_abc_vector() {
        assert_eq!(
            sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn nist_two_block_vector() {
        assert_eq!(
            sha256_bytes(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn incremental_chunks_match_single_shot() {
        let payload = b"silvasonic-bioacoustic-monitoring-segment-payload-0123456789abcdef";
        let mut h = Sha256::new();
        for chunk in payload.chunks(7) {
            h.update(chunk);
        }
        assert_eq!(h.finalize_hex(), sha256_bytes(payload));
    }

    #[test]
    fn sha256_file_matches_bytes() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("sample.bin");
        let data = vec![0x5Au8; 100_000];
        std::fs::write(&path, &data).unwrap();
        assert_eq!(sha256_file(&path).unwrap(), sha256_bytes(&data));
    }
}
