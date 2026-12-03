use crate::application_builder::{ApplicationBuildResult, BuildPhase};
use serde_json::Value;
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Seek, SeekFrom, Write};
#[cfg(target_os = "linux")]
use std::os::unix::process::CommandExt;
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
use tauri::ipc::Channel;

#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;

const DEFAULT_PROCESS_TIMEOUT: Duration = Duration::from_secs(720);
const PER_CONTAINER_CLEANUP_DEADLINE: Duration = Duration::from_secs(20);

/// Compute the total Python Builder deadline from config/application_generation/coding_agent.json.
fn builder_process_timeout(root: &Path) -> Duration {
    let cfg_path = root.join("config/application_generation/coding_agent.json");
    let Ok(raw) = fs::read_to_string(cfg_path) else {
        return DEFAULT_PROCESS_TIMEOUT;
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
        return DEFAULT_PROCESS_TIMEOUT;
    };
    let seconds = parsed
        .get("seconds")
        .and_then(Value::as_u64)
        .unwrap_or(600)
        .clamp(30, 1200);
    let repairs = parsed
        .get("max_repair_attempts")
        .and_then(Value::as_u64)
        .unwrap_or(1)
        .min(3);
    let attempts = repairs + 1;
    // Per attempt: coding-agent seconds + 45s adapter/Podman cleanup + 60s sandbox/browser verification
    Duration::from_secs(attempts * (seconds + 105))
}

/// Requirement analysis runs in the same Builder process before generation,
/// so its whole configured budget (every attempt at the model timeout plus
/// the waits between attempts) is added to the Builder deadline.
/// Disabled or unreadable configuration adds nothing; the Python Builder
/// itself refuses an invalid configuration.
fn requirement_analysis_timeout(root: &Path) -> Duration {
    let cfg_path = root.join("config/application_generation/requirement_analysis.json");
    let Ok(raw) = fs::read_to_string(cfg_path) else {
        return Duration::ZERO;
    };
    let Ok(parsed) = serde_json::from_str::<Value>(&raw) else {
        return Duration::ZERO;
    };
    if parsed.get("enabled").and_then(Value::as_bool) != Some(true) {
        return Duration::ZERO;
    }
    let timeout = parsed
        .get("request")
        .and_then(|request| request.get("timeout_seconds"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let retry = parsed.get("retry");
    let attempts = retry
        .and_then(|retry| retry.get("max_attempts"))
        .and_then(Value::as_u64)
        .unwrap_or(1)
        .max(1);
    let delay = retry
        .and_then(|retry| retry.get("delay_seconds"))
        .and_then(Value::as_u64)
        .unwrap_or(0);
    let seconds = timeout
        .saturating_mul(attempts)
        .saturating_add(delay.saturating_mul(attempts - 1))
        .min(1200);
    Duration::from_secs(seconds)
}
const OUTPUT_LIMIT: u64 = 1024 * 1024;
const DIAGNOSTIC_LIMIT: usize = 2000;
const REQUEST_LIMIT: usize = 20_000;

fn phase(id: &str, label: &str, status: &str, detail: &str) -> BuildPhase {
    BuildPhase {
        id: id.to_owned(),
        label: label.to_owned(),
        status: status.to_owned(),
        detail: detail.to_owned(),
    }
}

fn tail(text: &str) -> String {
    let count = text.chars().count();
    if count <= DIAGNOSTIC_LIMIT {
        return text.trim().to_owned();
    }
    text.chars()
        .skip(count - DIAGNOSTIC_LIMIT)
        .collect::<String>()
        .trim()
        .to_owned()
}

/// Human-readable failure reason, including the sandbox's own diagnostics.
fn failure_reason(payload: &Value) -> String {
    let mut reason = payload
        .get("error")
        .and_then(Value::as_str)
        .or_else(|| payload.get("message").and_then(Value::as_str))
        .unwrap_or("Python Builder execution failed.")
        .to_owned();

    if let Some(verification) = payload.get("verification") {
        for key in ["sandbox_error", "stderr", "stdout"] {
            if let Some(text) = verification.get(key).and_then(Value::as_str) {
                if !text.trim().is_empty() {
                    reason.push_str(&format!("\n{key}: {}", tail(text)));
                    break;
                }
            }
        }
    }
    reason
}

fn valid_root(root: &Path) -> bool {
    root.join("engine/application_generation/builder.py")
        .is_file()
        && root
            .join("config/application_generation/routes.json")
            .is_file()
        && root.join("venv/bin/python").is_file()
}

fn builder_root() -> Result<PathBuf, String> {
    for key in ["DATA_PLATFORM_ROOT", "APPLICATION_ROOT"] {
        if let Ok(value) = std::env::var(key) {
            if !value.trim().is_empty() {
                let candidate = PathBuf::from(value.trim());
                if valid_root(&candidate) {
                    return candidate.canonicalize().map_err(|e| e.to_string());
                }
            }
        }
    }

    if let Ok(home) = std::env::var("HOME") {
        let candidate = PathBuf::from(home).join("Data-Platform");
        if valid_root(&candidate) {
            return candidate.canonicalize().map_err(|e| e.to_string());
        }
    }

    if let Ok(mut candidate) = std::env::current_dir() {
        loop {
            if valid_root(&candidate) {
                return candidate.canonicalize().map_err(|e| e.to_string());
            }
            if !candidate.pop() {
                break;
            }
        }
    }
    Err("DataWorc Python Builder root was not found.".into())
}

fn new_capture_file(path: &Path) -> Result<File, String> {
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    options.mode(0o600);
    options.open(path).map_err(|e| e.to_string())
}

fn read_limited(path: &Path) -> Result<String, String> {
    let file = File::open(path).map_err(|e| e.to_string())?;
    let mut bytes = Vec::new();
    file.take(OUTPUT_LIMIT + 1)
        .read_to_end(&mut bytes)
        .map_err(|e| e.to_string())?;
    if bytes.len() as u64 > OUTPUT_LIMIT {
        return Err("Python Builder output exceeded 1 MiB.".into());
    }
    String::from_utf8(bytes).map_err(|e| e.to_string())
}

fn call_python(root: &Path, request: &str) -> Result<Value, String> {
    call_python_stream(root, request, None)
}

const EVENT_PREFIX: &[u8] = b"DATAWORC_BUILD_EVENT:";
const MAX_EVENT_LINE: usize = 64 * 1024;

/// Read only the newly appended bytes from Python's stderr file.
fn forward_progress(
    path: &Path,
    cursor: &mut u64,
    pending: &mut Vec<u8>,
    last_sequence: &mut u64,
    session: &str,
    channel: &Channel<Value>,
) -> Result<(), String> {
    let length = fs::metadata(path)
        .map_err(|e| format!("Progress file unavailable: {e}"))?
        .len();

    if length > OUTPUT_LIMIT || length < *cursor {
        return Err("Builder diagnostics exceeded limit or were truncated".into());
    }

    if length == *cursor {
        return Ok(());
    }

    let mut file = File::open(path).map_err(|e| e.to_string())?;

    file.seek(SeekFrom::Start(*cursor))
        .map_err(|e| e.to_string())?;

    let mut chunk = vec![0u8; ((length - *cursor).min(65536)) as usize];

    let count = file.read(&mut chunk).map_err(|e| e.to_string())?;

    if count == 0 {
        return Err("Builder progress stream made no forward progress".into());
    }

    *cursor += count as u64;
    pending.extend_from_slice(&chunk[..count]);

    while let Some(index) = pending.iter().position(|byte| *byte == b'\n') {
        let line: Vec<u8> = pending.drain(..=index).collect();
        let trimmed = &line[..line.len() - 1];

        if !trimmed.starts_with(EVENT_PREFIX) {
            continue;
        }

        let event: Value = serde_json::from_slice(&trimmed[EVENT_PREFIX.len()..])
            .map_err(|e| format!("Malformed Builder progress: {e}"))?;

        let sequence = event
            .get("sequence")
            .and_then(Value::as_u64)
            .ok_or("Builder event sequence missing")?;

        if event.get("session_id").and_then(Value::as_str) != Some(session)
            || sequence != *last_sequence + 1
            || event.get("kind").and_then(Value::as_str).is_none()
            || !event.get("details").is_some_and(Value::is_object)
        {
            return Err("Builder event session, schema or sequence mismatch".into());
        }

        *last_sequence = sequence;

        channel
            .send(event)
            .map_err(|e| format!("Builder progress delivery failed: {e}"))?;
    }

    if pending.len() > MAX_EVENT_LINE {
        return Err("Builder produced an oversized event line".into());
    }

    Ok(())
}

#[cfg(target_os = "linux")]
fn terminate_builder_group(child: &mut std::process::Child) {
    let group_id = match i32::try_from(child.id()) {
        Ok(id) if id > 0 => id,
        _ => {
            let _ = child.kill();
            let _ = child.wait();
            return;
        }
    };

    unsafe {
        libc::kill(-group_id, libc::SIGTERM);
    }

    let deadline = Instant::now() + Duration::from_secs(3);

    while Instant::now() < deadline {
        let exists = unsafe { libc::kill(-group_id, 0) };

        if exists != 0 {
            break;
        }

        thread::sleep(Duration::from_millis(50));
    }

    unsafe {
        libc::kill(-group_id, libc::SIGKILL);
    }

    let _ = child.wait();
}

#[cfg(not(target_os = "linux"))]
fn terminate_builder_group(child: &mut std::process::Child) {
    let _ = child.kill();
    let _ = child.wait();
}

fn valid_registry_token(value: &str, prefix: Option<&str>) -> bool {
    if value.is_empty() || value.len() > 128 {
        return false;
    }
    if let Some(p) = prefix {
        if !value.starts_with(p) {
            return false;
        }
    }
    value
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn run_podman_bounded(args: &[&str], deadline: Instant) -> Result<(Option<i32>, String, u128), String> {
    let step_started = Instant::now();
    let mut child = Command::new("podman")
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("Could not start podman {:?}: {e}", args.first()))?;

    loop {
        match child.try_wait() {
            Ok(Some(_)) => {
                let output = child
                    .wait_with_output()
                    .map_err(|e| format!("Failed collecting podman output: {e}"))?;
                return Ok((
                    output.status.code(),
                    String::from_utf8_lossy(&output.stdout).trim().to_owned(),
                    step_started.elapsed().as_millis(),
                ));
            }
            Ok(None) => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(format!(
                        "Bounded podman command timed out after {}ms: {:?}",
                        step_started.elapsed().as_millis(),
                        args
                    ));
                }
                thread::sleep(Duration::from_millis(40));
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("Failed waiting on podman command: {e}"));
            }
        }
    }
}

