use crate::{ffi, graph, provider};
use mlx_native_affine::fixture::sha256_hex;
use serde_json::{json, Value};
use std::{
    fs,
    io::Write,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Command,
};
type R<T> = Result<T, String>;
fn err(e: impl std::fmt::Display) -> String {
    e.to_string()
}
fn field<'a>(v: &'a Value, k: &str) -> R<&'a str> {
    v[k].as_str()
        .ok_or_else(|| format!("missing admission field {k}"))
}
fn read_json(p: &Path, limit: u64) -> R<Value> {
    let m = p.symlink_metadata().map_err(err)?;
    if !m.is_file() || m.len() > limit {
        return Err("unbounded private JSON".into());
    }
    serde_json::from_slice(&fs::read(p).map_err(err)?).map_err(err)
}
struct Sink {
    #[cfg(pulsar_diagnostic)]
    compact: bool,
    #[cfg(pulsar_diagnostic)]
    capture_state: bool,
    #[cfg(pulsar_diagnostic)]
    trace_kda0: bool,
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
        #[cfg(pulsar_diagnostic)]
        if self.compact
            && !(self.trace_kda0 && l == 0 && n.starts_with("kda."))
            && !(self.capture_state
                && matches!(
                    n,
                    "kda.conv_state"
                        | "kda.recurrent_state"
                        | "mla.latent"
                        | "mla.indexer"
                        | "state.offset"
                ))
        {
            return Ok(());
        }
        self.floats(&format!("{l:02}.{n}.f32"), x)
    }
    fn route(&mut self, l: usize, ids: &[usize], w: &[f32], gap: f32) -> R<()> {
        if l != self.routes.len() + 3
            || ids.len() != 8
            || w.len() != 8
            || !gap.is_finite()
            || gap < 0.
            || (gap == 0. && !cfg!(pulsar_diagnostic))
        {
            return Err("ambiguous or missing route".into());
        }
        #[cfg(pulsar_diagnostic)]
        {
            if self.compact {
                if gap == 0. {
                    self.floats(&format!("{l:02}.route.gap.f32"), &[gap])?;
                }
                self.routes.push(json!(ids));
                return Ok(());
            }
            let words: Vec<_> = ids.iter().flat_map(|k| (*k as u32).to_le_bytes()).collect();
            self.file(&format!("{l:02}.route.ids.u32"), &words)?;
            self.floats(&format!("{l:02}.route.weights.f32"), w)?;
            self.floats(&format!("{l:02}.route.gap.f32"), &[gap])?;
            self.routes.push(json!(l));
            return Ok(());
        }
        #[cfg(not(pulsar_diagnostic))]
        self.routes
            .push(json!({"layer":l,"ids":ids,"weights":w,"cutoff_gap":gap}));
        Ok(())
    }
}
/// Emit one flushed record into the supervisor's native stdout capture. A partial pair
/// cannot support a successful seal. The snapshots cover dyld images only.
fn observe_images(policy: &Value, operation: &str, phase: &str) -> R<Value> {
    if operation.len() != 32
        || !operation
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return Err("invalid observation operation".into());
    }
    let census = crate::native_images::census(policy)?;
    let mut line = serde_json::to_vec(&json!({
        "schema": "studio017-native-image-observation/1",
        "phase": phase,
        "pid": std::process::id(),
        "operation": operation,
        "census": &census,
    }))
    .map_err(err)?;
    line.push(b'\n');
    if line.len() > 256 << 10 {
        return Err("native image observation exceeds byte limit".into());
    }
    let mut stdout = std::io::stdout().lock();
    stdout
        .write_all(&line)
        .and_then(|_| stdout.flush())
        .map_err(err)?;
    Ok(census)
}

