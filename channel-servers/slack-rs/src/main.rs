//! `kirocrew-channel-slack`: the Slack channel MCP server, one process per Slack
//! app, serving Streamable HTTP on `127.0.0.1:$CHANNEL_PORT/mcp`.
//!
//! A drop-in for `python -m kirocrew_channel_slack`: the same environment
//! contract (see `src/kirocrew_channel_slack/server.py`), the
//! same tools, queue and state files.

mod approvals;
mod files;
mod inbox;
mod server;
mod slack;
mod socket;
mod tools;
mod util;

use std::collections::{HashMap, HashSet};
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::serve::ListenerExt;
use rmcp::transport::streamable_http_server::session::local::LocalSessionManager;
use rmcp::transport::streamable_http_server::{StreamableHttpServerConfig, StreamableHttpService};
use serde_json::{Value, json};

use crate::server::{App, Handler, INSTRUCTIONS, Seen};
use crate::slack::{REAL_BASE, Slack};
use crate::socket::SocketFeed;
use crate::util::log;

const TOKEN_NAMES: [&str; 2] = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"];

fn die(msg: impl std::fmt::Display) -> ! {
    eprintln!("{msg}");
    std::process::exit(1)
}

/// Tokens from a `KEY=value` file only its owner can read. Values are never logged.
fn read_env_file(path: &Path) -> HashMap<String, String> {
    let meta = std::fs::metadata(path).unwrap_or_else(|e| die(format!("{}: {e}", path.display())));
    // SAFETY: getuid has no preconditions.
    let uid = unsafe { libc::getuid() };
    if meta.mode() & 0o077 != 0 || meta.uid() != uid {
        die(format!(
            "{} must be owned by this user with mode 0600",
            path.display()
        ));
    }
    let text =
        std::fs::read_to_string(path).unwrap_or_else(|e| die(format!("{}: {e}", path.display())));
    let mut out = HashMap::new();
    for line in text.lines() {
        if let Some((name, value)) = line.trim().split_once('=') {
            let name = name.trim();
            if TOKEN_NAMES.contains(&name) {
                let v = value.trim().trim_matches(|c| c == '\'' || c == '"');
                out.insert(name.to_string(), v.to_string());
            }
        }
    }
    out
}

