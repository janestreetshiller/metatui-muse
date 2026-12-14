//! metatui broker slice (RFC 0001 §5-6, §8): one synthetic MCP call through
//! policy -> hash-bound approval -> single-use grant -> signed ledger receipt.
//!
//!   broker demo   --policy policy.json --ledger ledger.jsonl --key-hex <64hex>
//!                 [--tool notes.read] [--auto-approve]   (default tool: notes.read)
//!   broker verify --ledger ledger.jsonl --key-hex <64hex>
//!   broker explain --policy policy.json --tool notes.read
use hmac::{Hmac, Mac};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::io::{BufRead, BufReader, Write};
use std::process::{Child, Command, Stdio};

type HmacSha256 = Hmac<Sha256>;
const MAX_OUT: usize = 64 * 1024;

// ---------------------------------------------------------------- canonical

/// JCS subset: sorted keys, no whitespace, integers only (floats rejected so a
/// hash can never depend on float formatting).
fn canon(v: &Value) -> Result<String, String> {
    Ok(match v {
        Value::Null => "null".into(),
        Value::Bool(b) => b.to_string(),
        Value::Number(n) => {
            if n.is_f64() {
                return Err("non-integer number in canonical form".into());
            }
            match n.as_i64().or_else(|| n.as_u64().and_then(|u| i64::try_from(u).ok())) {
                Some(i) => i.to_string(),
                None => return Err("number out of range in canonical form".into()),
            }
        }
        Value::String(s) => serde_json::to_string(s).unwrap(),
        Value::Array(a) => format!("[{}]", a.iter().map(canon).collect::<Result<Vec<_>, _>>()?.join(",")),
        Value::Object(m) => {
            let mut keys: Vec<&String> = m.keys().collect();
            keys.sort();
            let parts = keys
                .iter()
                .map(|k| -> Result<String, String> {
                    Ok(format!("{}:{}", serde_json::to_string(k).unwrap(), canon(&m[*k])?))
                })
                .collect::<Result<Vec<_>, _>>()?;
            format!("{{{}}}", parts.join(","))
        }
    })
}

fn sha256_hex(s: &str) -> String {
    hex::encode(Sha256::digest(s.as_bytes()))
}

fn hmac_hex(key: &[u8], data: &str) -> String {
    let mut mac = HmacSha256::new_from_slice(key).expect("hmac key");
    mac.update(data.as_bytes());
    hex::encode(mac.finalize().into_bytes())
}

// ------------------------------------------------------------------- policy

#[derive(Debug, Clone)]
struct Rule {
    effect: String,
    tier: String, // auto | ask | deny
}

#[derive(Debug, Clone)]
struct Policy {
    default_tier: String,
    tools: HashMap<String, Rule>,
}

impl Policy {
    fn load(path: &str) -> Result<Policy, String> {
        let txt = std::fs::read_to_string(path).map_err(|e| format!("policy: {e}"))?;
        let v: Value = serde_json::from_str(&txt).map_err(|e| format!("policy json: {e}"))?;
        let mut tools = HashMap::new();
        for (name, r) in v.get("tools").and_then(Value::as_object).cloned().unwrap_or_default() {
            tools.insert(
                name,
                Rule {
                    effect: r.get("effect").and_then(Value::as_str).unwrap_or("").into(),
                    tier: r.get("tier").and_then(Value::as_str).unwrap_or("deny").into(),
                },
            );
        }
        Ok(Policy {
            default_tier: v.get("default").and_then(Value::as_str).unwrap_or("deny").into(),
            tools,
        })
    }
    /// (tier, effect) — unknown tools and unknown effects fall to the default.
    fn decide(&self, tool: &str) -> (String, String) {
        match self.tools.get(tool) {
            Some(r) if matches!(r.tier.as_str(), "auto" | "ask" | "deny") => (r.tier.clone(), r.effect.clone()),
            _ => (self.default_tier.clone(), "unknown".into()),
        }
    }
}

// ------------------------------------------------------------------- ledger

/// Append one signed entry: entry_hash = HMAC(key, prev_hash + canon(entry)).
/// The returned entry hash is the receipt for that event.
fn ledger_append(path: &str, key: &[u8], prev: &str, mut entry: Map<String, Value>) -> Result<String, String> {
    let hash = hmac_hex(key, &format!("{prev}{}", canon(&Value::Object(entry.clone()))?));
    entry.insert("prev".into(), json!(prev));
    entry.insert("hash".into(), json!(hash));
    let mut f = std::fs::OpenOptions::new().create(true).append(true).open(path).map_err(|e| e.to_string())?;
    writeln!(f, "{}", Value::Object(entry)).map_err(|e| e.to_string())?;
    Ok(hash)
}