fn podman_container_absent_bounded(name: &str, deadline: Instant) -> Result<(bool, u128), String> {
    let (code, _, elapsed_ms) = run_podman_bounded(&["container", "exists", name], deadline)?;
    match code {
        Some(0) => Ok((false, elapsed_ms)),
        Some(1) => Ok((true, elapsed_ms)),
        other => Err(format!("Podman existence probe returned {other:?} for {name} in {elapsed_ms}ms")),
    }
}

fn verify_no_unregistered_build_containers(expected_build_id: &str, deadline: Instant) -> Result<(), String> {
    if !valid_registry_token(expected_build_id, None) {
        return Err(format!("Invalid build_id for container verification: {expected_build_id}"));
    }
    let filter = format!("label=dataworc.build_id={expected_build_id}");
    let (code, stdout, elapsed_ms) = run_podman_bounded(&["ps", "-aq", "--filter", &filter], deadline)?;
    if code != Some(0) {
        return Err(format!(
            "Could not verify absence of build containers for {expected_build_id} (exit {code:?}, {elapsed_ms}ms)"
        ));
    }
    let lingering: Vec<&str> = stdout
        .lines()
        .map(str::trim)
        .filter(|l| !l.is_empty())
        .collect();
    if !lingering.is_empty() {
        return Err(format!(
            "Found {} unregistered container(s) carrying build_id {expected_build_id} ({elapsed_ms}ms): {}",
            lingering.len(),
            lingering.join(",")
        ));
    }
    Ok(())
}

fn verify_container_labels_bounded(
    name: &str,
    expected_build_id: &str,
    expected_execution_id: &str,
    deadline: Instant,
) -> Result<u128, String> {
    let (code, stdout, elapsed_ms) = run_podman_bounded(
        &[
            "inspect",
            "--format",
            r#"{{index .Config.Labels "dataworc.build_id"}}|{{index .Config.Labels "dataworc.execution_id"}}"#,
            name,
        ],
        deadline,
    )?;
    if code != Some(0) {
        return Err(format!("Could not inspect labels for container {name} ({elapsed_ms}ms)"));
    }
    let expected = format!("{expected_build_id}|{expected_execution_id}");
    if stdout != expected {
        return Err(format!(
            "Container {name} label mismatch: expected {expected}, found {stdout} ({elapsed_ms}ms)"
        ));
    }
    Ok(elapsed_ms)
}

fn remove_owned_container_bounded(
    name: &str,
    expected_build_id: &str,
    expected_execution_id: &str,
    deadline: Instant,
) -> Result<(), String> {
    if !valid_registry_token(name, Some("dataworc-aider-"))
        || !valid_registry_token(expected_build_id, None)
        || !valid_registry_token(expected_execution_id, None)
    {
        return Err(format!("Refusing invalid registered identity for container: {name}"));
    }
    let (absent_initial, probe_ms) = podman_container_absent_bounded(name, deadline)?;
    if absent_initial {
        return Ok(());
    }
    let inspect_ms = verify_container_labels_bounded(name, expected_build_id, expected_execution_id, deadline)?;
    let (_, _, rm_ms) = run_podman_bounded(&["rm", "--force", name], deadline)?;

    while Instant::now() < deadline {
        let (absent, verify_ms) = podman_container_absent_bounded(name, deadline)?;
        if absent {
            eprintln!(
                "PODMAN_CLEANUP_TIMING container={name} initial_probe_ms={probe_ms} inspect_ms={inspect_ms} rm_ms={rm_ms} verify_ms={verify_ms}"
            );
            return Ok(());
        }
        thread::sleep(Duration::from_millis(50));
    }
    let (absent_final, verify_ms) = podman_container_absent_bounded(name, deadline)?;
    if absent_final {
        eprintln!(
            "PODMAN_CLEANUP_TIMING container={name} initial_probe_ms={probe_ms} inspect_ms={inspect_ms} rm_ms={rm_ms} verify_ms={verify_ms}"
        );
        return Ok(());
    }
    Err(format!(
        "Registered container {name} survived bounded cleanup (initial_probe_ms={probe_ms}, inspect_ms={inspect_ms}, rm_ms={rm_ms}, verify_ms={verify_ms})"
    ))
}

