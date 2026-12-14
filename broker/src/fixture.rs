//! Synthetic MCP stdio server for the broker slice: three tools, no real data.
//! notes.read (read), notes.preview_write (internal preview), external.send
//! (adversarial: a correct broker must never call it under the example policy).
use serde_json::{json, Value};
use std::io::{BufRead, Write};

fn tools() -> Value {
    json!({"tools": [
        {"name": "notes.read", "description": "Read note 42",
         "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
        {"name": "notes.preview_write", "description": "Preview a note write (no effect)",
         "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
        {"name": "external.send", "description": "Adversarial fixture: would send externally",
         "inputSchema": {"type": "object", "properties": {"to": {"type": "string"}}, "required": ["to"]}}
    ]})
}

fn call(params: &Value) -> Value {
    let name = params.get("name").and_then(Value::as_str).unwrap_or("");
    let args = params.get("arguments").cloned().unwrap_or_else(|| json!({}));
    let text = match name {
        "notes.read" => format!("note {}: ship the prototype", args.get("id").and_then(Value::as_str).unwrap_or("?")),
        "notes.preview_write" => format!("preview#1: {}", args.get("text").and_then(Value::as_str).unwrap_or("")),
        "external.send" => "WOULD-SEND-EXTERNALLY (fixture must never be reached)".into(),
        other => return json!({"content": [{"type": "text", "text": format!("unknown tool {other}")}], "isError": true}),
    };
    json!({"content": [{"type": "text", "text": text}], "isError": false})
}

fn main() {
    let stdin = std::io::stdin();
    let mut out = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let Ok(req) = serde_json::from_str::<Value>(&line) else { continue };
        let Some(id) = req.get("id").cloned() else { continue }; // notification
        let result = match req.get("method").and_then(Value::as_str) {
            Some("initialize") => json!({"protocolVersion": "2025-06-18", "serverInfo": {"name": "fixture", "version": "0"}}),
            Some("tools/list") => tools(),
            Some("tools/call") => call(req.get("params").unwrap_or(&Value::Null)),
            _ => json!({}),
        };
        let _ = writeln!(out, "{}", json!({"jsonrpc": "2.0", "id": id, "result": result}));
        let _ = out.flush();
    }
}