/// Diagnostic build only. Use the same engine and witness file writer without
/// entering a historical qualification or consuming a historical admission.
#[cfg(pulsar_diagnostic)]
fn diagnostic(args: &[std::ffi::OsString]) -> R<()> {
    if args.len() != 5 {
        return Err("expected diagnostic input, witness, weights and fresh output".into());
    }
    let isolate = args[0] == "--router-pair";
    let sequence = args[0] != "--diagnostic";
    let cold_set = args[0] == "--regression";
    let greedy = args[0] == "--greedy";
    let teacher = args[0] == "--teacher";
    let compact = cold_set || greedy || teacher;
    let mut limit = 0;
    let mut capture_state = false;
    let mut prefill = 0;
    let mut probe = false;
    let mut tokens: Vec<usize> = if isolate {
        Vec::new()
    } else if greedy || teacher {
        let plan = read_json(Path::new(&args[1]), 64 << 10)?;
        limit = serde_json::from_value(plan["count"].clone()).map_err(err)?;
        capture_state = plan["state"].as_bool().ok_or("state")?;
        let mut prompt: Vec<usize> = serde_json::from_value(plan["prompt"].clone()).map_err(err)?;
        if prompt.is_empty() || !matches!(limit, 32 | 64) || prompt.len() + limit > 2048 {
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
    if (!isolate && tokens.is_empty()) || tokens.len() > 2048 || tokens.iter().any(|t| *t >= 154880)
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
            compact: false,
            capture_state: false,
            trace_kda0: false,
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
    let mut state = graph::DecodeState::serving(prefill);
    let mut cache = sequence.then(provider::RowCache::default);
    let prompt_length = tokens.len();
    let mut position = 0;
    while position < tokens.len() {
        if cold_set {
            state = graph::DecodeState::default();
        }
        let count = if position == 0 && prefill > 1 {
            prefill
        } else {
            1
        };
        let chunk = &tokens[position..position + count];
        let mut sinks = Vec::with_capacity(count);
        for i in position..position + count {
            let dest = if sequence {
                let dir = out.join(format!("p{i:04}"));
                fs::create_dir(&dir).map_err(err)?;
                dir
            } else {
                out.clone()
            };
            sinks.push(Sink {
                compact: compact && !(probe && i == 210),
                capture_state,
                trace_kda0: probe && matches!(i, 148 | 209),
                out: dest,
                files: Default::default(),
                routes: vec![],
                bytes: 0,
            });
        }
        ffi::verify_abi()?;
        let mut device = if count > 1 {
            provider::Metal::open_prompt(source, snapshot, &witness, chunk.len())?
        } else {
            provider::Metal::open(source, snapshot, &witness)?
        };
        let start = std::time::Instant::now();
        device.rows = cache.take();
        let batch = if count > 1 {
            println!("batched prompt start {count}");
            graph::prefill(&mut device, &mut sinks, chunk, &mut state)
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
                sink.floats("logits.f32", &row)?;
                sink.file("winner.u32", &(id as u32).to_le_bytes())?;
                ids.push(id);
            }
            Ok(ids)
        });
        let elapsed = start.elapsed().as_nanos() as u64;
        cache = device.rows.take();
        if let Some(c) = cache.as_mut() {
            println!("row times ns [load, experts, heads, dense] {:?}", c.times);
            c.times = [0; 4];
        }
        let mut shutdown = false;
        let finished = device.finish_with_closeout(result, |status| shutdown = status.is_ok());
        for (j, sink) in sinks.iter_mut().enumerate() {
            let mut index = json!({"mode":"diagnostic","position":position+j,"input_id":chunk[j],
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
        println!("position {position} diagnostic winner {id} ns {elapsed}");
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
            sink.file(
                "stop.json",
                &serde_json::to_vec(&json!({"reason":stop,"positions":position+1-prompt_length}))
                    .map_err(err)?,
            )?;
        }
    }
    Ok(())
}

#[cfg(pulsar_diagnostic)]
pub fn run() -> R<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if args.first().is_some_and(|x| {
        x == "--diagnostic"
            || x == "--router-pair"
            || x == "--decode"
            || x == "--regression"
            || x == "--teacher"
            || x == "--greedy"
    }) {
        return diagnostic(&args);
    }
    Err("diagnostic-only binary".into())
}

#[cfg(not(pulsar_diagnostic))]
pub fn run() -> R<()> {
    let mut a: Vec<_> = std::env::args_os().skip(1).collect();
    // This opt-in selects admission bindings only; the numerical path below is shared.
    let studio019 = a.first().is_some_and(|arg| arg == "--studio019-route-b");
    let studio020 = a
        .first()
        .is_some_and(|arg| arg == "--studio020-stream-reuse");
    if studio019 {
        a.remove(0);
    } else if studio020 {
        a.remove(0);
    }
    if a.len() == 2 && a[0] == "--synthetic-image-census" {
        let policy = read_json(Path::new(&a[1]), 64 << 10)?;
        println!("{}", crate::native_images::census(&policy)?);
        return Ok(());
    }
    if a.len() == 3 && a[0] == "--synthetic-image-observations" {
        let policy = read_json(Path::new(&a[1]), 64 << 10)?;
        let operation = a[2].to_str().ok_or("invalid observation operation")?;
        // No device or payload is opened between the two control observations.
        observe_images(&policy, operation, "before")?;
        observe_images(&policy, operation, "after")?;
        return Ok(());
    }
    if a.len() != 2 {
        return Err("expected stage capability and fresh output directory".into());
    }
    let out = PathBuf::from(&a[1]);
    let cap = PathBuf::from(&a[0]);
    if !cap.is_absolute() || out.canonicalize().map_err(err)? != out {
        return Err("noncanonical stage paths".into());
    }
    let (supervisor_name, supervisor_bytes, gate_name, gate_bytes): (&str, &[u8], &str, &[u8]) =
        if studio019 {
            (
                "studio019_supervise.py",
                include_bytes!("../../../../scripts/research/studio019_supervise.py"),
                "studio019_py_gate.py",
                include_bytes!("../../../../scripts/research/studio019_py_gate.py"),
            )
        } else if studio020 {
            (
                "studio020_supervise.py",
                include_bytes!("../../../../scripts/research/studio020_supervise.py"),
                "studio020_py_gate.py",
                include_bytes!("../../../../scripts/research/studio020_py_gate.py"),
            )
        } else {
            (
                "studio017_supervise.py",
                include_bytes!("../../../../scripts/research/studio017_supervise.py"),
                "studio017_py_gate.py",
                include_bytes!("../../../../scripts/research/studio017_py_gate.py"),
            )
        };
    let verify = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../scripts/research")
        .join(supervisor_name)
        .canonicalize()
        .map_err(err)?;
    if fs::read(&verify).map_err(err)? != supervisor_bytes {
        return Err("supervisor source changed".into());
    }
    let gate = verify.with_file_name(gate_name);
    if fs::read(&gate).map_err(err)? != gate_bytes {
        return Err("Python gate source changed".into());
    }
    let cap_doc = read_json(&cap, 64 << 10)?;
    let py = &cap_doc["python_gate"];
    let parent = cap.parent().ok_or("missing cap parent")?;
    let interpreter = Path::new("/opt/homebrew/bin/python3")
        .canonicalize()
        .map_err(err)?;
    if interpreter != Path::new(field(py, "interpreter")?) {
        return Err("pinned physical interpreter mismatch".into());
    }
    let v = Command::new(interpreter)
        .env_remove("DYLD_LIBRARY_PATH")
        .args(["-I", "-B", "-S", "-X"])
        .arg(format!(
            "pycache_prefix={}",
            parent.join("cache-helper").display()
        ))
        .arg(&gate)
        .arg("helper")
        .arg(field(py, "policy")?)
        .arg(field(py, "sha256")?)
        .arg(parent.join("python-helper.json"))
        .arg(field(&cap_doc, "operation")?)
        .arg(&cap)
        .output()
        .map_err(err)?;
    if !v.status.success() || v.stdout.len() > 32768 {
        return Err(format!(
            "child admission refused: {}",
            String::from_utf8_lossy(&v.stderr)
        ));
    }
    let info: Value = serde_json::from_slice(&v.stdout).map_err(err)?;
    if field(&info, "stage")? != "native"
        || Path::new(field(&info, "output")?) != out
        || out.symlink_metadata().map_err(err)?.mode() & 0o077 != 0
        || out.read_dir().map_err(err)?.next().is_some()
    {
        return Err("stage/output custody".into());
    }
    let policy = &info["native_image_policy"];
    let operation = field(&info, "operation")?;
    observe_images(policy, operation, "before")?;
    let source = Path::new(field(&info, "model_root")?);
    let witness = read_json(Path::new(field(&info, "witnesses")?), 64 << 10)?;
    let orig = read_json(Path::new(field(&info, "input")?), 65536)?;
    if orig["id"] != 154820
        || orig["position"] != 0
        || orig["batch"] != 1
        || orig["max_new_tokens"] != 1
        || orig["sampling"] != false
        || orig["empty_state"] != true
    {
        return Err("wrong frozen input".into());
    }
    ffi::verify_abi()?;
    let mut device = provider::Metal::open(
        source,
        "a2b1a6822bf21b8459952e1a0124d00b44f8008167c09f3dbf5099eb4d98deea",
        &witness,
    )?;
    let mut w = Sink {
        out: out.clone(),
        files: Default::default(),
        routes: vec![],
        bytes: 0,
    };
    let forward = graph::forward(&mut device, &mut w, 154820);
    let ((logits, id), cleanup) = device.finish_after(forward)?;
    let after = observe_images(policy, operation, "after")?;
    let observed = after["noncache_images"]
        .as_object()
        .ok_or("missing observed images")?;
    let program = field(policy, "program")?;
    let mut library_names = std::collections::BTreeSet::new();
    for image in observed.keys().filter(|image| image.as_str() != program) {
        let name = Path::new(image)
            .file_name()
            .and_then(|n| n.to_str())
            .ok_or("image basename")?;
        library_names.insert(name);
    }
    if logits.len() != 154880 || w.routes.len() != 42 {
        return Err("incomplete full model".into());
    }
    w.floats("logits.f32", &logits)?;
    let runner =
        (0..logits.len())
            .filter(|i| *i != id)
            .fold(if id == 0 { 1 } else { 0 }, |j, i| {
                if logits[i] > logits[j] {
                    i
                } else {
                    j
                }
            });
    let report = json!({"schema":"studio017-native/1","layer_count":45,"position":0,"generated_token_count":1,"input_id":154820,"token_id":id,"runner_up":runner,"margin":logits[id] as f64-logits[runner] as f64,"routes":w.routes,"files":w.files,"native":cleanup,"libraries":library_names});
    w.file("report.json", &serde_json::to_vec(&report).map_err(err)?)?;
    fs::File::open(out)
        .and_then(|f| f.sync_all())
        .map_err(err)?;
    Ok(())
}