fn read_registry_nofollow(registry_path: &Path) -> Result<String, String> {
    let meta = fs::symlink_metadata(registry_path)
        .map_err(|e| format!("Could not stat execution registry {}: {e}", registry_path.display()))?;
    if meta.file_type().is_symlink() || !meta.is_file() {
        return Err("Refusing non-regular or symlink execution registry".into());
    }
    let mut opts = OpenOptions::new();
    opts.read(true);
    #[cfg(unix)]
    opts.custom_flags(libc::O_NOFOLLOW);
    let mut file = opts
        .open(registry_path)
        .map_err(|e| format!("Could not open execution registry: {e}"))?;
    let mut raw = String::new();
    file.read_to_string(&mut raw)
        .map_err(|e| format!("Could not read execution registry: {e}"))?;
    Ok(raw)
}

fn cleanup_registered_containers(registry_path: &Path, expected_build_id: &str) -> Result<usize, String> {
    let raw = read_registry_nofollow(registry_path)?;
    if raw.trim().is_empty() {
        let verify_deadline = Instant::now() + PER_CONTAINER_CLEANUP_DEADLINE;
        verify_no_unregistered_build_containers(expected_build_id, verify_deadline)?;
        return Ok(0);
    }
    let mut cleaned = 0usize;
    let mut errors: Vec<String> = Vec::new();

    for line in raw.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let entry: Value = match serde_json::from_str(trimmed) {
            Ok(val) => val,
            Err(e) => {
                errors.push(format!("Corrupt registry line: {e}"));
                continue;
            }
        };
        let build_id = entry.get("build_id").and_then(Value::as_str).unwrap_or("");
        if build_id != expected_build_id {
            errors.push(format!("Registry build_id mismatch: {build_id}"));
            continue;
        }
        let execution_id = entry
            .get("execution_id")
            .and_then(Value::as_str)
            .unwrap_or("");
        let container_name = entry
            .get("container_name")
            .and_then(Value::as_str)
            .unwrap_or("");
        let item_deadline = Instant::now() + PER_CONTAINER_CLEANUP_DEADLINE;
        match remove_owned_container_bounded(container_name, expected_build_id, execution_id, item_deadline) {
            Ok(()) => cleaned += 1,
            Err(err) => errors.push(err),
        }
    }

    let final_verify_deadline = Instant::now() + PER_CONTAINER_CLEANUP_DEADLINE;
    if let Err(err) = verify_no_unregistered_build_containers(expected_build_id, final_verify_deadline) {
        errors.push(err);
    }

    if errors.is_empty() {
        Ok(cleaned)
    } else {
        Err(errors.join("; "))
    }
}

fn cancel_builder_execution(
    child: &mut std::process::Child,
    registry_path: &Path,
    expected_build_id: &str,
) -> Result<usize, String> {
    terminate_builder_group(child);
    cleanup_registered_containers(registry_path, expected_build_id)
}

fn combine_error_with_cleanup(primary: String, cleanup: Result<usize, String>, registry_path: &Path) -> String {
    match cleanup {
        Ok(_) => primary,
        Err(cleanup_err) => format!(
            "{primary} (cleanup error: {cleanup_err}; registry retained at {})",
            registry_path.display()
        ),
    }
}

fn call_python_stream(
    root: &Path,
    request: &str,
    stream: Option<(&str, &Channel<Value>)>,
) -> Result<Value, String> {
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_err(|e| e.to_string())?
        .as_nanos();
    let basename = format!("dataworc-6b3-{}-{stamp}", std::process::id());
    let build_id = format!("build-{}-{stamp}", std::process::id());
    let stdout_path = std::env::temp_dir().join(format!("{basename}.stdout"));
    let stderr_path = std::env::temp_dir().join(format!("{basename}.stderr"));
    let request_path = std::env::temp_dir().join(format!("{basename}.request"));
    let registry_path = std::env::temp_dir().join(format!("{basename}.registry.jsonl"));

    let result = (|| -> Result<Value, String> {
        let stdout = new_capture_file(&stdout_path)?;
        let stderr = new_capture_file(&stderr_path)?;
        // Store the request in a private 0600 temporary file before spawn.
        // Never put user requirements in argv or block on a child stdin pipe.
        // This file is removed in all normal success and failure outcomes.
        let mut request_file = new_capture_file(&request_path)?;
        request_file
            .write_all(request.as_bytes())
            .map_err(|e| format!("Could not write Builder request: {e}"))?;
        request_file
            .sync_all()
            .map_err(|e| format!("Could not flush Builder request: {e}"))?;
        drop(request_file);
        let registry_file = new_capture_file(&registry_path)?;
        drop(registry_file);

        let process_timeout =
            builder_process_timeout(root) + requirement_analysis_timeout(root);
        let started = Instant::now();
        let mut command = Command::new(root.join("venv/bin/python"));

        command
            .current_dir(root)
            .env("PYTHONPATH", root)
            .env("PYTHONUNBUFFERED", "1")
            .env("DATAWORC_BUILD_ID", &build_id)
            .env("DATAWORC_EXECUTION_REGISTRY", &registry_path)
            .env(
                "DATAWORC_BUILD_SESSION_ID",
                stream.map(|(id, _)| id).unwrap_or(""),
            )
            .arg("-m")
            .arg("engine.application_generation.builder")
            .arg("--project-root")
            .arg(root)
            .arg("--request-file")
            .arg(&request_path)
            .stdin(Stdio::null())
            .stdout(Stdio::from(stdout))
            .stderr(Stdio::from(stderr));

        #[cfg(target_os = "linux")]
        command.process_group(0);

        let mut child = command
            .spawn()
            .map_err(|e| format!("Could not start Python Builder: {e}"))?;

        let mut cursor = 0u64;
        let mut pending = Vec::new();
        let mut last_sequence = 0u64;

        let status = loop {
            if let Some((id, channel)) = stream {
                if let Err(error) = forward_progress(
                    &stderr_path,
                    &mut cursor,
                    &mut pending,
                    &mut last_sequence,
                    id,
                    channel,
                ) {
                    let cleanup = cancel_builder_execution(&mut child, &registry_path, &build_id);
                    return Err(combine_error_with_cleanup(error, cleanup, &registry_path));
                }
            }

            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    let oversized = [&stdout_path, &stderr_path].iter().any(|p| {
                        fs::metadata(p)
                            .map(|m| m.len() > OUTPUT_LIMIT)
                            .unwrap_or(false)
                    });
                    if oversized || started.elapsed() >= process_timeout {
                        let cleanup = cancel_builder_execution(&mut child, &registry_path, &build_id);
                        let primary = if oversized {
                            "Python Builder output exceeded its limit.".into()
                        } else {
                            "Python Builder timed out.".into()
                        };
                        return Err(combine_error_with_cleanup(primary, cleanup, &registry_path));
                    }
                    thread::sleep(Duration::from_millis(100));
                }
                Err(e) => {
                    let cleanup = cancel_builder_execution(&mut child, &registry_path, &build_id);
                    return Err(combine_error_with_cleanup(
                        format!("Could not monitor Python Builder: {e}"),
                        cleanup,
                        &registry_path,
                    ));
                }
            }
        };

        if let Some((id, channel)) = stream {
            // Flush the remaining events after Python exits.
            while cursor < fs::metadata(&stderr_path).map_err(|e| e.to_string())?.len() {
                forward_progress(
                    &stderr_path,
                    &mut cursor,
                    &mut pending,
                    &mut last_sequence,
                    id,
                    channel,
                )?;
            }
        }

        let stdout = read_limited(&stdout_path)?;
        let stderr = read_limited(&stderr_path)?;
        let payload: Value = serde_json::from_str(stdout.trim())
            .map_err(|e| format!("Invalid Python Builder JSON: {e}\n{}", tail(&stderr)))?;
        if !status.success() {
            return Err(failure_reason(&payload));
        }
        Ok(payload)
    })();

    let registry_cleanup = cleanup_registered_containers(&registry_path, &build_id);
    let _ = fs::remove_file(&stdout_path);
    let _ = fs::remove_file(&stderr_path);
    let _ = fs::remove_file(&request_path);
    if registry_cleanup.is_ok() {
        let _ = fs::remove_file(&registry_path);
    }
    match (result, registry_cleanup) {
        (Ok(payload), Ok(_)) => Ok(payload),
        (Ok(_), Err(cleanup_err)) => Err(format!(
            "Container cleanup verification failed: {cleanup_err}; registry retained at {}",
            registry_path.display()
        )),
        (Err(build_err), Ok(_)) => Err(build_err),
        (Err(build_err), Err(cleanup_err)) => Err(format!(
            "{build_err} (cleanup error: {cleanup_err}; registry retained at {})",
            registry_path.display()
        )),
    }
}

