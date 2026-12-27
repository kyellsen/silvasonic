//! Framed JSON wire protocol: strict check order (§3), validation (§4–§5), and bounded encoding.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::backend::{DomainError, NetworkManagerBackend};
use crate::json_strict::{parse_strict_json, JsonInt, JsonValue};
use crate::logging;
use crate::secret::WifiPassword;
use crate::service::NetworkHelperService;
use crate::types::{
    AddNetworkArgs, ConnectArgs, HelperError, HelperFieldError, HelperResponse, PasswordUpdate,
    RemoveNetworkArgs, UpdateNetworkArgs, UpdateWifiArgs, ValidatedOp, ValidatedRequest,
    MAX_FIELD_ERRORS, MAX_MESSAGE_BYTES, PROTOCOL_VERSION,
};

const OPERATIONS: [&str; 8] = [
    "status",
    "update_wifi",
    "scan",
    "list_networks",
    "add_network",
    "update_network",
    "remove_network",
    "connect",
];

/// Canonical `unreadable.error` response for frames without a readable JSON object or UUID `id`.
pub fn unreadable_response() -> HelperResponse {
    HelperResponse {
        v: PROTOCOL_VERSION,
        id: None,
        ok: false,
        result: None,
        error: Some(HelperError {
            code: "invalid".to_string(),
            detail: Some("The request is not a JSON object with an id".to_string()),
            errors: None,
        }),
    }
}

pub fn error_response(
    request_id: Option<String>,
    code: &str,
    detail: &str,
    errors: Option<Vec<HelperFieldError>>,
) -> HelperResponse {
    HelperResponse {
        v: PROTOCOL_VERSION,
        id: request_id,
        ok: false,
        result: None,
        error: Some(HelperError {
            code: code.to_string(),
            detail: Some(detail.to_string()),
            errors,
        }),
    }
}

/// Encode `response` as one compact UTF-8 JSON line terminated by `\n`, guaranteed `<= 65536` B.
pub fn encode_bounded_response(response: &HelperResponse) -> Vec<u8> {
    let mut encoded = encode_line(response);
    if encoded.len() <= MAX_MESSAGE_BYTES {
        return encoded;
    }

    if !response.ok {
        if let Some(err) = &response.error {
            if err.errors.as_ref().is_some_and(|e| !e.is_empty()) {
                let trimmed = HelperResponse {
                    v: response.v,
                    id: response.id.clone(),
                    ok: false,
                    result: None,
                    error: Some(HelperError {
                        code: err.code.clone(),
                        detail: err.detail.clone(),
                        errors: None,
                    }),
                };
                encoded = encode_line(&trimmed);
                if encoded.len() <= MAX_MESSAGE_BYTES {
                    return encoded;
                }
            }
        }
    }

    logging::warning(
        "network_helper.response_too_large",
        &[
            ("request_id", json!(response.id)),
            ("size_bytes", json!(encoded.len())),
        ],
    );
    let fallback = error_response(
        response.id.clone(),
        "internal",
        "The response exceeded the maximum message size",
        None,
    );
    encode_line(&fallback)
}

fn encode_line(response: &HelperResponse) -> Vec<u8> {
    let mut bytes = serde_json::to_vec(response).unwrap_or_else(|_| {
        br#"{"v":1,"id":null,"ok":false,"error":{"code":"internal","detail":"Unexpected internal helper error"}}"#.to_vec()
    });
    bytes.push(b'\n');
    bytes
}

/// Validate a canonical 36-character hyphenated UUID and return it in lowercase.
pub fn parse_canonical_uuid(raw: &str) -> Option<String> {
    let bytes = raw.as_bytes();
    if bytes.len() != 36 {
        return None;
    }
    for (idx, &b) in bytes.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if b != b'-' {
                return None;
            }
        } else if !b.is_ascii_hexdigit() {
            return None;
        }
    }
    Some(raw.to_ascii_lowercase())
}

fn find_field<'a>(entries: &'a [(String, JsonValue)], name: &str) -> Option<&'a JsonValue> {
    entries.iter().find(|(k, _)| k == name).map(|(_, v)| v)
}

fn push_err(errors: &mut Vec<HelperFieldError>, field: &str, code: &str) {
    if errors.len() < MAX_FIELD_ERRORS {
        errors.push(HelperFieldError {
            field: field.to_string(),
            code: code.to_string(),
        });
    }
}