fn json_env(env: &HashMap<String, String>, name: &str) -> serde_json::Map<String, Value> {
    let raw = env
        .get(name)
        .map(String::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or("{}");
    match serde_json::from_str::<Value>(raw) {
        Ok(Value::Object(m)) => m,
        Ok(_) => die(format!("{name} must be a JSON object")),
        Err(e) => die(format!("{name}: {e}")),
    }
}

fn vet_base(base: &str, real: bool) -> String {
    if real {
        if !base.is_empty() && format!("{}/", base.trim_end_matches('/')) != REAL_BASE {
            die(format!(
                "CHANNEL_REAL=1 talks to {REAL_BASE} only; unset SLACK_API_BASE"
            ));
        }
        return REAL_BASE.into();
    }
    let loopback = url::Url::parse(base).ok().is_some_and(|u| {
        u.scheme() == "http"
            && matches!(
                u.host_str(),
                Some("127.0.0.1" | "localhost" | "[::1]" | "::1")
            )
    });
    if !loopback {
        die("SLACK_API_BASE must be a loopback http:// fake Slack unless CHANNEL_REAL=1");
    }
    base.into()
}

fn main() {
    let env: HashMap<String, String> = std::env::vars().collect();
    let port: u16 = env
        .get("CHANNEL_PORT")
        .and_then(|p| p.parse().ok())
        .filter(|p| *p > 0)
        .unwrap_or_else(|| die("CHANNEL_PORT is not set"));
    // The tokens now live in this process's memory only; nothing it starts inherits them.
    // SAFETY: no other thread exists yet (the runtime is built below).
    unsafe {
        for n in TOKEN_NAMES {
            std::env::remove_var(n);
        }
    }
    let _ = rustls::crypto::aws_lc_rs::default_provider().install_default();
    let rt = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap_or_else(|e| die(e));
    rt.block_on(run(env, port));
}

async fn run(env: HashMap<String, String>, port: u16) {
    let get = |k: &str| env.get(k).cloned().unwrap_or_default();
    let real = get("CHANNEL_REAL") == "1";
    let mut tokens: HashMap<String, String> = TOKEN_NAMES
        .iter()
        .map(|n| (n.to_string(), get(n)))
        .collect();
    if !get("SLACK_ENV_FILE").is_empty() {
        tokens.extend(read_env_file(Path::new(&get("SLACK_ENV_FILE"))));
    }
    let token = tokens["SLACK_BOT_TOKEN"].clone();
    if token.is_empty() {
        die("SLACK_BOT_TOKEN is not set (env or SLACK_ENV_FILE)");
    }
    if real && tokens["SLACK_APP_TOKEN"].is_empty() {
        die("CHANNEL_REAL=1 needs SLACK_APP_TOKEN (xapp-, connections:write)");
    }
    let base = vet_base(&get("SLACK_API_BASE"), real);
    let slack = Slack::new(&base, &token, real);
    let (auth, headers) = slack
        .auth_test()
        .await
        .unwrap_or_else(|e| die(format!("slack auth.test: {}", e.0)));
    let bot_user = {
        let u = get("SLACK_BOT_USER_ID");
        if u.is_empty() {
            util::py_str(auth.get("user_id"))
        } else {
            u
        }
    };
    let scopes: HashSet<String> = headers
        .get("x-oauth-scopes")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    let has_assistant = scopes.contains("assistant:write");

    let mut keys = HashMap::new();
    for (k, b) in json_env(&env, "CHANNEL_ACTION_KEYS") {
        keys.insert(k, (util::py_str(Some(&b)), tools::MODEL));
    }
    for (k, b) in json_env(&env, "CHANNEL_EVENT_KEYS") {
        keys.insert(k, (util::py_str(Some(&b)), tools::HARNESS));
    }
    let mut allow: HashMap<String, Vec<String>> = HashMap::new();
    for (b, users) in json_env(&env, "CHANNEL_ALLOW_SENDERS") {
        let list = users
            .as_array()
            .map(|a| a.iter().map(|u| util::py_str(Some(u))).collect())
            .unwrap_or_default();
        allow.insert(b, list);
    }
    let allowed_senders: HashSet<String> = allow.values().flatten().cloned().collect();
    let state_dir = Some(get("CHANNEL_STATE_DIR"))
        .filter(|s| !s.is_empty())
        .map(PathBuf::from);
    if let Some(d) = &state_dir {
        std::fs::create_dir_all(d).unwrap_or_else(|e| die(format!("{}: {e}", d.display())));
    }
    let own: HashSet<String> = [bot_user.clone()]
        .into_iter()
        .filter(|u| !u.is_empty())
        .collect();
    let reply_only = get("SLACK_REPLY_ONLY") == "1";
    let work_dirs = files::work_dirs(&get("CHANNEL_WORK_DIRS")).unwrap_or_else(|e| die(e));
    let gate = files::file_gate(&get("CHANNEL_FILE_GATE")).unwrap_or_else(|e| die(e));
    let file_max: u64 = Some(get("CHANNEL_FILE_MAX_BYTES"))
        .filter(|s| !s.is_empty())
        .map(|s| {
            s.parse()
                .unwrap_or_else(|_| die("CHANNEL_FILE_MAX_BYTES is not a number"))
        })
        .unwrap_or(files::DEFAULT_MAX_BYTES);
    let file_hosts = if real {
        vec![files::SLACK_FILE_HOST.to_string()]
    } else {
        vec![
            url::Url::parse(&base)
                .ok()
                .and_then(|u| u.host_str().map(|h| h.trim_matches(['[', ']']).to_string()))
                .unwrap_or_else(|| "127.0.0.1".into()),
        ]
    };
    let account = Some(get("CHANNEL_ACCOUNT"))
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| "default".into());
    let inbox = inbox::Inbox::new(
        "slack",
        &account,
        allow,
        state_dir.as_ref().map(|d| d.join("inbox.json")),
        own,
    );
    let feed = real.then(|| {
        Arc::new(SocketFeed::new(
            tokens["SLACK_APP_TOKEN"].clone(),
            slack.clone(),
            bot_user.clone(),
            state_dir.as_ref().map(|d| d.join("socket-journal.jsonl")),
            inbox.fetched(),
            get("SLACK_SEED_SINCE_S").parse().unwrap_or(0.0),
        ))
    });
    let instructions = INSTRUCTIONS
        .replace("{search}", if real { "" } else { ", and search" })
        .replace(
            "{session}",
            if has_assistant {
                "This is a Slack agent app: set_session_status shows working, waiting or \
                 idle on the thread, and can rename it. "
            } else {
                ""
            },
        );
    let app = Arc::new(App {
        slack: slack.clone(),
        token,
        reply_only,
        instructions,
        keys,
        tools: tools::catalog(reply_only, file_max, real, has_assistant),
        inbox,
        feed: feed.clone(),
        allowed_senders,
        seen: Mutex::new(Seen::default()),
        work_dirs,
        gate,
        file_max,
        file_hosts,
    });

    if let Some(f) = &feed {
        // Where a person wrote before this start is in the journal: replay it, so a
        // restart does not shut a reply-only bot out of a DM or thread it was answering.
        for u in f.rows_from(0) {
            if !app.inbox.is_own(&u) {
                app.note_trigger(&app.inbox.event_of(&u)["data"]);
            }
        }
        tokio::spawn(f.clone().run());
    }
    tokio::spawn(inbox_loop(app.clone(), slack, feed));

    let mut sessions = LocalSessionManager::default();
    // The bot facade and the events shim keep one session for the process's life,
    // as the Python server did: no idle close, no SSE priming events, and no copy
    // of answered requests kept for an SSE resume neither client makes (a poll
    // answer can hold 50 events).
    sessions.session_config.keep_alive = None;
    sessions.session_config.sse_retry = None;
    sessions.session_config.completed_cache_ttl = Duration::ZERO;
    let mut config = StreamableHttpServerConfig::default();
    config.sse_retry = None;
    let handler = Handler(app);
    let service =
        StreamableHttpService::new(move || Ok(handler.clone()), Arc::new(sessions), config);
    let router = axum::Router::new().nest_service("/mcp", service);
    let listener = tokio::net::TcpListener::bind(("127.0.0.1", port))
        .await
        .unwrap_or_else(|e| die(format!("bind 127.0.0.1:{port}: {e}")))
        // Small SSE frames go out at once (no Nagle wait on the long polls).
        .tap_io(|tcp| {
            let _ = tcp.set_nodelay(true);
        });
    log("listening", json!({"port": port, "real": real}));
    axum::serve(listener, router)
        .await
        .unwrap_or_else(|e| die(e));
}

/// The one reader of the platform feed (Socket Mode rows, or the fake's `events.poll`).
async fn inbox_loop(app: Arc<App>, slack: Slack, feed: Option<Arc<SocketFeed>>) {
    log(
        "inbox_start",
        json!({"fetched": app.inbox.fetched(), "pending": app.inbox.pending()}),
    );
    loop {
        let offset = app.inbox.fetched() + 1;
        let ups: Vec<Value> = match &feed {
            Some(f) => f.fetch(offset).await,
            None => {
                match slack
                    .call("events.poll", obj! {"offset" => offset, "timeout_s" => 20})
                    .await
                {
                    Ok(r) => r["updates"].as_array().cloned().unwrap_or_default(),
                    Err(_) => {
                        tokio::time::sleep(Duration::from_secs(1)).await;
                        Vec::new()
                    }
                }
            }
        };
        for event in app.inbox.take(&ups) {
            app.note_trigger(&event["data"]);
        }
        if ups.is_empty() && feed.is_none() {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }
}
