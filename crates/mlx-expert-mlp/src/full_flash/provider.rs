use crate::{
    graph::{Provider, R},
    native::{self, DeviceKind, NativeContext},
};
use mlx_expert_ranges::flash_tiles::{FlashRows, Matrix, MAX_ROWS};
use mlx_native_affine::dtype::Dtype;
use std::path::Path;
extern "C" {
    fn studio017_aux(
        x: *const f32,
        w: *const f32,
        n: i32,
        k: i32,
        rank: i32,
        f: *mut f32,
        ids: *mut u32,
        stream: crate::ffi::mlx_stream,
    ) -> i32;
    fn studio017_limits() -> i32;
    fn mlx_clear_cache() -> i32;
    fn studio017_affine4_checked_v2(
        x: *const u16,
        w: *const u8,
        s: *const u8,
        b: *const u8,
        cols: i32,
        n: i32,
        out: *mut u16,
        stream: crate::ffi::mlx_stream,
        event: unsafe extern "C" fn(
            *mut std::ffi::c_void,
            *const std::ffi::c_char,
            i32,
            bool,
        ) -> i32,
        events: *mut std::ffi::c_void,
        retained: *mut *mut std::ffi::c_void,
    ) -> i32;
    fn studio017_affine4_release_quiesced(
        bundle: *mut std::ffi::c_void,
        event: unsafe extern "C" fn(
            *mut std::ffi::c_void,
            *const std::ffi::c_char,
            i32,
            bool,
        ) -> i32,
    );
}
fn err(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn decode(dtype: &str, bytes: &[u8]) -> R<Vec<f32>> {
    let v: Vec<_> = match dtype {
        "F32" if bytes.len() % 4 == 0 => bytes
            .chunks_exact(4)
            .map(|b| f32::from_le_bytes(b.try_into().unwrap()))
            .collect(),
        "BF16" if bytes.len() % 2 == 0 => bytes
            .chunks_exact(2)
            .map(|b| f32::from_bits((u16::from_le_bytes(b.try_into().unwrap()) as u32) << 16))
            .collect(),
        _ => return Err("unexpected scalar format".into()),
    };
    if v.is_empty() || v.iter().any(|f| !f.is_finite()) {
        return Err("empty/nonfinite tensor".into());
    }
    Ok(v)
}
/// How a missed block is read. Both give the same bytes; only the reads differ.
#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Transport {
    Tiles,
    Block,
}
impl Transport {
    pub fn name(self) -> &'static str {
        match self {
            Self::Tiles => "tiles",
            Self::Block => "block",
        }
    }
}
// A sequence owns this cache from its first token through final closeout.
// Keys never cross a model or process. Retain original per-descriptor reads.
pub struct RowCache {
    payload_limit: usize,
    transport: Transport,
    blocks: std::collections::HashMap<(String, Option<usize>, usize), (u64, [Vec<u8>; 3])>,
    bytes: usize,
    clock: u64,
    pub profile: bool,
    counters: [u64; 14],
}
impl RowCache {
    pub fn new(payload_limit: usize, transport: Transport) -> Self {
        Self {
            payload_limit,
            transport,
            blocks: Default::default(),
            bytes: 0,
            clock: 0,
            profile: false,
            counters: [0; 14],
        }
    }

    fn start(&self) -> Option<std::time::Instant> {
        self.profile.then(std::time::Instant::now)
    }
    fn add(&mut self, i: usize, t: Option<std::time::Instant>) {
        if let Some(t) = t {
            self.counters[i] += t.elapsed().as_nanos() as u64;
        }
    }
    // Read and copy are subsets of block acquisition. The block transport has
    // no copy: tile_read holds its whole read. Projection timings include host
    // conversion and synchronization, not just device work.
    pub fn take_profile(&mut self) -> Option<serde_json::Value> {
        if !self.profile {
            return None;
        }
        let t = std::mem::take(&mut self.counters);
        Some(
            serde_json::json!({"block_ns":t[0],"expert_ns":t[1],"head_ns":t[2],"dense_ns":t[3],
            "tile_read_ns":t[4],"assemble_ns":t[5],"partition_ns":t[6],"router_aux_ns":t[7],
            "miss_bytes":t[8],"blocks":t[9],"misses":t[10],"affine4_setup_ns":t[11],
            "affine4_apply_wait_ns":t[12],"import8_ns":t[13],"cache_bytes":self.bytes,
            "transport":self.transport.name()}),
        )
    }

