//! `silvasonic-recorder` — native systemd audio recorder binary (ADR-0042, ADR-0051).

use serde_json::json;
use silvasonic_recorder::config::{StationEnv, TestOverrides};
use silvasonic_recorder::contracts::{parse_recorder_config, OutputFormatKind};
use silvasonic_recorder::device::{effective_sysfs_root, udev_identify_from_sysfs};
use silvasonic_recorder::exit_codes::{EXIT_CHECK_FAILED, EXIT_OK, EXIT_USAGE_OR_INSTALL};
use silvasonic_recorder::lifecycle::{run_lifecycle, RunOptions};
use silvasonic_recorder::status::record_stop_with_invocation;
use silvasonic_recorder::verify::verify_paths;
use silvasonic_recorder::version::format_version_banner;
use std::env;
use std::fs;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::AtomicBool;
use std::sync::Arc;

fn print_help() {
    println!(
        "{}\n\
         \n\
         USAGE:\n\
           silvasonic-recorder --version | -V\n\
           silvasonic-recorder --help | -h\n\
           silvasonic-recorder run --instance <id> --config <file>\n\
           silvasonic-recorder check-config --instance <id> <file>\n\
           silvasonic-recorder udev-identify [--sysfs-root <dir>] [--devpath <path>]\n\
           silvasonic-recorder record-stop --instance <id> [--runtime-path <dir>]\n\
           silvasonic-recorder verify (--config <file> | --format flac|wav) <path>...",
        format_version_banner()
    );
}

fn cmd_run(args: &[String]) -> u8 {
    let mut instance_id: Option<String> = None;
    let mut config_path: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--instance" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --instance requires a value");
                    return EXIT_USAGE_OR_INSTALL;
                };
                instance_id = Some(val.clone());
            }
            "--config" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --config requires a file path");
                    return EXIT_USAGE_OR_INSTALL;
                };
                config_path = Some(PathBuf::from(val));
            }
            "-h" | "--help" => {
                print_help();
                return EXIT_OK;
            }
            other => {
                eprintln!("error: unknown argument to `run`: {other}");
                return EXIT_USAGE_OR_INSTALL;
            }
        }
        i += 1;
    }

    let Some(instance_id) = instance_id else {
        eprintln!("error: `run` requires --instance <id>");
        return EXIT_USAGE_OR_INSTALL;
    };
    let Some(config_path) = config_path else {
        eprintln!("error: `run` requires --config <file>");
        return EXIT_USAGE_OR_INSTALL;
    };

    let stop = Arc::new(AtomicBool::new(false));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGTERM, Arc::clone(&stop));
    let _ = signal_hook::flag::register(signal_hook::consts::SIGINT, Arc::clone(&stop));

    run_lifecycle(
        RunOptions {
            instance_id,
            config_path,
            station_env: StationEnv::from_process_env(),
            test_opts: TestOverrides::from_process_env(),
        },
        stop,
    )
}

fn cmd_check_config(args: &[String]) -> u8 {
    let mut instance_id: Option<String> = None;
    let mut file_path: Option<PathBuf> = None;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--instance" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --instance requires a value");
                    return EXIT_USAGE_OR_INSTALL;
                };
                instance_id = Some(val.clone());
            }
            "-h" | "--help" => {
                print_help();
                return EXIT_OK;
            }
            other if other.starts_with('-') => {
                eprintln!("error: unknown option to `check-config`: {other}");
                return EXIT_USAGE_OR_INSTALL;
            }
            path_arg => {
                if file_path.is_some() {
                    eprintln!("error: unexpected extra argument to `check-config`: {path_arg}");
                    return EXIT_USAGE_OR_INSTALL;
                }
                file_path = Some(PathBuf::from(path_arg));
            }
        }
        i += 1;
    }

    let Some(instance_id) = instance_id else {
        eprintln!("error: `check-config` requires --instance <id>");
        return EXIT_USAGE_OR_INSTALL;
    };
    let Some(file_path) = file_path else {
        eprintln!("error: `check-config` requires <file>");
        return EXIT_USAGE_OR_INSTALL;
    };

    let raw = match fs::read_to_string(&file_path) {
        Ok(c) => c,
        Err(e) => {
            println!(
                "{}",
                json!({
                    "ok": false,
                    "path": file_path.display().to_string(),
                    "error": format!("failed to read config file: {e}"),
                })
            );
            return EXIT_CHECK_FAILED;
        }
    };

    match parse_recorder_config(&raw, Some(&instance_id)) {
        Ok(doc) => {
            println!(
                "{}",
                json!({
                    "ok": true,
                    "path": file_path.display().to_string(),
                    "contract_version": doc.contract_version,
                    "revision": doc.revision,
                    "instance_id": doc.instance_id,
                    "profile_slug": doc.profile_slug,
                    "workspace_name": doc.workspace_name,
                    "output_format": doc.output_format.as_str(),
                })
            );
            EXIT_OK
        }
        Err(err) => {
            println!(
                "{}",
                json!({
                    "ok": false,
                    "path": file_path.display().to_string(),
                    "error": err.to_string(),
                })
            );
            EXIT_CHECK_FAILED
        }
    }
}