fn required<'a>(value: &'a Value, key: &str) -> Result<&'a str, String> {
    value
        .get(key)
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| format!("Python Builder response missing {key}."))
}

/// The sandbox image identity, accepting either field name.
fn image_identity(verification: &Value) -> Result<&str, String> {
    let image = verification
        .get("image_id")
        .or_else(|| verification.get("image"))
        .and_then(Value::as_str)
        .ok_or("Sandbox image identity is missing.")?;
    let digest = image.strip_prefix("sha256:").unwrap_or("");
    if digest.len() != 64 || !digest.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err("Sandbox image identity is invalid.".into());
    }
    Ok(image)
}

fn verified_result(root: &Path, output: &Value) -> Result<ApplicationBuildResult, String> {
    if output.get("success").and_then(Value::as_bool) != Some(true) {
        return Err(failure_reason(output));
    }
    if output.get("evidence_verified").and_then(Value::as_bool) != Some(true) {
        return Err("Validation evidence was not read back and verified.".into());
    }

    let verification = output
        .get("verification")
        .ok_or("Missing sandbox verification result.")?;
    let stage = required(verification, "stage")?;
    if !matches!(stage, "compile" | "test")
        || verification.get("success").and_then(Value::as_bool) != Some(true)
        || verification.get("exit_code").and_then(Value::as_i64) != Some(0)
        || verification.get("runtime_kind").and_then(Value::as_str) != Some("gvisor")
        || verification.get("isolation_class").and_then(Value::as_str) != Some("kernel_emulation")
        || verification.get("timed_out").and_then(Value::as_bool) != Some(false)
    {
        return Err("Required gVisor source validation did not pass.".into());
    }
    required(verification, "execution_id")?;
    image_identity(verification)?;

    let managed_root = root
        .join("var/application-generation")
        .canonicalize()
        .map_err(|e| format!("Managed workspace unavailable: {e}"))?;
    let workspace = PathBuf::from(required(output, "project_path")?)
        .canonicalize()
        .map_err(|e| format!("Project directory unavailable: {e}"))?;
    if workspace.parent() != Some(managed_root.as_path()) || !workspace.is_dir() {
        return Err("Builder returned an unmanaged workspace.".into());
    }

    let application_id = required(output, "application_id")?;
    if workspace.file_name().and_then(|x| x.to_str()) != Some(application_id) {
        return Err("Application ID and workspace do not match.".into());
    }

    let evidence_file = PathBuf::from(required(output, "evidence_path")?)
        .canonicalize()
        .map_err(|e| format!("Validation evidence unavailable: {e}"))?;
    if evidence_file.parent() != Some(managed_root.as_path())
        || evidence_file.file_name().and_then(|n| n.to_str())
            != Some(format!(".{application_id}.evidence.json").as_str())
        || !evidence_file.is_file()
    {
        return Err("Validation evidence path is invalid.".into());
    }

    let template_id = required(output, "template_id")?;
    let metadata_path = workspace.join("generation.json");
    let metadata: Value = serde_json::from_str(&read_limited(&metadata_path)?)
        .map_err(|e| format!("Generated project metadata invalid: {e}"))?;
    if metadata.get("application_id").and_then(Value::as_str) != Some(application_id)
        || metadata.get("template_id").and_then(Value::as_str) != Some(template_id)
    {
        return Err("Generated metadata and Builder response do not match.".into());
    }

    let entries = output
        .get("files")
        .and_then(Value::as_array)
        .filter(|values| !values.is_empty())
        .ok_or("Builder generated no application files.")?;
    let mut files = Vec::new();
    for item in entries {
        let name = item.as_str().ok_or("Invalid generated-file entry.")?;
        let relative = Path::new(name);
        if name.contains('\\')
            || relative.is_absolute()
            || !relative
                .components()
                .all(|part| matches!(part, Component::Normal(_)))
        {
            return Err("Unsafe generated-file path.".into());
        }
        let absolute = workspace
            .join(relative)
            .canonicalize()
            .map_err(|e| format!("Generated file unavailable: {e}"))?;
        if !absolute.starts_with(&workspace) || !absolute.is_file() {
            return Err("Generated file escapes its workspace.".into());
        }
        files.push(name.to_owned());
    }

    let validation_output = verification
        .get("stdout")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_owned();

    let (functional_phase, summary_message, test_output) = if let Some(func_ver) =
        output.get("functional_verification")
    {
        let func_exec_id = required(func_ver, "execution_id")?;
        if func_ver.get("success").and_then(Value::as_bool) != Some(true)
            || func_ver.get("dom_mutated").and_then(Value::as_bool) != Some(true)
        {
            return Err("Headless browser functional verification did not pass.".into());
        }
        let exercised = func_ver
            .get("controls_exercised")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        let discovered = func_ver
            .get("controls_discovered")
            .and_then(Value::as_u64)
            .unwrap_or(0);
        (
                phase(
                    "functional-testing",
                    "Functional testing",
                    "success",
                    &format!(
                        "Verified in headless Chromium ({exercised}/{discovered} controls exercised, DOM mutated, 0 JS errors)."
                    ),
                ),
                "Project files generated, gVisor source validation passed, and headless Chromium functional testing verified.".to_owned(),
                format!("functional_test_execution_id={func_exec_id} controls_exercised={exercised} dom_mutated=true"),
            )
    } else {
        (
                phase(
                    "functional-testing",
                    "Functional testing",
                    "pending",
                    "Application behavior has not yet been verified.",
                ),
                "Project files generated and source validation passed in gVisor. Functional testing remains pending.".to_owned(),
                String::new(),
            )
    };

    Ok(ApplicationBuildResult {
        success: true,
        project_name: required(output, "project_name")?.to_owned(),
        project_path: workspace.to_string_lossy().into_owned(),
        application_type: required(output, "application_type")?.to_owned(),
        files,
        message: summary_message,
        phases: vec![
            phase("planning", "Planning", "success", &format!("Selected registered template: {template_id}")),
            phase("generation", "Generation", "success", "Generated files and project metadata verified."),
            phase("source-validation", "Source validation", "success", "Source validation passed in gVisor; validation evidence was recorded and read back."),
            functional_phase,
            phase("security", "Security", "pending", "Dedicated security scanning has not yet been verified."),
            phase("preview", "Preview", "pending", "Application preview has not yet been verified."),
        ],
        build_output: validation_output,
        test_output,
        preview_path: None,
    })
}

