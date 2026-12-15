//! Inbound queue with a cursor, shaped like SEP-3415 `events/poll`.
//!
//! Same rules and the same state file as the Python `inbox.py`, so the two
//! servers can replace each other on one state dir: a fetched update is written
//! to `inbox.json` (atomic replace) before any poll can see it, and stays until
//! every bot with an allow list has acked past it. Deny by default: a bot sees
//! only senders on its own list; `"*"` lets every person through. A click on an
//! approval card goes to the bot named on the card, whoever clicked.

use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Mutex;
use std::time::Duration;

use serde_json::value::RawValue;
use serde_json::{Value, json};
use tokio::sync::watch;

use crate::approvals::{EVENT_NAME, approval_event};
use crate::files::{file_rows, files_line};
use crate::util::{as_f64, clip, clip_v, log, utc_stamp};

pub const MAX_TIMEOUT_MS: i64 = 60_000;
const PAGE: usize = 50;
const MAX_TEXT: usize = 8_000;
const MAX_ID: usize = 200;
const MAX_PENDING: usize = 10_000;

/// One queued event, kept as its JSON text plus the fields the filters read
/// (a `Value` tree per event cost about 6 KB; this costs its text size).
struct Pending {
    cursor: i64,
    user: Box<str>,
    /// The bot named on an approval card; `None` for every other event.
    card_bot: Option<Box<str>>,
    event_id: Box<str>,
    raw: Box<RawValue>,
}

impl Pending {
    fn new(event: &Value) -> Self {
        let raw = RawValue::from_string(event.to_string()).expect("event JSON");
        let field = |v: &Value| v.as_str().unwrap_or("").into();
        Pending {
            cursor: event["cursor"]
                .as_str()
                .and_then(|c| c.parse().ok())
                .unwrap_or(0),
            user: field(&event["data"]["user_id"]),
            card_bot: (event["name"] == EVENT_NAME).then(|| field(&event["data"]["bot"])),
            event_id: field(&event["eventId"]),
            raw,
        }
    }
}

struct State {
    acked: HashMap<String, i64>,
    events: Vec<Pending>,
    fetched: i64,
}

pub struct Inbox {
    channel: String,
    account: String,
    allow: HashMap<String, HashSet<String>>,
    state_file: Option<PathBuf>,
    own: HashSet<String>,
    st: Mutex<State>,
    changed: watch::Sender<u64>,
}

impl Inbox {
    pub fn new(
        channel: &str,
        account: &str,
        allow: HashMap<String, Vec<String>>,
        state_file: Option<PathBuf>,
        own: HashSet<String>,
    ) -> Self {
        let mut st = State {
            acked: HashMap::new(),
            events: Vec::new(),
            fetched: 0,
        };
        if let Some(path) = &state_file
            && let Ok(raw) = std::fs::read_to_string(path)
        {
            let v: Value = serde_json::from_str(&raw).expect("inbox state file is not JSON");
            if let Some(a) = v["acked"].as_object() {
                for (b, c) in a {
                    st.acked.insert(b.clone(), c.as_i64().unwrap_or(0));
                }
            }
            if let Some(p) = v["pending"].as_array() {
                st.events = p.iter().map(Pending::new).collect();
            }
            st.fetched = v["fetched"].as_i64().unwrap_or(0);
        }
        Inbox {
            channel: channel.into(),
            account: account.into(),
            allow: allow
                .into_iter()
                .map(|(b, u)| (b, u.into_iter().collect()))
                .collect(),
            state_file,
            own,
            st: Mutex::new(st),
            changed: watch::channel(0).0,
        }
    }

    pub fn fetched(&self) -> i64 {
        self.st.lock().unwrap().fetched
    }

    pub fn pending(&self) -> usize {
        self.st.lock().unwrap().events.len()
    }