    fn project(
        &mut self,
        source: &FlashRows,
        ctx: &NativeContext,
        m: &Matrix,
        path: &str,
        group: Option<usize>,
        x: &[f32],
        transpose: bool,
    ) -> R<Vec<f32>> {
        const SIZE: usize = 4096;
        // A non-transposed K projection reduces all rows of one head.
        // Splitting along that axis would require another reduction.
        if !transpose && (m.rows > SIZE || m.bits != 8 || x.len() != m.rows) {
            return Err("invalid prefill K projection".into());
        }
        let mut result = Vec::with_capacity(if transpose { m.rows } else { m.cols });
        for row in (0..m.rows).step_by(SIZE) {
            let key = (path.to_owned(), group, row);
            let n = (m.rows - row).min(SIZE);
            self.clock += 1;
            let begin = self.start();
            if self.profile {
                self.counters[9] += 1;
            }
            if !self.blocks.contains_key(&key) {
                let weight_len = n * m.cols * m.bits as usize / 8;
                let coeff_len = n * (m.cols / 64) * 2;
                let need = weight_len + 2 * coeff_len;
                let room = self
                    .payload_limit
                    .checked_sub(need)
                    .ok_or("cache block too large")?;
                while self.bytes > room {
                    let oldest = self
                        .blocks
                        .iter()
                        .min_by_key(|(_, b)| b.0)
                        .map(|(k, _)| k.clone())
                        .ok_or("cache block too large")?;
                    let (_, evicted) = self.blocks.remove(&oldest).unwrap();
                    self.bytes -= evicted.iter().map(Vec::len).sum::<usize>();
                }
                let blocks = match self.transport {
                    Transport::Tiles => {
                        let mut blocks = [
                            Vec::with_capacity(weight_len),
                            Vec::with_capacity(coeff_len),
                            Vec::with_capacity(coeff_len),
                        ];
                        for off in (0..n).step_by(MAX_ROWS) {
                            let start = self.start();
                            let tile = source
                                .tile(m, row + off, (n - off).min(MAX_ROWS))
                                .map_err(err)?;
                            self.add(4, start);
                            let stamp = self.start();
                            for (dst, src) in blocks.iter_mut().zip(tile) {
                                dst.extend_from_slice(&src);
                            }
                            self.add(5, stamp);
                        }
                        blocks
                    }
                    Transport::Block => {
                        let start = self.start();
                        let blocks = source.block(m, row, n).map_err(err)?;
                        self.add(4, start);
                        blocks
                    }
                };
                if blocks.iter().map(Vec::len).sum::<usize>() != need {
                    return Err("block geometry".into());
                }
                self.blocks.insert(key.clone(), (self.clock, blocks));
                self.bytes += need;
                if self.profile {
                    self.counters[8] += need as u64;
                    self.counters[10] += 1;
                }
            }
            let (stamp, [pw, sc, bi]) = self.blocks.get_mut(&key).unwrap();
            *stamp = self.clock;
            let compute = begin.map(|start| {
                let t = std::time::Instant::now();
                self.counters[0] += (t - start).as_nanos() as u64;
                t
            });
            result.extend(oriented_tile(
                ctx,
                m.cols,
                m.bits,
                n,
                pw,
                sc,
                bi,
                Some(x),
                transpose,
                self.profile.then_some(&mut self.counters),
            )?);
            let i = if m.bits == 4 {
                1
            } else if group.is_some() {
                2
            } else {
                3
            };
            self.add(i, compute);
        }
        Ok(result)
    }
}