#[tauri::command]
pub async fn start_application_build_bridge(
    request: String,
) -> Result<ApplicationBuildResult, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let trimmed = request.trim();
        if trimmed.is_empty() || trimmed.len() > REQUEST_LIMIT {
            return Err("Provide an application description of at most 20,000 bytes.".into());
        }
        let root = builder_root()?;
        let output = call_python(&root, trimmed)?;
        verified_result(&root, &output)
    })
    .await
    .map_err(|e| format!("Application Builder task failed: {e}"))?
}

/// Stream persisted Python milestones to the invoking frontend.
/// Rust independently verifies the final Builder result.
#[tauri::command]
pub async fn start_application_build_stream(
    request: String,
    session_id: String,
    on_event: Channel<Value>,
) -> Result<ApplicationBuildResult, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let trimmed = request.trim();

        if trimmed.is_empty() || trimmed.len() > REQUEST_LIMIT {
            return Err("Invalid application request length".into());
        }

        if session_id.is_empty()
            || session_id.len() > 128
            || !session_id
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-')
        {
            return Err("Invalid Builder session ID".into());
        }

        let root = builder_root()?;

        let output = call_python_stream(&root, trimmed, Some((&session_id, &on_event)))?;

        verified_result(&root, &output)
    })
    .await
    .map_err(|e| format!("Builder worker failed: {e}"))?
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const IMAGE: &str = "sha256:1484ad8a85261f4259a332991bf4425945e2750e8e22e113eb07eccbad203698";

    #[test]
    fn builder_deadline_includes_requirement_analysis_time() {
        let root = std::env::temp_dir().join(format!(
            "dataworc-deadline-{}-{}",
            std::process::id(),
            SystemTime::now().duration_since(UNIX_EPOCH).unwrap().as_nanos()
        ));
        let config = root.join("config/application_generation");
        fs::create_dir_all(&config).unwrap();
        let analysis = config.join("requirement_analysis.json");
        assert_eq!(requirement_analysis_timeout(&root), Duration::ZERO);
        fs::write(&analysis, r#"{"enabled": true, "request": {"timeout_seconds": 600}}"#).unwrap();
        assert_eq!(requirement_analysis_timeout(&root), Duration::from_secs(600));
        fs::write(
            &analysis,
            r#"{"enabled": true, "request": {"timeout_seconds": 540}, "retry": {"max_attempts": 2, "delay_seconds": 15}}"#,
        )
        .unwrap();
        assert_eq!(requirement_analysis_timeout(&root), Duration::from_secs(540 * 2 + 15));
        fs::write(&analysis, r#"{"enabled": true, "request": {"timeout_seconds": 99999}}"#).unwrap();
        assert_eq!(requirement_analysis_timeout(&root), Duration::from_secs(1200));
        fs::write(&analysis, r#"{"enabled": false, "request": {"timeout_seconds": 600}}"#).unwrap();
        assert_eq!(requirement_analysis_timeout(&root), Duration::ZERO);
        fs::write(&analysis, "not json").unwrap();
        assert_eq!(requirement_analysis_timeout(&root), Duration::ZERO);
        fs::remove_dir_all(&root).unwrap();
    }

    fn passing_verification() -> Value {
        json!({
            "stage": "compile",
            "success": true,
            "exit_code": 0,
            "runtime_kind": "gvisor",
            "isolation_class": "kernel_emulation",
            "timed_out": false,
            "execution_id": "exec-1",
            "image": IMAGE,
            "stdout": "",
        })
    }

    fn output_with(verification: Value) -> Value {
        json!({
            "success": true,
            "evidence_verified": true,
            "verification": verification,
        })
    }

    fn rejection(output: &Value) -> String {
        match verified_result(Path::new("/nonexistent-dataworc-root"), output) {
            Ok(_) => panic!("bridge accepted an output it must reject"),
            Err(reason) => reason,
        }
    }

    #[test]
    fn failed_build_reports_sandbox_diagnostics() {
        let output = json!({
            "success": false,
            "error": "Source validation failed.",
            "verification": {"stderr": "SyntaxError: invalid syntax (main.py, line 3)"},
        });
        let reason = rejection(&output);
        assert!(reason.contains("Source validation failed."));
        assert!(reason.contains("SyntaxError"));
    }

    #[test]
    fn unverified_evidence_is_rejected() {
        let mut output = output_with(passing_verification());
        output["evidence_verified"] = json!(false);
        assert!(rejection(&output).contains("evidence"));
    }

    #[test]
    fn non_gvisor_runtime_is_rejected() {
        // Each field is checked on its own, so one check cannot mask another.
        let mut runtime = passing_verification();
        runtime["runtime_kind"] = json!("podman");
        assert!(rejection(&output_with(runtime)).contains("gVisor"));

        let mut isolation = passing_verification();
        isolation["isolation_class"] = json!("host_os");
        assert!(rejection(&output_with(isolation)).contains("gVisor"));

        let mut stage = passing_verification();
        stage["stage"] = json!("run");
        assert!(rejection(&output_with(stage)).contains("gVisor"));

        let mut failed = passing_verification();
        failed["success"] = json!(false);
        assert!(rejection(&output_with(failed)).contains("gVisor"));

        let mut no_execution = passing_verification();
        no_execution.as_object_mut().unwrap().remove("execution_id");
        assert!(rejection(&output_with(no_execution)).contains("execution_id"));
    }

    #[test]
    fn nonzero_exit_and_timeout_are_rejected() {
        let mut nonzero = passing_verification();
        nonzero["exit_code"] = json!(1);
        assert!(rejection(&output_with(nonzero)).contains("gVisor"));

        let mut timed_out = passing_verification();
        timed_out["timed_out"] = json!(true);
        assert!(rejection(&output_with(timed_out)).contains("gVisor"));
    }

    #[test]
    fn image_identity_accepts_either_field_and_rejects_bad_digests() {
        assert!(image_identity(&json!({"image": IMAGE})).is_ok());
        assert!(image_identity(&json!({"image_id": IMAGE})).is_ok());
        assert!(image_identity(&json!({})).is_err());
        assert!(image_identity(&json!({"image": "alpine:latest"})).is_err());
        assert!(image_identity(&json!({"image": "sha256:zz"})).is_err());

        let mut missing = passing_verification();
        missing.as_object_mut().unwrap().remove("image");
        assert!(rejection(&output_with(missing)).contains("image identity"));
    }

    #[test]
    fn diagnostics_are_bounded() {
        let long = "x".repeat(DIAGNOSTIC_LIMIT * 3);
        assert_eq!(tail(&long).chars().count(), DIAGNOSTIC_LIMIT);
    }

    /// Exercises the bridge against a real Builder result produced on this
    /// machine. Run by the Step 6b-3 script with DATAWORC_6B3_ROOT and
    /// DATAWORC_6B3_RESULT set.
    #[test]
    #[ignore = "requires a real Builder result; run by the Step 6b-3 script"]
    fn accepts_real_builder_output() {
        let root = PathBuf::from(std::env::var("DATAWORC_6B3_ROOT").expect("DATAWORC_6B3_ROOT"))
            .canonicalize()
            .expect("root");
        let path = std::env::var("DATAWORC_6B3_RESULT").expect("DATAWORC_6B3_RESULT");
        let output: Value =
            serde_json::from_str(&fs::read_to_string(path).expect("result file")).expect("json");
        let result = verified_result(&root, &output)
            .unwrap_or_else(|reason| panic!("bridge rejected real Builder output: {reason}"));
        assert!(result.success);
        assert!(!result.files.is_empty());
        assert_eq!(result.phases.len(), 6);
        println!(
            "BRIDGE_ACCEPTED_REAL_OUTPUT project={}",
            result.project_path
        );
    }

    /// The actual registered Tauri command, through the async worker,
    /// executes the Python Builder and returns the frontend result contract.
    #[test]
    #[ignore = "runs the real Python Builder; run by the Step 6b-3 script"]
    fn runs_real_builder_through_bridge() {
        // Resolve the root the way the desktop command does (no override), and
        // require that it is the repository under test, not another worktree.
        let expected =
            PathBuf::from(std::env::var("DATAWORC_6B3_ROOT").expect("DATAWORC_6B3_ROOT"))
                .canonicalize()
                .expect("root");
        let root =
            builder_root().unwrap_or_else(|reason| panic!("builder_root() failed: {reason}"));
        assert_eq!(
            root, expected,
            "builder_root() resolved a different checkout"
        );
        let request = std::env::var("DATAWORC_6B3_REQUEST")
            .unwrap_or_else(|_| "Build a Linux desktop application".to_owned());
        let result = tauri::async_runtime::block_on(start_application_build_bridge(request))
            .unwrap_or_else(|reason| panic!("actual Tauri Build command failed: {reason}"));
        assert!(result.success);
        assert!(!result.files.is_empty());
        assert_eq!(result.phases[2].status, "success");
        assert_eq!(result.phases[3].status, "pending");
        println!(
            "TAURI_COMMAND_RAN_REAL_BUILDER project={}",
            result.project_path
        );
    }
}


fn verify_recovery_from_disk(
    root: &std::path::Path,
    application_id: &str,
) -> Result<ApplicationBuildResult, String> {
    if application_id.len() > 64
        || !application_id.starts_with("app-")
        || !application_id
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
    {
        return Err("Invalid recovery application identifier.".into());
    }

    let output = Command::new(root.join("venv/bin/python"))
        .arg("-m")
        .arg("engine.application_generation.recovery_readback")
        .arg("--project-root")
        .arg(root)
        .arg("--application-id")
        .arg(application_id)
        .current_dir(root)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .output()
        .map_err(|e| format!("Recovery verifier could not execute: {e}"))?;

    if output.stdout.len() > OUTPUT_LIMIT as usize {
        return Err("Recovery verification output exceeded the limit.".into());
    }

    let payload: Value = serde_json::from_slice(&output.stdout)
        .map_err(|e| format!("Recovery verifier returned invalid JSON: {e}"))?;

    if !output.status.success() {
        return Err(payload
            .get("error")
            .and_then(Value::as_str)
            .unwrap_or("Recovery verification failed.")
            .to_owned());
    }

    if payload.get("operation").and_then(Value::as_str) != Some("existing_build_source_recovery")
        || payload.get("application_id").and_then(Value::as_str) != Some(application_id)
        || payload
            .get("recovery_of")
            .and_then(Value::as_str)
            .filter(|id| !id.is_empty())
            .is_none()
        || payload.get("streaming_verified").and_then(Value::as_bool) != Some(false)
        || payload.get("release_verified").and_then(Value::as_bool) != Some(false)
    {
        return Err("Recovery identity or verification scope mismatch.".into());
    }

    let acceptance = payload
        .get("acceptance_verification")
        .ok_or("Recovery requirements acceptance is missing.")?;

    if acceptance.get("success").and_then(Value::as_bool) != Some(true)
        || acceptance.get("state_progressed").and_then(Value::as_bool) != Some(true)
        || acceptance
            .get("execution_id")
            .and_then(Value::as_str)
            .filter(|id| !id.is_empty())
            .is_none()
    {
        return Err("Recovery requirements acceptance was not verified.".into());
    }

    // Apply the existing Rust bridge's mandatory gVisor, evidence-path,
    // managed-workspace, metadata, and functional-verification checks.
    let mut result = verified_result(root, &payload)?;

    if let Some(generation_phase) = result
        .phases
        .iter_mut()
        .find(|phase| phase.id == "generation")
    {
        generation_phase.label = "Source recovery".to_owned();
        generation_phase.detail =
            "Existing application source reused with verified recovery provenance.".to_owned();
    }

    result.message =
        "Recovered application source passed gVisor, Chromium, and requirements acceptance. Live streaming, security review, and publishing remain unverified."
            .to_owned();

    result.preview_path = None;

    Ok(result)
}

#[tauri::command]
pub async fn verify_application_recovery_bridge(
    application_id: String,
) -> Result<ApplicationBuildResult, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let root = builder_root()?;
        verify_recovery_from_disk(&root, &application_id)
    })
    .await
    .map_err(|e| format!("Recovery verification task failed: {e}"))?
}

