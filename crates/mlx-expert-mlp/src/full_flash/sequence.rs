use crate::graph;
#[cfg(pulsar_native_mlx)]
use crate::{ffi, provider};
use mlx_native_affine::fixture::sha256_hex;
use serde_json::{json, Value};
use std::{
    ffi::OsStr,
    fs,
    io::Write,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};
// Retained immutable host tiles only. This is neither GPU allocation
// accounting nor a reason to bypass the process memory watchdog. Long
// appends carry expanded K/V state alongside the layer's working set.
fn cache_payload_bytes(long: bool) -> usize {
    if long {
        8usize << 30
    } else {
        32usize << 30
    }
}

/// Split off the block transport. Its modes are otherwise the mode they name.
fn split_transport(mode: &OsStr) -> (&OsStr, bool) {
    match mode.to_str() {
        Some("--timed-block") => ("--timed".as_ref(), true),
        Some("--profile-block") => ("--profile".as_ref(), true),
        Some("--greedy-block") => ("--greedy".as_ref(), true),
        _ => (mode, false),
    }
}
fn accepts(mode: &OsStr) -> bool {
    let (mode, _) = split_transport(mode);
    (cfg!(pulsar_diagnostic) && (mode == "--diagnostic" || mode == "--router-pair"))
        || mode == "--decode"
        || mode == "--regression"
        || mode == "--teacher"
        || mode == "--greedy"
        || mode == "--timed"
        || mode == "--profile"
        || mode == "--cutover"
        || mode == "--context"
        || mode == "--reset-context"
}