fn cmd_udev_identify(args: &[String]) -> u8 {
    let (mut sysfs_root, _) = effective_sysfs_root();
    let mut devpath = env::var("DEVPATH").ok();

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--sysfs-root" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --sysfs-root requires a path");
                    return EXIT_USAGE_OR_INSTALL;
                };
                sysfs_root = PathBuf::from(val);
            }
            "--devpath" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --devpath requires a path");
                    return EXIT_USAGE_OR_INSTALL;
                };
                devpath = Some(val.clone());
            }
            "-h" | "--help" => {
                print_help();
                return EXIT_OK;
            }
            other => {
                eprintln!("error: unknown argument to `udev-identify`: {other}");
                return EXIT_USAGE_OR_INSTALL;
            }
        }
        i += 1;
    }

    let Some(devpath) = devpath.filter(|d| !d.trim().is_empty()) else {
        eprintln!("error: DEVPATH environment variable (or --devpath) is required");
        return EXIT_CHECK_FAILED;
    };

    match udev_identify_from_sysfs(&sysfs_root, &devpath) {
        Ok(line) => {
            println!("{line}");
            EXIT_OK
        }
        Err(err) => {
            // Print NOTHING to stdout so udev IMPORT{program} imports no variable (N-3).
            eprintln!("udev-identify: {err}");
            EXIT_CHECK_FAILED
        }
    }
}

fn cmd_record_stop(args: &[String]) -> u8 {
    let mut instance_id: Option<String> = None;
    let mut runtime_path = StationEnv::from_process_env().runtime_path;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--instance" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --instance requires a value");
                    return EXIT_USAGE_OR_INSTALL;
                };
                instance_id = Some(val.clone());
            }
            "--runtime-path" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --runtime-path requires a directory");
                    return EXIT_USAGE_OR_INSTALL;
                };
                runtime_path = PathBuf::from(val);
            }
            "-h" | "--help" => {
                print_help();
                return EXIT_OK;
            }
            other => {
                eprintln!("error: unknown argument to `record-stop`: {other}");
                return EXIT_USAGE_OR_INSTALL;
            }
        }
        i += 1;
    }

    let Some(instance_id) = instance_id else {
        eprintln!("error: `record-stop` requires --instance <id>");
        return EXIT_USAGE_OR_INSTALL;
    };

    let service_result = env::var("SERVICE_RESULT").unwrap_or_default();
    let exit_code = env::var("EXIT_CODE").unwrap_or_default();
    let exit_status = env::var("EXIT_STATUS").unwrap_or_default();
    let invocation_id = env::var("INVOCATION_ID").ok();

    match record_stop_with_invocation(
        &runtime_path,
        &instance_id,
        &service_result,
        &exit_code,
        &exit_status,
        invocation_id.as_deref(),
        None,
    ) {
        Ok(_) => EXIT_OK,
        Err(err) => {
            eprintln!("record-stop: {err}");
            EXIT_CHECK_FAILED
        }
    }
}

