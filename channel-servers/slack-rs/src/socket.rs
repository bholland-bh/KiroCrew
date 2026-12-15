//! Real Slack inbound: Socket Mode envelopes -> a durable journal -> the inbox.
//!
//! Same rules and the same journal file (`socket-journal.jsonl`) as the Python
//! `socket_feed.py`: each envelope becomes one row with the next sequence
//! number, is appended and fsynced, and only then acked to Slack. A row key
//! already held is dropped (Slack retries, a mention arriving as both `message`
//! and `app_mention`, backfill). On every `hello` the feed reads
//! `conversations.history` / `conversations.replies` after the newest ts it
//! holds per conversation and recent thread.

use std::collections::{HashMap, HashSet};
use std::io::Write;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::{Map, Value, json};
use tokio::sync::Notify;
use tokio_tungstenite::tungstenite::Message;

use crate::files::file_rows;
use crate::obj;
use crate::slack::Slack;
use crate::util::{as_f64, log, now_s, py_str};

const SAID: [&str; 5] = [
    "",
    "thread_broadcast",
    "file_share",
    "bot_message",
    "me_message",
];
const EVENT_STOPPED: &str = "agent_session_stopped";
const EVENT_TITLE: &str = "agent_session_title_changed";
const KEEP_ROWS: usize = 5_000;
const COMPACT_AT: usize = 10_000;
const BACKFILL_MAX: usize = 1_000;
// shortcut: an older thread's replies sent while down are lost; raise it or keep
// a per-thread mark file if bots work in many threads at once.
const BACKFILL_THREADS: usize = 20;
const SEED_TYPES: &str = "public_channel,im";
const PING_EVERY: Duration = Duration::from_secs(10);
const SILENT_LIMIT: Duration = Duration::from_secs(30);

fn s(v: Option<&Value>) -> String {
    py_str(v)
}

/// (key, inbox message) for a Slack event, or None when it is not delivered.
pub fn message_update(ev: &Value, bot_user: &str) -> Option<(String, Value)> {
    let kind = ev.get("type").and_then(Value::as_str).unwrap_or("");
    if kind == "reaction_added" {
        let item = ev.get("item").cloned().unwrap_or(json!({}));
        if item.get("type").and_then(Value::as_str) != Some("message") {
            return None;
        }
        let user = s(ev.get("user"));
        let name = s(ev.get("reaction"));
        let key = format!("reaction:{}:{user}:{name}", s(ev.get("event_ts")));
        let msg = json!({
            "kind": "reaction",
            "key": key,
            "message_id": item.get("ts"),
            "conversation": item.get("channel"),
            "user": user,
            "text": format!("(reaction) :{name}: on message {}", s(item.get("ts"))),
            "thread": null,
            "mentions_bot": false,
            "ts": as_f64(ev.get("event_ts")),
        });
        return Some((key, msg));
    }
    if kind == EVENT_STOPPED || kind == EVENT_TITLE {
        let channel = s(ev.get("channel"));
        let thread = s(ev.get("thread_ts"));
        if channel.is_empty() {
            return None;
        }
        let title = s(ev.get("title")).trim().to_string();
        let stopped = kind == EVENT_STOPPED;
        let key = format!("{kind}:{channel}:{thread}:{}", s(ev.get("event_ts")));
        let msg = json!({
            "kind": if stopped { "stop" } else { "title" },
            "key": key,
            "message_id": if thread.is_empty() { s(ev.get("event_ts")) } else { thread.clone() },
            "conversation": channel,
            "user": s(ev.get("user")),
            "text": if stopped { "(stop) the person pressed Stop".to_string() } else { format!("(title) {title}") },
            "value": if stopped { String::new() } else { title },
            "thread": if thread.is_empty() { Value::Null } else { json!(thread) },
            "mentions_bot": false,
            "ts": as_f64(ev.get("event_ts")),
        });
        return Some((key, msg));
    }
    if kind != "message" && kind != "app_mention" {
        return None;
    }
    let subtype = s(ev.get("subtype"));
    let hidden = ev
        .get("hidden")
        .is_some_and(|h| h.as_bool() != Some(false) && !h.is_null());
    if !SAID.contains(&subtype.as_str()) || hidden {
        return None;
    }
    let channel = s(ev.get("channel"));
    let ts = s(ev.get("ts"));
    if channel.is_empty() || ts.is_empty() {
        return None;
    }
    let text = s(ev.get("text"));
    let thread = s(ev.get("thread_ts"));
    let user = {
        let u = s(ev.get("user"));
        if u.is_empty() { s(ev.get("bot_id")) } else { u }
    };
    let key = format!("message:{channel}:{ts}");
    let msg = json!({
        "kind": "message",
        "key": key,
        "message_id": ts,
        "conversation": channel,
        "user": user,
        "mentions_bot": !bot_user.is_empty() && text.contains(&format!("<@{bot_user}>")),
        "text": text,
        "thread": if !thread.is_empty() && thread != ts { json!(thread) } else { Value::Null },
        "ts": ts.parse::<f64>().unwrap_or(0.0),
        "files": file_rows(ev.get("files")),
    });
    Some((key, msg))
}