fn is_valid_country(s: &str) -> bool {
    s.len() == 2 && s.bytes().all(|b| b.is_ascii_uppercase())
}

fn validate_ssid(val: &JsonValue, errors: &mut Vec<HelperFieldError>) -> Option<String> {
    match val {
        JsonValue::Null => {
            push_err(errors, "ssid", "not_allowed");
            None
        }
        JsonValue::String(s) => {
            if s.is_empty() {
                push_err(errors, "ssid", "too_short");
                return None;
            }
            if s.len() > 32 {
                push_err(errors, "ssid", "too_long");
                return None;
            }
            if s.contains('\0') {
                push_err(errors, "ssid", "invalid_format");
                return None;
            }
            Some(s.clone())
        }
        _ => {
            push_err(errors, "ssid", "invalid_type");
            None
        }
    }
}

fn validate_password(
    val: &JsonValue,
    errors: &mut Vec<HelperFieldError>,
) -> Option<Option<WifiPassword>> {
    match val {
        JsonValue::Null => Some(None),
        JsonValue::String(s) => {
            let char_len = s.chars().count();
            if char_len < 8 {
                push_err(errors, "password", "too_short");
                return None;
            }
            if char_len > 64 {
                push_err(errors, "password", "too_long");
                return None;
            }
            if char_len == 64 && !s.chars().all(|c| c.is_ascii_hexdigit()) {
                push_err(errors, "password", "invalid_format");
                return None;
            }
            if !s.chars().all(|c| (' '..='~').contains(&c)) {
                push_err(errors, "password", "invalid_format");
                return None;
            }
            Some(Some(WifiPassword::new(s.clone())))
        }
        _ => {
            push_err(errors, "password", "invalid_type");
            None
        }
    }
}

fn validate_bool(val: &JsonValue, field: &str, errors: &mut Vec<HelperFieldError>) -> Option<bool> {
    match val {
        JsonValue::Null => {
            push_err(errors, field, "not_allowed");
            None
        }
        JsonValue::Bool(b) => Some(*b),
        _ => {
            push_err(errors, field, "invalid_type");
            None
        }
    }
}

fn validate_priority(val: &JsonValue, errors: &mut Vec<HelperFieldError>) -> Option<i32> {
    match val {
        JsonValue::Null => {
            push_err(errors, "priority", "not_allowed");
            None
        }
        JsonValue::Int(JsonInt::Exact(n)) => {
            if !(-999..=999).contains(n) {
                push_err(errors, "priority", "out_of_range");
                return None;
            }
            Some(*n as i32)
        }
        JsonValue::Int(JsonInt::TooLargePositive | JsonInt::TooLargeNegative) => {
            push_err(errors, "priority", "out_of_range");
            None
        }
        _ => {
            push_err(errors, "priority", "invalid_type");
            None
        }
    }
}

fn validate_country(val: &JsonValue, errors: &mut Vec<HelperFieldError>) -> Option<String> {
    match val {
        JsonValue::Null => {
            push_err(errors, "country", "not_allowed");
            None
        }
        JsonValue::String(s) => {
            if !is_valid_country(s) {
                push_err(errors, "country", "invalid_format");
                return None;
            }
            Some(s.clone())
        }
        _ => {
            push_err(errors, "country", "invalid_type");
            None
        }
    }
}

fn validate_network_id(val: &JsonValue, errors: &mut Vec<HelperFieldError>) -> Option<String> {
    match val {
        JsonValue::Null => {
            push_err(errors, "network_id", "not_allowed");
            None
        }
        JsonValue::String(s) => Some(s.clone()),
        _ => {
            push_err(errors, "network_id", "invalid_type");
            None
        }
    }
}