type R<T> = Result<T, String>;
fn err(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn read_json(p: &Path, limit: u64) -> R<Value> {
    let m = p.symlink_metadata().map_err(err)?;
    if !m.is_file() || m.len() > limit {
        return Err("unbounded private JSON".into());
    }
    serde_json::from_slice(&fs::read(p).map_err(err)?).map_err(err)
}
#[derive(Default)]
struct Sink {
    ties: Vec<Value>,
    prompt_id: String,
    position: usize,
    compact: bool,
    capture_state: bool,
    trace_kda0: bool,
    cancel: bool,
    out: PathBuf,
    files: serde_json::Map<String, Value>,
    routes: Vec<Value>,
    bytes: usize,
}
impl Sink {
    fn file(&mut self, name: &str, b: &[u8]) -> R<()> {
        if b.is_empty()
            || b.len() > 8 << 20
            || self.bytes + b.len() > 256 << 20
            || name.contains('/')
            || self.files.contains_key(name)
        {
            return Err("duplicate/oversized output".into());
        }
        let mut f = fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .custom_flags(libc::O_NOFOLLOW)
            .open(self.out.join(name))
            .map_err(err)?;
        f.write_all(b).and_then(|_| f.sync_all()).map_err(err)?;
        self.bytes += b.len();
        self.files
            .insert(name.into(), json!({"bytes":b.len(),"sha256":sha256_hex(b)}));
        Ok(())
    }
    fn floats(&mut self, name: &str, x: &[f32]) -> R<()> {
        if x.iter().any(|v| !v.is_finite()) {
            return Err("nonfinite output".into());
        }
        self.file(
            name,
            &x.iter().flat_map(|v| v.to_le_bytes()).collect::<Vec<_>>(),
        )
    }
}
impl graph::Witness for Sink {
    fn vector(&mut self, l: usize, n: &str, x: &[f32]) -> R<()> {
        if self.cancel && l == 1 && n == "attention.output" {
            return Err("cooperative prefill cancellation".into());
        }
        if self.compact
            && !(self.trace_kda0 && l == 0 && n.starts_with("kda."))
            && !(self.capture_state
                && matches!(
                    n,
                    "kda.conv_state"
                        | "kda.recurrent_state"
                        | "mla.latent"
                        | "mla.indexer"
                        | "mla.selected"
                        | "state.offset"
                ))
        {
            return Ok(());
        }
        self.floats(&format!("{l:02}.{n}.f32"), x)
    }
    fn route(&mut self, l: usize, ids: &[usize], w: &[f32], gap: f32, corrected: &[f32]) -> R<()> {
        if l != self.routes.len() + 3
            || ids.len() != 8
            || w.len() != 8
            || !gap.is_finite()
            || gap < 0.
            || corrected.len() != 288
            || !corrected.iter().all(|v| v.is_finite())
            || !w.iter().all(|v| v.is_finite() && *v >= 0.)
            || ids
                .iter()
                .enumerate()
                .any(|(i, id)| *id >= 288 || ids[..i].contains(id))
        {
            return Err("ambiguous or missing route".into());
        }
        let cutoff = ids
            .iter()
            .map(|&i| corrected[i])
            .fold(f32::INFINITY, f32::min);
        let outside = (0..288)
            .filter(|i| !ids.contains(i))
            .map(|i| corrected[i])
            .fold(f32::NEG_INFINITY, f32::max);
        if cutoff < outside || cutoff - outside != gap {
            return Err("wrong route membership or gap".into());
        }
        if gap == 0. {
            let tied: Vec<_> = (0..288).filter(|&i| corrected[i] == cutoff).collect();
            let chosen: Vec<_> = ids
                .iter()
                .copied()
                .filter(|&i| corrected[i] == cutoff)
                .collect();
            self.ties.push(
                json!({"input":self.prompt_id,"position":self.position,"layer":l,
                "tied_ids":tied,"selected_tied":chosen,"provider_ids":ids}),
            );
        }
        if !self.compact {
            let words: Vec<_> = ids.iter().flat_map(|k| (*k as u32).to_le_bytes()).collect();
            self.file(&format!("{l:02}.route.ids.u32"), &words)?;
            self.floats(&format!("{l:02}.route.weights.f32"), w)?;
            self.floats(&format!("{l:02}.route.gap.f32"), &[gap])?;
        }
        self.routes
            .push(if self.compact { json!(ids) } else { json!(l) });
        Ok(())
    }
}
const CONTEXT_ID: &str = "8670dce17efd1a418e3c049d9e6482e4ac7f74a4dd500e6e727e85cce500615d";
const APPENDS: [usize; 16] = [
    33, 273, 513, 753, 993, 1233, 1473, 1713, 1953, 2047, 2051, 2083, 2319, 2555, 2791, 2792,
];

fn context(plan: &Value, reset: bool, probe: bool) -> R<Vec<usize>> {
    let mut prompt: Vec<usize> = serde_json::from_value(plan["prompt"].clone()).map_err(err)?;
    if prompt.len() != 2792
        || prompt.iter().any(|t| *t >= 154880)
        || sha256_hex(
            &prompt
                .iter()
                .flat_map(|&v| (v as u32).to_le_bytes())
                .collect::<Vec<_>>(),
        ) != CONTEXT_ID
    {
        return Err("expected the complete frozen long prompt".into());
    }
    if reset || probe {
        prompt.truncate(if reset { 33 } else { 2083 });
    } else {
        let forced: Vec<usize> = serde_json::from_value(plan["forced"].clone()).map_err(err)?;
        if forced.len() != 8
            || forced
                .iter()
                .any(|t| *t >= 154880 || matches!(t, 154820 | 154827 | 154829))
        {
            return Err("expected eight packed continuation inputs".into());
        }
        prompt.extend(forced);
    }
    Ok(prompt)
}

/// Nothing else holds a timed run's ties, so a failed run keeps its record.
#[cfg(any(test, pulsar_native_mlx))]
fn keep_timings(sink: &mut Sink, timings: &[Value], failure: String) -> String {
    let kept = serde_json::to_vec(timings)
        .map_err(err)
        .and_then(|b| sink.file("timing.json", &b));
    match kept {
        Ok(()) => failure,
        Err(lost) => format!("{failure} | timing record: {lost}"),
    }
}

#[cfg(pulsar_native_mlx)]
fn execute(args: &[std::ffi::OsString]) -> R<()> {
    if args.len() != 5 {
        return Err("expected sequence input, witness, weights and fresh output".into());
    }
    let (mode, block) = split_transport(&args[0]);
    let transport = if block {
        provider::Transport::Block
    } else {
        provider::Transport::Tiles
    };
    let isolate = mode == "--router-pair";
    let sequence = mode != "--diagnostic";
    let cold_set = mode == "--regression";
    let reset = mode == "--reset-context";
    let cutover = mode == "--cutover";
    let long = reset || cutover || mode == "--context";
    let profile = mode == "--profile";
    let timed = mode == "--timed" || profile;
    let greedy = mode == "--greedy" || timed;
    let teacher = mode == "--teacher";
    let compact = long || cold_set || greedy || teacher;
    let mut limit = 0;
    let mut capture_state = false;
    let mut prefill = 0;
    let mut probe = false;
    let mut tokens: Vec<usize> = if isolate {
        Vec::new()
    } else if long {
        prefill = 2791;
        context(&read_json(Path::new(&args[1]), 64 << 10)?, reset, cutover)?
    } else if greedy || teacher {
        let plan = read_json(Path::new(&args[1]), 64 << 10)?;
        limit = serde_json::from_value(plan["count"].clone()).map_err(err)?;
        capture_state = plan["state"].as_bool().ok_or("state")?;
        let mut prompt: Vec<usize> = serde_json::from_value(plan["prompt"].clone()).map_err(err)?;
        // The serving prefill reads all but the last prompt token in one
        // batch, and the provider admits at most 255 rows.
        if prompt.is_empty() || prompt.len() > 256 || !matches!(limit, 32 | 64) {
            return Err("invalid prompt or limit".into());
        }
        // Only the original prompt contributes to the serving prefill.
        // Forced answers are ordinary one-position decode inputs.
        prefill = prompt.len() - 1;
        if teacher {
            let forced: Vec<usize> = serde_json::from_value(plan["forced"].clone()).map_err(err)?;
            if forced.len() >= limit || forced.iter().any(|x| matches!(x, 154820 | 154827 | 154829))
            {
                return Err("invalid teacher prefix".into());
            }
            probe = plan["m63"].as_bool().unwrap_or(false);
            if probe && (prompt.len() != 149 || forced.len() != 62 || limit != 64 || capture_state)
            {
                return Err("M63 needs the original M prompt and 62 forced tokens".into());
            }
            prompt.extend(forced);
        } else if plan.get("forced").is_some() {
            return Err("unexpected teacher tokens".into());
        }
        prompt
    } else if sequence {
        serde_json::from_value(read_json(Path::new(&args[1]), 64 << 10)?).map_err(err)?
    } else {
        vec![args[1]
            .to_str()
            .ok_or("input")?
            .parse::<usize>()
            .map_err(err)?]
    };
    if (!isolate && tokens.is_empty())
        || (!long && tokens.len() > 2048)
        || tokens.iter().any(|t| *t >= 154880)
    {
        return Err("invalid text sequence".into());
    }
    let source = Path::new(&args[3]);
    let witness = read_json(Path::new(&args[2]), 64 << 10)?;
    let out = PathBuf::from(&args[4]);
    let m = out.symlink_metadata().map_err(err)?;
    if !m.is_dir()
        || m.uid() != unsafe { libc::geteuid() }
        || m.mode() & 0o077 != 0
        || out.canonicalize().map_err(err)? != out
        || out.read_dir().map_err(err)?.next().is_some()
    {
        return Err("fresh private directory required".into());
    }
    let snapshot = "a2b1a6822bf21b8459952e1a0124d00b44f8008167c09f3dbf5099eb4d98deea";
    #[cfg(pulsar_diagnostic)]
    if isolate {
        // Exactly two raw BF16 rows, packed then Rust, evaluated individually.
        use std::io::Read;
        let file = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW)
            .open(&args[1])
            .map_err(err)?;
        if !file.metadata().map_err(err)?.is_file() {
            return Err("router inputs".into());
        }
        let mut raw = Vec::new();
        file.take(16385).read_to_end(&mut raw).map_err(err)?;
        if raw.len() != 16384 {
            return Err("expected two BF16 inputs".into());
        }
        ffi::verify_abi()?;
        let mut device = provider::Metal::open(source, snapshot, &witness)?;
        let mut sink = Sink {
            ties: vec![],
            prompt_id: String::new(),
            position: 0,
            compact: false,
            capture_state: false,
            trace_kda0: false,
            cancel: false,
            out,
            files: Default::default(),
            routes: vec![],
            bytes: 0,
        };
        let observed = (|| -> R<()> {
            for (name, row) in ["packed", "rust"].iter().zip(raw.chunks_exact(8192)) {
                let x: Vec<f32> = row
                    .chunks_exact(2)
                    .map(|v| f32::from_bits((u16::from_le_bytes([v[0], v[1]]) as u32) << 16))
                    .collect();
                let (scores, ids, weights) = graph::isolated_router(&mut device, &x)?;
                sink.floats(&format!("{name}.corrected.f32"), &scores)?;
                sink.floats(&format!("{name}.weights.f32"), &weights)?;
                sink.file(
                    &format!("{name}.ids.u32"),
                    &ids.into_iter()
                        .flat_map(|v| (v as u32).to_le_bytes())
                        .collect::<Vec<_>>(),
                )?;
            }
            Ok(())
        })();
        let (_, close) = device.finish_after(observed)?;
        let index = json!({"inputs":sha256_hex(&raw),"files":sink.files,"layer":10,"close":close});
        return sink.file("index.json", &serde_json::to_vec(&index).map_err(err)?);
    }
    let prompt_id = if long {
        CONTEXT_ID.to_string()
    } else {
        sha256_hex(
            &serde_json::to_vec(
                &tokens[..if greedy || teacher {
                    prefill + 1
                } else {
                    tokens.len()
                }],
            )
            .map_err(err)?,
        )
    };
    let mut state = graph::DecodeState::serving(prefill);
    if reset {
        // Abort after mutating the first two layers. A dirty continuation
        // must be refused before the provider can read anything else.
        ffi::verify_abi()?;
        let mut device = provider::Metal::open_prompt(source, snapshot, &witness, tokens.len())?;
        device.rows = Some(provider::RowCache::new(
            cache_payload_bytes(long),
            transport,
        ));
        let mut sinks: Vec<_> = tokens
            .iter()
            .map(|_| Sink {
                compact: true,
                ..Sink::default()
            })
            .collect();
        sinks[0].cancel = true;
        let check = (|| -> R<()> {
            let cancelled = graph::append(&mut device, &mut sinks, &tokens, &mut state);
            if let Some(e) = cancelled
                .as_ref()
                .err()
                .filter(|e| e.as_str() != "cooperative prefill cancellation")
            {
                return Err(e.clone());
            }
            if cancelled.is_ok() {
                return Err("expected cooperative cancellation".into());
            }
            let mut sink = Sink {
                compact: true,
                ..Sink::default()
            };
            let decode = graph::decode(&mut device, &mut sink, tokens[0], &mut state);
            let retry = graph::append(&mut device, &mut sinks, &tokens, &mut state);
            if decode.err().as_deref() != Some("reset required after interrupted append")
                || retry.err().as_deref() != Some("reset required after interrupted append")
            {
                return Err("dirty continuation".into());
            }
            Ok(())
        })();
        let (_, close) = device.finish_after(check)?;
        state.reset();
        let mut mark = Sink {
            out: out.clone(),
            ..Sink::default()
        };
        mark.file(
            "reset.json",
            &serde_json::to_vec(
                &json!({"cancel":"layer 1 attention.output", "dirty_append_rejected":true,
                 "dirty_decode_rejected":true,"close":close,"reset":true}),
            )
            .map_err(err)?,
        )?;
    }
    let mut cache = sequence.then(|| provider::RowCache::new(cache_payload_bytes(long), transport));
    let prompt_length = tokens.len();
    let mut position = 0;
    let mut timings = Vec::new();
    let epoch = std::time::Instant::now();
    let mut previous = 0;
    while position < tokens.len() {
        if cold_set {
            state = graph::DecodeState::default();
        }
        let count = if long {
            APPENDS
                .iter()
                .copied()
                .find(|&end| end > position)
                .unwrap_or(position + 1)
                - position
        } else if position == 0 && prefill > 1 {
            prefill
        } else {
            1
        };
        let chunk = &tokens[position..position + count];
        let mut sinks = Vec::with_capacity(count);
        for i in position..position + count {
            let dest = if sequence && !timed {
                let dir = out.join(format!("p{i:04}"));
                fs::create_dir(&dir).map_err(err)?;
                dir
            } else {
                out.clone()
            };
            sinks.push(Sink {
                ties: vec![],
                position: if cold_set { 0 } else { i },
                prompt_id: if cold_set {
                    format!("token-{}", tokens[i])
                } else {
                    prompt_id.clone()
                },
                compact: compact && !(probe && i == 210),
                capture_state: if long {
                    matches!(i, 32 | 2046 | 2050 | 2082 | 2791..=2799)
                } else {
                    capture_state && !timed
                },
                cancel: false,
                trace_kda0: probe && matches!(i, 148 | 209),
                out: dest,
                files: Default::default(),
                routes: vec![],
                bytes: 0,
            });
        }
        let abi = ffi::verify_abi();
        let wall_start = std::time::Instant::now();
        let opened = abi.and_then(|_| {
            if count > 1 {
                provider::Metal::open_prompt(source, snapshot, &witness, chunk.len())
            } else {
                provider::Metal::open(source, snapshot, &witness)
            }
        });
        let mut device = match opened {
            Err(e) if timed => return Err(keep_timings(&mut sinks[0], &timings, e)),
            opened => opened?,
        };
        let start = std::time::Instant::now();
        device.rows = cache.take();
        if let Some(c) = device.rows.as_mut() {
            c.profile = profile;
        }
        let batch = if count > 1 {
            println!("batched prompt start {count}");
            if long {
                graph::append(&mut device, &mut sinks, chunk, &mut state)
            } else {
                graph::prefill(&mut device, &mut sinks, chunk, &mut state)
            }
        } else {
            graph::decode(&mut device, &mut sinks[0], chunk[0], &mut state).map(|one| vec![one])
        };
        let result = batch.and_then(|rows| {
            if rows.len() != count {
                return Err("incomplete prompt".into());
            }
            let mut ids = Vec::with_capacity(count);
            for ((row, id), sink) in rows.into_iter().zip(&mut sinks) {
                if row.len() != 154880 || sink.routes.len() != 42 {
                    return Err("incomplete diagnostic".into());
                }
                if !timed && (!long || sink.capture_state) {
                    sink.floats("logits.f32", &row)?;
                    sink.file("winner.u32", &(id as u32).to_le_bytes())?;
                }
                ids.push(id);
            }
            Ok(ids)
        });
        let elapsed = start.elapsed().as_nanos() as u64;
        cache = device.rows.take();
        let stages = cache.as_mut().map(|c| c.take_profile());
        let closing = std::time::Instant::now();
        let mut shutdown = false;
        let finished = device.finish_with_closeout(result, |status| shutdown = status.is_ok());
        let close_ns = closing.elapsed().as_nanos() as u64;
        let wall_ns = wall_start.elapsed().as_nanos() as u64;
        let completed = epoch.elapsed().as_nanos() as u64;
        if timed {
            let (ids, receipt) = match &finished {
                Ok((ids, receipt)) => (json!(ids), receipt.clone()),
                Err(_) => (Value::Null, Value::Null),
            };
            let ties: Vec<_> = sinks.iter().flat_map(|s| s.ties.iter()).collect();
            let routes: Vec<_> = sinks.iter().map(|s| &s.routes).collect();
            timings.push(json!({"start":position,"count":count,"winners":ids,"input":chunk,
                "complete_to_complete_ns":completed-previous,"completed_ns":completed,
                "wall_ns":wall_ns,"compute_window_ns":elapsed,"close_ns":close_ns,"stages":stages,
                "prompt_id":prompt_id,"exact_tie_count":ties.len(),"exact_ties":ties,"close":receipt,
                "transport":transport.name(),"routes":routes}));
            if let Err(e) = &finished {
                return Err(keep_timings(&mut sinks[0], &timings, e.clone()));
            }
        }
        previous = completed;
        for (j, sink) in sinks.iter_mut().enumerate().filter(|_| !timed) {
            let mut index = json!({"mode": if cfg!(pulsar_diagnostic) {"diagnostic"} else {"native"}, "exact_tie_count":sink.ties.len(), "exact_ties":sink.ties, "prompt_id":sink.prompt_id,"position":position+j,"input_id":chunk[j],
                "shutdown_ok":shutdown, "complete":finished.is_ok(), "routes":sink.routes,
                "vectors":"little-endian float32 flattened", "files":sink.files});
            if count == 1 {
                index["elapsed_ns"] = json!(elapsed);
            } else {
                index["prefill_rows"] = json!(count);
                if j == 0 {
                    index["batch_elapsed_ns"] = json!(elapsed);
                }
            }
            sink.file("index.json", &serde_json::to_vec(&index).map_err(err)?)?;
        }
        let (ids, receipt) = finished?;
        if count > 1 {
            println!(
                "batched prompt complete {count} ns {elapsed} logical bytes {} reads {}",
                receipt["logical_bytes"], receipt["reads"]
            );
            position += count;
            continue;
        }
        let id = ids[0];
        let sink = &mut sinks[0];
        println!("position {position} winner {id} ns {elapsed}");
        position += 1;
        if greedy && position == tokens.len() {
            let stop = match id {
                154820 | 154827 | 154829 => "terminal",
                _ if position + 1 == prompt_length + limit => "length",
                _ => {
                    tokens.push(id);
                    continue;
                }
            };
            if timed {
                sink.file("timing.json", &serde_json::to_vec(&timings).map_err(err)?)?;
            }
            sink.file(
                "stop.json",
                &serde_json::to_vec(&json!({"reason":stop,"positions":position+1-prompt_length}))
                    .map_err(err)?,
            )?;
        }
    }
    Ok(())
}

