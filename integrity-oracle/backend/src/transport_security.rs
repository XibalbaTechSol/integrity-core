//! Secure-transport policy, mirroring `integrity_sdk/transport_security.py`.
//!
//! Plaintext `http` is allowed only to loopback / private / link-local /
//! single-label (compose service) / reserved-suffix hosts. A public host must
//! be `https`. Postgres to a public host must carry `sslmode=require` or
//! stricter (`prefer` silently downgrades, so it does not count); Redis to a
//! public host must be `rediss://`. Credentials never ride in URL userinfo or
//! sensitive query parameters. URLs are logged only via [`redact_url`]
//! (RPC provider keys live in the path, DB passwords in the userinfo).

use std::net::IpAddr;

const INTERNAL_SUFFIXES: [&str; 6] = [
    ".local",
    ".internal",
    ".test",
    ".invalid",
    ".localhost",
    ".home.arpa",
];

const SENSITIVE_QUERY_KEYS: [&str; 15] = [
    "token",
    "access_token",
    "auth_token",
    "api_key",
    "apikey",
    "api-key",
    "secret",
    "password",
    "passwd",
    "auth",
    "authorization",
    "key",
    "private_key",
    "session",
    "cookie",
];

pub fn is_production_env() -> bool {
    ["INTEGRITY_ENV", "ENVIRONMENT", "APP_ENV"]
        .iter()
        .filter_map(|name| std::env::var(name).ok())
        .any(|v| {
            matches!(
                v.trim().to_ascii_lowercase().as_str(),
                "production" | "prod" | "staging" | "stage"
            )
        })
}