pub struct Metal {
    pub rows: Option<RowCache>,
    src: FlashRows,
    ctx: NativeContext,
}
impl Metal {
    pub fn open(root: &Path, snapshot: &str, w: &serde_json::Value) -> R<Self> {
        let src = FlashRows::new_checked_text(root, snapshot, w).map_err(err)?;
        Self::open_source(src)
    }
    pub fn open_prompt(
        root: &Path,
        snapshot: &str,
        w: &serde_json::Value,
        positions: usize,
    ) -> R<Self> {
        let src = FlashRows::new_checked_prompt(root, snapshot, w, positions).map_err(err)?;
        Self::open_source(src)
    }
    fn open_source(src: FlashRows) -> R<Self> {
        native::ensure_error_handler();
        if !native::metal_available().map_err(err)? {
            return Err("Metal unavailable".into());
        }
        native::set_default_device_gpu().map_err(err)?;
        let ctx = NativeContext::new(DeviceKind::Gpu).map_err(err)?;
        if unsafe { studio017_limits() } != 0 {
            return Err("allocator limits refused".into());
        }
        Ok(Self {
            src,
            ctx,
            rows: None,
        })
    }
    fn run_tile(&self, m: &Matrix, row: usize, n: usize, x: Option<&[f32]>) -> R<Vec<f32>> {
        let [pw, sc, bi] = self.src.tile(m, row, n).map_err(err)?;
        copied_tile(&self.ctx, m.cols, m.bits, n, &pw, &sc, &bi, x)
    }
    pub fn finish(self) -> R<serde_json::Value> {
        self.finish_context(false)
    }
    /// Preserve the primary operation failure and report shutdown independently.
    pub fn finish_after<T>(self, operation: R<T>) -> R<(T, serde_json::Value)> {
        self.finish_with_closeout(operation, |_| {})
    }
    /// Observe the exact shutdown result before normal error combination.
    pub fn finish_with_closeout<T>(
        self,
        operation: R<T>,
        record: impl FnOnce(&R<serde_json::Value>),
    ) -> R<(T, serde_json::Value)> {
        let cleanup = self.finish_context(operation.is_err());
        record(&cleanup);
        combine(operation, cleanup)
    }
    fn finish_context(self, operation_failed: bool) -> R<serde_json::Value> {
        let source = self.src.finish().map_err(err);
        finish_context(self.ctx, source, operation_failed)
    }
}

// The graph propagates string errors. This exact internal stop signal
// prevents the bridge from promoting a release-only failure into an operation
// failure. The detailed release record remains in the cleanup ledger.
const AFFINE_CLEANUP_STOP: &str = "affine4 stopped after release/drain failure";

fn combine<T>(operation: R<T>, cleanup: R<serde_json::Value>) -> R<(T, serde_json::Value)> {
    match (operation, cleanup) {
        (Ok(value), Ok(receipt)) => Ok((value, receipt)),
        (Ok(_), Err(teardown)) => Err(teardown),
        (Err(primary), Ok(_)) => Err(primary),
        (Err(primary), Err(teardown)) if primary == AFFINE_CLEANUP_STOP => Err(teardown),
        (Err(primary), Err(teardown)) => Err(format!("{primary} | shutdown: {teardown}")),
    }
}

fn finish_context(
    ctx: NativeContext,
    source: R<(u64, u64)>,
    operation_failed: bool,
) -> R<serde_json::Value> {
    // Attempt every final check. A failed source check or synchronization must
    // not skip drop, the final handle census, or the original failure.
    // A residual callback must not be consumed by the first shutdown call
    // and falsely assigned to its synchronization.
    native::drain_residual_error("unconsumed callback at shutdown entry");
    let sync = ctx.synchronize().map_err(err);
    let peak = native::peak_memory().map_err(err);
    drop(ctx);
    // SAFETY: the linked MLX C ABI takes no arguments. Only release the
    // current child's cache, after synchronization and context drop.
    let cache_status = if crate::SEQUENCE_ENTRY {
        unsafe { mlx_clear_cache() }
    } else {
        0
    };
    native::drain_residual_error("studio017 teardown");
    let (live, freed) = native::handle_census();
    let messages = native::handler_messages();
    let operation_messages = native::affine_operation_messages();
    let cleanup = native::cleanup_errors();
    let mut errors = Vec::new();
    if cache_status != 0 {
        errors.push(format!("MLX cache clear failed: {cache_status}"));
    }
    if let Err(e) = &source {
        errors.push(format!("source closeout: {e}"));
    }
    if let Err(e) = sync {
        errors.push(format!("shutdown synchronization: {e}"));
    }
    match &peak {
        Err(e) => errors.push(format!("allocator query: {e}")),
        Ok(n) if *n > 512 << 20 => errors.push(format!("allocator peak {n} > 512 MiB")),
        _ => {}
    }
    if live != 0 || native::double_free_attempts() != 0 {
        errors.push(format!(
            "Rust-owned arrays live={live}, double_free_attempts={}",
            native::double_free_attempts()
        ));
    }
    if !cleanup.is_empty() {
        errors.push(format!("release/drain errors: {cleanup:?}"));
    }
    let consumed = native::consumed_handler_messages();
    if messages != consumed {
        errors.push(format!("unattributed handler callbacks: total={messages}, consumed at specific calls={consumed}"));
    } else if !operation_failed && messages != 0 && errors.is_empty() {
        errors.push(format!(
            "successful forward with nonzero handler count: {messages}"
        ));
    }
    if !errors.is_empty() {
        return Err(errors.join(" | "));
    }
    let (bytes, reads) = source?;
    Ok(
        serde_json::json!({"logical_bytes":bytes,"reads":reads,"native_allocator_peak":peak?,
        "affine_handles_freed":freed,"affine_live":live,"handler_messages":messages,
        "consumed_handler_messages":consumed,"affine_operation_messages":operation_messages}),
    )
}

