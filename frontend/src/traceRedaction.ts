/** Best-effort credential/media redaction before a trace enters review state. */
const sensitive = new Set([
  "accesstoken", "apikey", "authorization", "bearertoken", "clientsecret", "cookie",
  "credential", "databasepassword", "idtoken", "oauthtoken", "password", "passwordhash",
  "passwd", "privatekey", "refreshtoken", "secret", "secretaccesskey", "sessionkey",
  "signingsecret", "webhooksecret",
]);
const marker = /^\[redacted(?::[a-z_]+)?\]$/i;

const KEY = String.raw`[\w.-]{0,100}(?:api[_-]?key|secret[_-]?(?:access[_-]?)?key|account[_-]?key|token|secret|password|passwd|passphrase)|(?:[\w.-]{0,100}[_.-])?pwd`;
// Groups: key, closing key quote, separator, then a double-quoted, single-quoted or bare value.
const ASSIGNMENT = new RegExp(String.raw`\b(${KEY})(["']?)(\s*[:=]\s*)(?:"(?!\[redacted)((?:[^"\\\r\n]|\\.)+)"|'(?!\[redacted)((?:[^'\\\r\n]|\\.)+)'|(?!\[redacted)([^\s"',}\];]+))`, "gi");
const SECRET_CHARSET = /^[A-Za-z0-9_\-+/=.~%!@#$^*:]+$/;
const NON_SECRET_WORD = /^(?:null|nil|none|undefined|true|false|string|number|boolean|any|unknown|object|void)$/i;
const DOTTED_IDENTIFIER = /^[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)+$/;

/** Unquoted values are redacted only when they look like a literal: env/query style `NAME=value`, or 8+ secret-charset characters (4+ with a digit). Types, calls and identifiers stay. */
function literalLooking(value: string, separator: string): boolean {
  if (NON_SECRET_WORD.test(value)) return false;
  if (separator === "=") return true;
  if (!SECRET_CHARSET.test(value) || DOTTED_IDENTIFIER.test(value)) return false;
  return value.length >= 8 || (value.length >= 4 && /\d/.test(value));
}

function sensitiveKey(key: string) {
  const compact = key.toLowerCase().replace(/[^a-z0-9]/g, "");
  return sensitive.has(compact) || /(?:accesstoken|refreshtoken|bearertoken|clientsecret|privatekey|secretkey)$/.test(compact) || compact.startsWith("authorization");
}

export function redactTraceText(text: string): { text: string; redactions: number } {
  let redactions = 0;
  let output = text;
  function scrub(value: unknown): unknown {
    if (Array.isArray(value)) return value.map(scrub);
    if (value && typeof value === "object") {
      const object = value as Record<string, unknown>;
      const mediaType = String(object.media_type ?? object.mimeType ?? object.mime_type ?? "");
      if (/^(?:image|input_image|image_url|audio|input_audio|output_audio|video)$/.test(String(object.type)) || (object.type === "base64" && /^(?:image|audio|video)\//.test(mediaType))) {
        redactions += 1;
        return "[attachment omitted]";
      }
      return Object.fromEntries(Object.entries(object).map(([key, child]) => {
        if (sensitiveKey(key) && child !== null && child !== "" && !(typeof child === "string" && marker.test(child))) {
          redactions += 1;
          return [key, "[redacted]"];
        }
        return [key, scrub(child)];
      }));
    }
    return value;
  }
  if (/^\s*[[{]/.test(text)) {
    try {
      const parsed = JSON.parse(text) as unknown;
      const before = redactions;
      const cleaned = scrub(parsed);
      if (redactions !== before) output = JSON.stringify(cleaned);
    } catch { /* Ordinary non-JSON text is redacted by the text patterns below. */ }
  }
  function replace(pattern: RegExp, replacement: string | ((...args: string[]) => string)) {
    output = output.replace(pattern, (...args: string[]) => {
      const next = typeof replacement === "function" ? replacement(...args) : replacement;
      if (next !== args[0]) redactions += 1;
      return next;
    });
  }
  replace(/data:(?:image|audio|video)\/[^\s"'<>;,]+(?:;[^\s"'<>;,]+)*;base64,[a-z0-9+/_=-]+/gi, "[attachment omitted]");
  // Any PEM/PGP private key block, encrypted or not. An unterminated block (truncated log) runs to the end of the text.
  replace(/-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----|$)/g, "[redacted:private_key]");
  replace(/\bhttps?:\/\/hooks\.slack\.com\/(?:services|workflows|triggers)\/[A-Za-z0-9/_-]+/gi, "[redacted:webhook_url]");
  replace(/\bhttps?:\/\/(?:(?:ptb|canary)\.)?discord(?:app)?\.com\/api(?:\/v\d+)?\/webhooks\/\d+\/[A-Za-z0-9._-]+/gi, "[redacted:webhook_url]");
  replace(/\b(https?|postgres|postgresql|mysql|mongodb|redis):\/\/[^\s/:@]+:[^\s/@]+@/gi, (_all, scheme) => `${scheme}://[redacted]@`);
  replace(/(\bAuthorization["']?\s*[:=]\s*["']?Digest\s+)(?!\[redacted)(?:[^\r\n"']|"[^"\r\n]*")+/gi, (_all, prefix) => `${prefix}[redacted]`);
  replace(/(\bAuthorization["']?\s*[:=]\s*["']?(?:Basic|Token|Bearer)\s+)(?!\[redacted)[^\s"']+/gi, (_all, prefix) => `${prefix}[redacted]`);
  replace(/(\bcurl\b[^\r\n]*?\s(?:-u|--user)(?:\s+|=))(?:"[^"\r\n]*:[^"\r\n]*"|'[^'\r\n]*:[^'\r\n]*'|[^\s"':]+:[^\s"']+)/g, (_all, prefix) => `${prefix}[redacted]`);
  replace(/(\bmysql\b[^\r\n]*?\s-p)(?!\[redacted)\S+/g, (_all, prefix) => `${prefix}[redacted]`);
  replace(ASSIGNMENT, (_all, key, keyQuote, separator, double, single, bare) => {
    if (double !== undefined) return `${key}${keyQuote}${separator}"[redacted]"`;
    if (single !== undefined) return `${key}${keyQuote}${separator}'[redacted]'`;
    return literalLooking(bare, separator) ? `${key}${keyQuote}${separator}[redacted]` : _all;
  });
  replace(/\b(Bearer\s+)(?!\[redacted)[A-Za-z0-9._~+/-]{8,}={0,2}/gi, (_all, prefix) => `${prefix}[redacted]`);
  replace(/\bsk-ant-[A-Za-z0-9_-]{20,}\b/g, "[redacted:anthropic_key]");
  replace(/\bsk-[A-Za-z0-9_-]{20,}\b/g, "[redacted:openai_key]");
  replace(/\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{10,}\b/g, "[redacted:stripe_key]");
  replace(/\bwhsec_[A-Za-z0-9+/=]{16,}/g, "[redacted:stripe_webhook_secret]");
  replace(/\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b/g, "[redacted:github_token]");
  replace(/\bnpm_[A-Za-z0-9]{36}\b/g, "[redacted:npm_token]");
  replace(/\bhf_[A-Za-z0-9]{30,}\b/g, "[redacted:huggingface_token]");
  replace(/\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}/g, "[redacted:sendgrid_key]");
  replace(/\bya29\.[A-Za-z0-9_-]{20,}/g, "[redacted:google_oauth_token]");
  replace(/\bglsa_[A-Za-z0-9_]{20,}/g, "[redacted:grafana_token]");
  replace(/\b(?:AKIA|ASIA)[A-Z0-9]{16}\b/g, "[redacted:aws_access_key]");
  replace(/\b(?:xox[baprs]|xapp)-[A-Za-z0-9-]{10,}\b/g, "[redacted:slack_token]");
  replace(/\bAIza[A-Za-z0-9_-]{30,}\b/g, "[redacted:google_api_key]");
  replace(/\bglpat-[A-Za-z0-9_-]{20,}\b/g, "[redacted:gitlab_token]");
  replace(/\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g, "[redacted:jwt]");
  replace(/\/(?:Users|home)\/[^/\s\\"']+/g, "$HOME");
  replace(/[A-Za-z]:\\Users\\[^\\\s"']+/gi, "$HOME");
  // Claude Code names project folders after the path: ~/.claude/projects/-Users-alice-app.
  replace(/(?<![A-Za-z0-9])-(?:Users|home)-[^-/\s\\"']+/g, "-$HOME");
  // user@host:path and user@host/path are git/ssh remotes, not mailboxes.
  replace(/\b[A-Z0-9._%+-]{1,64}@[A-Z0-9.-]{1,253}\.[A-Z]{2,63}\b(?![:/][\w~./-])/gi, "[redacted:email]");
  return { text: output, redactions };
}