/// One row per action of a `block_actions` payload: the raw ids, no meaning.
pub fn interactive_updates(payload: &Value) -> Vec<(String, Value)> {
    if payload.get("type").and_then(Value::as_str) != Some("block_actions") {
        return Vec::new();
    }
    let user = s(payload.pointer("/user/id"));
    let container = payload.get("container").cloned().unwrap_or(json!({}));
    let channel = {
        let c = s(payload.pointer("/channel/id"));
        if c.is_empty() {
            s(container.get("channel_id"))
        } else {
            c
        }
    };
    let message = payload.get("message").cloned().unwrap_or(json!({}));
    let ts = {
        let t = s(container.get("message_ts"));
        if t.is_empty() {
            s(message.get("ts"))
        } else {
            t
        }
    };
    let thread = s(message.get("thread_ts"));
    let mut out = Vec::new();
    for act in payload
        .get("actions")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default()
    {
        let action_id = s(act.get("action_id"));
        let mut value = act.get("value").cloned().unwrap_or(Value::Null);
        if value.is_null()
            && let Some(sel) = act.get("selected_option").filter(|v| !v.is_null())
        {
            value = sel.get("value").cloned().unwrap_or(Value::Null);
        }
        let value_s = s(Some(&value));
        let key = format!(
            "interactive:{}:{action_id}:{}",
            s(payload.get("trigger_id")),
            s(act.get("action_ts"))
        );
        let msg = json!({
            "kind": "interactive",
            "key": key,
            "message_id": ts,
            "conversation": channel,
            "user": user,
            "text": format!("(button) {action_id} {value_s}").trim().to_string(),
            "action_id": action_id,
            "value": value_s,
            "thread": if !thread.is_empty() && thread != ts { json!(thread) } else { Value::Null },
            "mentions_bot": false,
            "ts": as_f64(act.get("action_ts")),
        });
        out.push((key, msg));
    }
    out
}

struct Journal {
    rows: Vec<Value>,
    keys: HashSet<String>,
    latest: HashMap<String, String>,
    /// (conversation, thread ts) -> newest reply ts, most recent thread last.
    latest_thread: Vec<((String, String), String)>,
    seq: i64,
}

impl Journal {
    fn remember(&mut self, row: Value) {
        if let Some(k) = row.get("key").and_then(Value::as_str) {
            self.keys.insert(k.to_string());
        }
        let m = &row["message"];
        if s(m.get("key")).starts_with("message:") {
            let conv = s(m.get("conversation"));
            let ts = s(m.get("message_id"));
            let thread = s(m.get("thread"));
            let tsf: f64 = ts.parse().unwrap_or(0.0);
            if !thread.is_empty() {
                let at = (conv, thread);
                let old = match self.latest_thread.iter().position(|(w, _)| *w == at) {
                    Some(i) => self.latest_thread.remove(i).1,
                    None => "0".into(),
                };
                let keep = if tsf > old.parse().unwrap_or(0.0) {
                    ts
                } else {
                    old
                };
                self.latest_thread.push((at, keep));
                while self.latest_thread.len() > BACKFILL_THREADS {
                    self.latest_thread.remove(0);
                }
            } else if tsf
                > self
                    .latest
                    .get(&conv)
                    .and_then(|t| t.parse().ok())
                    .unwrap_or(0.0)
            {
                self.latest.insert(conv, ts);
            }
        }
        self.rows.push(row);
    }
}