fn cmd_verify(args: &[String]) -> u8 {
    let mut format_opt: Option<OutputFormatKind> = None;
    let mut config_opt: Option<PathBuf> = None;
    let mut paths: Vec<PathBuf> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--format" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --format requires flac or wav");
                    return EXIT_USAGE_OR_INSTALL;
                };
                format_opt = match val.as_str() {
                    "flac" => Some(OutputFormatKind::Flac),
                    "wav" => Some(OutputFormatKind::Wav),
                    other => {
                        eprintln!("error: unsupported --format '{other}' (expected flac or wav)");
                        return EXIT_USAGE_OR_INSTALL;
                    }
                };
            }
            "--config" => {
                i += 1;
                let Some(val) = args.get(i) else {
                    eprintln!("error: --config requires a file path");
                    return EXIT_USAGE_OR_INSTALL;
                };
                config_opt = Some(PathBuf::from(val));
            }
            "-h" | "--help" => {
                print_help();
                return EXIT_OK;
            }
            other if other.starts_with('-') => {
                eprintln!("error: unknown option to `verify`: {other}");
                return EXIT_USAGE_OR_INSTALL;
            }
            p => paths.push(PathBuf::from(p)),
        }
        i += 1;
    }

    let expected_format = match (format_opt, config_opt) {
        (Some(_), Some(_)) => {
            eprintln!("error: specify either --config or --format, not both");
            return EXIT_USAGE_OR_INSTALL;
        }
        (None, None) => {
            eprintln!("error: `verify` requires --config <file> or --format flac|wav");
            return EXIT_USAGE_OR_INSTALL;
        }
        (Some(fmt), None) => fmt,
        (None, Some(cfg_path)) => {
            let raw = match fs::read_to_string(&cfg_path) {
                Ok(c) => c,
                Err(e) => {
                    println!(
                        "{}",
                        json!({
                            "ok": false,
                            "errors": [{
                                "code": "config_read_error",
                                "path": cfg_path.display().to_string(),
                                "message": format!("failed to read config: {e}"),
                            }]
                        })
                    );
                    return EXIT_CHECK_FAILED;
                }
            };
            match parse_recorder_config(&raw, None) {
                Ok(doc) => doc.output_format,
                Err(e) => {
                    println!(
                        "{}",
                        json!({
                            "ok": false,
                            "errors": [{
                                "code": "config_invalid",
                                "path": cfg_path.display().to_string(),
                                "message": e.to_string(),
                            }]
                        })
                    );
                    return EXIT_CHECK_FAILED;
                }
            }
        }
    };

    if paths.is_empty() {
        eprintln!("error: `verify` requires at least one <path>");
        return EXIT_USAGE_OR_INSTALL;
    }

    let report = verify_paths(expected_format, &paths);
    println!("{}", serde_json::to_string(&report).unwrap());
    if report.ok {
        EXIT_OK
    } else {
        EXIT_CHECK_FAILED
    }
}

fn main() -> ExitCode {
    // Ignore SIGXFSZ so hitting RLIMIT_FSIZE delivers EFBIG to write(2) and flows
    // through the normal writer error + JSON logging path instead of terminating silently.
    // SAFETY: setting SIG_IGN for SIGXFSZ is POSIX-standard and async-signal-safe.
    unsafe {
        libc::signal(libc::SIGXFSZ, libc::SIG_IGN);
    }

    let args: Vec<String> = env::args().collect();
    if args.len() < 2 {
        eprintln!("error: missing subcommand (try --help)");
        return ExitCode::from(EXIT_USAGE_OR_INSTALL);
    }

    let code = match args[1].as_str() {
        "-V" | "--version" => {
            println!("{}", format_version_banner());
            EXIT_OK
        }
        "-h" | "--help" => {
            print_help();
            EXIT_OK
        }
        "run" => cmd_run(&args[2..]),
        "check-config" => cmd_check_config(&args[2..]),
        "udev-identify" => cmd_udev_identify(&args[2..]),
        "record-stop" => cmd_record_stop(&args[2..]),
        "verify" => cmd_verify(&args[2..]),
        other => {
            eprintln!("error: unknown subcommand '{other}' (try --help)");
            EXIT_USAGE_OR_INSTALL
        }
    };

    ExitCode::from(code)
}
