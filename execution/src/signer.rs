use hmac::{Hmac, Mac};
use sha2::Sha256;

type HmacSha256 = Hmac<Sha256>;

/// Sign a set of ordered parameters with HMAC-SHA256.
///
/// Builds a query string from `params` in insertion order (order-sensitive —
/// Binance validates the signature against the exact serialised string),
/// hashes it with the API secret, and returns both the query string and the
/// hex signature.
///
/// Equivalent to the Python course reference:
///   query_string = urlencode(params)
///   signature = hmac.new(secret.encode(), query_string.encode(), sha256).hexdigest()
///
/// Returns: (query_string, hex_signature)
pub fn sign_params(params: &[(&str, String)], secret: &str) -> (String, String) {
    // Build "key1=val1&key2=val2&..." preserving insertion order
    let query_string = params
        .iter()
        .map(|(k, v)| format!("{}={}", k, v))
        .collect::<Vec<_>>()
        .join("&");

    // HMAC-SHA256: secret is the key, query_string is the message
    let mut mac = HmacSha256::new_from_slice(secret.as_bytes())
        .expect("HMAC accepts keys of any length");
    mac.update(query_string.as_bytes());

    let signature = hex::encode(mac.finalize().into_bytes());

    (query_string, signature)
}