/// Parse and strictly validate one raw wire request line following §3 check order.
///
/// Returns either a `ValidatedRequest` or a boxed `(HelperResponse, Option<&'static str>)` on refusal.
pub fn parse_and_validate_request(
    line: &[u8],
) -> Result<ValidatedRequest, Box<(HelperResponse, Option<&'static str>)>> {
    // Check 3: strict UTF-8, RFC 8259 JSON object, canonical UUID id.
    let parsed = parse_strict_json(line).map_err(|_| Box::new((unreadable_response(), None)))?;
    let JsonValue::Object(top) = parsed else {
        return Err(Box::new((unreadable_response(), None)));
    };

    let raw_id = match find_field(&top, "id") {
        Some(JsonValue::String(s)) => s.as_str(),
        _ => return Err(Box::new((unreadable_response(), None))),
    };
    let Some(canonical_id) = parse_canonical_uuid(raw_id) else {
        return Err(Box::new((unreadable_response(), None)));
    };

    // Check 4: strict integer protocol version v == 1.
    let version_ok = matches!(
        find_field(&top, "v"),
        Some(JsonValue::Int(JsonInt::Exact(PROTOCOL_VERSION)))
    );
    if !version_ok {
        return Err(Box::new((
            error_response(
                Some(canonical_id),
                "unsupported_version",
                &format!("Protocol version {PROTOCOL_VERSION} is required"),
                None,
            ),
            None,
        )));
    }

    // Check 5: closed operation set.
    let op_str = match find_field(&top, "op") {
        Some(JsonValue::String(s)) => s.as_str(),
        _ => {
            return Err(Box::new((
                error_response(
                    Some(canonical_id),
                    "unsupported_operation",
                    "Unknown operation",
                    None,
                ),
                None,
            )));
        }
    };
    let Some(&op_name) = OPERATIONS.iter().find(|&&known| known == op_str) else {
        return Err(Box::new((
            error_response(
                Some(canonical_id),
                "unsupported_operation",
                "Unknown operation",
                None,
            ),
            None,
        )));
    };

    // Check 6: strict envelope and args validation.
    let mut errors: Vec<HelperFieldError> = Vec::new();
    let args_val = find_field(&top, "args");

    let validated_op = match op_name {
        "status" | "scan" | "list_networks" => {
            if let Some(av) = args_val {
                match av {
                    JsonValue::Object(arg_entries) => {
                        for (k, _) in arg_entries {
                            push_err(&mut errors, k, "not_allowed");
                        }
                    }
                    _ => push_err(&mut errors, "args", "invalid"),
                }
            }
            match op_name {
                "status" => Some(ValidatedOp::Status),
                "scan" => Some(ValidatedOp::Scan),
                _ => Some(ValidatedOp::ListNetworks),
            }
        }
        "update_wifi" => validate_update_wifi(args_val, &mut errors),
        "add_network" => validate_add_network(args_val, &mut errors),
        "update_network" => validate_update_network(args_val, &mut errors),
        "remove_network" => validate_remove_network(args_val, &mut errors),
        "connect" => validate_connect(args_val, &mut errors),
        _ => None,
    };

    for (k, _) in &top {
        if !matches!(k.as_str(), "v" | "id" | "op" | "args") {
            push_err(&mut errors, k, "not_allowed");
        }
    }

    if !errors.is_empty() {
        return Err(Box::new((
            error_response(
                Some(canonical_id),
                "invalid",
                "The request arguments are not valid",
                Some(errors),
            ),
            Some(op_name),
        )));
    }

    match validated_op {
        Some(op) => Ok(ValidatedRequest {
            id: canonical_id,
            op,
        }),
        None => Err(Box::new((
            error_response(
                Some(canonical_id),
                "invalid",
                "The request arguments are not valid",
                Some(vec![HelperFieldError {
                    field: "args".to_string(),
                    code: "invalid".to_string(),
                }]),
            ),
            Some(op_name),
        ))),
    }
}

fn require_args_object<'a>(
    args_val: Option<&'a JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<&'a [(String, JsonValue)]> {
    match args_val {
        None => {
            push_err(errors, "args", "required");
            None
        }
        Some(JsonValue::Object(entries)) => Some(entries),
        Some(_) => {
            push_err(errors, "args", "invalid");
            None
        }
    }
}

