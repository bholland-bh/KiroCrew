//! The MCP side: one `ServerHandler` over rmcp's Streamable HTTP transport.
//!
//! Who calls is told apart by the bearer key on each HTTP request (the
//! `http::request::Parts` rmcp puts in the request extensions): a bot's action
//! key sees and calls the model tools only, a bot's events key `events_poll`
//! only, anything else nothing. A call naming an argument the tool does not
//! declare is refused before it runs, as the Python Guard did.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use rmcp::model::{
    CallToolRequestParams, CallToolResponse, CallToolResult, Implementation, InitializeResult,
    ListToolsResult, PaginatedRequestParams, ServerCapabilities,
};
use rmcp::service::RequestContext;
use rmcp::{ErrorData, RoleServer, ServerHandler};
use serde_json::{Map, Value, json};

use crate::approvals;
use crate::files::{self, FileError, Gate};
use crate::inbox::{Inbox, MAX_TIMEOUT_MS};
use crate::obj;
use crate::slack::Slack;
use crate::socket::SocketFeed;
use crate::tools::{HARNESS, MODEL, ToolDef};
use crate::util::{log, py_str, repr};

const SESSION_STATUSES: [&str; 3] = ["active", "processing", "suspended"];
const TITLE_MAX: usize = 200;
pub const INSTRUCTIONS: &str = "Slack. A conversation is a Slack channel or DM id, as the message you got names it. \
Threads exist: reply_in_thread with a top-level message id opens a thread under it. \
Reactions, edits of your own messages, history and threads exist{search}. \
{session}\
A person's attached file shows as a (file) line with its id; download_file saves it \
in your work dir's received/ folder, and upload_file posts a file from your work dir, \
the outbox or the workspace; a file holding a credential is refused. \
Inbound lines start with (reaction), (button), (stop) or (title) when they are \
not a message; (stop) means the person pressed Stop: end the work you are doing. \
There are no polls, no scheduled messages and no message deletes here.";

/// What reply-only mode lets the bot do, learned from what people said.
#[derive(Default)]
pub struct Seen {
    reply_threads: HashSet<(String, String)>,
    own_posts: HashSet<(String, String)>,
    react_targets: HashSet<(String, String)>,
    dm_open: HashSet<String>,
    shared_files: HashSet<String>,
}

pub struct App {
    pub slack: Slack,
    pub token: String,
    pub reply_only: bool,
    pub instructions: String,
    pub keys: HashMap<String, (String, &'static str)>,
    pub tools: Vec<ToolDef>,
    pub inbox: Inbox,
    pub feed: Option<Arc<SocketFeed>>,
    pub allowed_senders: HashSet<String>,
    pub seen: Mutex<Seen>,
    pub work_dirs: HashMap<String, PathBuf>,
    pub gate: Option<Gate>,
    pub file_max: u64,
    pub file_hosts: Vec<String>,
}

type ToolResult = Result<Value, String>;

fn arg<'a>(a: &'a Map<String, Value>, k: &str) -> &'a str {
    a.get(k).and_then(Value::as_str).unwrap_or("")
}

fn int(a: &Map<String, Value>, k: &str) -> i64 {
    a.get(k).and_then(Value::as_i64).unwrap_or(0)
}

fn pair(a: &str, b: &str) -> (String, String) {
    (a.to_string(), b.to_string())
}

impl App {
    /// Reply-only notes from one inbound event (every event, before the sender filter).
    pub fn note_trigger(&self, data: &Value) {
        let kind = data
            .get("kind")
            .and_then(Value::as_str)
            .unwrap_or("message");
        if kind != "message" {
            return;
        }
        let user = py_str(data.get("user_id"));
        if !self.allowed_senders.contains("*") && !self.allowed_senders.contains(&user) {
            return;
        }
        let conv = py_str(data.get("conversation_id"));
        let mid = py_str(data.get("message_id"));
        let thread = py_str(data.get("thread_id"));
        let mut seen = self.seen.lock().unwrap();
        seen.reply_threads
            .insert(pair(&conv, if thread.is_empty() { &mid } else { &thread }));
        seen.react_targets.insert(pair(&conv, &mid));
        seen.dm_open.insert(conv); // a person spoke here: the bot may answer here
        if let Ok(Value::Array(fs)) =
            serde_json::from_str::<Value>(data.get("files").and_then(Value::as_str).unwrap_or("[]"))
        {
            for f in fs {
                if let Some(id) = f.get("id") {
                    seen.shared_files.insert(py_str(Some(id)));
                }
            }
        }
    }