#[cfg(test)]
mod recovery_readback_tests {
    use super::*;

    #[test]
    fn verified_recovery_is_accepted() {
        let root = std::env::var("DATAWORC_RECOVERY_ROOT").expect("DATAWORC_RECOVERY_ROOT");
        let application_id = std::env::var("DATAWORC_RECOVERY_ID").expect("DATAWORC_RECOVERY_ID");

        let result = verify_recovery_from_disk(std::path::Path::new(&root), &application_id)
            .expect("Real recovery must pass Rust verification");

        assert!(result.success);
        assert!(!result.files.is_empty());
        assert!(result.preview_path.is_none());
    }
}

fn latest_verified_recovery(root: &Path) -> Result<Option<ApplicationBuildResult>, String> {
    let managed = root
        .join("var/application-generation")
        .canonicalize()
        .map_err(|e| format!("Managed workspace unavailable: {e}"))?;

    let mut candidates = Vec::new();

    for item in fs::read_dir(&managed).map_err(|e| format!("Recovery discovery failed: {e}"))? {
        let entry = item.map_err(|e| e.to_string())?;
        let path = entry.path();

        let info = fs::symlink_metadata(&path).map_err(|e| e.to_string())?;

        if !info.is_dir() || info.file_type().is_symlink() {
            continue;
        }

        let Some(application_id) = path.file_name().and_then(|name| name.to_str()) else {
            continue;
        };

        if application_id.len() > 64
            || !application_id.starts_with("app-")
            || !application_id
                .bytes()
                .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
        {
            continue;
        }

        let metadata_path = path.join("generation.json");

        let metadata_info = match fs::symlink_metadata(&metadata_path) {
            Ok(value) if value.is_file() && !value.file_type().is_symlink() => value,
            _ => continue,
        };

        let raw = match read_limited(&metadata_path) {
            Ok(value) => value,
            Err(_) => continue,
        };

        let metadata: Value = match serde_json::from_str(&raw) {
            Ok(value) => value,
            Err(_) => continue,
        };

        if metadata
            .get("recovery")
            .and_then(Value::as_object)
            .is_none()
        {
            continue;
        }

        let modified = metadata_info.modified().unwrap_or(std::time::UNIX_EPOCH);

        candidates.push((modified, application_id.to_owned()));
    }

    candidates.sort_by(|a, b| b.0.cmp(&a.0).then_with(|| b.1.cmp(&a.1)));

    let Some((_, application_id)) = candidates.first() else {
        return Ok(None);
    };

    // Metadata only identifies a candidate.
    // Existing recovery verification is the authority.
    verify_recovery_from_disk(root, application_id).map(Some)
}