#[derive(Default)]
struct AffineEvents {
    timer: Option<std::time::Instant>,
    setup: u64,
    apply_wait: u64,
    primary: Option<String>,
    cleanup_failed: bool,
}
unsafe fn release_retained_affine4(bundle: *mut std::ffi::c_void) {
    unsafe { studio017_affine4_release_quiesced(bundle, affine_event) }
}

unsafe extern "C" fn affine_event(
    state: *mut std::ffi::c_void,
    call: *const std::ffi::c_char,
    status: i32,
    cleanup: bool,
) -> i32 {
    // Both pointers are supplied by this synchronous bridge. C labels are
    // constant NUL-terminated strings; the Rust state remains borrowed here.
    let name = unsafe { std::ffi::CStr::from_ptr(call) }.to_string_lossy();
    if cleanup {
        if native::affine_cleanup_status(&name, status) {
            return 0;
        }
        if !state.is_null() {
            unsafe {
                (*state.cast::<AffineEvents>()).cleanup_failed = true;
            }
        }
        return 4;
    }
    // release_retained_affine4 only emits cleanup events, handled above.
    if state.is_null() {
        return 4;
    }
    // SAFETY: all non-cleanup notifications borrow this invocation's events.
    let e = unsafe { &mut *state.cast::<AffineEvents>() };
    if let Some(t) = e.timer {
        if name.starts_with("mlx_fast_metal_kernel_config_set_thread_group(") {
            e.setup = t.elapsed().as_nanos() as u64;
        } else if name == "mlx_synchronize(s)" {
            e.apply_wait = (t.elapsed().as_nanos() as u64).saturating_sub(e.setup);
        }
    }
    let message = native::affine_operation_message();
    if status == 0 && message.is_none() {
        return 0;
    }
    let error = &mut e.primary;
    if error.is_none() {
        let message = message.map(|m| format!(": {m}")).unwrap_or_default();
        *error = Some(format!(
            "packed BF16 affine4 {name} status {status}{message}"
        ));
    }
    if status == 0 {
        1
    } else {
        status
    }
}

impl Metal {
    fn project_prompt(
        &mut self,
        base: &str,
        key: &str,
        input: &[f32],
        count: usize,
        d: usize,
        n: usize,
    ) -> R<Vec<f32>> {
        if !(2..=255).contains(&count) || input.len() != count * d {
            return Err("prefill projection geometry".into());
        }
        let started = std::time::Instant::now();
        let path = format!("{base}.{key}");
        let m = self.src.matrix(&path, None).map_err(err)?;
        if (m.rows, m.cols, m.bits) != (n, d, 8) {
            return Err("prefill matrix geometry".into());
        }
        let mut blocks = [Vec::new(), Vec::new(), Vec::new()];
        for off in (0..n).step_by(MAX_ROWS) {
            let tile = self
                .src
                .tile(&m, off, (n - off).min(MAX_ROWS))
                .map_err(err)?;
            for (dest, src) in blocks.iter_mut().zip(tile) {
                dest.extend_from_slice(&src);
            }
        }
        let [pw, sc, bi] = blocks;
        let ready = std::time::Instant::now();
        let y = native_tile(
            &self.ctx,
            d,
            8,
            n,
            &pw,
            &sc,
            &bi,
            Some(input),
            true,
            count,
            None,
        )?;
        if let Some(cache) = self.rows.as_mut() {
            if cache.profile {
                cache.counters[0] += (ready - started).as_nanos() as u64;
            }
            if cache.profile {
                cache.counters[3] += ready.elapsed().as_nanos() as u64;
            }
        }
        Ok(y)
    }
}

