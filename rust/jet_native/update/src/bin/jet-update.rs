#[cfg(target_os = "linux")]
fn run() -> jet_update::Result<()> {
    use jet_update::{
        linux::{enter_boot, power_once, LinuxBackend},
        Backend, Config, Error, Manager, DEFAULT_MANIFEST,
    };
    use std::{env, sync::Arc};
    let args = env::args().skip(1).collect::<Vec<_>>();
    let config = Config::default();
    let backend = Arc::new(LinuxBackend::new(config.clone())?);
    match args.as_slice() {
        [action] if action == "power" => power_once(&config),
        [action] if action == "boot" || action == "parked-boot" => {
            enter_boot(Manager::new(config)?, backend, action == "parked-boot")
        }
        [action] if action == "activate" => {
            // Live swaps require the negotiated parked gate. This legacy service action is
            // limited to interrupted-transaction recovery with the native services stopped.
            let manager = Manager::new(config)?;
            if manager.recovery_needed()? {
                backend.services_stopped()?;
                manager.activate(&*backend, &|| false)?;
            }
            Ok(())
        }
        [action] if action == "stage" => {
            Manager::new(config)?.stage_url(DEFAULT_MANIFEST, &*backend, &|_| {})
        }
        [action, option, url] if action == "stage" && option == "--manifest" => {
            Manager::new(config)?.stage_url(url, &*backend, &|_| {})
        }
        _ => Err(Error::Invalid(
            "Usage: jet-update power|boot|parked-boot|activate|stage [--manifest URL]",
        )),
    }
}

#[cfg(target_os = "linux")]
fn main() -> std::process::ExitCode {
    match run() {
        Ok(()) => std::process::ExitCode::SUCCESS,
        Err(error) => {
            eprintln!("jet-update: {error}");
            std::process::ExitCode::FAILURE
        }
    }
}

#[cfg(not(target_os = "linux"))]
fn main() -> std::process::ExitCode {
    eprintln!("jet-update requires an AArch64 Linux Jetson");
    std::process::ExitCode::FAILURE
}
