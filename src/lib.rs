//! Agent TTS command dispatch.
//!
//! Parsing, settings, wording, and synthesis each have their own module.

mod args;
mod settings;
mod speak;
mod wording;

use args::Command;
use speak::{speak, Speech};

/// Run one agent-tts invocation.
///
/// Parameters: args - arguments after the program name.
///
/// Returns: the process exit code.
pub fn run(args: Vec<String>) -> i32 {
    match args::parse(&args) {
        Ok(command) => execute(command),
        Err(message) => {
            eprintln!("{message}");
            2
        }
    }
}

/// Run the operation selected by the command parser.
/// Parameters: command - parsed CLI command and arguments.
/// Returns: the operation's exit status.
fn execute(command: Command) -> i32 {
    eprintln!("command={command:?}");
    let result = match command {
        Command::Voice { text, voice, codex_home, play, workspace } => speak_exit(Speech {
            text: &text,
            voice: &voice,
            codex_home: &codex_home,
            play,
            ignore_silent: false,
            workspace: workspace.as_deref(),
            guard_replays: false,
        }),
        Command::Announce {
            event,
            voice,
            codex_home,
            label,
            project_name,
            project_path,
            completion_message,
            model_name,
        } => announce(&event, &voice, &codex_home, &label, &project_name, &project_path, &completion_message, &model_name),
        Command::Clarify { voice, codex_home, project_name, project_path } => clarify(&voice, &codex_home, &project_name, &project_path),
        Command::Silent { action, voice, codex_home } => silent(&action, &voice, &codex_home),
        Command::Prewarm { voice, codex_home } => {
            let _ = speak(Speech {
                text: "Agent text to speech ready.",
                voice: &voice,
                codex_home: &codex_home,
                play: false,
                ignore_silent: true,
                workspace: None,
                guard_replays: false,
            });
            0
        }
        Command::Speed { value } => speed(value.as_deref()),
        Command::Volume { value } => volume(value.as_deref()),
    };
    eprintln!("{result}");
    result
}

/// Speak a lifecycle event after applying the speech settings.
/// Parameters: event - start or finish; voice - synthesis voice; codex_home - model lookup path;
/// label - agent label; project_name - project label; project_path - project folder;
/// completion_message - explicit finish text; model_name - spoken model label.
/// Returns: zero when delivered or disabled, one on playback failure.
fn announce(
    event: &str,
    voice: &str,
    codex_home: &str,
    label: &str,
    project_name: &str,
    project_path: &str,
    completion_message: &str,
    model_name: &str,
) -> i32 {
    eprintln!("event={event:?} voice={voice:?} codex_home={codex_home:?} label={label:?} project_name={project_name:?} project_path={project_path:?} completion_message={completion_message:?} model_name={model_name:?}");
    if wording::announcements_suppressed() || !wording::announcement_enabled(event) {
        eprintln!("0");
        return 0;
    }
    let text = wording::announcement_text(label, project_name, event, project_path, completion_message, model_name);
    if text.is_empty() {
        eprintln!("0");
        return 0;
    }
    // A global observer finish carries no individual turn context.
    let guard_replays = event == "finish" && [label, project_name, project_path, model_name]
        .iter().all(|value| value.is_empty());
    let result = speak_exit(Speech {
        text: &text,
        voice,
        codex_home,
        play: true,
        ignore_silent: false,
        workspace: None,
        guard_replays,
    });
    eprintln!("{result}");
    result
}

/// Speak the shared attention prompt when enabled.
/// Parameters: voice - synthesis voice; codex_home - model lookup path;
/// project_name - project label; project_path - project folder.
/// Returns: zero when delivered or disabled, one on playback failure.
fn clarify(voice: &str, codex_home: &str, project_name: &str, project_path: &str) -> i32 {
    eprintln!("voice={voice:?} codex_home={codex_home:?} project_name={project_name:?} project_path={project_path:?}");
    if wording::announcements_suppressed() || !wording::announcement_enabled("attention") {
        eprintln!("0");
        return 0;
    }
    let text = wording::clarify_text(project_name, project_path);
    let result = speak_exit(Speech {
        text: &text,
        voice,
        codex_home,
        play: true,
        ignore_silent: false,
        workspace: None,
        guard_replays: false,
    });
    eprintln!("{result}");
    result
}

/// Report or update whether speech is muted.
/// Parameters: action - requested change or status; voice - confirmation voice;
/// codex_home - model lookup path.
/// Returns: zero on success, one on write failure, or two for an invalid action.
fn silent(action: &str, voice: &str, codex_home: &str) -> i32 {
    eprintln!("action={action:?} voice={voice:?} codex_home={codex_home:?}");
    if action == "status" {
        println!("{}", if settings::silent_enabled() { "on" } else { "off" });
        eprintln!("0");
        return 0;
    }
    let target = match action {
        "on" => true,
        "off" => false,
        "toggle" => !settings::silent_enabled(),
        _ => {
            eprintln!("unknown silent action: {action}");
            eprintln!("2");
            return 2;
        }
    };
    if let Err(message) = settings::set_silent(target) {
        eprintln!("{message}");
        eprintln!("1");
        return 1;
    }
    println!("{}", if target { "on" } else { "off" });
    let text = if target {
        "Agent command center silent mode enabled. Announcements muted."
    } else {
        "Agent command center silent mode unmuted. Announcements restored."
    };
    let _ = speak(Speech {
        text,
        voice,
        codex_home,
        play: true,
        ignore_silent: true,
        workspace: None,
        guard_replays: false,
    });
    eprintln!("0");
    0
}

fn speed(value: Option<&str>) -> i32 {
    match value {
        None | Some("status") => {
            println!("{}", settings::format_speed(settings::current_speed()));
            0
        }
        Some(value) => match settings::parse_speed(value) {
            Ok(speed) => match settings::set_speed(speed) {
                Ok(()) => {
                    println!("{}", settings::format_speed(speed));
                    0
                }
                Err(message) => {
                    eprintln!("{message}");
                    1
                }
            },
            Err(message) => {
                eprintln!("invalid speed: {message}");
                2
            }
        },
    }
}

fn volume(value: Option<&str>) -> i32 {
    match value {
        None | Some("status") => {
            println!("{}", settings::format_volume(settings::current_volume()));
            0
        }
        Some(value) => match settings::parse_volume(value) {
            Ok(percent) => match settings::set_volume(percent) {
                Ok(()) => {
                    println!("{}", settings::format_volume(percent));
                    0
                }
                Err(message) => {
                    eprintln!("{message}");
                    1
                }
            },
            Err(message) => {
                eprintln!("invalid volume: {message}");
                2
            }
        },
    }
}

/// Convert the synthesis result into a CLI exit status.
/// Parameters: speech - text, synthesis settings, and playback options.
/// Returns: zero for success or one for failure.
fn speak_exit(speech: Speech<'_>) -> i32 {
    eprintln!("speech={speech:?}");
    let result = if speak(speech) { 0 } else { 1 };
    eprintln!("{result}");
    result
}