impl Provider for Metal {
    fn allow_cutoff_ties(&self) -> bool {
        // Membership policy belongs to the entry point, independent of cache ownership.
        crate::SEQUENCE_ENTRY
    }
    fn linear(&mut self, path: &str, g: Option<usize>, x: &[f32]) -> R<Vec<f32>> {
        if path.ends_with(".mlp.gate") {
            if g.is_some() || x.len() != 4096 {
                return Err("router geometry".into());
            }
            let (sh, dt, raw) = self.src.raw(&format!("{path}.weight")).map_err(err)?;
            if sh != [288, 4096] || dt != "BF16" {
                return Err("router weight geometry".into());
            }
            let weights = decode(&dt, &raw)?;
            let mut y = vec![0.; 288];
            let start = self.rows.as_ref().and_then(RowCache::start);
            // SAFETY: self.ctx owns this same-thread stream for the synchronous
            // call; aux borrows it without retaining or freeing it.
            if unsafe {
                studio017_aux(
                    x.as_ptr(),
                    weights.as_ptr(),
                    4096,
                    288,
                    0,
                    y.as_mut_ptr(),
                    std::ptr::null_mut(),
                    self.ctx.borrowed_stream(),
                )
            } != 0
            {
                return Err("native F32 router".into());
            }
            if let Some(c) = self.rows.as_mut() {
                c.add(7, start);
            }
            return Ok(y);
        }
        let m = self.src.matrix(path, g).map_err(err)?;
        if x.len() != m.cols || (m.bits == 4) != path.contains(".switch_mlp.") {
            return Err("packed width/recipe".into());
        }
        if let Some(cache) = self.rows.as_mut() {
            return cache.project(&self.src, &self.ctx, &m, path, g, x, true);
        }
        let mut out = Vec::with_capacity(m.rows);
        for row in (0..m.rows).step_by(MAX_ROWS) {
            out.extend(self.run_tile(&m, row, MAX_ROWS.min(m.rows - row), Some(x))?)
        }
        Ok(out)
    }
    fn tensor(&mut self, path: &str) -> R<Vec<f32>> {
        let (_, dt, raw) = self.src.raw(path).map_err(err)?;
        decode(&dt, &raw)
    }
    fn embedding(&mut self, path: &str, t: usize) -> R<Vec<f32>> {
        let m = self.src.matrix(path, None).map_err(err)?;
        if (m.rows, m.cols, m.bits) != (154880, 4096, 8) {
            return Err("embedding geometry".into());
        }
        self.run_tile(&m, t, 1, None)
    }
    // The serving prefill uses one QMM over the real prompt matrix. Read
    // checked row tiles and concatenate only on the output axis. Do not
    // include decode rows or change the original block layout for them.
    fn prefill_inputs(&mut self, base: &str, rows: &[Vec<f32>]) -> R<Vec<f32>> {
        const D: usize = 4096;
        const N: usize = 24896;
        if !(2..=255).contains(&rows.len()) || rows.iter().any(|r| r.len() != D) {
            return Err("KDA prefill input geometry".into());
        }
        let load = std::time::Instant::now();
        let mut blocks = [
            Vec::with_capacity(N * D),
            Vec::with_capacity(N * D / 32),
            Vec::with_capacity(N * D / 32),
        ];
        for (key, expected) in crate::graph::KDA_INPUTS
            .into_iter()
            .zip([8192, 8192, 8192, 128, 128, 64])
        {
            let m = self
                .src
                .matrix(&format!("{base}.{key}"), None)
                .map_err(err)?;
            if (m.rows, m.cols, m.bits) != (expected, D, 8) {
                return Err(format!("prefill matrix geometry {key}"));
            }
            for off in (0..expected).step_by(MAX_ROWS) {
                let tile = self
                    .src
                    .tile(&m, off, (expected - off).min(MAX_ROWS))
                    .map_err(err)?;
                for (dest, src) in blocks.iter_mut().zip(tile) {
                    dest.extend_from_slice(&src);
                }
            }
        }
        let [pw, sc, bi] = blocks;
        let x: Vec<f32> = rows.iter().flatten().copied().collect();
        let started = std::time::Instant::now();
        let result = native_tile(
            &self.ctx,
            D,
            8,
            N,
            &pw,
            &sc,
            &bi,
            Some(&x),
            true,
            rows.len(),
            None,
        )?;
        if let Some(cache) = self.rows.as_mut() {
            if cache.profile {
                cache.counters[0] += (started - load).as_nanos() as u64;
            }
            if cache.profile {
                cache.counters[3] += started.elapsed().as_nanos() as u64;
            }
        }
        Ok(result)
    }

