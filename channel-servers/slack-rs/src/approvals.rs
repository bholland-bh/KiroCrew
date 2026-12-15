//! Tool-approval cards (the approvals branch's `approval_tools.py`): the
//! gateway-only tools that draw them, and what a click becomes.
//!
//! The host calls these with a bot's events key, never the model. A click is not
//! answered here: it becomes one `approval.response` event in the queue, routed
//! to the bot named on the card whoever clicked; the host decides if it counts.

use serde_json::{Value, json};

use crate::util::{as_f64, clip, py_str, utc_stamp};

pub const EVENT_NAME: &str = "approval.response";
pub const ACTION_APPROVE: &str = "kc_approval_approve";
pub const ACTION_DENY: &str = "kc_approval_deny";
const TITLE_MAX: usize = 300;
const REASON_MAX: usize = 500;
const ARGUMENTS_MAX: usize = 1_500;
pub const TEXT_MAX: usize = 1_000;
const MAX_ID: usize = 200;

/// Plain text for mrkdwn: no links, mentions or `<!channel>` can be formed.
pub fn escape(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
}

pub fn card_blocks(
    bot: &str,
    request_id: &str,
    title: &str,
    reason: &str,
    arguments: &str,
) -> Value {
    let mut lines = vec![format!(
        "*Approval needed:* {}",
        escape(&clip(title, TITLE_MAX))
    )];
    if !reason.is_empty() {
        lines.push(format!("_{}_", escape(&clip(reason, REASON_MAX))));
    }
    let mut blocks =
        vec![json!({"type": "section", "text": {"type": "mrkdwn", "text": lines.join("\n")}})];
    if !arguments.is_empty() {
        let code = format!(
            "```{}```",
            escape(&clip(arguments, ARGUMENTS_MAX)).replace("```", "'''")
        );
        blocks.push(json!({"type": "section", "text": {"type": "mrkdwn", "text": code}}));
    }
    let value = json!({"b": bot, "r": request_id}).to_string();
    let button = |label: &str, action_id: &str, style: &str| {
        json!({"type": "button", "text": {"type": "plain_text", "text": label},
               "action_id": action_id, "value": value, "style": style})
    };
    blocks.push(json!({"type": "actions", "elements": [
        button("Approve", ACTION_APPROVE, "primary"),
        button("Deny", ACTION_DENY, "danger"),
    ]}));
    Value::Array(blocks)
}

/// A plain member id (`[A-Za-z0-9]{1,40}`), the only `by_user` shown as a mention.
pub fn is_user_id(s: &str) -> bool {
    (1..=40).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric())
}

/// The queue event for one click row, or None when the row is not one of our buttons.
pub fn approval_event(channel: &str, account: &str, update: &Value) -> Option<Value> {
    let a = update.get("message")?;
    if a.get("kind").and_then(Value::as_str) != Some("interactive") {
        return None;
    }
    let decision = match py_str(a.get("action_id")).as_str() {
        ACTION_APPROVE => "approve",
        ACTION_DENY => "deny",
        _ => return None,
    };
    let value: Value = serde_json::from_str(&py_str(a.get("value"))).ok()?;
    let bot = value
        .get("b")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())?;
    let request_id = value
        .get("r")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())?;
    let raw_ts = utc_stamp(as_f64(a.get("ts")));
    let c = |v: Option<&Value>| clip(&py_str(v), MAX_ID);
    let uid = update.get("update_id").cloned().unwrap_or(Value::Null);
    let key = {
        let k = c(a.get("key"));
        if k.is_empty() { c(Some(&uid)) } else { k }
    };
    Some(json!({
        "eventId": format!("{channel}:{account}:{key}"),
        "name": EVENT_NAME,
        "timestamp": raw_ts,
        "data": {
            "schema": 1,
            "kind": "approval_response",
            "channel_type": channel,
            "account": account,
            "bot": clip(bot, MAX_ID),
            "request_id": clip(request_id, MAX_ID),
            "decision": decision,
            "user_id": c(a.get("user")),
            "conversation_id": c(a.get("conversation")),
            "message_id": c(a.get("message_id")),
            "thread_id": c(a.get("thread")),
            "raw_ts": raw_ts,
        },
        "cursor": py_str(Some(&uid)),
    }))
}
