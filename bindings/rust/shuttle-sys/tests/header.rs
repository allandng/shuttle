//! The hand-written declarations against `include/shuttle/shuttle_c.h`.
//!
//! The compiler never sees the header, so this is what notices a wrong
//! constant, a missing function or a drifted signature. Outside the repository
//! there is no header to compare with, and the test passes without checking.

use std::collections::BTreeMap;
use std::mem::{align_of, size_of};
use std::path::Path;

use shuttle_sys::*;

const RUST: &str = include_str!("../src/lib.rs");

/// The header without its comments.
fn header() -> Option<String> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../../include/shuttle/shuttle_c.h");
    let text = std::fs::read_to_string(path).ok()?;
    let mut code = String::new();
    let mut rest = text.as_str();
    while let Some(start) = rest.find("/*") {
        code.push_str(&rest[..start]);
        let end = rest[start..].find("*/").expect("unterminated comment");
        rest = &rest[start + end + 2..];
    }
    code.push_str(rest);
    Some(code)
}

/// Every numeric `#define SHUTTLE_*`.
fn defines(header: &str) -> BTreeMap<String, i64> {
    let mut found = BTreeMap::new();
    for line in header.lines() {
        let mut words = line.split_whitespace();
        if words.next() != Some("#define") {
            continue;
        }
        if let (Some(name), Some(value)) = (words.next(), words.next()) {
            let value = value.trim_matches(|c| c == '(' || c == ')');
            let value = match value.strip_prefix("0x") {
                Some(hex) => i64::from_str_radix(hex, 16),
                None => value.parse(),
            };
            found.insert(name.to_string(), value.expect("numeric define"));
        }
    }
    found
}

#[test]
fn constants_match() {
    let header = match header() {
        Some(h) => h,
        None => return,
    };
    macro_rules! ours {
        ($($name:ident)*) => {
            [$((stringify!($name).to_string(), $name as i64)),*]
        };
    }
    let ours: BTreeMap<String, i64> = ours![
        SHUTTLE_ABI_VERSION SHUTTLE_OK SHUTTLE_DROPPED
        SHUTTLE_ERR_INVALID_ARGS SHUTTLE_ERR_NAME_TOO_LONG SHUTTLE_ERR_EXISTS
        SHUTTLE_ERR_NOT_FOUND SHUTTLE_ERR_SYS SHUTTLE_ERR_BAD_MAGIC
        SHUTTLE_ERR_BAD_VERSION SHUTTLE_ERR_CAPACITY_TOO_SMALL
        SHUTTLE_ERR_INIT_TIMEOUT SHUTTLE_ERR_CORRUPT SHUTTLE_ERR_MSG_TOO_LARGE
        SHUTTLE_ERR_WOULD_BLOCK SHUTTLE_ERR_PEER_DEAD SHUTTLE_ERR_NO_HUGEPAGES
        SHUTTLE_ERR_NO_STATS SHUTTLE_NONBLOCK SHUTTLE_DROP_NEWEST
        SHUTTLE_CREATE_HUGEPAGES SHUTTLE_CREATE_HUGETLB_2MB
        SHUTTLE_CREATE_HUGETLB_1GB SHUTTLE_CREATE_STATS
        SHUTTLE_CREATE_ALIGNED_SPANS SHUTTLE_CREATE_FILE_BACKED
    ]
    .into_iter()
    .collect();
    assert_eq!(ours, defines(&header));
}

/// The Rust spelling of a C type from the header.
fn rust_type(c: &str) -> &'static str {
    match c {
        "void" => "()",
        "int" => "c_int",
        "long" => "c_long",
        "size_t" => "usize",
        "uint32_t" => "u32",
        "int*" => "*mut c_int",
        "size_t*" => "*mut usize",
        "const char*" => "*const c_char",
        "const void*" => "*const c_void",
        "void**" => "*mut *mut c_void",
        "void*" => "*mut c_void",
        "const void**" => "*mut *const c_void",
        "shuttle_channel*" => "*mut shuttle_channel",
        "shuttle_stats*" => "*mut shuttle_stats",
        other => panic!("no Rust type for {:?}", other),
    }
}

/// Collapse every run of whitespace to one space.
fn squeeze(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

#[test]
fn signatures_match() {
    let header = match header() {
        Some(h) => h,
        None => return,
    };
    let mut theirs = BTreeMap::new();
    for stmt in header.split(';').map(squeeze) {
        // "<type> shuttle_xxx(<type> name, ...)"
        let (head, args) = match stmt.split_once('(') {
            Some(parts) if stmt.ends_with(')') => parts,
            _ => continue,
        };
        let (ret, name) = head.rsplit_once(' ').expect("return type");
        let args: Vec<_> = args
            .trim_end_matches(')')
            .split(',')
            .map(|a| rust_type(a.trim().rsplit_once(' ').expect("argument name").0))
            .collect();
        theirs.insert(name.to_string(), (args.join(", "), rust_type(ret).to_string()));
    }
    assert_eq!(theirs.len(), 17, "{:#?}", theirs);

    let code: String = RUST
        .lines()
        .filter(|l| !l.trim_start().starts_with("//"))
        .collect::<Vec<_>>()
        .join(" ");
    let externs = &code[code.find("extern \"C\"").expect("extern block")..];
    let mut ours = BTreeMap::new();
    for item in externs.split("pub fn ").skip(1).map(squeeze) {
        let item = &item[..item.find(';').expect("declaration end")];
        let (name, rest) = item.split_once('(').expect("argument list");
        let (args, ret) = rest.split_once(')').expect("argument list end");
        let args: Vec<_> = args
            .split(',')
            .filter(|a| !a.trim().is_empty())
            .map(|a| a.split_once(':').expect("argument type").1.trim())
            .collect();
        let ret = ret.trim().strip_prefix("-> ").unwrap_or("()");
        ours.insert(name.to_string(), (args.join(", "), ret.to_string()));
    }
    assert_eq!(ours, theirs);
}

#[test]
fn the_stats_struct_matches() {
    let header = match header() {
        Some(h) => h,
        None => return,
    };
    let fields = |text: &str, open: &str| -> Vec<String> {
        let body = &text[text.find(open).expect("struct") + open.len()..];
        let body = &body[..body.find('}').expect("struct end")];
        body.split_whitespace()
            .map(|w| w.trim_matches(|c| c == ';' || c == ':').to_string())
            .filter(|w| w.contains('_') && w != "uint64_t")
            .collect()
    };
    let theirs = fields(&header, "struct shuttle_stats {");
    assert_eq!(theirs.len(), 5);
    assert_eq!(fields(RUST, "struct shuttle_stats {"), theirs);
    assert_eq!(size_of::<shuttle_stats>(), 5 * size_of::<u64>());
    assert_eq!(align_of::<shuttle_stats>(), align_of::<u64>());
}