fn allow_insecure_http() -> bool {
    std::env::var("INTEGRITY_ALLOW_INSECURE_HTTP")
        .map(|v| matches!(v.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
        .unwrap_or(false)
}

pub fn host_is_internal(host: &str) -> bool {
    let host = host.trim().trim_matches(['[', ']']).to_ascii_lowercase();
    let host = host.trim_end_matches('.');
    if host == "localhost" || INTERNAL_SUFFIXES.iter().any(|s| host.ends_with(s)) {
        return true;
    }
    match host.parse::<IpAddr>() {
        Ok(ip) => {
            ip.is_loopback()
                || ip.is_unspecified()
                || match ip {
                    IpAddr::V4(v4) => v4.is_private() || v4.is_link_local(),
                    IpAddr::V6(v6) => {
                        // Unique-local fc00::/7 and link-local fe80::/10.
                        (v6.segments()[0] & 0xfe00) == 0xfc00
                            || (v6.segments()[0] & 0xffc0) == 0xfe80
                    }
                }
        }
        // A single label resolves only via search domains / compose DNS.
        Err(_) => !host.contains('.'),
    }
}

pub fn validate_endpoint_url(
    raw: &str,
    name: &str,
    allow_sensitive_query: bool,
) -> Result<(), String> {
    let parsed = url::Url::parse(raw).map_err(|_| format!("{name} is not a valid URL"))?;
    if !matches!(parsed.scheme(), "http" | "https" | "ws" | "wss") {
        return Err(format!(
            "{name} must be an http(s) URL, got scheme {:?}",
            parsed.scheme()
        ));
    }
    let host = parsed
        .host_str()
        .ok_or_else(|| format!("{name} has no host"))?;
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(format!(
            "{name} must not embed credentials in the URL userinfo; use an Authorization header"
        ));
    }
    if !allow_sensitive_query {
        for (key, _) in parsed.query_pairs() {
            if SENSITIVE_QUERY_KEYS.contains(&key.to_ascii_lowercase().as_str()) {
                return Err(format!(
                    "{name} must not carry {key:?} in the query string (URLs are logged); \
                     use an Authorization header"
                ));
            }
        }
    }
    if matches!(parsed.scheme(), "http" | "ws")
        && !host_is_internal(host)
        && !allow_insecure_http()
    {
        return Err(format!(
            "refusing plaintext {}:// to public host {host} for {name}; use https:// \
             (loopback/private/compose hosts may stay http://)",
            parsed.scheme()
        ));
    }
    Ok(())
}

pub fn validate_database_url(raw: &str) -> Result<(), String> {
    let parsed =
        url::Url::parse(raw).map_err(|_| "DATABASE_URL is not a valid URL".to_string())?;
    if !matches!(parsed.scheme(), "postgres" | "postgresql") {
        return Err("DATABASE_URL must be a postgres:// URL".to_string());
    }
    if let Some(host) = parsed.host_str() {
        if !host_is_internal(host) {
            let sslmode = parsed
                .query_pairs()
                .find(|(k, _)| k == "sslmode")
                .map(|(_, v)| v.to_ascii_lowercase())
                .unwrap_or_default();
            if !matches!(sslmode.as_str(), "require" | "verify-ca" | "verify-full") {
                return Err(format!(
                    "DATABASE_URL points at public host {host} without TLS; append \
                     ?sslmode=verify-full (or at minimum sslmode=require)"
                ));
            }
        }
    }
    Ok(())
}

pub fn validate_redis_url(raw: &str) -> Result<(), String> {
    let parsed = url::Url::parse(raw).map_err(|_| "REDIS_URL is not a valid URL".to_string())?;
    if !matches!(parsed.scheme(), "redis" | "rediss") {
        return Err("REDIS_URL must be a redis:// or rediss:// URL".to_string());
    }
    if parsed.scheme() == "redis" {
        if let Some(host) = parsed.host_str() {
            if !host_is_internal(host) {
                return Err(format!(
                    "REDIS_URL points at public host {host} over plaintext redis://; use rediss://"
                ));
            }
        }
    }
    Ok(())
}

/// `CORS_ALLOWED_ORIGINS`: comma-separated origins, or `*` outside production.
/// Unset means `*` in local dev and *no* browser origins in production.
pub fn parse_cors_origins(raw: Option<&str>) -> Result<Vec<String>, String> {
    let raw = raw.map(str::trim).filter(|s| !s.is_empty());
    let Some(raw) = raw else {
        return Ok(if is_production_env() {
            Vec::new()
        } else {
            vec!["*".to_string()]
        });
    };
    let origins: Vec<String> = raw
        .split(',')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
        .collect();
    if origins.iter().any(|o| o == "*") && is_production_env() {
        return Err(
            "CORS_ALLOWED_ORIGINS=* is refused in production; list the dashboard \
             origin(s) explicitly"
                .to_string(),
        );
    }
    for origin in &origins {
        if origin != "*" {
            validate_endpoint_url(origin, "CORS origin", false)?;
        }
    }
    Ok(origins)
}

/// Log-safe rendering: scheme + host + port only. Drops userinfo, path, and
/// query, where provider keys and passwords live.
pub fn redact_url(raw: &str) -> String {
    match url::Url::parse(raw) {
        Ok(parsed) => match parsed.host_str() {
            Some(host) => {
                let host = if host.contains(':') && !host.starts_with('[') {
                    format!("[{host}]")
                } else {
                    host.to_string()
                };
                let port = parsed
                    .port()
                    .map(|p| format!(":{p}"))
                    .unwrap_or_default();
                format!("{}://{host}{port}/<redacted>", parsed.scheme())
            }
            None => "<url-without-host>".to_string(),
        },
        Err(_) => "<unparseable-url>".to_string(),
    }
}

/// Constant-time equality for API-key comparison (lengths are not secret).
pub fn constant_time_eq(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for i in 0..a.len() {
        diff |= a[i] ^ b[i];
    }
    diff == 0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plaintext_public_host_is_refused_internal_is_allowed() {
        assert!(validate_endpoint_url("http://oracle.example.com:8080", "ORACLE_URL", false).is_err());
        assert!(validate_endpoint_url("https://oracle.example.com", "ORACLE_URL", false).is_ok());
        for ok in [
            "http://localhost:8080",
            "http://127.0.0.1:8545",
            "http://oracle-backend:8080",
            "http://host.docker.internal:8545",
            "http://10.0.0.5:8181",
            "http://[::1]:4317",
        ] {
            assert!(validate_endpoint_url(ok, "X", false).is_ok(), "{ok}");
        }
    }

    #[test]
    fn credentials_in_url_are_refused() {
        assert!(validate_endpoint_url("https://user:pass@oracle.example.com", "X", false).is_err());
        assert!(validate_endpoint_url("https://oracle.example.com/?token=abc", "X", false).is_err());
        // RPC provider keys in the query are the provider's design; allowed when opted in.
        assert!(validate_endpoint_url("https://rpc.example.com/?api_key=abc", "RPC_URL", true).is_ok());
    }

    #[test]
    fn database_and_redis_require_tls_to_public_hosts() {
        assert!(validate_database_url("postgres://u:p@db.example.com:5432/x").is_err());
        assert!(validate_database_url("postgres://u:p@db.example.com:5432/x?sslmode=prefer").is_err());
        assert!(validate_database_url("postgres://u:p@db.example.com:5432/x?sslmode=verify-full").is_ok());
        assert!(validate_database_url("postgres://u:p@postgres:5432/x").is_ok());
        assert!(validate_redis_url("redis://cache.example.com:6379").is_err());
        assert!(validate_redis_url("rediss://cache.example.com:6379").is_ok());
        assert!(validate_redis_url("redis://redis:6379").is_ok());
    }

    #[test]
    fn redact_url_drops_userinfo_path_and_query() {
        assert_eq!(
            redact_url("https://rpc.example.com/v2/SECRETKEY?x=1"),
            "https://rpc.example.com/<redacted>"
        );
        assert_eq!(
            redact_url("postgres://user:pass@db.example.com:5432/x"),
            "postgres://db.example.com:5432/<redacted>"
        );
    }

    #[test]
    fn constant_time_eq_matches_equality() {
        assert!(constant_time_eq("abc", "abc"));
        assert!(!constant_time_eq("abc", "abd"));
        assert!(!constant_time_eq("abc", "abcd"));
    }
}