    fn check(&self, kind: &str, conv: &str, ts: &str) -> Result<(), String> {
        if !self.reply_only {
            return Ok(());
        }
        let seen = self.seen.lock().unwrap();
        let at = pair(conv, ts);
        let ok = match kind {
            "send" => seen.dm_open.contains(conv),
            "reply" => seen.reply_threads.contains(&at) || seen.dm_open.contains(conv),
            "edit" => seen.own_posts.contains(&at),
            _ => seen.react_targets.contains(&at) || seen.own_posts.contains(&at),
        };
        if ok {
            Ok(())
        } else {
            Err(format!(
                "not allowed here: this bot may {kind} only in a conversation a person \
                 wrote in, on its own posts or on a person's message"
            ))
        }
    }

    async fn api(&self, method: &str, body: Map<String, Value>) -> ToolResult {
        self.slack
            .call(method, body)
            .await
            .map_err(|e| format!("slack {method}: {}", e.0))
    }

    fn own_post(&self, conv: &str, r: &Value) {
        let ts = py_str(r.get("ts"));
        let ts = if ts.is_empty() { "None".into() } else { ts };
        self.seen.lock().unwrap().own_posts.insert(pair(conv, &ts));
    }

    fn folder_of(&self, bot: &str) -> Result<PathBuf, String> {
        let folder = self
            .work_dirs
            .get(bot)
            .ok_or("this bot has no work dir (CHANNEL_WORK_DIRS), so no file tools")?;
        std::fs::create_dir_all(folder).map_err(|e| format!("{}", e.kind()))?;
        Ok(folder.clone())
    }