fn validate_update_wifi(
    args_val: Option<&JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<ValidatedOp> {
    let entries = require_args_object(args_val, errors)?;
    let before = errors.len();

    let enabled = find_field(entries, "enabled").and_then(|v| validate_bool(v, "enabled", errors));
    let country = find_field(entries, "country").and_then(|v| validate_country(v, errors));
    let confirm = find_field(entries, "confirm")
        .and_then(|v| validate_bool(v, "confirm", errors))
        .unwrap_or(false);

    for (k, _) in entries {
        if !matches!(k.as_str(), "enabled" | "country" | "confirm") {
            push_err(errors, k, "not_allowed");
        }
    }

    if errors.len() > before {
        return None;
    }
    if enabled.is_none() && country.is_none() {
        push_err(errors, "args", "required");
        return None;
    }
    Some(ValidatedOp::UpdateWifi(UpdateWifiArgs {
        enabled,
        country,
        confirm,
    }))
}

fn validate_add_network(
    args_val: Option<&JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<ValidatedOp> {
    let entries = require_args_object(args_val, errors)?;
    let before = errors.len();

    let ssid = match find_field(entries, "ssid") {
        Some(v) => validate_ssid(v, errors),
        None => {
            push_err(errors, "ssid", "required");
            None
        }
    };
    let password = match find_field(entries, "password") {
        Some(v) => validate_password(v, errors).flatten(),
        None => None,
    };
    let hidden = find_field(entries, "hidden")
        .and_then(|v| validate_bool(v, "hidden", errors))
        .unwrap_or(false);
    let priority = find_field(entries, "priority")
        .and_then(|v| validate_priority(v, errors))
        .unwrap_or(0);

    for (k, _) in entries {
        if !matches!(k.as_str(), "ssid" | "password" | "hidden" | "priority") {
            push_err(errors, k, "not_allowed");
        }
    }

    if errors.len() > before {
        return None;
    }
    Some(ValidatedOp::AddNetwork(AddNetworkArgs {
        ssid: ssid?,
        password,
        hidden,
        priority,
    }))
}

fn validate_update_network(
    args_val: Option<&JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<ValidatedOp> {
    let entries = require_args_object(args_val, errors)?;
    let before = errors.len();

    let network_id = match find_field(entries, "network_id") {
        Some(v) => validate_network_id(v, errors),
        None => {
            push_err(errors, "network_id", "required");
            None
        }
    };
    let password = match find_field(entries, "password") {
        Some(v) => validate_password(v, errors).map(PasswordUpdate::Set),
        None => Some(PasswordUpdate::Unchanged),
    };
    let hidden = find_field(entries, "hidden").and_then(|v| validate_bool(v, "hidden", errors));
    let priority = find_field(entries, "priority").and_then(|v| validate_priority(v, errors));

    for (k, _) in entries {
        if !matches!(
            k.as_str(),
            "network_id" | "password" | "hidden" | "priority"
        ) {
            push_err(errors, k, "not_allowed");
        }
    }

    if errors.len() > before {
        return None;
    }
    let password = password?;
    let has_change =
        !matches!(password, PasswordUpdate::Unchanged) || hidden.is_some() || priority.is_some();
    if !has_change {
        push_err(errors, "args", "required");
        return None;
    }
    Some(ValidatedOp::UpdateNetwork(UpdateNetworkArgs {
        network_id: network_id?,
        password,
        hidden,
        priority,
    }))
}

fn validate_remove_network(
    args_val: Option<&JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<ValidatedOp> {
    let entries = require_args_object(args_val, errors)?;
    let before = errors.len();

    let network_id = match find_field(entries, "network_id") {
        Some(v) => validate_network_id(v, errors),
        None => {
            push_err(errors, "network_id", "required");
            None
        }
    };
    let confirm = find_field(entries, "confirm")
        .and_then(|v| validate_bool(v, "confirm", errors))
        .unwrap_or(false);

    for (k, _) in entries {
        if !matches!(k.as_str(), "network_id" | "confirm") {
            push_err(errors, k, "not_allowed");
        }
    }

    if errors.len() > before {
        return None;
    }
    Some(ValidatedOp::RemoveNetwork(RemoveNetworkArgs {
        network_id: network_id?,
        confirm,
    }))
}

fn validate_connect(
    args_val: Option<&JsonValue>,
    errors: &mut Vec<HelperFieldError>,
) -> Option<ValidatedOp> {
    let entries = require_args_object(args_val, errors)?;
    let before = errors.len();

    let network_id = match find_field(entries, "network_id") {
        Some(v) => validate_network_id(v, errors),
        None => {
            push_err(errors, "network_id", "required");
            None
        }
    };

    for (k, _) in entries {
        if k != "network_id" {
            push_err(errors, k, "not_allowed");
        }
    }

    if errors.len() > before {
        return None;
    }
    Some(ValidatedOp::Connect(ConnectArgs {
        network_id: network_id?,
    }))
}

/// Handle one raw request line against `service` and return `(HelperResponse, Option<op>)`.
pub async fn handle_raw_request<B: NetworkManagerBackend + 'static>(
    line: &[u8],
    service: &Arc<NetworkHelperService<B>>,
) -> (HelperResponse, Option<&'static str>) {
    let request = match parse_and_validate_request(line) {
        Ok(req) => req,
        Err(boxed) => return *boxed,
    };
    let op_name = request.op.name();
    let req_id = request.id.clone();

    let dispatched: Result<Value, DomainError> = match request.op {
        ValidatedOp::Status => service.status().await.and_then(|r| to_json_result(&r)),
        ValidatedOp::UpdateWifi(args) => service
            .update_wifi(args)
            .await
            .and_then(|r| to_json_result(&r)),
        ValidatedOp::Scan => service.scan().await.and_then(|r| to_json_result(&r)),
        ValidatedOp::ListNetworks => service
            .list_networks()
            .await
            .and_then(|r| to_json_result(&r)),
        ValidatedOp::AddNetwork(args) => service
            .add_network(args)
            .await
            .and_then(|r| to_json_result(&r)),
        ValidatedOp::UpdateNetwork(args) => service
            .update_network(args)
            .await
            .and_then(|r| to_json_result(&r)),
        ValidatedOp::RemoveNetwork(args) => service.remove_network(args).await.map(|()| json!({})),
        ValidatedOp::Connect(args) => service.connect(args).await.and_then(|r| to_json_result(&r)),
    };

    match dispatched {
        Ok(result) => (
            HelperResponse {
                v: PROTOCOL_VERSION,
                id: Some(req_id),
                ok: true,
                result: Some(result),
                error: None,
            },
            Some(op_name),
        ),
        Err(err) => {
            if let Some(error_class) = err.unexpected_class {
                logging::error(
                    "network_helper.unexpected_error",
                    &[
                        ("op", json!(op_name)),
                        ("request_id", json!(req_id)),
                        ("error", json!(error_class)),
                    ],
                );
            }
            (
                error_response(Some(req_id), err.code, &err.detail, err.errors),
                Some(op_name),
            )
        }
    }
}

fn to_json_result<T: serde::Serialize>(val: &T) -> Result<Value, DomainError> {
    serde_json::to_value(val).map_err(|_| DomainError::unexpected("SerializeError"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enforces_check_order_and_strict_types() {
        // Non-object / missing id / non-hyphenated id -> unreadable.error (id: null)
        let (resp, _) = *parse_and_validate_request(b"[1,2,3]\n").expect_err("array");
        assert_eq!(resp.id, None);
        assert_eq!(resp.error.as_ref().expect("err").code, "invalid");

        let (resp, _) = *parse_and_validate_request(
            br#"{"v":2,"id":"0193f1c27b3a7c4e9d550a1b2c3d4e01","op":"status"}"#,
        )
        .expect_err("no hyphens");
        assert_eq!(resp.id, None);

        // Version checked before operation; true and 1.0 rejected with echoed lowercase id
        for bad_v in [
            r#"{"v":2,"id":"0193F1C2-7B3A-7C4E-9D55-0A1B2C3D4E11","op":"reboot","args":123}"#,
            r#"{"v":true,"id":"0193F1C2-7B3A-7C4E-9D55-0A1B2C3D4E11","op":"status"}"#,
            r#"{"v":1.0,"id":"0193F1C2-7B3A-7C4E-9D55-0A1B2C3D4E11","op":"status"}"#,
            r#"{"v":"1","id":"0193F1C2-7B3A-7C4E-9D55-0A1B2C3D4E11","op":"status"}"#,
            r#"{"id":"0193F1C2-7B3A-7C4E-9D55-0A1B2C3D4E11","op":"status"}"#,
        ] {
            let (resp, _) = *parse_and_validate_request(bad_v.as_bytes()).expect_err("bad version");
            assert_eq!(
                resp.id.as_deref(),
                Some("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e11")
            );
            assert_eq!(
                resp.error.as_ref().expect("err").code,
                "unsupported_version"
            );
        }

        // Operation checked before args
        let (resp, _) = *parse_and_validate_request(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e12","op":"reboot","args":123}"#,
        )
        .expect_err("bad op");
        assert_eq!(
            resp.error.as_ref().expect("err").code,
            "unsupported_operation"
        );
    }

    #[test]
    fn enforces_password_rules_without_leaking_secret() {
        let cases = [
            (
                r#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e26","op":"add_network","args":{"ssid":"net-a","password":"abc1234"}}"#,
                "too_short",
                "abc1234",
            ),
            (
                r#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e27","op":"add_network","args":{"ssid":"net-a","password":"pw-too-long-0123456789abcdef0123456789abcdef0123456789abcdef01234"}}"#,
                "too_long",
                "pw-too-long",
            ),
            (
                r#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e28","op":"add_network","args":{"ssid":"net-a","password":"gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg"}}"#,
                "invalid_format",
                "gggggggg",
            ),
            (
                r#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e29","op":"add_network","args":{"ssid":"net-a","password":"passwört-123"}}"#,
                "invalid_format",
                "passwört",
            ),
        ];
        for (req, expected_code, secret) in cases {
            let (resp, _) = *parse_and_validate_request(req.as_bytes()).expect_err("bad password");
            let wire = String::from_utf8(encode_bounded_response(&resp)).expect("utf8");
            assert!(!wire.contains(secret));
            let errs = resp.error.expect("err").errors.expect("field errors");
            assert_eq!(errs.len(), 1);
            assert_eq!(errs[0].field, "password");
            assert_eq!(errs[0].code, expected_code);
        }

        // Valid 64-hex password accepted
        let hex64 = "0123456789abcdef".repeat(4);
        let req = format!(
            r#"{{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e29","op":"add_network","args":{{"ssid":"net-a","password":"{hex64}"}}}}"#
        );
        assert!(parse_and_validate_request(req.as_bytes()).is_ok());
    }

    #[test]
    fn caps_field_errors_at_20_and_bounds_oversized_responses() {
        let mut req = String::from(
            r#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e80","op":"status","args":{}"#,
        );
        for i in 0..50 {
            req.push_str(&format!(r#","k{i}":1"#));
        }
        req.push('}');
        let (resp, _) = *parse_and_validate_request(req.as_bytes()).expect_err("extra fields");
        assert_eq!(
            resp.error
                .as_ref()
                .expect("err")
                .errors
                .as_ref()
                .expect("errs")
                .len(),
            MAX_FIELD_ERRORS
        );

        let huge_ok = HelperResponse {
            v: 1,
            id: Some("0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e83".to_string()),
            ok: true,
            result: Some(json!({"blob": "x".repeat(MAX_MESSAGE_BYTES + 100)})),
            error: None,
        };
        let encoded = encode_bounded_response(&huge_ok);
        assert!(encoded.len() <= MAX_MESSAGE_BYTES);
        let parsed: Value = serde_json::from_slice(&encoded).expect("json");
        assert_eq!(parsed["ok"], false);
        assert_eq!(parsed["error"]["code"], "internal");
    }

    #[test]
    fn rejects_unknown_and_duplicate_keys_at_nested_depth_and_ssid_utf8_boundaries() {
        // Duplicate key inside args -> unreadable.error (id: null)
        let (resp, _) = *parse_and_validate_request(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e88","op":"add_network","args":{"ssid":"a","ssid":"b"}}"#,
        )
        .expect_err("dup nested key");
        assert_eq!(resp.id, None);

        // Lone surrogate inside nested args -> unreadable.error (id: null)
        let (resp, _) = *parse_and_validate_request(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e89","op":"add_network","args":{"ssid":"\ud800"}}"#,
        )
        .expect_err("lone surrogate");
        assert_eq!(resp.id, None);

        // 32-byte UTF-8 SSID accepted; 33-byte UTF-8 SSID (multi-byte chars) rejected
        let ok_ssid = "ä".repeat(16); // 32 bytes
        let ok_req = format!(
            r#"{{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e90","op":"add_network","args":{{"ssid":"{ok_ssid}"}}}}"#
        );
        assert!(parse_and_validate_request(ok_req.as_bytes()).is_ok());

        let bad_ssid = format!("{}a", "ä".repeat(16)); // 33 bytes
        let bad_req = format!(
            r#"{{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e91","op":"add_network","args":{{"ssid":"{bad_ssid}"}}}}"#
        );
        let (resp, _) = *parse_and_validate_request(bad_req.as_bytes()).expect_err("33 bytes");
        let errs = resp.error.expect("err").errors.expect("errs");
        assert_eq!(errs[0].field, "ssid");
        assert_eq!(errs[0].code, "too_long");

        // Unknown field inside args rejected with not_allowed
        let (resp, _) = *parse_and_validate_request(
            br#"{"v":1,"id":"0193f1c2-7b3a-7c4e-9d55-0a1b2c3d4e92","op":"update_wifi","args":{"enabled":true,"extra":1}}"#,
        )
        .expect_err("unknown arg");
        let errs = resp.error.expect("err").errors.expect("errs");
        assert_eq!(errs[0].field, "extra");
        assert_eq!(errs[0].code, "not_allowed");
    }
}
