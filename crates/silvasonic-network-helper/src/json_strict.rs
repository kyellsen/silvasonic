//! Strict RFC 8259 JSON parser for incoming wire requests (§2, §3, §5).
//!
//! Enforces every strictness rule of the contract without panicking or overflowing the stack:
//! - Strict UTF-8 without a UTF-8 BOM (`0xEF 0xBB 0xBF`).
//! - Rejects non-standard constants (`NaN`, `Infinity`, `-Infinity`).
//! - Rejects duplicate object keys at every nesting depth.
//! - Rejects escaped lone UTF-16 surrogates (`\ud800`..`\udfff`) in keys and values, while
//!   decoding valid surrogate pairs (`\ud83d\udce1` -> `📡`) into one Unicode scalar value.
//! - Parses RFC 8259 integers of arbitrary digit length (within the 64 KiB frame limit) as
//!   `JsonInt` without overflowing into an unreadable error, keeping integers strictly distinct
//!   from floats (`1.0`, `1e0`) and booleans (`true`).
//! - Enforces a bounded recursion depth so deeply nested inputs (`[[[...`) are rejected cleanly.
//! - Rejects trailing non-whitespace bytes after the root JSON value.

use std::collections::HashSet;
use std::fmt;

const MAX_DEPTH: usize = 64;

/// A JSON integer of arbitrary RFC 8259 digit length.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JsonInt {
    Exact(i64),
    TooLargePositive,
    TooLargeNegative,
}

/// Strictly parsed RFC 8259 JSON value preserving object key insertion order.
///
/// `Debug` redacts string contents (and their lengths) so raw passwords cannot leak if a
/// parsed request tree is ever formatted.
#[derive(Clone, PartialEq)]
pub enum JsonValue {
    Null,
    Bool(bool),
    Int(JsonInt),
    Float,
    String(String),
    Array(Vec<JsonValue>),
    Object(Vec<(String, JsonValue)>),
}

impl fmt::Debug for JsonValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Null => f.write_str("Null"),
            Self::Bool(b) => f.debug_tuple("Bool").field(b).finish(),
            Self::Int(i) => f.debug_tuple("Int").field(i).finish(),
            Self::Float => f.write_str("Float"),
            Self::String(_) => f.write_str("String(***)"),
            Self::Array(items) => f.debug_tuple("Array").field(items).finish(),
            Self::Object(entries) => {
                let mut map = f.debug_map();
                for (k, v) in entries {
                    map.entry(k, v);
                }
                map.finish()
            }
        }
    }
}

/// Non-leaking parse error category (never embeds input text or secrets).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum JsonParseError {
    Bom,
    InvalidUtf8,
    Syntax,
    DuplicateKey,
    LoneSurrogate,
    DepthLimit,
    TrailingBytes,
}

/// Parse a strict UTF-8 RFC 8259 JSON document from raw wire bytes.
pub fn parse_strict_json(raw: &[u8]) -> Result<JsonValue, JsonParseError> {
    if raw.starts_with(&[0xEF, 0xBB, 0xBF]) {
        return Err(JsonParseError::Bom);
    }
    let text = std::str::from_utf8(raw).map_err(|_| JsonParseError::InvalidUtf8)?;
    let mut parser = Parser {
        bytes: text.as_bytes(),
        pos: 0,
    };
    parser.skip_ws();
    let value = parser.parse_value(0)?;
    parser.skip_ws();
    if parser.pos != parser.bytes.len() {
        return Err(JsonParseError::TrailingBytes);
    }
    Ok(value)
}