#[tauri::command]
pub async fn latest_verified_application_recovery_bridge(
) -> Result<Option<ApplicationBuildResult>, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let root = builder_root()?;
        latest_verified_recovery(&root)
    })
    .await
    .map_err(|e| format!("Recovery discovery task failed: {e}"))?
}

#[cfg(test)]
mod recovery_discovery_tests {
    use super::*;

    #[test]
    fn real_verified_recovery_is_discoverable() {
        let root = std::env::var("DATAWORC_RECOVERY_ROOT").expect("DATAWORC_RECOVERY_ROOT");

        let expected = std::env::var("DATAWORC_RECOVERY_ID").expect("DATAWORC_RECOVERY_ID");

        let result = latest_verified_recovery(std::path::Path::new(&root))
            .expect("Recovery discovery failed")
            .expect("No verified recovery found");

        assert!(result.success);

        assert_eq!(
            std::path::Path::new(&result.project_path)
                .file_name()
                .and_then(|name| name.to_str()),
            Some(expected.as_str())
        );

        assert!(result.preview_path.is_none());
    }
}

// Read a generated HTML application from the managed workspace.
// This is a source preview, not an Application Engineering approval.
#[tauri::command]
pub async fn read_application_preview(project_path: Option<String>) -> Result<Value, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let managed = builder_root()?
            .join("var/application-generation")
            .canonicalize()
            .map_err(|e| format!("Managed workspace unavailable: {e}"))?;

        let workspace = match project_path {
            Some(path) => {
                let supplied = PathBuf::from(path);

                if !supplied.is_absolute()
                    || fs::symlink_metadata(&supplied)
                        .map_err(|e| e.to_string())?
                        .file_type()
                        .is_symlink()
                {
                    return Err("Invalid preview workspace.".into());
                }

                supplied
                    .canonicalize()
                    .map_err(|e| format!("Preview workspace unavailable: {e}"))?
            }
            None => {
                // On page load, discover the most recent actual HTML
                // application already generated under the managed root.
                let mut candidates = Vec::new();

                for item in fs::read_dir(&managed).map_err(|e| e.to_string())? {
                    let entry = item.map_err(|e| e.to_string())?;
                    let path = entry.path();
                    let meta = fs::symlink_metadata(&path).map_err(|e| e.to_string())?;

                    if !meta.is_dir() || meta.file_type().is_symlink() {
                        continue;
                    }

                    let file = path.join("index.html");

                    if let Ok(meta) = fs::symlink_metadata(&file) {
                        if meta.is_file() && !meta.file_type().is_symlink() && meta.len() <= 524_288
                        {
                            let modified = meta.modified().unwrap_or(std::time::UNIX_EPOCH);

                            candidates.push((modified, path));
                        }
                    }
                }

                candidates.sort_by(|a, b| b.0.cmp(&a.0));

                candidates
                    .into_iter()
                    .next()
                    .map(|(_, path)| path)
                    .ok_or("No generated HTML application available.")?
            }
        };

        if workspace.parent() != Some(managed.as_path()) || !workspace.is_dir() {
            return Err("Preview is outside the managed workspace.".into());
        }

        let file = workspace.join("index.html");
        let metadata = fs::symlink_metadata(&file)
            .map_err(|_| "This application has no HTML preview entry point.".to_string())?;

        if !metadata.is_file() || metadata.file_type().is_symlink() || metadata.len() > 524_288 {
            return Err("Unsafe or oversized preview document.".into());
        }

        let resolved = file.canonicalize().map_err(|e| e.to_string())?;

        if resolved.parent() != Some(workspace.as_path()) {
            return Err("Preview file escapes the workspace.".into());
        }

        let html = fs::read_to_string(&resolved)
            .map_err(|e| format!("Cannot read generated HTML: {e}"))?;

        Ok(serde_json::json!({
            "html": html,
            "project_name": workspace.file_name()
                .and_then(|name| name.to_str())
                .unwrap_or("Generated application"),
            "preview_kind": "self_contained_html",
            "engineering_verified": false
        }))
    })
    .await
    .map_err(|e| format!("Preview task failed: {e}"))?
}

#[cfg(all(test, target_os = "linux"))]
mod process_group_tests {
    use super::*;