#[cfg(pulsar_native_mlx)]
pub fn run() -> R<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.first().is_some_and(|mode| accepts(mode)) {
        return execute(&args);
    }
    Err("expected a sequence, context or timing mode".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn long_context_reduces_only_retained_host_tiles() {
        assert_eq!(cache_payload_bytes(true), 8_589_934_592);
        assert_eq!(cache_payload_bytes(false), 34_359_738_368);
    }
    #[test]
    fn only_the_new_modes_select_the_block_transport() {
        for (mode, base) in [
            ("--timed-block", "--timed"),
            ("--profile-block", "--profile"),
            ("--greedy-block", "--greedy"),
        ] {
            assert!(accepts(mode.as_ref()));
            assert_eq!(split_transport(mode.as_ref()), (base.as_ref(), true));
        }
        for mode in [
            "--decode",
            "--regression",
            "--teacher",
            "--greedy",
            "--timed",
            "--profile",
            "--cutover",
            "--context",
            "--reset-context",
        ] {
            assert!(accepts(mode.as_ref()));
            assert_eq!(split_transport(mode.as_ref()), (mode.as_ref(), false));
        }
        for mode in [
            "",
            "--block",
            "--timed-blocks",
            "--decode-block",
            "--teacher-block",
            "--context-block",
            "--regression-block",
            "--timed-block-block",
        ] {
            assert!(!accepts(mode.as_ref()));
        }
    }
    #[test]
    fn a_failed_timing_run_keeps_its_record_and_first_error() {
        let out = std::env::temp_dir().join(format!("pulsar-glm-timing-{}", std::process::id()));
        fs::create_dir(&out).unwrap();
        let mut sink = Sink {
            out: out.clone(),
            ..Default::default()
        };
        let record = [json!({"exact_ties":[{"layer":30,"position":5}]})];
        let first = keep_timings(&mut sink, &record, "device".into());
        let second = keep_timings(&mut sink, &[], "device".into());
        let kept: Value =
            serde_json::from_slice(&fs::read(out.join("timing.json")).unwrap()).unwrap();
        fs::remove_dir_all(&out).unwrap();
        assert_eq!(first, "device");
        assert_eq!(second, "device | timing record: duplicate/oversized output");
        assert_eq!(kept, json!(record));
    }
    #[test]
    fn context_schedule_includes_every_head_and_eight_single_steps() {
        let mut start = 0;
        for end in APPENDS {
            let n = end - start;
            assert!(if end < 2792 {
                (2..=255).contains(&n)
            } else {
                n == 1
            });
            start = end;
        }
        for length in [33, 2047, 2051, 2083] {
            assert!(APPENDS.contains(&length));
        }
        assert_eq!(start, 2792);
        assert!(context(&json!({"prompt":vec![0;2792]}), false, false).is_err());
    }
    struct ProviderChoice {
        ids: Vec<usize>,
        dc: bool,
    }
    impl graph::Provider for ProviderChoice {
        fn allow_cutoff_ties(&self) -> bool {
            self.dc
        }
        fn partition(&mut self, _: &[f32], k: usize) -> R<Vec<usize>> {
            assert_eq!(k, 8);
            Ok(self.ids.clone())
        }
        fn tensor(&mut self, _: &str) -> R<Vec<f32>> {
            unreachable!()
        }
        fn embedding(&mut self, _: &str, _: usize) -> R<Vec<f32>> {
            unreachable!()
        }
        fn linear(&mut self, _: &str, _: Option<usize>, _: &[f32]) -> R<Vec<f32>> {
            unreachable!()
        }
    }

    #[test]
    fn provider_cutoff_is_preserved_through_recording() {
        let mut p = ProviderChoice {
            ids: vec![12, 2, 0, 1, 9, 4, 5, 3],
            dc: true,
        };
        let mut corrected = vec![0.1; 288];
        corrected[..6].fill(0.8);
        for i in [6, 7, 9, 12] {
            corrected[i] = 0.5;
        }
        let scores = vec![0.25; 288];
        let route = graph::select_route(&mut p, &scores, corrected.clone(), 8).unwrap();
        let mut out = Sink {
            compact: true,
            prompt_id: "fixture".into(),
            position: 21,
            ..Default::default()
        };
        route.record(&mut out, 3).unwrap();
        assert_eq!(out.routes, vec![json!([12, 2, 0, 1, 9, 4, 5, 3])]);
        assert_eq!(
            out.ties,
            vec![json!({"input":"fixture","position":21,"layer":3,
            "tied_ids":[6,7,9,12],"selected_tied":[12,9],"provider_ids":[12,2,0,1,9,4,5,3]})]
        );
        p.dc = false;
        assert!(graph::select_route(&mut p, &scores, corrected.clone(), 8).is_err());
        p.dc = true;
        for id in [2, 13, 288] {
            p.ids[0] = id;
            assert!(graph::select_route(&mut p, &scores, corrected.clone(), 8).is_err());
        }
        p.ids[0] = 12;
        corrected[7] = f32::NAN;
        assert!(graph::select_route(&mut p, &scores, corrected, 8).is_err());
    }
}