    /// Take a batch of platform updates; returns the new events (for the trigger notes).
    pub fn take(&self, ups: &[Value]) -> Vec<Value> {
        let mut added = Vec::new();
        let mut clicked = false;
        {
            let mut st = self.st.lock().unwrap();
            for u in ups {
                let uid = u["update_id"].as_i64().unwrap_or(0);
                if uid <= st.fetched {
                    continue;
                }
                st.fetched = uid;
                if let Some(click) = approval_event(&self.channel, &self.account, u) {
                    // One of our approval buttons: never delivered as a message too.
                    st.events.push(Pending::new(&click));
                    clicked = true;
                    continue;
                }
                let empty = json!({});
                let m = u.get("message").filter(|m| m.is_object()).unwrap_or(&empty);
                if self.own.contains(&crate::util::py_str(m.get("user"))) {
                    continue; // the bot's own post echoed back
                }
                let event = self.event(uid, m);
                st.events.push(Pending::new(&event));
                added.push(event);
            }
            if st.events.len() > MAX_PENDING {
                let dropped = st.events.len() - MAX_PENDING;
                st.events.drain(..dropped);
                log("queue_overflow", json!({"dropped": dropped}));
            }
            if !ups.is_empty() {
                self.save(&st);
            }
        }
        if !added.is_empty() || clicked {
            self.changed.send_modify(|n| *n += 1);
        }
        added
    }

    /// The event an update becomes (for the reply-only replay of the journal).
    pub fn event_of(&self, update: &Value) -> Value {
        let empty = json!({});
        let m = update
            .get("message")
            .filter(|m| m.is_object())
            .unwrap_or(&empty);
        self.event(update["update_id"].as_i64().unwrap_or(0), m)
    }

    pub fn is_own(&self, update: &Value) -> bool {
        self.own
            .contains(&crate::util::py_str(update.pointer("/message/user")))
    }

    fn event(&self, uid: i64, m: &Value) -> Value {
        let files = file_rows(m.get("files"));
        let file_text = files_line(&files);
        let text_room = MAX_TEXT.saturating_sub(file_text.chars().count());
        let ts = as_f64(m.get("ts"));
        let raw_ts = utc_stamp(ts);
        let message_id = clip_v(m.get("message_id"), MAX_ID);
        let kind = {
            let k = clip_v(m.get("kind"), MAX_ID);
            if k.is_empty() { "message".into() } else { k }
        };
        let data = json!({
            "schema": 1,
            "channel_type": self.channel,
            "account": self.account,
            "user_id": clip_v(m.get("user"), MAX_ID),
            "conversation_id": clip_v(m.get("conversation"), MAX_ID),
            "thread_id": clip_v(m.get("thread"), MAX_ID),
            "message_id": message_id,
            "text": clip_v(m.get("text"), text_room) + &file_text,
            "files": Value::Array(files).to_string(),
            "is_mention": if truthy(m.get("mentions_bot")) { "true" } else { "false" },
            "kind": kind,
            "action_id": clip_v(m.get("action_id"), MAX_ID),
            "value": clip_v(m.get("value"), MAX_TEXT),
            "person_origin": "true",
            "sender_is_bot": "false",
            "raw_ts": raw_ts,
        });
        let key = clip_v(m.get("key"), MAX_ID);
        let event_key = if key.is_empty() {
            clip(&message_id, MAX_ID)
        } else {
            key
        };
        json!({
            "eventId": format!("{}:{}:{}", self.channel, self.account, event_key),
            "name": "message.received",
            "timestamp": raw_ts,
            "data": data,
            "cursor": uid.to_string(),
        })
    }

    fn save(&self, st: &State) {
        let Some(path) = &self.state_file else {
            return;
        };
        let pending: Vec<&RawValue> = st.events.iter().map(|e| e.raw.as_ref()).collect();
        let body = json!({"fetched": st.fetched, "acked": st.acked, "pending": pending});
        let tmp = path.with_extension("tmp");
        std::fs::write(&tmp, body.to_string()).expect("write inbox state");
        std::fs::rename(&tmp, path).expect("replace inbox state");
    }

    fn ack(&self, bot: &str, cursor: i64) {
        let mut st = self.st.lock().unwrap();
        if cursor <= *st.acked.get(bot).unwrap_or(&0) {
            return;
        }
        st.acked.insert(bot.into(), cursor);
        let floor = if self.allow.is_empty() {
            cursor
        } else {
            self.allow
                .keys()
                .map(|b| *st.acked.get(b).unwrap_or(&0))
                .min()
                .unwrap_or(0)
        };
        let before = st.events.len();
        st.events.retain(|e| e.cursor > floor);
        self.save(&st);
        if st.events.len() < before {
            trim();
        }
    }