fn ledger_verify(path: &str, key: &[u8]) -> Result<usize, String> {
    let txt = std::fs::read_to_string(path).map_err(|e| e.to_string())?;
    let (mut prev, mut used, mut issued, mut n) = (String::new(), HashSet::new(), HashSet::new(), 0usize);
    for (i, line) in txt.lines().enumerate() {
        if line.trim().is_empty() {
            continue;
        }
        let mut v: Value = serde_json::from_str(line).map_err(|e| format!("line {}: {e}", i + 1))?;
        let obj = v.as_object_mut().ok_or("line is not an object")?;
        let hash = obj.remove("hash").and_then(|h| h.as_str().map(str::to_owned)).ok_or("missing hash")?;
        let claimed_prev = obj.remove("prev").and_then(|p| p.as_str().map(str::to_owned)).unwrap_or_default();
        if claimed_prev != prev {
            return Err(format!("line {}: prev mismatch (reordered or truncated)", i + 1));
        }
        if hmac_hex(key, &format!("{prev}{}", canon(&Value::Object(obj.clone()))?)) != hash {
            return Err(format!("line {}: signature mismatch (tampered)", i + 1));
        }
        if obj.get("event").and_then(Value::as_str) == Some("grant") {
            if let Some(g) = obj.get("grant").and_then(Value::as_str) {
                issued.insert(g.to_owned());
            }
        }
        if obj.get("event").and_then(Value::as_str) == Some("outcome") {
            if let Some(g) = obj.get("grant").and_then(Value::as_str) {
                if !issued.contains(g) {
                    return Err(format!("line {}: outcome without an issued grant", i + 1));
                }
                if !used.insert(g.to_owned()) {
                    return Err(format!("line {}: grant replayed", i + 1));
                }
            }
        }
        prev = hash;
        n += 1;
    }
    Ok(n)
}

// ------------------------------------------------------------------ MCP stdio

struct Mcp {
    child: Child,
    writer: std::process::ChildStdin,
    reader: BufReader<std::process::ChildStdout>,
    next_id: i64,
}

impl Mcp {
    fn start() -> Result<Mcp, String> {
        let exe = std::env::current_exe().map_err(|e| e.to_string())?;
        let fixture = exe.with_file_name("fixture-mcp");
        let mut child = Command::new(&fixture)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|e| format!("start fixture-mcp at {}: {e}", fixture.display()))?;
        let writer = child.stdin.take().unwrap();
        let reader = BufReader::new(child.stdout.take().unwrap());
        let mut m = Mcp { child, writer, reader, next_id: 1 };
        m.call("initialize", json!({"protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "metatui-broker", "version": "0.1.0"}}))?;
        m.notify("notifications/initialized");
        Ok(m)
    }
    fn send(&mut self, msg: Value) -> Result<(), String> {
        writeln!(self.writer, "{msg}").map_err(|e| e.to_string())?;
        self.writer.flush().map_err(|e| e.to_string())
    }
    fn notify(&mut self, method: &str) {
        let _ = self.send(json!({"jsonrpc": "2.0", "method": method}));
    }
    fn call(&mut self, method: &str, params: Value) -> Result<Value, String> {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))?;
        let mut line = String::new();
        loop {
            line.clear();
            if self.reader.read_line(&mut line).map_err(|e| e.to_string())? == 0 {
                return Err("fixture-mcp closed the stream".into());
            }
            if line.len() > MAX_OUT * 4 {
                return Err("fixture output over bound".into());
            }
            let v: Value = serde_json::from_str(&line).map_err(|e| format!("bad json: {e}"))?;
            if v.get("id").and_then(Value::as_i64) == Some(id) {
                return v.get("result").cloned().ok_or_else(|| format!("rpc error: {}", v.get("error").unwrap_or(&Value::Null)));
            }
        }
    }
    fn shutdown(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn tool_text(result: &Value) -> String {
    result
        .get("content")
        .and_then(Value::as_array)
        .map(|a| {
            a.iter()
                .filter_map(|c| c.get("text").and_then(Value::as_str))
                .collect::<Vec<_>>()
                .join("\n")
        })
        .unwrap_or_default()
}

// --------------------------------------------------------------------- main

fn arg<'a>(args: &'a [String], name: &str) -> Option<&'a str> {
    args.windows(2).find(|w| w[0] == name).map(|w| w[1].as_str())
}