    fn prefill_linear(
        &mut self,
        base: &str,
        key: &str,
        input: &[f32],
        count: usize,
    ) -> R<Vec<f32>> {
        let (d, n) = match key {
            "g_b_proj" | "forget_gate.f_b_proj" => (128, 8192),
            "o_proj" => (8192, 4096),
            _ => return Err("unexpected KDA prefill projection".into()),
        };
        self.project_prompt(base, key, input, count, d, n)
    }
    fn prefill_dense(&mut self, base: &str, key: &str, input: &[f32], count: usize) -> R<Vec<f32>> {
        if !base.ends_with(".mlp") {
            return Err("not a dense MLP".into());
        }
        let (d, n) = match key {
            "up_proj" | "gate_proj" => (4096, 12288),
            "down_proj" => (12288, 4096),
            _ => return Err("unknown dense projection".into()),
        };
        self.project_prompt(base, key, input, count, d, n)
    }

    fn prefill_key(&mut self, base: &str, h: usize, kv: &[f32]) -> R<Vec<f32>> {
        let path = format!("{base}.embed_q");
        let m = self.src.matrix(&path, Some(h)).map_err(err)?;
        if (m.rows, m.cols, m.bits) != (512, 256, 8) {
            return Err("unexpected prefill K geometry".into());
        }
        self.rows.as_mut().ok_or("missing prefill cache")?.project(
            &self.src,
            &self.ctx,
            &m,
            &path,
            Some(h),
            kv,
            false,
        )
    }
    fn partition(&mut self, c: &[f32], k: usize) -> R<Vec<usize>> {
        if c.len() != 288 || k != 8 || c.iter().any(|x| !x.is_finite()) {
            return Err("invalid router scores".into());
        }
        let a: Vec<_> = c.iter().map(|x| -*x).collect();
        let mut out = [0u32; 8];
        let start = self.rows.as_ref().and_then(RowCache::start);
        // SAFETY: self.ctx remains live on its owning thread throughout aux.
        if unsafe {
            studio017_aux(
                a.as_ptr(),
                std::ptr::null(),
                288,
                8,
                1,
                std::ptr::null_mut(),
                out.as_mut_ptr(),
                self.ctx.borrowed_stream(),
            )
        } != 0
        {
            return Err("native router partition".into());
        }
        if let Some(c) = self.rows.as_mut() {
            c.add(6, start);
        }
        Ok(out.iter().map(|&i| i as usize).collect())
    }
}

pub(crate) fn copied_tile(
    ctx: &NativeContext,
    cols: usize,
    bits: u32,
    n: usize,
    pw: &[u8],
    sc: &[u8],
    bi: &[u8],
    x: Option<&[f32]>,
) -> R<Vec<f32>> {
    oriented_tile(ctx, cols, bits, n, pw, sc, bi, x, true, None)
}