pub struct SocketFeed {
    app_token: String,
    web: Slack,
    bot_user: String,
    journal_path: Option<PathBuf>,
    j: Mutex<Journal>,
    seed_since_s: f64,
    /// (channel, thread) -> the title this server last set (Slack echoes our rename).
    pub own_titles: Mutex<HashMap<(String, String), String>>,
    pub arrived: Notify,
}

impl SocketFeed {
    pub fn new(
        app_token: String,
        web: Slack,
        bot_user: String,
        journal_path: Option<PathBuf>,
        start_seq: i64,
        seed_since_s: f64,
    ) -> Self {
        let mut j = Journal {
            rows: Vec::new(),
            keys: HashSet::new(),
            latest: HashMap::new(),
            latest_thread: Vec::new(),
            seq: start_seq,
        };
        if let Some(p) = &journal_path
            && let Ok(raw) = std::fs::read_to_string(p)
        {
            for line in raw.lines() {
                // A line cut by kill -9 mid-write: its envelope was never acked.
                if let Ok(row) = serde_json::from_str::<Value>(line)
                    && row.get("key").is_some()
                    && row.get("update_id").and_then(Value::as_i64).is_some()
                {
                    j.remember(row);
                }
            }
        }
        j.seq = j
            .rows
            .iter()
            .filter_map(|r| r["update_id"].as_i64())
            .fold(start_seq, i64::max);
        SocketFeed {
            app_token,
            web,
            bot_user,
            journal_path,
            j: Mutex::new(j),
            seed_since_s,
            own_titles: Mutex::new(HashMap::new()),
            arrived: Notify::new(),
        }
    }

    /// Journal one message unless its key was seen. True when it was new.
    pub fn take(&self, key: &str, message: Value, via: &str) -> bool {
        let mut j = self.j.lock().unwrap();
        if j.keys.contains(key) {
            return false;
        }
        let row = json!({"update_id": j.seq + 1, "key": key, "via": via, "message": message});
        if let Some(p) = &self.journal_path {
            let mut fh = std::fs::OpenOptions::new()
                .create(true)
                .append(true)
                .open(p)
                .expect("open socket journal");
            fh.write_all(format!("{row}\n").as_bytes())
                .expect("write socket journal");
            fh.sync_all().expect("fsync socket journal");
        }
        j.seq += 1;
        j.remember(row);
        drop(j);
        self.arrived.notify_waiters();
        true
    }

    fn own_title(&self, msg: &Value) -> bool {
        if msg.get("kind").and_then(Value::as_str) != Some("title") {
            return false;
        }
        let at = (s(msg.get("conversation")), s(msg.get("thread")));
        let mut titles = self.own_titles.lock().unwrap();
        if titles.get(&at).map(String::as_str) == msg.get("value").and_then(Value::as_str) {
            titles.remove(&at); // one echo per rename
            return true;
        }
        false
    }

    fn on_request(&self, env: &Value) {
        let kind = env.get("type").and_then(Value::as_str).unwrap_or("");
        let mut rows = Vec::new();
        if kind == "events_api" {
            let ev = env.pointer("/payload/event").cloned().unwrap_or(json!({}));
            if let Some(got) = message_update(&ev, &self.bot_user)
                && !self.own_title(&got.1)
            {
                rows.push(got);
            }
        } else if kind == "interactive" {
            rows = interactive_updates(env.get("payload").unwrap_or(&Value::Null));
        }
        for (key, msg) in rows {
            let k = msg["kind"].clone();
            let new = self.take(&key, msg, "socket");
            log(
                "socket_event",
                json!({"row_kind": k, "new": new, "retry": env.get("retry_attempt")}),
            );
        }
    }

    /// Rows with `update_id >= offset`; waits up to a second for one when none.
    pub async fn fetch(&self, offset: i64) -> Vec<Value> {
        let notified = self.arrived.notified();
        let out = self.rows_from(offset);
        if !out.is_empty() {
            return out;
        }
        let _ = tokio::time::timeout(Duration::from_secs(1), notified).await;
        self.rows_from(offset)
    }

    pub fn rows_from(&self, offset: i64) -> Vec<Value> {
        let mut j = self.j.lock().unwrap();
        let out: Vec<Value> = j
            .rows
            .iter()
            .filter(|r| r["update_id"].as_i64().unwrap_or(0) >= offset)
            .map(|r| json!({"update_id": r["update_id"], "message": r["message"]}))
            .collect();
        if j.rows.len() > COMPACT_AT {
            self.compact(&mut j, offset);
        }
        out
    }

