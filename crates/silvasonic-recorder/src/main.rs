//! `silvasonic-recorder` — native ALSA + libsoxr + libFLAC bioacoustic recorder.

use std::env;
use std::process::ExitCode;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use serde_json::json;

use silvasonic_recorder::config::{OutputFormat, RecorderConfig, SampleFormat};
use silvasonic_recorder::durable::{init_workspace, rescue_orphans_with_duration};
use silvasonic_recorder::health::{
    read_oom_score_adj, sd_notify, spawn_health_server, spawn_heartbeat_thread, HealthState,
};
use silvasonic_recorder::logging;
use silvasonic_recorder::pipeline::{run_pipeline_once, run_watchdog_loop};
use silvasonic_recorder::stats::RecordingStats;

fn print_help() {
    println!(
        "silvasonic-recorder {} (native ALSA + libsoxr + libFLAC)\n\
         \n\
         USAGE:\n\
           silvasonic-recorder [OPTIONS]\n\
         \n\
         OPTIONS:\n\
           -V, --version                  Print version and exit\n\
           -h, --help                     Print this help message\n\
               --self-test                Run 384 kHz + 48 kHz synthetic FLAC self-test\n\
               --format <flac|wav>        Output segment format (default: flac)\n\
               --device <alsa-dev>        ALSA device string (default: hw:1,0)\n\
               --workspace <dir>          Workspace directory (default: /app/workspace)\n\
               --config-json <json>       Runtime profile JSON\n\
               --mock-source              Use deterministic 440 Hz sine mock source\n\
               --mock-file <wav-path>     Loop WAV file as mock source\n\
               --fast-mock                Run mock source without real-time pacing\n\
               --oneshot-segments <n>     Record exactly N segments and exit 0\n\
               --inject-write-delay-ms <ms> Inject disk delay on first segment (testing)",
        env!("CARGO_PKG_VERSION")
    );
}

#[allow(clippy::field_reassign_with_default)]
fn run_self_test() -> Result<(), String> {
    let tmp = env::temp_dir().join(format!("silvasonic-self-test-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    init_workspace(&tmp)?;

    let mut cfg = RecorderConfig::default();
    cfg.workspace = tmp.clone();
    cfg.mock_source = true;
    cfg.fast_mock = true;
    cfg.sample_rate_hz = 384_000;
    cfg.capture_channels = 1;
    cfg.output_channels = 1;
    cfg.sample_format = SampleFormat::S16LE;
    cfg.gain_db = 12.0;
    cfg.raw_enabled = true;
    cfg.processed_enabled = true;
    cfg.segment_duration_s = 1;
    cfg.output_format = OutputFormat::Flac;
    cfg.oneshot_segments = Some(2);
    cfg.redis_url = None;

    let health = HealthState::new(cfg.output_format);
    let stats = Arc::new(RecordingStats::new(60.0, 60.0));
    let stop = Arc::new(AtomicBool::new(false));

    let res = run_pipeline_once(&cfg, &health, &stats, &stop);
    let mut raw_names: Vec<String> = std::fs::read_dir(tmp.join("data/raw"))
        .map_err(|e| e.to_string())?
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    raw_names.sort();
    let mut proc_names: Vec<String> = std::fs::read_dir(tmp.join("data/processed"))
        .map_err(|e| e.to_string())?
        .flatten()
        .map(|e| e.file_name().to_string_lossy().into_owned())
        .collect();
    proc_names.sort();
    let _ = std::fs::remove_dir_all(&tmp);

    res?;
    if raw_names.len() != 2 || raw_names != proc_names {
        return Err(format!(
            "self-test expected 2 exact 1:1 paired FLAC segments, got raw={raw_names:?} processed={proc_names:?}"
        ));
    }
    logging::info(
        "recorder.self_test_passed",
        &[
            ("raw_segments", json!(raw_names.len())),
            ("processed_segments", json!(proc_names.len())),
        ],
    );
    Ok(())
}

fn main() -> ExitCode {
    // Ignore SIGXFSZ so hitting RLIMIT_FSIZE delivers EFBIG to write(2) and flows
    // through the normal writer error + JSON logging path instead of terminating silently.
    // SAFETY: setting SIG_IGN for SIGXFSZ is POSIX-standard and async-signal-safe.
    unsafe {
        libc::signal(libc::SIGXFSZ, libc::SIG_IGN);
    }

    let args: Vec<String> = env::args().collect();
    let cfg = match RecorderConfig::load_from_env_and_args(&args) {
        Ok(c) => c,
        Err(err) => {
            eprintln!("error: {err}");
            return ExitCode::from(2);
        }
    };

    if cfg.show_version {
        println!("silvasonic-recorder {}", env!("CARGO_PKG_VERSION"));
        return ExitCode::SUCCESS;
    }
    if cfg.show_help {
        print_help();
        return ExitCode::SUCCESS;
    }
    if cfg.self_test {
        return match run_self_test() {
            Ok(()) => ExitCode::SUCCESS,
            Err(err) => {
                logging::error("recorder.self_test_failed", &[("error", json!(err))]);
                ExitCode::FAILURE
            }
        };
    }

    if let Err(err) = init_workspace(&cfg.workspace) {
        logging::error("workspace.init_failed", &[("error", json!(err))]);
        return ExitCode::FAILURE;
    }
    let initial_rescue = rescue_orphans_with_duration(&cfg.workspace, Some(cfg.segment_duration_s));

    let stop = Arc::new(AtomicBool::new(false));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGTERM, Arc::clone(&stop));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGINT, Arc::clone(&stop));

    let health = HealthState::new_from_config(&cfg);
    health.record_rescue_report(&initial_rescue);
    let stats = Arc::new(RecordingStats::new(
        cfg.log_startup_s,
        cfg.log_summary_interval_s,
    ));

    let health_handle = if cfg.health_port > 0 {
        Some(spawn_health_server(
            &cfg.health_host,
            cfg.health_port,
            Arc::clone(&health),
            Arc::clone(&stop),
        ))
    } else {
        None
    };

    let hb_handle = spawn_heartbeat_thread(
        cfg.instance_id.clone(),
        cfg.workspace.clone(),
        cfg.runtime_path.clone(),
        cfg.redis_url.clone(),
        cfg.heartbeat_interval_s,
        Arc::clone(&health),
        Arc::clone(&stats),
        Arc::clone(&stop),
    );

    logging::info(
        "recorder.oom_score_adj",
        &[("value", json!(read_oom_score_adj()))],
    );
    logging::info(
        "recorder.starting",
        &[
            ("version", json!(env!("CARGO_PKG_VERSION"))),
            ("engine", json!("rust")),
            ("instance_id", json!(cfg.instance_id)),
            ("device", json!(cfg.device)),
            ("format", json!(cfg.output_format.as_str())),
            ("workspace", json!(cfg.workspace.display().to_string())),
        ],
    );
    sd_notify("READY=1");

    let mut first_attempt = true;
    let exit_code = match run_watchdog_loop(&cfg, &health, &stats, &stop, || {
        if !first_attempt {
            let r = rescue_orphans_with_duration(&cfg.workspace, Some(cfg.segment_duration_s));
            health.record_rescue_report(&r);
        }
        first_attempt = false;
        run_pipeline_once(&cfg, &health, &stats, &stop)
    }) {
        Ok(()) => ExitCode::SUCCESS,
        Err(_) => ExitCode::FAILURE,
    };

    stop.store(true, Ordering::Release);
    sd_notify("STOPPING=1");
    stats.emit_final_summary();
    let _ = hb_handle.join();
    if let Some(h) = health_handle {
        let _ = h.join();
    }
    exit_code
}