    async fn run_tool(&self, name: &str, bot: &str, a: &Map<String, Value>) -> ToolResult {
        let conv = arg(a, "conversation");
        match name {
            "send_message" => {
                self.check("send", conv, "")?;
                let r = self
                    .api(
                        "chat.postMessage",
                        obj! {"channel" => conv, "text" => arg(a, "text")},
                    )
                    .await?;
                self.own_post(conv, &r);
                Ok(json!({"message_id": r.get("ts"), "conversation": conv}))
            }
            "reply_in_thread" => {
                let thread = arg(a, "thread_id");
                self.check("reply", conv, thread)?;
                let r = self
                    .api(
                        "chat.postMessage",
                        obj! {"channel" => conv, "text" => arg(a, "text"), "thread_ts" => thread},
                    )
                    .await?;
                self.own_post(conv, &r);
                Ok(json!({"message_id": r.get("ts"), "conversation": conv, "thread_id": thread}))
            }
            "update_message" => {
                let mid = arg(a, "message_id");
                self.check("edit", conv, mid)?;
                self.api(
                    "chat.update",
                    obj! {"channel" => conv, "ts" => mid, "text" => arg(a, "text")},
                )
                .await?;
                Ok(json!({"ok": true}))
            }
            "add_reaction" => {
                let mid = arg(a, "message_id");
                self.check("react", conv, mid)?;
                let emoji = arg(a, "emoji").trim_matches(':');
                self.api(
                    "reactions.add",
                    obj! {"channel" => conv, "timestamp" => mid, "name" => emoji},
                )
                .await?;
                Ok(json!({"ok": true}))
            }
            "read_history" => {
                let limit = int(a, "limit").clamp(1, 200);
                let r = self
                    .api(
                        "conversations.history",
                        obj! {"channel" => conv, "limit" => limit},
                    )
                    .await?;
                Ok(json!({"messages": r.get("messages").cloned().unwrap_or(json!([]))}))
            }
            "read_thread" => {
                let limit = int(a, "limit").clamp(1, 200);
                let r = self
                    .api(
                        "conversations.replies",
                        obj! {"channel" => conv, "ts" => arg(a, "thread_id"), "limit" => limit},
                    )
                    .await?;
                Ok(json!({"messages": r.get("messages").cloned().unwrap_or(json!([]))}))
            }
            "search" => {
                let limit = int(a, "limit").clamp(1, 100);
                let r = self
                    .api(
                        "search.messages",
                        obj! {"query" => arg(a, "query"), "count" => limit},
                    )
                    .await?;
                let matches = r.pointer("/messages/matches").cloned().unwrap_or(json!([]));
                Ok(json!({"messages": matches}))
            }
            "set_session_status" => {
                let status = arg(a, "status");
                if !SESSION_STATUSES.contains(&status) {
                    let mut all = SESSION_STATUSES.to_vec();
                    all.sort();
                    return Err(format!("status must be one of {}", all.join(", ")));
                }
                let thread = arg(a, "thread_id");
                let mut wher = obj! {"channel_id" => conv};
                if !thread.is_empty() {
                    wher.insert("thread_ts".into(), json!(thread));
                }
                let mut body = wher.clone();
                body.insert("status".into(), json!(status));
                self.api("agents.sessions.setStatus", body).await?;
                let title: String = arg(a, "title").trim().chars().take(TITLE_MAX).collect();
                if !title.is_empty() {
                    if let Some(feed) = &self.feed {
                        feed.own_titles
                            .lock()
                            .unwrap()
                            .insert(pair(conv, thread), title.clone());
                    }
                    let mut body = wher;
                    body.insert("title".into(), json!(title));
                    self.api("agents.sessions.rename", body).await?;
                }
                Ok(json!({"ok": true}))
            }
            "upload_file" => {
                let folder = self.folder_of(bot)?;
                let Some(gate) = &self.gate else {
                    return Err(
                        "no file check is configured (CHANNEL_FILE_GATE), so no uploads".into(),
                    );
                };
                let thread = arg(a, "thread_id");
                if thread.is_empty() {
                    self.check("send", conv, thread)?;
                } else {
                    self.check("reply", conv, thread)?;
                }
                let r = files::upload(
                    &self.slack,
                    gate,
                    bot,
                    &folder,
                    self.file_max,
                    conv,
                    arg(a, "path"),
                    thread,
                    arg(a, "title"),
                    arg(a, "comment"),
                )
                .await
                .map_err(|e| match e {
                    FileError::Refused(m) | FileError::Io(m) => m,
                    FileError::Slack(m) => format!("slack files upload: {m}"),
                })?;
                log(
                    "file_upload",
                    json!({"conversation": conv, "size": r["size"]}),
                );
                Ok(r)
            }
            "download_file" => {
                let folder = self.folder_of(bot)?;
                let fid = arg(a, "file_id");
                if self.reply_only && !self.seen.lock().unwrap().shared_files.contains(fid) {
                    return Err("not allowed here: only a file a person posted to this bot".into());
                }
                let r = files::download(
                    &self.slack,
                    &self.token,
                    &folder,
                    self.file_max,
                    fid,
                    &self.file_hosts,
                )
                .await
                .map_err(|e| match e {
                    FileError::Refused(m) => m,
                    FileError::Slack(m) => format!("slack files.info: {m}"),
                    FileError::Io(m) => format!("download failed: {m}"),
                })?;
                log("file_download", json!({"file_id": fid, "size": r["size"]}));
                Ok(r)
            }
            "events_poll" => {
                let ev = arg(a, "name");
                if ev != "message.received" {
                    return Err(format!("no event {}", repr(ev)));
                }
                let raw = arg(a, "cursor");
                let cursor: i64 = if raw.is_empty() {
                    0
                } else {
                    raw.trim().parse().map_err(|_| {
                        format!("invalid literal for int() with base 10: {}", repr(raw))
                    })?
                };
                let wait = int(a, "timeoutMs").clamp(0, MAX_TIMEOUT_MS) as u64;
                Ok(self
                    .inbox
                    .poll(bot, cursor, Duration::from_millis(wait))
                    .await)
            }
            "post_approval" => {
                let thread = arg(a, "thread_id");
                let title = arg(a, "title");
                let blocks = approvals::card_blocks(
                    bot,
                    arg(a, "request_id"),
                    title,
                    arg(a, "reason"),
                    arg(a, "arguments"),
                );
                let mut body = obj! {
                    "channel" => conv,
                    "text" => format!("Approval needed: {}", title.chars().take(300).collect::<String>()),
                    "blocks" => blocks,
                };
                if !thread.is_empty() {
                    body.insert("thread_ts".into(), json!(thread));
                }
                let r = self.api("chat.postMessage", body).await?;
                Ok(json!({"message_id": r.get("ts"), "conversation": conv}))
            }
            "update_approval" => {
                let text: String = arg(a, "text").chars().take(approvals::TEXT_MAX).collect();
                let mut line = approvals::escape(&text);
                let by = arg(a, "by_user");
                if approvals::is_user_id(by) {
                    // Only a plain member id becomes a mention, so it cannot carry markup.
                    line.push_str(&format!(" (<@{by}>)"));
                }
                self.api(
                    "chat.update",
                    obj! {
                        "channel" => conv,
                        "ts" => arg(a, "message_id"),
                        "text" => text,
                        "blocks" => json!([{"type": "section", "text": {"type": "mrkdwn", "text": line}}]),
                    },
                )
                .await?;
                Ok(json!({"ok": true}))
            }
            "notify_user" => {
                let thread = arg(a, "thread_id");
                let text: String = arg(a, "text").chars().take(approvals::TEXT_MAX).collect();
                let mut body = obj! {"channel" => conv, "user" => arg(a, "user"), "text" => text};
                if !thread.is_empty() {
                    body.insert("thread_ts".into(), json!(thread));
                }
                self.api("chat.postEphemeral", body).await?;
                Ok(json!({"ok": true}))
            }
            other => Err(format!("Unknown tool: {other}")),
        }
    }
}