    fn compact(&self, j: &mut Journal, offset: i64) {
        // shortcut: a conversation quiet for KEEP_ROWS rows loses its backfill mark;
        // keep a per-conversation mark file if that matters.
        let n = j.rows.len();
        let rows = std::mem::take(&mut j.rows);
        let keep: Vec<Value> = rows
            .into_iter()
            .enumerate()
            .filter(|(i, r)| r["update_id"].as_i64().unwrap_or(0) >= offset || *i >= n - KEEP_ROWS)
            .map(|(_, r)| r)
            .collect();
        j.keys.clear();
        j.latest.clear();
        j.latest_thread.clear();
        for r in keep.iter().cloned() {
            j.remember(r);
        }
        if let Some(p) = &self.journal_path {
            let tmp = p.with_extension("tmp");
            let body: String = keep.iter().map(|r| format!("{r}\n")).collect();
            std::fs::write(&tmp, body).expect("write compacted journal");
            std::fs::rename(&tmp, p).expect("replace journal");
        }
    }

    async fn seed_marks(&self, marks: &mut HashMap<String, String>) {
        let start = format!("{:.6}", now_s() - self.seed_since_s);
        let mut cursor = String::new();
        loop {
            let mut body = obj! {"types" => SEED_TYPES, "exclude_archived" => true, "limit" => 200};
            if !cursor.is_empty() {
                body.insert("cursor".into(), json!(cursor));
            }
            match self.web.call("users.conversations", body).await {
                Ok(r) => {
                    for c in r["channels"].as_array().cloned().unwrap_or_default() {
                        marks.entry(s(c.get("id"))).or_insert_with(|| start.clone());
                    }
                    cursor = s(r.pointer("/response_metadata/next_cursor"));
                    if cursor.is_empty() {
                        break;
                    }
                }
                Err(e) => {
                    log("seed_failed", json!({"error": e.0}));
                    break;
                }
            }
        }
    }

    async fn read_pages(&self, kind: &str, conv: &str, base: Map<String, Value>) {
        let method = if kind == "history" {
            "conversations.history"
        } else {
            "conversations.replies"
        };
        let (mut added, mut read, mut cursor) = (0, 0usize, String::new());
        while read < BACKFILL_MAX {
            let mut body = base.clone();
            if !cursor.is_empty() {
                body.insert("cursor".into(), json!(cursor));
            }
            let r = match self.web.call(method, body).await {
                Ok(r) => r,
                Err(e) => {
                    log(
                        "backfill_failed",
                        json!({"row_kind": kind, "conversation": conv, "error": e.0}),
                    );
                    return;
                }
            };
            let msgs = r["messages"].as_array().cloned().unwrap_or_default();
            read += msgs.len();
            for mut ev in msgs {
                if let Some(o) = ev.as_object_mut() {
                    o.insert("channel".into(), json!(conv));
                }
                if let Some((k, m)) = message_update(&ev, &self.bot_user)
                    && self.take(&k, m, "backfill")
                {
                    added += 1;
                }
            }
            cursor = s(r.pointer("/response_metadata/next_cursor"));
            if r.get("has_more").and_then(Value::as_bool) != Some(true) || cursor.is_empty() {
                break;
            }
        }
        log(
            "backfill",
            json!({"row_kind": kind, "conversation": conv, "added": added}),
        );
    }

    /// Read what was said while no socket was open.
    async fn backfill(self: Arc<Self>) {
        let (mut marks, threads) = {
            let j = self.j.lock().unwrap();
            (j.latest.clone(), j.latest_thread.clone())
        };
        if self.seed_since_s > 0.0 {
            self.seed_marks(&mut marks).await;
        }
        for (conv, oldest) in marks {
            let body = obj! {"channel" => conv, "oldest" => oldest, "limit" => 200};
            self.read_pages("history", &conv, body).await;
        }
        for ((conv, thread), oldest) in threads.into_iter().rev() {
            let body = obj! {"channel" => conv, "ts" => thread, "oldest" => oldest, "limit" => 200};
            self.read_pages("replies", &conv, body).await;
        }
    }

    /// Connect, read, ack, reconnect; forever.
    pub async fn run(self: Arc<Self>) {
        let mut delay = Duration::from_secs(1);
        loop {
            match self.clone().session().await {
                Ok(()) => delay = Duration::from_secs(1),
                Err(e) => {
                    log("socket_error", json!({"error": e}));
                    tokio::time::sleep(delay).await;
                    delay = (delay * 2).min(Duration::from_secs(30));
                }
            }
        }
    }