fn key_bytes(args: &[String]) -> Result<Vec<u8>, String> {
    let hexs = arg(args, "--key-hex").map(str::to_owned).or_else(|| std::env::var("BROKER_KEY").ok())
        .ok_or("--key-hex (64 hex chars) or BROKER_KEY is required")?;
    hex::decode(hexs.trim()).map_err(|e| format!("key hex: {e}"))
}

fn demo(args: &[String]) -> i32 {
    let policy_path = arg(args, "--policy").unwrap_or("policy.example.json");
    let ledger = arg(args, "--ledger").unwrap_or("ledger.jsonl");
    let tool = arg(args, "--tool").unwrap_or("notes.read").to_owned();
    let (policy, key) = match (Policy::load(policy_path), key_bytes(args)) {
        (Ok(p), Ok(k)) => (p, k),
        (Err(e), _) | (_, Err(e)) => {
            eprintln!("broker: {e}");
            return 2;
        }
    };
    let arguments = match tool.as_str() {
        "notes.read" => json!({"id": "42"}),
        "notes.preview_write" => json!({"text": "hello from the broker slice"}),
        "external.send" => json!({"to": "9135550100"}),
        _ => json!({}),
    };
    // The approval is bound to this exact request: tool + arguments.
    let request = json!({"tool": tool, "arguments": arguments, "server": "fixture-mcp"});
    let request_hash = match canon(&request).map(|c| sha256_hex(&c)) {
        Ok(h) => h,
        Err(e) => {
            eprintln!("broker: {e}");
            return 2;
        }
    };
    let (tier, effect) = policy.decide(&tool);
    let mut prev = std::fs::read_to_string(ledger).ok().and_then(|t| {
        t.lines().rev().find_map(|l| serde_json::from_str::<Value>(l).ok())
            .and_then(|v| v.get("hash").and_then(Value::as_str).map(str::to_owned))
    }).unwrap_or_default();
    let mut log = |entry: Map<String, Value>, prev: &mut String| -> String {
        match ledger_append(ledger, &key, prev, entry) {
            Ok(h) => {
                *prev = h.clone();
                h
            }
            Err(e) => {
                eprintln!("ledger: {e}");
                String::new()
            }
        }
    };
    log(json!({"event": "decision", "tool": tool, "effect": effect, "tier": tier,
               "request_hash": request_hash}).as_object().unwrap().clone(), &mut prev);
    println!("{tool} ({effect}) tier={tier} request={request_hash:.16}…");

    if tier == "deny" {
        log(json!({"event": "blocked", "tool": tool, "request_hash": request_hash}).as_object().unwrap().clone(), &mut prev);
        eprintln!("denied by policy (tier=deny); no MCP call made");
        return 3;
    }
    // Grant: HMAC over the request hash — valid for this request only, once.
    let grant = hmac_hex(&key, &request_hash);
    if tier == "ask" {
        if args.iter().any(|a| a == "--auto-approve") {
            println!("(auto-approved for this run)");
        } else {
            print!("Approve {tool} with args {arguments}? [y/N] ");
            let _ = std::io::stdout().flush();
            let mut line = String::new();
            let _ = std::io::stdin().read_line(&mut line);
            if line.trim() != "y" {
                log(json!({"event": "blocked", "tool": tool, "request_hash": request_hash,
                           "reason": "owner declined"}).as_object().unwrap().clone(), &mut prev);
                eprintln!("not approved; nothing executed");
                return 3;
            }
        }
    }
    log(json!({"event": "grant", "tool": tool, "request_hash": request_hash, "grant": grant})
        .as_object().unwrap().clone(), &mut prev);
    // Intent is recorded before any side effect (RFC §8: UNKNOWN on crash).
    log(json!({"event": "intent", "tool": tool, "request_hash": request_hash}).as_object().unwrap().clone(), &mut prev);

    let mut mcp = match Mcp::start() {
        Ok(m) => m,
        Err(e) => {
            eprintln!("broker: {e}");
            return 2;
        }
    };
    let listed = mcp.call("tools/list", json!({})).unwrap_or_default();
    let known = listed.get("tools").and_then(Value::as_array)
        .map(|a| a.iter().any(|t| t.get("name").and_then(Value::as_str) == Some(tool.as_str()))).unwrap_or(false);
    if !known {
        mcp.shutdown();
        log(json!({"event": "outcome", "tool": tool, "request_hash": request_hash, "grant": grant,
                   "state": "error", "detail": "tool not advertised by server"}).as_object().unwrap().clone(), &mut prev);
        eprintln!("server does not advertise {tool}");
        return 2;
    }
    let result = mcp.call("tools/call", json!({"name": tool, "arguments": arguments}));
    mcp.shutdown();
    let (state, text) = match &result {
        Ok(r) if r.get("isError").and_then(Value::as_bool) != Some(true) => ("done", tool_text(r)),
        Ok(r) => ("error", tool_text(r)),
        Err(e) => ("error", e.clone()),
    };
    let receipt = log(json!({"event": "outcome", "tool": tool, "request_hash": request_hash, "grant": grant,
                             "state": state, "result_sha256": sha256_hex(&text),
                             "result_preview": text.chars().take(120).collect::<String>()})
        .as_object().unwrap().clone(), &mut prev);
    println!("{state}: {text}");
    println!("receipt {receipt}");
    if state == "done" { 0 } else { 2 }
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.first().map(String::as_str) {
        Some("demo") => demo(&args),
        Some("verify") => {
            let ledger = arg(&args, "--ledger").unwrap_or("ledger.jsonl");
            match key_bytes(&args).and_then(|k| ledger_verify(ledger, &k)) {
                Ok(n) => {
                    println!("ledger ok: {n} entries, chain and grants valid");
                    0
                }
                Err(e) => {
                    eprintln!("verify: {e}");
                    1
                }
            }
        }
        Some("explain") => {
            let policy_path = arg(&args, "--policy").unwrap_or("policy.example.json");
            let tool = arg(&args, "--tool").unwrap_or("notes.read");
            match Policy::load(policy_path) {
                Ok(p) => {
                    let (tier, effect) = p.decide(tool);
                    println!("{tool}: tier={tier} effect={effect}");
                    0
                }
                Err(e) => {
                    eprintln!("broker: {e}");
                    2
                }
            }
        }
        _ => {
            eprintln!("usage: broker demo|verify|explain [--policy P] [--ledger L] [--tool T] [--key-hex HEX] [--auto-approve]");
            2
        }
    };
    std::process::exit(code);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn canon_sorts_keys_and_rejects_floats() {
        let v: Value = serde_json::from_str(r#"{"b":1,"a":{"y":[2,3],"x":"s"}}"#).unwrap();
        assert_eq!(canon(&v).unwrap(), r#"{"a":{"x":"s","y":[2,3]},"b":1}"#);
        let f: Value = serde_json::from_str(r#"{"a":1.5}"#).unwrap();
        assert!(canon(&f).is_err());
    }

    #[test]
    fn policy_defaults_to_deny() {
        let p = Policy { default_tier: "deny".into(), tools: HashMap::new() };
        assert_eq!(p.decide("anything.at.all").0, "deny");
    }

    #[test]
    fn ledger_detects_tamper_and_replay() {
        let key = vec![7u8; 32];
        let path = std::env::temp_dir().join(format!("broker-test-{}.jsonl", std::process::id()));
        let path = path.to_str().unwrap().to_owned();
        let _ = std::fs::remove_file(&path);
        let e1 = json!({"event": "grant", "grant": "g1", "request_hash": "r"}).as_object().unwrap().clone();
        let h1 = ledger_append(&path, &key, "", e1).unwrap();
        let e2 = json!({"event": "outcome", "grant": "g1", "state": "done"}).as_object().unwrap().clone();
        let _ = ledger_append(&path, &key, &h1, e2.clone()).unwrap();
        assert_eq!(ledger_verify(&path, &key).unwrap(), 2);
        // replay the same grant
        let _ = ledger_append(&path, &key, & {
            std::fs::read_to_string(&path).unwrap().lines().last().unwrap().to_owned()
                .split("\"hash\":\"").nth(1).unwrap().trim_end_matches(['"', '}']).to_owned()
        }, e2).unwrap();
        assert!(ledger_verify(&path, &key).is_err(), "replayed grant must fail");
        // tamper with a stored field
        let txt = std::fs::read_to_string(&path).unwrap().replace("\"done\"", "\"done!\"");
        std::fs::write(&path, txt).unwrap();
        assert!(ledger_verify(&path, &key).is_err(), "tampered entry must fail");
        let _ = std::fs::remove_file(&path);
    }

    #[test]
    fn grant_is_bound_to_the_request() {
        let key = vec![3u8; 32];
        let a = hmac_hex(&key, &sha256_hex("notes.read{}"));
        let b = hmac_hex(&key, &sha256_hex("notes.read{\"x\":1}"));
        assert_ne!(a, b);
        assert_eq!(a, hmac_hex(&key, &sha256_hex("notes.read{}")));
    }
}
