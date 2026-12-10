/**
 * Birth certificates and Ed25519 signatures as Sautium's Workers check them —
 * the notary (verify.js, which issues the certificates) and the Last.fm proxy
 * (lastfm.js, which admits only born keys) import this one module, so the two
 * can never disagree on who is born (LASTFM-WORKER-1). Wrangler bundles it
 * into each Worker at its own deploy: a change here reaches a Worker when that
 * Worker is deployed again.
 */

// Birth certificate authority keys. MIRRORS backend/birth_authority.py and
// desktop/p2p/birth_cert.py — update all three together. [0] is the active
// signing key (its private half is the BIRTH_SIGNING_KEY secret); later
// entries would be co-authorities (accepted for verification, not signing).
export const TRUSTED_AUTHORITIES = [
  "a9f40f70a796926828d894d4384655963ae5bdce38d2c502ede75792552d33cd",
];
// v2 (2026-08-17): {pubkey, issued_at, method: pow|email, difficulty,
// params_version, email_token, email_class}; v3 (2026-08-18) adds
// email_domain_token — the peppered DOMAIN of a verified mailbox, a
// similarity axis on its own ("50 identities on one rare domain") that the
// whole-address token cannot express; v4 (2026-08-18) adds predecessor —
// the pubkey that held this mailbox before (succession across a password
// change: the notary names the link, nodes carry standing AND bans over it;
// email records only, "" otherwise). Payload format is mirrored by
// canonical_payload() in the two Python files above. A version bump
// re-signs every record; a pow identity's proof (mined over the signature)
// goes stale and is re-mined by the node — the price of "challenge = the
// authority signature", acceptable pre-release, a grace policy later.
export const BIRTH_CERT_VERSION = 4;
export const SIG_FIELD = `sig_v${BIRTH_CERT_VERSION}`;
export const CERT_METHODS = new Set(["pow", "email"]);

export function birthPayload(pubkeyHex, rec) {
  // Fixed eleven-field shape; the three email fields and the predecessor are
  // empty for method:pow. Field values never contain ':' (hex, ISO seconds,
  // enum names, integers).
  return new TextEncoder().encode(
    `sautium-birth:v${BIRTH_CERT_VERSION}:${pubkeyHex}:${rec.issued_at}:` +
    `${rec.method}:${rec.difficulty}:${rec.params_version}:` +
    `${rec.email_token || ""}:${rec.email_class || ""}:${rec.email_domain_token || ""}:` +
    `${rec.predecessor || ""}`
  );
}

export function isValidCertShape(cert) {
  if (!cert || cert.v !== BIRTH_CERT_VERSION) return false;
  if (!TRUSTED_AUTHORITIES.includes(cert.issuer)) return false;
  if (!isValidPubkeyHex(cert.pubkey)) return false;
  if (!CERT_METHODS.has(cert.method)) return false;
  if (typeof cert.issued_at !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(cert.issued_at)) return false;
  if (!Number.isInteger(cert.difficulty) || cert.difficulty < 1) return false;
  if (!Number.isInteger(cert.params_version) || cert.params_version < 1) return false;
  if (cert.method === "email") {
    if (!/^[0-9a-f]{64}$/.test(cert.email_token || "")) return false;
    if (!["major", "other", "disposable"].includes(cert.email_class)) return false;
    // Domain token: 64 hex, or absent on a record migrated before the field
    // existed (recomputed on the next email touch — register/check-email).
    if (cert.email_domain_token && !/^[0-9a-f]{64}$/.test(cert.email_domain_token)) return false;
    if (cert.predecessor && (!isValidPubkeyHex(cert.predecessor) || cert.predecessor === cert.pubkey)) return false;
  } else if (cert.email_token || cert.email_class || cert.email_domain_token || cert.predecessor) {
    return false;
  }
  return true;
}

export function isValidPubkeyHex(pubkeyHex) {
  return typeof pubkeyHex === "string" && /^[0-9a-f]{64}$/.test(pubkeyHex);
}

export async function verifyBirthCertificate(cert) {
  try {
    if (!isValidCertShape(cert)) return false;
    return await verifySignatureBytes(
      birthPayload(cert.pubkey, cert), cert.sig, cert.issuer
    );
  } catch {
    return false;
  }
}

export async function verifySignature(message, signatureHex, publicKeyHex) {
  return await verifySignatureBytes(
    new TextEncoder().encode(message), signatureHex, publicKeyHex
  );
}

// The encodings of edwards25519's eight small-order points — y = 0, 1, p-1,
// the two of order 8, and y = p, p+1 written past the field — with the sign
// bit masked off. A signature under such a key proves nothing (anyone can
// make one), whatever a runtime's verifier does with them.
export const SMALL_ORDER_KEYS = new Set([
  "0000000000000000000000000000000000000000000000000000000000000000",
  "0100000000000000000000000000000000000000000000000000000000000000",
  "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
  "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
  "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
  "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
  "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
]);

export function isSmallOrderKey(publicKeyHex) {
  const h = publicKeyHex.toLowerCase();
  const last = (parseInt(h.slice(62), 16) & 0x7f).toString(16).padStart(2, "0");
  return SMALL_ORDER_KEYS.has(h.slice(0, 62) + last);
}

export async function verifySignatureBytes(messageBytes, signatureHex, publicKeyHex) {
  // One spelling per key and per signature — exact length, hex digits only,
  // either case — so a nonce taken over a signature's lower-case text is
  // single-use for the signature, not for one of its spellings; and no
  // small-order key.
  if (typeof publicKeyHex !== "string" || typeof signatureHex !== "string"
      || !/^[0-9a-fA-F]{64}$/.test(publicKeyHex) || !/^[0-9a-fA-F]{128}$/.test(signatureHex)
      || isSmallOrderKey(publicKeyHex)) {
    return false;
  }
  try {
    const publicKeyBytes = hexToBytes(publicKeyHex);
    const signatureBytes = hexToBytes(signatureHex);

    const key = await crypto.subtle.importKey(
      "raw",
      publicKeyBytes,
      { name: "Ed25519" },
      false,
      ["verify"]
    );

    return await crypto.subtle.verify(
      "Ed25519",
      key,
      signatureBytes,
      messageBytes
    );
  } catch (e) {
    console.error("Signature verification failed:", e);
    return false;
  }
}

export function hexToBytes(hex) {
  const bytes = new Uint8Array(hex.length / 2);
  for (let i = 0; i < hex.length; i += 2) {
    bytes[i / 2] = parseInt(hex.substr(i, 2), 16);
  }
  return bytes;
}

export function bytesToHex(bytes) {
  return Array.from(bytes).map(b => b.toString(16).padStart(2, "0")).join("");
}