    /// One Socket Mode connection, until Slack says disconnect or it goes quiet.
    async fn session(self: Arc<Self>) -> Result<(), String> {
        let (r, _) = self
            .web
            .call_as(&self.app_token, "apps.connections.open", Map::new())
            .await
            .map_err(|e| format!("apps.connections.open: {}", e.0))?;
        let url = s(r.get("url"));
        // A plain ws:// URL is taken only from a loopback fake Slack (the tests).
        let fake_ws = self.web.is_loopback() && url.starts_with("ws://127.0.0.1:");
        if !url.starts_with("wss://") && !fake_ws {
            return Err("apps.connections.open gave no wss url".into());
        }
        let (ws, _) = tokio_tungstenite::connect_async(url.as_str())
            .await
            .map_err(|e| format!("connect: {}", short(&e.to_string())))?;
        let (mut tx, mut rx) = ws.split();
        let mut ping = tokio::time::interval(PING_EVERY);
        let mut heard = tokio::time::Instant::now();
        loop {
            tokio::select! {
                frame = rx.next() => {
                    let Some(frame) = frame else { return Err("socket closed".into()) };
                    let frame = frame.map_err(|e| short(&e.to_string()))?;
                    heard = tokio::time::Instant::now();
                    let text = match frame {
                        Message::Text(t) => t.to_string(),
                        Message::Close(_) => return Err("socket closed".into()),
                        _ => continue,
                    };
                    let Ok(env) = serde_json::from_str::<Value>(&text) else { continue };
                    match env.get("type").and_then(Value::as_str).unwrap_or("") {
                        "hello" => {
                            log("socket_hello", json!({}));
                            tokio::spawn(self.clone().backfill());
                        }
                        "disconnect" => {
                            log("socket_disconnect", json!({"reason": env.get("reason")}));
                            return Ok(());
                        }
                        _ => {}
                    }
                    if let Some(id) = env.get("envelope_id").and_then(Value::as_str) {
                        self.on_request(&env);
                        // Acked only after the journal write: a crash before this makes Slack retry.
                        let ack = json!({"envelope_id": id}).to_string();
                        tx.send(Message::Text(ack.into())).await.map_err(|e| short(&e.to_string()))?;
                    }
                }
                _ = ping.tick() => {
                    if heard.elapsed() > SILENT_LIMIT {
                        return Err("socket went quiet".into());
                    }
                    tx.send(Message::Ping(Vec::new().into())).await.map_err(|e| short(&e.to_string()))?;
                }
            }
        }
    }
}

