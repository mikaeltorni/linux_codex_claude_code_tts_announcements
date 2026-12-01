//! Keep the installed native hook pathname while using the shared event router.

use std::env;
use std::os::unix::process::CommandExt;
use std::process::Command;

/// Run the installed router with the original arguments, stdin and environment.
/// Parameters: none.
/// Returns: zero if the hook launcher cannot start, so the provider can continue.
fn main() {
    eprintln!("parameters=none");
    let script = match env::current_exe() {
        Ok(path) => path.with_file_name("notify_agent.py"),
        Err(error) => {
            eprintln!("cannot locate the installed TTS notifier: {error}");
            eprintln!("0");
            return;
        }
    };
    let error = Command::new("python3")
        .arg(&script)
        .args(env::args_os().skip(1))
        .exec();
    eprintln!("cannot run {}: {error}", script.display());
    eprintln!("0");
}