    fn visible(&self, bot: &str, after: i64) -> (Vec<Box<RawValue>>, i64) {
        let st = self.st.lock().unwrap();
        let empty = HashSet::new();
        let allowed = self.allow.get(bot).unwrap_or(&empty);
        let mut out = Vec::new();
        let mut last = after;
        for e in &st.events {
            let c = e.cursor;
            if c <= after {
                continue;
            }
            let seen = match &e.card_bot {
                // A click goes to the bot whose card it was, whoever clicked: the
                // host decides who may answer, and tells a refused clicker why.
                Some(card) => card.as_ref() == bot,
                None => allowed.contains("*") || allowed.contains(e.user.as_ref()),
            };
            if seen {
                if out.len() == PAGE {
                    break; // the cursor must stop at the last event returned
                }
                out.push(e.raw.clone());
            } else {
                log(
                    "dropped_sender",
                    json!({"bot": bot, "eventId": e.event_id.as_ref()}),
                );
            }
            last = c;
        }
        (out, last)
    }

    pub async fn poll(&self, bot: &str, mut cursor: i64, timeout: Duration) -> Value {
        self.ack(bot, cursor);
        let end = tokio::time::Instant::now() + timeout;
        let mut rx = self.changed.subscribe();
        let (evs, last) = loop {
            rx.borrow_and_update();
            let (evs, last) = self.visible(bot, cursor);
            let now = tokio::time::Instant::now();
            if !evs.is_empty() || now >= end {
                break (evs, last);
            }
            let _ = tokio::time::timeout_at(end, rx.changed()).await;
            cursor = cursor.max(last);
        };
        let more = evs.len() == PAGE && !self.visible(bot, last).0.is_empty();
        json!({
            "events": evs,
            "cursor": last.max(cursor).to_string(),
            "hasMore": more,
            "nextPollMs": 0,
        })
    }
}

/// Give freed queue memory back to the system (glibc keeps it otherwise).
fn trim() {
    #[cfg(target_env = "gnu")]
    // SAFETY: malloc_trim only walks the allocator's own free lists.
    unsafe {
        libc::malloc_trim(0);
    }
}

fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn ups(from: i64, n: i64, user: &str) -> Vec<Value> {
        (from..from + n)
            .map(|i| json!({"update_id": i, "message": {"message_id": format!("{i}.0"), "conversation": "C1", "user": user, "text": "t", "ts": 1.0}}))
            .collect()
    }

    #[tokio::test]
    async fn filters_pages_acks_and_survives_restart() {
        let dir = std::env::temp_dir().join(format!("slrs-inbox-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let file = dir.join("inbox.json");
        let _ = std::fs::remove_file(&file);
        let allow = HashMap::from([
            ("momo".to_string(), vec!["alice".to_string()]),
            ("all".to_string(), vec!["*".to_string()]),
            ("none".to_string(), vec![]),
        ]);
        let own = HashSet::from(["UBOT".to_string()]);
        let inbox = Inbox::new(
            "slack",
            "acct",
            allow.clone(),
            Some(file.clone()),
            own.clone(),
        );
        inbox.take(&ups(1, 60, "alice"));
        inbox.take(&ups(61, 1, "mallory"));
        inbox.take(&ups(62, 1, "UBOT"));
        let zero = Duration::ZERO;
        let page = inbox.poll("momo", 0, zero).await;
        assert_eq!(page["events"].as_array().unwrap().len(), PAGE);
        assert_eq!(page["cursor"], "50");
        assert_eq!(page["hasMore"], true);
        let rest = inbox.poll("momo", 50, zero).await;
        assert_eq!(rest["events"].as_array().unwrap().len(), 10);
        assert_eq!(
            rest["cursor"], "61",
            "the stranger is skipped, not returned"
        );
        assert_eq!(
            inbox.poll("none", 0, zero).await["events"]
                .as_array()
                .unwrap()
                .len(),
            0
        );
        assert_eq!(
            inbox.poll("all", 0, zero).await["events"]
                .as_array()
                .unwrap()
                .len(),
            PAGE
        );
        assert_eq!(inbox.pending(), 61, "the bot's own echo is never queued");
        // momo acked 50, the others nothing: all 61 kept, and a restart keeps them.
        drop(inbox);
        let again = Inbox::new("slack", "acct", allow, Some(file), own);
        assert_eq!(again.fetched(), 62);
        assert_eq!(again.pending(), 61);
        let e = &again.poll("momo", 50, zero).await["events"][0];
        assert_eq!(e["eventId"], "slack:acct:51.0");
        assert_eq!(e["data"]["kind"], "message");
        let _ = std::fs::remove_dir_all(dir);
    }
}