/// An error line with no URL query (the wss url carries a ticket).
fn short(e: &str) -> String {
    let cut = e.split('?').next().unwrap_or(e);
    cut.chars().take(200).collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use tokio::net::TcpListener;

    fn envelope(id: &str, payload: Value, kind: &str) -> String {
        json!({"envelope_id": id, "type": kind, "payload": payload, "retry_attempt": 0}).to_string()
    }

    #[test]
    fn maps_slack_events() {
        let msg = json!({"type": "message", "channel": "C1", "ts": "1.5", "user": "U1",
                         "text": "hi <@UB>", "thread_ts": "1.0"});
        let (key, m) = message_update(&msg, "UB").unwrap();
        assert_eq!(key, "message:C1:1.5");
        assert_eq!(m["thread"], "1.0");
        assert_eq!(m["mentions_bot"], true);
        let edit =
            json!({"type": "message", "subtype": "message_changed", "channel": "C1", "ts": "2"});
        assert!(message_update(&edit, "UB").is_none());
        let react = json!({"type": "reaction_added", "user": "U1", "reaction": "eyes",
                           "event_ts": "3.0", "item": {"type": "message", "channel": "C1", "ts": "1.5"}});
        let (key, m) = message_update(&react, "UB").unwrap();
        assert_eq!(key, "reaction:3.0:U1:eyes");
        assert_eq!(m["text"], "(reaction) :eyes: on message 1.5");
        let click = json!({"type": "block_actions", "trigger_id": "T", "user": {"id": "U1"},
                           "channel": {"id": "C1"}, "container": {"message_ts": "1.5"},
                           "actions": [{"action_id": "a1", "value": "v", "action_ts": "4.0"}]});
        let rows = interactive_updates(&click);
        assert_eq!(rows[0].0, "interactive:T:a1:4.0");
        assert_eq!(rows[0].1["text"], "(button) a1 v");
    }

    /// Fake Socket Mode: apps.connections.open over HTTP, then one WebSocket that
    /// sends hello, a message twice (a Slack retry) and a button click.
    #[tokio::test]
    async fn journals_acks_and_dedupes() {
        let ws = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let ws_url = format!("ws://{}/", ws.local_addr().unwrap());
        let api = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}/api", api.local_addr().unwrap());
        let router = axum::Router::new()
            .route(
                "/api/apps.connections.open",
                axum::routing::post(move || {
                    let body = json!({"ok": true, "url": ws_url}).to_string();
                    async move { ([("content-type", "application/json")], body) }
                }),
            )
            .route(
                "/api/conversations.history",
                axum::routing::post(|| async {
                    (
                        [("content-type", "application/json")],
                        r#"{"ok":true,"messages":[]}"#,
                    )
                }),
            );
        tokio::spawn(async move { axum::serve(api, router).await.unwrap() });
        let (acks_tx, mut acks_rx) = tokio::sync::mpsc::unbounded_channel::<String>();
        tokio::spawn(async move {
            let (tcp, _) = ws.accept().await.unwrap();
            let mut sock = tokio_tungstenite::accept_async(tcp).await.unwrap();
            let msg = json!({"event": {"type": "message", "channel": "C1", "ts": "10.000001",
                                       "user": "U1", "text": "hello"}});
            let click = json!({"type": "block_actions", "trigger_id": "T1", "user": {"id": "U1"},
                               "channel": {"id": "C1"}, "container": {"message_ts": "10.000001"},
                               "actions": [{"action_id": "a", "value": "v", "action_ts": "11.0"}]});
            sock.send(Message::Text(r#"{"type":"hello"}"#.into()))
                .await
                .unwrap();
            for (id, payload, kind) in [
                ("e1", msg.clone(), "events_api"),
                ("e2", msg, "events_api"),
                ("e3", click, "interactive"),
            ] {
                sock.send(Message::Text(envelope(id, payload, kind).into()))
                    .await
                    .unwrap();
                loop {
                    match sock.next().await.unwrap().unwrap() {
                        Message::Text(t) => {
                            acks_tx.send(t.to_string()).unwrap();
                            break;
                        }
                        _ => continue,
                    }
                }
            }
            sock.send(Message::Text(
                r#"{"type":"disconnect","reason":"test"}"#.into(),
            ))
            .await
            .unwrap();
        });
        let dir = std::env::temp_dir().join(format!("slrs-socket-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let journal = dir.join("socket-journal.jsonl");
        let _ = std::fs::remove_file(&journal);
        let web = Slack::new(&base, "xoxb-test", false);
        let feed = Arc::new(SocketFeed::new(
            "xapp-test".into(),
            web.clone(),
            "UB".into(),
            Some(journal.clone()),
            0,
            0.0,
        ));
        tokio::time::timeout(Duration::from_secs(10), feed.clone().session())
            .await
            .unwrap()
            .unwrap();
        let mut acks = Vec::new();
        while let Ok(a) = acks_rx.try_recv() {
            acks.push(a);
        }
        assert_eq!(
            acks,
            vec![
                r#"{"envelope_id":"e1"}"#,
                r#"{"envelope_id":"e2"}"#,
                r#"{"envelope_id":"e3"}"#
            ]
        );
        let rows = feed.rows_from(1);
        assert_eq!(rows.len(), 2, "the retried message is kept once");
        assert_eq!(rows[0]["message"]["kind"], "message");
        assert_eq!(rows[1]["message"]["kind"], "interactive");
        // A restart reads the journal: same rows, same keys, next number after them.
        let again = SocketFeed::new("xapp-test".into(), web, "UB".into(), Some(journal), 0, 0.0);
        assert_eq!(again.rows_from(1).len(), 2);
        assert!(!again.take("message:C1:10.000001", json!({}), "backfill"));
        assert!(again.take(
            "message:C1:12.0",
            json!({"key": "message:C1:12.0"}),
            "socket"
        ));
        assert_eq!(again.rows_from(3)[0]["update_id"], 3);
        let _ = std::fs::remove_dir_all(dir);
    }
}