fn oriented_tile(
    ctx: &NativeContext,
    cols: usize,
    bits: u32,
    n: usize,
    pw: &[u8],
    sc: &[u8],
    bi: &[u8],
    x: Option<&[f32]>,
    transpose: bool,
    timing: Option<&mut [u64; 14]>,
) -> R<Vec<f32>> {
    if !matches!(bits, 4 | 8)
        || n == 0
        || n > 4096
        || cols == 0
        || cols > 24576
        || cols % 64 != 0
        || pw.len() != n * cols * bits as usize / 8
        || sc.len() != n * cols / 64 * 2
        || bi.len() != sc.len()
        || (!transpose && (bits != 8 || x.is_none()))
        || x.is_some_and(|v| v.len() != if transpose { cols } else { n })
    {
        return Err("invalid copied tile shape".into());
    }
    if bits == 4 && x.is_some() {
        let x = x.unwrap();
        if cols > 4096 || x.iter().any(|y| !y.is_finite() || y.to_bits() & 65535 != 0) {
            return Err("4-bit BF16 geometry/edge".into());
        }
        let input: Vec<u16> = x.iter().map(|y| (y.to_bits() >> 16) as u16).collect();
        let mut out = vec![0u16; n];
        // SAFETY: ctx stays borrowed for this synchronous call on its owning
        // thread. affine4 neither retains nor frees the stream, and evaluates
        // and synchronizes it before copying output, including after 8-bit ops.
        native::check_affine_entry().map_err(err)?;
        if ctx.has_deferred_release() {
            return Err("unconfirmed prior affine4 stream completion".into());
        }
        let mut events = AffineEvents {
            timer: timing.as_ref().map(|_| std::time::Instant::now()),
            ..Default::default()
        };
        let mut retained = std::ptr::null_mut();
        let rc = unsafe {
            studio017_affine4_checked_v2(
                input.as_ptr(),
                pw.as_ptr(),
                sc.as_ptr(),
                bi.as_ptr(),
                cols as i32,
                n as i32,
                out.as_mut_ptr(),
                ctx.borrowed_stream(),
                affine_event,
                std::ptr::from_mut(&mut events).cast(),
                &mut retained,
            )
        };
        if let Some(c) = timing {
            c[11] += events.setup;
            c[12] += events.apply_wait;
        }
        if !retained.is_null() {
            // SAFETY: the C bridge transferred ownership to the prechecked
            // single slot on the same-thread context. Release needs a successful drain.
            unsafe {
                ctx.retain_until_sync(retained, release_retained_affine4);
            }
        }
        if rc != 0 {
            return Err(events.primary.unwrap_or_else(|| {
                if events.cleanup_failed {
                    AFFINE_CLEANUP_STOP.to_owned()
                } else {
                    format!("packed BF16 affine4 bridge status {rc}")
                }
            }));
        }
        return decode(
            "BF16",
            &out.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<_>>(),
        );
    }
    native_tile(ctx, cols, bits, n, pw, sc, bi, x, transpose, 1, timing)
}

#[allow(clippy::too_many_arguments)]
fn native_tile(
    ctx: &NativeContext,
    cols: usize,
    bits: u32,
    n: usize,
    pw: &[u8],
    sc: &[u8],
    bi: &[u8],
    x: Option<&[f32]>,
    transpose: bool,
    batch: usize,
    timing: Option<&mut [u64; 14]>,
) -> R<Vec<f32>> {
    let reduction = if transpose { cols } else { n };
    if batch == 0
        || batch > 255
        || (batch > 1
            && (!matches!(
                (n, cols),
                (24896, 4096) | (8192, 128) | (4096, 8192) | (12288, 4096) | (4096, 12288)
            ) || bits != 8
                || !transpose
                || x.is_none()))
        || x.is_some_and(|v| v.len() != batch * reduction)
    {
        return Err("invalid native projection batch".into());
    }
    let start = timing.as_ref().map(|_| std::time::Instant::now());
    let w = ctx
        .import(Dtype::U32, &[n, cols * bits as usize / 32], pw)
        .map_err(err)?;
    let scale = ctx.import(Dtype::BF16, &[n, cols / 64], sc).map_err(err)?;
    let bias = ctx.import(Dtype::BF16, &[n, cols / 64], bi).map_err(err)?;
    if let (Some(c), Some(t)) = (timing, start) {
        c[13] += t.elapsed().as_nanos() as u64;
    }
    let z = if let Some(x) = x {
        let mut raw = Vec::with_capacity(x.len() * 2);
        for t in x {
            if !t.is_finite() || t.to_bits() & 65535 != 0 {
                return Err("non-BF16 projection input".into());
            }
            raw.extend_from_slice(&((t.to_bits() >> 16) as u16).to_le_bytes());
        }
        let v = ctx
            .import(Dtype::BF16, &[batch, reduction], &raw)
            .map_err(err)?;
        ctx.quantized_matmul(&v, &w, &scale, &bias, transpose, 64, bits)
            .map_err(err)?
    } else {
        ctx.dequantize(&w, &scale, &bias, 64, bits).map_err(err)?
    };
    let out = z.evaluate().map_err(err)?.host_copy().map_err(err)?;
    let shape = if x.is_some() {
        [batch, if transpose { n } else { cols }]
    } else {
        [n, cols]
    };
    if out.shape != shape || out.dtype != Dtype::BF16 {
        return Err("native result shape/dtype".into());
    }
    decode("BF16", &out.bytes)
}