struct Parser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn next_byte(&mut self) -> Option<u8> {
        let b = self.peek()?;
        self.pos += 1;
        Some(b)
    }

    fn skip_ws(&mut self) {
        while let Some(b) = self.peek() {
            if matches!(b, b' ' | b'\t' | b'\n' | b'\r') {
                self.pos += 1;
            } else {
                break;
            }
        }
    }

    fn expect_bytes(&mut self, literal: &[u8]) -> Result<(), JsonParseError> {
        let end = self
            .pos
            .checked_add(literal.len())
            .ok_or(JsonParseError::Syntax)?;
        let slice = self
            .bytes
            .get(self.pos..end)
            .ok_or(JsonParseError::Syntax)?;
        if slice != literal {
            return Err(JsonParseError::Syntax);
        }
        self.pos = end;
        Ok(())
    }

    fn parse_value(&mut self, depth: usize) -> Result<JsonValue, JsonParseError> {
        if depth >= MAX_DEPTH {
            return Err(JsonParseError::DepthLimit);
        }
        let b = self.peek().ok_or(JsonParseError::Syntax)?;
        match b {
            b'n' => {
                self.expect_bytes(b"null")?;
                Ok(JsonValue::Null)
            }
            b't' => {
                self.expect_bytes(b"true")?;
                Ok(JsonValue::Bool(true))
            }
            b'f' => {
                self.expect_bytes(b"false")?;
                Ok(JsonValue::Bool(false))
            }
            b'"' => self.parse_string().map(JsonValue::String),
            b'[' => self.parse_array(depth + 1),
            b'{' => self.parse_object(depth + 1),
            b'-' | b'0'..=b'9' => self.parse_number(),
            _ => Err(JsonParseError::Syntax),
        }
    }

    fn parse_array(&mut self, depth: usize) -> Result<JsonValue, JsonParseError> {
        self.pos += 1; // '['
        self.skip_ws();
        let mut items = Vec::new();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Ok(JsonValue::Array(items));
        }
        loop {
            items.push(self.parse_value(depth)?);
            self.skip_ws();
            match self.next_byte() {
                Some(b',') => self.skip_ws(),
                Some(b']') => return Ok(JsonValue::Array(items)),
                _ => return Err(JsonParseError::Syntax),
            }
        }
    }

    fn parse_object(&mut self, depth: usize) -> Result<JsonValue, JsonParseError> {
        self.pos += 1; // '{'
        self.skip_ws();
        let mut entries = Vec::new();
        let mut seen = HashSet::new();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Ok(JsonValue::Object(entries));
        }
        loop {
            if self.peek() != Some(b'"') {
                return Err(JsonParseError::Syntax);
            }
            let key = self.parse_string()?;
            if !seen.insert(key.clone()) {
                return Err(JsonParseError::DuplicateKey);
            }
            self.skip_ws();
            if self.next_byte() != Some(b':') {
                return Err(JsonParseError::Syntax);
            }
            self.skip_ws();
            let val = self.parse_value(depth)?;
            entries.push((key, val));
            self.skip_ws();
            match self.next_byte() {
                Some(b',') => self.skip_ws(),
                Some(b'}') => return Ok(JsonValue::Object(entries)),
                _ => return Err(JsonParseError::Syntax),
            }
        }
    }

    fn parse_string(&mut self) -> Result<String, JsonParseError> {
        self.pos += 1; // opening '"'
        let mut out = String::new();
        let mut chunk_start = self.pos;

        while let Some(b) = self.peek() {
            match b {
                b'"' => {
                    if chunk_start < self.pos {
                        let s = std::str::from_utf8(
                            self.bytes
                                .get(chunk_start..self.pos)
                                .ok_or(JsonParseError::Syntax)?,
                        )
                        .map_err(|_| JsonParseError::InvalidUtf8)?;
                        out.push_str(s);
                    }
                    self.pos += 1;
                    return Ok(out);
                }
                b'\\' => {
                    if chunk_start < self.pos {
                        let s = std::str::from_utf8(
                            self.bytes
                                .get(chunk_start..self.pos)
                                .ok_or(JsonParseError::Syntax)?,
                        )
                        .map_err(|_| JsonParseError::InvalidUtf8)?;
                        out.push_str(s);
                    }
                    self.pos += 1;
                    let esc = self.next_byte().ok_or(JsonParseError::Syntax)?;
                    match esc {
                        b'"' => out.push('"'),
                        b'\\' => out.push('\\'),
                        b'/' => out.push('/'),
                        b'b' => out.push('\u{0008}'),
                        b'f' => out.push('\u{000C}'),
                        b'n' => out.push('\n'),
                        b'r' => out.push('\r'),
                        b't' => out.push('\t'),
                        b'u' => {
                            let code = self.parse_hex4()?;
                            if (0xD800..=0xDBFF).contains(&code) {
                                // High surrogate: must be followed immediately by \uXXXX low surrogate.
                                self.expect_bytes(b"\\u")
                                    .map_err(|_| JsonParseError::LoneSurrogate)?;
                                let low = self
                                    .parse_hex4()
                                    .map_err(|_| JsonParseError::LoneSurrogate)?;
                                if !(0xDC00..=0xDFFF).contains(&low) {
                                    return Err(JsonParseError::LoneSurrogate);
                                }
                                let scalar = 0x10000
                                    + (u32::from(code - 0xD800) << 10)
                                    + u32::from(low - 0xDC00);
                                let ch =
                                    char::from_u32(scalar).ok_or(JsonParseError::LoneSurrogate)?;
                                out.push(ch);
                            } else if (0xDC00..=0xDFFF).contains(&code) {
                                return Err(JsonParseError::LoneSurrogate);
                            } else {
                                let ch = char::from_u32(u32::from(code))
                                    .ok_or(JsonParseError::Syntax)?;
                                out.push(ch);
                            }
                        }
                        _ => return Err(JsonParseError::Syntax),
                    }
                    chunk_start = self.pos;
                }
                0x00..=0x1F => return Err(JsonParseError::Syntax),
                _ => {
                    self.pos += 1;
                }
            }
        }
        Err(JsonParseError::Syntax)
    }

    fn parse_hex4(&mut self) -> Result<u16, JsonParseError> {
        let mut val: u16 = 0;
        for _ in 0..4 {
            let b = self.next_byte().ok_or(JsonParseError::Syntax)?;
            let digit = match b {
                b'0'..=b'9' => u16::from(b - b'0'),
                b'a'..=b'f' => u16::from(b - b'a' + 10),
                b'A'..=b'F' => u16::from(b - b'A' + 10),
                _ => return Err(JsonParseError::Syntax),
            };
            val = (val << 4) | digit;
        }
        Ok(val)
    }

    fn parse_number(&mut self) -> Result<JsonValue, JsonParseError> {
        let start = self.pos;
        let negative = self.peek() == Some(b'-');
        if negative {
            self.pos += 1;
        }
        match self.next_byte() {
            Some(b'0') => {
                // Leading zero cannot be followed by another digit.
                if matches!(self.peek(), Some(b'0'..=b'9')) {
                    return Err(JsonParseError::Syntax);
                }
            }
            Some(b'1'..=b'9') => {
                while matches!(self.peek(), Some(b'0'..=b'9')) {
                    self.pos += 1;
                }
            }
            _ => return Err(JsonParseError::Syntax),
        }

        let mut is_float = false;
        if self.peek() == Some(b'.') {
            is_float = true;
            self.pos += 1;
            if !matches!(self.next_byte(), Some(b'0'..=b'9')) {
                return Err(JsonParseError::Syntax);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }

        if matches!(self.peek(), Some(b'e' | b'E')) {
            is_float = true;
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            if !matches!(self.next_byte(), Some(b'0'..=b'9')) {
                return Err(JsonParseError::Syntax);
            }
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
        }

        if is_float {
            return Ok(JsonValue::Float);
        }

        let slice = self
            .bytes
            .get(start..self.pos)
            .ok_or(JsonParseError::Syntax)?;
        let token = std::str::from_utf8(slice).map_err(|_| JsonParseError::Syntax)?;
        match token.parse::<i64>() {
            Ok(n) => Ok(JsonValue::Int(JsonInt::Exact(n))),
            Err(_) => {
                if negative {
                    Ok(JsonValue::Int(JsonInt::TooLargeNegative))
                } else {
                    Ok(JsonValue::Int(JsonInt::TooLargePositive))
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_bom_duplicate_keys_surrogates_constants_depth_and_trailing() {
        assert_eq!(
            parse_strict_json(b"\xEF\xBB\xBF{}"),
            Err(JsonParseError::Bom)
        );
        assert_eq!(
            parse_strict_json(b"{\"a\":1,\"a\":2}"),
            Err(JsonParseError::DuplicateKey)
        );
        assert_eq!(
            parse_strict_json(b"{\"outer\":{\"k\":1,\"k\":2}}"),
            Err(JsonParseError::DuplicateKey)
        );
        assert_eq!(
            parse_strict_json(b"{\"s\":\"\\ud800\"}"),
            Err(JsonParseError::LoneSurrogate)
        );
        assert_eq!(
            parse_strict_json(b"{\"\\udfff\":1}"),
            Err(JsonParseError::LoneSurrogate)
        );
        assert_eq!(
            parse_strict_json(b"{\"n\":NaN}"),
            Err(JsonParseError::Syntax)
        );
        assert_eq!(
            parse_strict_json(b"{\"n\":Infinity}"),
            Err(JsonParseError::Syntax)
        );
        assert_eq!(
            parse_strict_json(b"{} trailing"),
            Err(JsonParseError::TrailingBytes)
        );
        assert_eq!(
            parse_strict_json(&"[".repeat(1000).into_bytes()),
            Err(JsonParseError::DepthLimit)
        );
    }

    #[test]
    fn decodes_surrogate_pair_and_huge_integers() {
        let parsed = parse_strict_json(b"{\"ssid\":\"\\ud83d\\udce1\"}").expect("surrogate pair");
        assert_eq!(
            parsed,
            JsonValue::Object(vec![(
                "ssid".to_string(),
                JsonValue::String("📡".to_string())
            )])
        );

        let huge_pos = format!("{{\"v\":{}}}", "9".repeat(5000));
        assert_eq!(
            parse_strict_json(huge_pos.as_bytes()).expect("huge int"),
            JsonValue::Object(vec![(
                "v".to_string(),
                JsonValue::Int(JsonInt::TooLargePositive)
            )])
        );

        let huge_neg = format!("{{\"p\":-{}}}", "9".repeat(5000));
        assert_eq!(
            parse_strict_json(huge_neg.as_bytes()).expect("huge neg int"),
            JsonValue::Object(vec![(
                "p".to_string(),
                JsonValue::Int(JsonInt::TooLargeNegative)
            )])
        );

        assert_eq!(parse_strict_json(b"1.0").expect("float"), JsonValue::Float);
        assert_eq!(
            parse_strict_json(b"1e0").expect("exp float"),
            JsonValue::Float
        );
        assert_eq!(
            parse_strict_json(b"1").expect("int"),
            JsonValue::Int(JsonInt::Exact(1))
        );
    }

    #[test]
    fn debug_output_never_reveals_string_values_or_lengths() {
        let canary = "top-secret-canary-42";
        let val = JsonValue::Object(vec![(
            "password".to_string(),
            JsonValue::String(canary.to_string()),
        )]);
        let rendered = format!("{val:?}");
        assert!(
            !rendered.contains(canary),
            "JsonValue Debug leaked string value: {rendered}"
        );
        assert!(
            !rendered.contains(&canary.len().to_string()),
            "JsonValue Debug leaked string length: {rendered}"
        );
    }
}