#[derive(Clone)]
pub struct Handler(pub Arc<App>);

fn caller(app: &App, ctx: &RequestContext<RoleServer>) -> Option<(String, &'static str)> {
    let parts = ctx.extensions.get::<axum::http::request::Parts>()?;
    let raw = parts.headers.get("authorization")?.to_str().ok()?;
    let key = raw.strip_prefix("Bearer ").unwrap_or(raw).trim();
    if key.is_empty() {
        return None;
    }
    app.keys.get(key).cloned()
}

fn text_result(text: String, is_error: bool) -> CallToolResult {
    let r: CallToolResult = serde_json::from_value(json!({
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }))
    .expect("tool result shape");
    r
}

impl ServerHandler for Handler {
    fn get_info(&self) -> InitializeResult {
        InitializeResult::new(ServerCapabilities::builder().enable_tools().build())
            .with_server_info(Implementation::new("kirocrew-channel-slack", "0.1.0"))
            .with_instructions(self.0.instructions.clone())
    }

    async fn list_tools(
        &self,
        _request: Option<PaginatedRequestParams>,
        ctx: RequestContext<RoleServer>,
    ) -> Result<ListToolsResult, ErrorData> {
        let audience = caller(&self.0, &ctx).map(|w| w.1);
        let tools: Vec<Value> = self
            .0
            .tools
            .iter()
            .filter(|t| Some(t.audience) == audience)
            .map(ToolDef::wire)
            .collect();
        serde_json::from_value(json!({"tools": tools}))
            .map_err(|e| ErrorData::internal_error(e.to_string(), None))
    }

    async fn call_tool(
        &self,
        request: CallToolRequestParams,
        ctx: RequestContext<RoleServer>,
    ) -> Result<CallToolResponse, ErrorData> {
        let app = &self.0;
        let name = request.name.to_string();
        let Some((bot, audience)) = caller(app, &ctx) else {
            return Ok(text_result(
                "this caller is not allowed to use this channel".into(),
                true,
            )
            .into());
        };
        let Some(tool) = app
            .tools
            .iter()
            .find(|t| t.name == name && t.audience == audience)
        else {
            return Ok(
                text_result(format!("no tool {} on this channel", repr(&name)), true).into(),
            );
        };
        let args = request.arguments.unwrap_or_default();
        if let Some(msg) = tool.unknown_args(&args) {
            return Ok(text_result(msg, true).into());
        }
        let bound = match tool.bind(&args) {
            Ok(b) => b,
            Err(msg) => {
                return Ok(text_result(format!("Error executing tool {name}: {msg}"), true).into());
            }
        };
        // Each tool checks its caller kind again, as the Python tools did.
        if (audience == MODEL) != (tool.audience == MODEL)
            || (name == "events_poll" && audience != HARNESS)
        {
            return Ok(text_result(
                format!(
                    "Error executing tool {name}: this caller is not allowed to use this channel"
                ),
                true,
            )
            .into());
        }
        let result = match app.run_tool(&name, &bot, &bound).await {
            Ok(v) => {
                let text = serde_json::to_string_pretty(&v).unwrap_or_default();
                let r: CallToolResult = serde_json::from_value(json!({
                    "content": [{"type": "text", "text": text}],
                    "isError": false,
                    "structuredContent": v,
                }))
                .expect("tool result shape");
                r
            }
            Err(msg) => text_result(format!("Error executing tool {name}: {msg}"), true),
        };
        Ok(result.into())
    }
}
