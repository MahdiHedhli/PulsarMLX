//! Bounded research entry point for the sealed Qwen4 affine PLE fixture.
//! Host CPU only. No generator, MLX worker, GPU, network, or oracle dependency.
use mlx_affine::{dequantize_rows, Bits, GroupSize, Mode, QuantSpec, ScaleDtype};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::fs::{self, OpenOptions};
use std::io::{BufRead, Read, Write};
use std::path::Path;
use stream::{MatrixReadSpec, PositionalSource, ReadTelemetry};

pub const CHECKPOINT: &str = "a273992c21ffb7ce7fdfd67c360a6497d5bb364f";
const EOS: u32 = 248044;
const INVALID: u32 = u32::MAX;
const SIZES: [u32; 16] = [
    10000019, 10000079, 10000103, 10000121, 10000139, 10000141, 10000169, 10000189, 10000223,
    10000229, 10000247, 10000253, 10000261, 10000271, 10000303, 10000339,
];
const MULTS: [u64; 3] = [23703573157769, 20109073645365, 8052911324071];
fn hash(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn key(s: &[u8; 80]) -> u32 {
    u32::from_le_bytes(s[72..76].try_into().unwrap())
}
fn age(s: &[u8; 80]) -> u32 {
    u32::from_le_bytes(s[76..80].try_into().unwrap())
}
fn bf16(value: f32) -> u16 {
    let b = value.to_bits();
    let hi = b >> 16;
    let lo = b & 65535;
    (hi + u32::from(lo > 32768 || (lo == 32768 && hi & 1 != 0))) as u16
}
#[derive(Default)]
struct Counters {
    hits: u64,
    misses: u64,
    evictions: u64,
    failures: u64,
    committed: u64,
    active: u32,
    peak_active: u32,
    pending: u32,
    peak_pending: u32,
    peak_slots: usize,
    peak_source_return_bytes: usize,
}

/// Original global row keys and packed-only fixed slots; source opened once.
pub struct Pager {
    source: PositionalSource,
    identities: [u32; 32],
    slots: Box<[[u8; 80]]>,
    capacity: usize,
    tail: [u32; 2],
    position: u64,
    clock: u32,
    staging: [u8; 72],
    wave: [u8; 4096],
    row_ids: [u32; 16],
    words: [u32; 16],
    decoded: [f32; 128],
    traffic: ReadTelemetry,
    count: Counters,
}
impl Pager {
    pub fn open(fixture: &Path, identities: &Path, capacity: usize) -> Result<Self, String> {
        if !(1..=2).contains(&capacity) {
            return Err("only one/two slots per head admitted".into());
        }
        if fs::metadata(fixture).map_err(|e| e.to_string())?.len() != 2304 {
            return Err("fixture length mismatch".into());
        }
        let bytes = fs::read(fixture).map_err(|e| e.to_string())?;
        if bytes.len() != 2304
            || hash(&bytes) != "f48133cbda8a50ae765281a49fd079d62c8b7e69f3299690f27bd95bf8537c80"
        {
            return Err("sealed compact fixture identity mismatch".into());
        }
        if fs::metadata(identities).map_err(|e| e.to_string())?.len() != 256 {
            return Err("row directory length mismatch".into());
        }
        let ids = fs::read(identities).map_err(|e| e.to_string())?;
        if ids.len() != 256
            || hash(&ids) != "fab15a7667db88fe1fe91bd3c95368ca1a0a630c567cd98cc5730ef3f458aba1"
        {
            return Err("sealed row identity mismatch".into());
        }
        let mut rows = [0; 32];
        for i in 0..32 {
            let head = u32::from_le_bytes(ids[i * 8..i * 8 + 4].try_into().unwrap());
            rows[i] = u32::from_le_bytes(ids[i * 8 + 4..i * 8 + 8].try_into().unwrap());
            if head as usize != i / 2 || rows[i] >= SIZES[i / 2] {
                return Err("invalid row directory".into());
            }
        }
        let source = PositionalSource::open(fixture).map_err(|e| e.to_string())?;
        let mut slots = vec![[0; 80]; 16 * capacity].into_boxed_slice();
        for s in slots.iter_mut() {
            s[72..76].copy_from_slice(&INVALID.to_le_bytes());
        }
        Ok(Self {
            source,
            identities: rows,
            slots,
            capacity,
            tail: [EOS; 2],
            position: 0,
            clock: 0,
            staging: [0; 72],
            wave: [0; 4096],
            row_ids: [0; 16],
            words: [0; 16],
            decoded: [0.; 128],
            traffic: ReadTelemetry::default(),
            count: Counters::default(),
        })
    }
    pub fn reset_history(&mut self) {
        self.tail = [EOS; 2];
        self.position = 0;
    }
    pub fn clear_cache(&mut self) {
        for s in self.slots.iter_mut() {
            s.fill(0);
            s[72..76].copy_from_slice(&INVALID.to_le_bytes());
        }
        self.clock = 0;
    }
    pub fn reset_counters(&mut self) {
        self.count = Counters::default();
        self.count.peak_slots = self.slots.iter().filter(|s| key(s) != INVALID).count();
        self.traffic = ReadTelemetry::default();
    }
    fn map(&self, id: u32) -> [u32; 16] {
        let previous = self.tail[1];
        let older = if previous == EOS { EOS } else { self.tail[0] };
        let two = (id as u64 * MULTS[0]) ^ (previous as u64 * MULTS[1]);
        let three = two ^ (older as u64 * MULTS[2]);
        std::array::from_fn(|h| ((if h < 8 { two } else { three }) % SIZES[h] as u64) as u32)
    }
    fn admit(&mut self, head: usize, row: u32) -> Result<usize, String> {
        let lo = head * self.capacity;
        let hi = lo + self.capacity;
        let next_clock = self
            .clock
            .checked_add(1)
            .ok_or("LRU clock exhausted; explicit cache reset required")?;
        if let Some(i) = (lo..hi).find(|&i| key(&self.slots[i]) == row) {
            self.count.hits += 1;
            self.clock = next_clock;
            self.slots[i][76..80].copy_from_slice(&next_clock.to_le_bytes());
            return Ok(i);
        }
        self.count.misses += 1;
        let index = (0..2)
            .map(|p| head * 2 + p)
            .find(|&i| self.identities[i] == row)
            .ok_or_else(|| format!("head={head} row={row} outside sealed fixture"))?;
        let victim = (lo..hi)
            .find(|&i| key(&self.slots[i]) == INVALID)
            .unwrap_or_else(|| (lo..hi).min_by_key(|&i| age(&self.slots[i])).unwrap());
        self.count.pending = 1;
        self.count.peak_pending = 1;
        // PositionalSource returns owned slabs. Drop each before the next read.
        // No slot mutation until every span has been read successfully.
        let outcome = (|| {
            for (offset, len, dst) in [
                (64 * index, 64, 0),
                (2048 + 4 * index, 4, 64),
                (2176 + 4 * index, 4, 68),
            ] {
                self.count.active = 1;
                self.count.peak_active = 1;
                let result = self.source.fetch_matrix_rows(
                    MatrixReadSpec {
                        tensor_offset: offset as u64,
                        rows: 1,
                        row_bytes: len as u64,
                    },
                    &mut self.traffic,
                );
                self.count.active = 0;
                let slabs = result
                    .map_err(|e| format!("head={head} row={row} offset={offset} len={len}: {e}"))?;
                if slabs.len() != 1 || slabs[0].payload().len() != len {
                    return Err("unexpected positional slab geometry".into());
                }
                self.count.peak_source_return_bytes = self.count.peak_source_return_bytes.max(
                    slabs.capacity() * std::mem::size_of::<stream::OwnedSlab>()
                        + slabs.iter().map(|s| s.payload().len()).sum::<usize>(),
                );
                self.staging[dst..dst + len].copy_from_slice(slabs[0].payload());
            }
            Ok::<(), String>(())
        })();
        self.count.pending = 0;
        if let Err(e) = outcome {
            self.count.failures += 1;
            return Err(e);
        }
        if key(&self.slots[victim]) != INVALID {
            self.count.evictions += 1;
        }
        self.slots[victim][..72].copy_from_slice(&self.staging);
        self.slots[victim][72..76].copy_from_slice(&row.to_le_bytes());
        self.slots[victim][76..80].copy_from_slice(&next_clock.to_le_bytes());
        self.clock = next_clock;
        self.count.committed += 1;
        let live = self.slots.iter().filter(|s| key(s) != INVALID).count();
        self.count.peak_slots = self.count.peak_slots.max(live);
        Ok(victim)
    }
    pub fn step(&mut self, id: u32) -> Result<(), String> {
        if id >= 248320 {
            return Err("token outside pinned vocabulary".into());
        }
        let rows = self.map(id);
        let spec = QuantSpec::new(Bits::Four, GroupSize::SixtyFour, Mode::Affine);
        for (head, &row) in rows.iter().enumerate() {
            let i = self.admit(head, row)?;
            let slot = &self.slots[i];
            for (w, word) in self.words.iter_mut().zip(slot[..64].chunks_exact(4)) {
                *w = u32::from_le_bytes(word.try_into().unwrap());
            }
            dequantize_rows(
                "qwen4.fixture.ple",
                &self.words,
                &slot[64..68],
                &slot[68..72],
                ScaleDtype::Bf16,
                spec,
                1,
                &mut self.decoded,
            )
            .map_err(|e| format!("head={head} row={row}: {e}"))?;
            for (lane, &value) in self.decoded.iter().enumerate() {
                self.wave[head * 256 + lane * 2..head * 256 + lane * 2 + 2]
                    .copy_from_slice(&bf16(value).to_le_bytes());
            }
        }
        self.row_ids = rows;
        self.tail = [self.tail[1], id];
        self.position += 1;
        Ok(())
    }
    pub fn save_history(&self, path: &Path) -> Result<(), String> {
        let state = json!({"schema":1,"checkpoint":CHECKPOINT,"position":self.position,"slot3_xor_eos":[self.tail[0]^EOS,self.tail[1]^EOS]});
        let mut f = OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(path)
            .map_err(|e| e.to_string())?;
        f.write_all(state.to_string().as_bytes())
            .and_then(|_| f.sync_all())
            .map_err(|e| e.to_string())
    }
    pub fn load_history(&mut self, path: &Path) -> Result<(), String> {
        let f = fs::File::open(path).map_err(|e| e.to_string())?;
        let mut bytes = Vec::new();
        f.take(1025)
            .read_to_end(&mut bytes)
            .map_err(|e| e.to_string())?;
        if bytes.len() > 1024 {
            return Err("mapping history too large".into());
        }
        let v: Value = serde_json::from_slice(&bytes).map_err(|e| e.to_string())?;
        if v["schema"] != 1 || v["checkpoint"] != CHECKPOINT {
            return Err("mapping history identity mismatch".into());
        }
        let pos = v["position"].as_u64().ok_or("invalid mapping position")?;
        let a = v["slot3_xor_eos"]
            .as_array()
            .ok_or("invalid mapping history")?;
        if a.len() != 2 {
            return Err("invalid history length".into());
        }
        let mut tail = [0; 2];
        for i in 0..2 {
            let t = a[i].as_u64().ok_or("invalid history token")?;
            if t > u32::MAX as u64 || (t as u32 ^ EOS) >= 248320 {
                return Err("invalid history token".into());
            }
            tail[i] = t as u32 ^ EOS;
        }
        self.tail = tail;
        self.position = pos;
        Ok(())
    }
    pub fn stats(&self) -> Value {
        let live = self.slots.iter().filter(|s| key(s) != INVALID).count();
        let bytes: Vec<u8> = self.slots.iter().flat_map(|s| s.iter().copied()).collect();
        json!({"hits":self.count.hits,"misses":self.count.misses,"evictions":self.count.evictions,"failures":self.count.failures,"committed":self.count.committed,"read_requests":self.traffic.request_count,"requested_bytes":self.traffic.requested_bytes,"actual_bytes":self.traffic.actual_bytes,"active_reads":self.count.active,"peak_active_reads":self.count.peak_active,"pending_admissions":self.count.pending,"peak_pending_admissions":self.count.peak_pending,"live_slots":live,"peak_slots":self.count.peak_slots,"source_opens":1,"cache_bytes":self.slots.len()*80,"persistent_tensor_bytes":self.slots.len()*72,"decoded_cache_rows":0,"staging_bytes":72,"wave_bytes":4096,"mapping_ids_bytes":64,"history_tokens_bytes":8,"decode_scratch_bytes":576,"peak_source_return_bytes":self.count.peak_source_return_bytes,"pager_struct_bytes":std::mem::size_of::<Self>(),"slot_heap_bytes":self.slots.len()*80,"position":self.position,"tail":self.tail,"cache_sha256":hash(&bytes)})
    }
    fn wave_json(&self) -> Value {
        json!({"kind":"wave","position":self.position-1,"rows":self.row_ids,"bf16le":self.wave.iter().map(|b|format!("{b:02x}")).collect::<String>()})
    }
}
/// JSONL fixture adapter for the PulsarMLX CLI. Evaluation stays outside Pager.
pub fn serve(fixture: &Path, identities: &Path, capacity: usize) -> Result<(), String> {
    let mut p = Pager::open(fixture, identities, capacity)?;
    println!(
        "{}",
        json!({"kind":"ready","checkpoint":CHECKPOINT,"stats":p.stats()})
    );
    let stdin = std::io::stdin();
    let mut input = stdin.lock();
    let mut line = String::new();
    loop {
        line.clear();
        if (&mut input)
            .take(16385)
            .read_line(&mut line)
            .map_err(|e| e.to_string())?
            == 0
        {
            break;
        }
        if line.len() > 16384 {
            return Err("command exceeds bound".into());
        }
        let result = (|| {
            let v: Value = serde_json::from_str(&line).map_err(|e| e.to_string())?;
            match v["op"].as_str().ok_or("missing operation")? {
                "chunk" => {
                    if v["offset"].as_u64() != Some(p.position) {
                        return Err("offset/history mismatch".into());
                    }
                    let ids = v["ids"].as_array().ok_or("missing ids")?;
                    if ids.is_empty() || ids.len() > 6 {
                        return Err("chunk size outside fixture bound".into());
                    }
                    // Validate whole chunk before mutating state.
                    for id in ids {
                        if id.as_u64().is_none_or(|x| x >= 248320) {
                            return Err("invalid token".into());
                        }
                    }
                    for id in ids {
                        p.step(id.as_u64().unwrap() as u32)?;
                        println!("{}", p.wave_json());
                    }
                }
                "reset_history" => p.reset_history(),
                "clear_cache" => p.clear_cache(),
                "reset_counters" => p.reset_counters(),
                "save_history" => {
                    p.save_history(Path::new(v["path"].as_str().ok_or("missing path")?))?
                }
                "load_history" => {
                    p.load_history(Path::new(v["path"].as_str().ok_or("missing path")?))?
                }
                "stats" => (),
                _ => return Err("unknown operation".into()),
            }
            Ok::<(), String>(())
        })();
        match result {
            Ok(()) => println!("{}", json!({"kind":"done","stats":p.stats()})),
            Err(e) => println!("{}", json!({"kind":"error","error":e,"stats":p.stats()})),
        }
        std::io::stdout().flush().map_err(|e| e.to_string())?;
    }
    Ok(())
}