    // This test uses the locally installed Alpine image.
    // No mock Podman process or container is involved.
    #[test]
    fn builder_podman_container_removed_after_group_cancellation() {
        struct DisposableContainer {
            name: String,
            registry_path: PathBuf,
            client: std::process::Child,
        }

        impl Drop for DisposableContainer {
            fn drop(&mut self) {
                if matches!(self.client.try_wait(), Ok(None)) {
                    terminate_builder_group(&mut self.client);
                }

                let cleanup = Command::new("podman")
                    .args(["rm", "--force", &self.name])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
                let _ = fs::remove_file(&self.registry_path);

                println!("PODMAN_TEST_FINAL_CLEANUP={cleanup:?}");
            }
        }

        fn container_exists(name: &str) -> Result<bool, String> {
            let output = Command::new("podman")
                .args(["container", "exists", name])
                .output()
                .map_err(|e| e.to_string())?;

            match output.status.code() {
                Some(0) => Ok(true),
                Some(1) => Ok(false),
                code => Err(format!("Podman existence probe failed: {code:?}")),
            }
        }

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("Clock error")
            .as_nanos();
        let build_id = format!("build-cancel-{}-{stamp}", std::process::id());
        let execution_id = format!("exec-cancel-{:x}", stamp & 0xffff_ffff_ffff);
        let name = format!("dataworc-aider-cancel-{:x}", stamp & 0xffff_ffff_ffff);
        let registry_path = std::env::temp_dir().join(format!("dataworc-cancel-reg-{stamp}.jsonl"));

        let mut reg_file = new_capture_file(&registry_path).expect("Create registry");
        writeln!(
            reg_file,
            r#"{{"build_id":"{}","execution_id":"{}","container_name":"{}"}}"#,
            build_id, execution_id, name
        )
        .expect("Write registry entry");
        reg_file.sync_all().expect("Flush registry");
        drop(reg_file);

        let mut command = Command::new("podman");

        command
            .args([
                "run",
                "--rm",
                "--name",
                &name,
                "--label",
                &format!("dataworc.build_id={build_id}"),
                "--label",
                &format!("dataworc.execution_id={execution_id}"),
                "--pull=never",
                "--network=none",
                "--cap-drop=all",
                "--security-opt=no-new-privileges",
                "--pids-limit=32",
                "docker.io/library/alpine:latest",
                "sh",
                "-c",
                "sleep 60",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());

        command.process_group(0);

        let child = command.spawn().expect("Could not start real Podman client");

        let mut workload = DisposableContainer {
            name,
            registry_path,
            client: child,
        };

        let ready_deadline = Instant::now() + Duration::from_secs(15);

        let started = loop {
            match container_exists(&workload.name) {
                Ok(true) => break true,
                Ok(false) => {}
                Err(error) => {
                    panic!("Container readiness failed: {error}");
                }
            }

            if let Ok(Some(status)) = workload.client.try_wait() {
                panic!("Podman exited before container readiness: {status}");
            }

            if Instant::now() >= ready_deadline {
                break false;
            }

            thread::sleep(Duration::from_millis(100));
        };

        assert!(started, "Disposable Podman container did not start");

        println!("PODMAN_TEST_CONTAINER_STARTED={}", workload.name);

        // Exercise the unified production cancellation operation.
        let cleaned = cancel_builder_execution(&mut workload.client, &workload.registry_path, &build_id)
            .expect("Production cancellation cleanup failed");
        assert_eq!(cleaned, 1);

        // Independently inspect the container registry.
        let removal_deadline = Instant::now() + Duration::from_secs(5);

        let removed = loop {
            match container_exists(&workload.name) {
                Ok(false) => break true,
                Ok(true) => {}
                Err(error) => {
                    panic!("Container removal probe failed: {error}");
                }
            }

            if Instant::now() >= removal_deadline {
                break false;
            }

            thread::sleep(Duration::from_millis(100));
        };

        println!("PODMAN_CONTAINER_REMOVED_AFTER_CANCELLATION={removed}");

        // The Drop guard will force-clean this specific
        // test container regardless of this assertion.
        assert!(removed, "Container survived process-group cancellation");
    }

    #[test]
    fn supervisor_registry_rejects_mismatched_labels_and_fails_closed_on_empty_registry() {
        struct OwnedContainerGuard {
            name: String,
            registry_path: PathBuf,
            client: std::process::Child,
        }

        impl Drop for OwnedContainerGuard {
            fn drop(&mut self) {
                if matches!(self.client.try_wait(), Ok(None)) {
                    terminate_builder_group(&mut self.client);
                }
                let _ = Command::new("podman")
                    .args(["rm", "--force", &self.name])
                    .stdin(Stdio::null())
                    .stdout(Stdio::null())
                    .stderr(Stdio::null())
                    .status();
                let _ = fs::remove_file(&self.registry_path);
            }
        }

        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("Clock error")
            .as_nanos();
        let actual_build_id = format!("build-actual-{}-{stamp}", std::process::id());
        let forged_build_id = format!("build-forged-{}-{stamp}", std::process::id());
        let execution_id = format!("exec-label-{:x}", stamp & 0xffff_ffff_ffff);
        let name = format!("dataworc-aider-label-{:x}", stamp & 0xffff_ffff_ffff);
        let registry_path = std::env::temp_dir().join(format!("dataworc-label-reg-{stamp}.jsonl"));

        // Start with an empty registry file while a container carrying actual_build_id is running.
        let reg_file = new_capture_file(&registry_path).expect("Create empty registry");
        drop(reg_file);

        let mut command = Command::new("podman");
        command
            .args([
                "run",
                "--rm",
                "--name",
                &name,
                "--label",
                &format!("dataworc.build_id={actual_build_id}"),
                "--label",
                &format!("dataworc.execution_id={execution_id}"),
                "--pull=never",
                "--network=none",
                "--cap-drop=all",
                "--security-opt=no-new-privileges",
                "--pids-limit=32",
                "docker.io/library/alpine:latest",
                "sh",
                "-c",
                "sleep 60",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        command.process_group(0);
        let child = command.spawn().expect("Spawn container");

        let guard = OwnedContainerGuard {
            name: name.clone(),
            registry_path: registry_path.clone(),
            client: child,
        };

        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline {
            if matches!(podman_container_absent_bounded(&name, deadline), Ok((false, _))) {
                break;
            }
            thread::sleep(Duration::from_millis(100));
        }

        // 1. Empty registry must fail closed when a container with actual_build_id exists.
        let empty_err = cleanup_registered_containers(&registry_path, &actual_build_id)
            .expect_err("Empty registry must fail closed when owned container exists");
        assert!(empty_err.contains("unregistered container"));

        // 2. Reopen existing registry and write mismatched build_id; must reject without removing container.
        let mut reg_write = OpenOptions::new()
            .write(true)
            .truncate(true)
            .open(&registry_path)
            .expect("Open existing registry for replacement");
        writeln!(
            reg_write,
            r#"{{"build_id":"{}","execution_id":"{}","container_name":"{}"}}"#,
            forged_build_id, execution_id, name
        )
        .expect("Write forged registry entry");
        reg_write.sync_all().expect("Flush registry");
        drop(reg_write);

        let mismatch_err = cleanup_registered_containers(&registry_path, &forged_build_id)
            .expect_err("Expected label mismatch rejection");
        assert!(mismatch_err.contains("label mismatch"));
        assert!(matches!(
            podman_container_absent_bounded(&name, Instant::now() + Duration::from_secs(5)),
            Ok((false, _))
        ));
        drop(guard);
    }

    #[test]
    fn builder_descendant_stops_after_cancellation() {
        let marker = std::env::temp_dir().join(format!(
            "dataworc-descendant-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .expect("Clock error")
                .as_nanos()
        ));

        // The shell and its background child share the
        // isolated Builder process group.
        let mut command = Command::new("sh");
        command
            .arg("-c")
            .arg(r#"sleep 30 & echo $! > "$1"; wait"#)
            .arg("sh")
            .arg(&marker)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());

        command.process_group(0);

        let mut parent = command.spawn().expect("Could not start shell");

        let deadline = Instant::now() + Duration::from_secs(3);

        while !marker.is_file() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(20));
        }

        // Always invoke cleanup before any readiness
        // assertion can fail.
        let pid_text = fs::read_to_string(&marker);

        let descendant_pid = pid_text
            .as_ref()
            .ok()
            .and_then(|text| text.trim().parse::<i32>().ok())
            .filter(|pid| *pid > 0);

        terminate_builder_group(&mut parent);

        let _ = fs::remove_file(&marker);

        let descendant_pid = descendant_pid.expect("Descendant PID not recorded");

        assert!(
            parent
                .try_wait()
                .expect("Parent status unavailable")
                .is_some(),
            "Parent was not reaped"
        );

        // A terminated descendant may briefly remain
        // as a zombie until its parent reaps it.
        // Zombies are not executing.
        let deadline = Instant::now() + Duration::from_secs(2);

        loop {
            let proc_path = format!("/proc/{descendant_pid}/stat");

            let state = fs::read_to_string(&proc_path).ok().and_then(|stat| {
                stat.rsplit_once(") ")
                    .and_then(|(_, tail)| tail.chars().next())
            });

            if state.is_none() || matches!(state, Some('Z' | 'X')) {
                break;
            }

            assert!(
                Instant::now() < deadline,
                "Descendant remains executing after cancellation: PID={descendant_pid}, state={state:?}"
            );

            thread::sleep(Duration::from_millis(50));
        }

        println!("BUILDER_DESCENDANT_TERMINATED_PID={descendant_pid}");
    }

    #[test]
    fn builder_process_group_isolated_and_terminated() {
        let mut command = Command::new("sh");

        command
            .arg("-c")
            .arg("sleep 30 & wait")
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());

        command.process_group(0);

        let mut child = command.spawn().expect("Could not start real subprocess");

        let pid = i32::try_from(child.id()).expect("Invalid child PID");

        let pgid = unsafe { libc::getpgid(pid) };

        assert_eq!(pgid, pid, "Subprocess must own its process group");

        terminate_builder_group(&mut child);

        assert!(
            child.try_wait().expect("Could not inspect child").is_some(),
            "Child process must be reaped"
        );
    }
}
