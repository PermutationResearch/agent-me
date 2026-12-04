import { describe, expect, it } from "vitest";
import { redactTraceText } from "./traceRedaction";

describe("browser trace redaction", () => {
  it("redacts credential values, bearer keys, owner paths and email before review", () => {
    const input = 'API_KEY="secret-value" Bearer abcdefghijklmnopqrstuvwxyz /Users/alice/project /home/bob/repo C:\\Users\\person\\work alice@example.com';
    const result = redactTraceText(input);
    expect(result.text).not.toContain("secret-value");
    expect(result.text).not.toContain("abcdefghijklmnopqrstuvwxyz");
    expect(result.text).not.toMatch(/alice|bob|person/);
    expect(result.text).toContain("$HOME");
    expect(result.redactions).toBeGreaterThanOrEqual(6);
  });

  it("redacts nested credential JSON and whole private keys while keeping useful tool content", () => {
    const result = redactTraceText(JSON.stringify({ settings: { password: { actual: "sensitive" } }, max_tokens: 4096, command: "npm test" }));
    expect(result.text).not.toContain("sensitive");
    expect(result.text).toContain("npm test");
    expect(result.text).toContain("4096");
    const key = redactTraceText("before -----BEGIN OPENSSH PRIVATE KEY-----\nsecretbytes\n-----END OPENSSH PRIVATE KEY----- after");
    expect(key.text).toBe("before [redacted:private_key] after");
  });

  it("omits inline media data without clipping ordinary long text", () => {
    const useful = "observable tool result ".repeat(1000);
    const result = redactTraceText(useful + "data:image/png;base64,QUJDREVGR0g=\nend");
    expect(result.text).toContain(useful);
    expect(result.text).toContain("[attachment omitted]");
    expect(result.text).not.toContain("QUJDREVGR0g=");
    expect(result.text).toContain("end");
  });

  it("is idempotent and does not redact ordinary token counts", () => {
    const once = redactTraceText('token_count=12345 max_tokens=4096 password=short');
    expect(once.text).toContain("token_count=12345 max_tokens=4096");
    expect(once.text).not.toContain("short");
    expect(redactTraceText(once.text)).toEqual({ text: once.text, redactions: 0 });
  });
});

it("keeps long uninterrupted tool text responsive and unchanged", () => {
  const plain = "x".repeat(200000);
  const start = performance.now();
  expect(redactTraceText(plain)).toEqual({ text: plain, redactions: 0 });
  expect(performance.now() - start).toBeLessThan(1000);
});

it("omits typed multimodal bytes nested inside normalized JSON payloads", () => {
  const value = [{ type: "image", source: { type: "base64", data: "BINARY-SECRET" } }, { type: "text", text: "keep me" }];
  const redacted = redactTraceText(JSON.stringify(value));
  expect(redacted.text).not.toContain("BINARY-SECRET");
  expect(redacted.text).toContain("keep me");
});

describe("common secret formats", () => {
  const pad = (n: number, c = "a") => c.repeat(n);
  const secrets: [string, string][] = [
    ["Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"],
    ["Authorization: Token abcdef1234567890", "abcdef1234567890"],
    ['Authorization: Digest username="bob", realm="r", response="deadbeefcafe"', "deadbeefcafe"],
    ["curl -u alice:hunter2pass https://example.test/x", "hunter2pass"],
    ["curl -sS --user 'alice:hunter2pass' https://example.test/x", "hunter2pass"],
    [`key sk_live_${pad(24)}`, `sk_live_${pad(24)}`], [`key sk_test_${pad(24)}`, "sk_test_"], [`key rk_live_${pad(24)}`, "rk_live_"],
    [`secret whsec_${pad(32)}`, "whsec_"], [`npm_${pad(36)}`, "npm_aaa"], [`hf_${pad(34)}`, "hf_aaa"],
    [`SG.${pad(22)}.${pad(43)}`, "SG.aaa"], [`token ya29.${pad(40)}`, "ya29.aaa"], [`xapp-1-A111-222-${pad(20)}`, "xapp-1"],
    ["https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXX", "XXXXXXXXXXXX"],
    ["https://discord.com/api/webhooks/123456789012345678/abcDEF-ghi_JKL", "abcDEF-ghi_JKL"],
    [`glsa_${pad(32)}_1a2b3c4d`, "glsa_aaa"], ["passphrase=open-sesame-now", "open-sesame"], ["pwd=hunter2", "hunter2"],
    ["DefaultEndpointsProtocol=https;AccountKey=abc123XYZ+/abc123==;EndpointSuffix=core", "abc123XYZ"],
    ['password: "correct horse battery staple"', "staple"],
    ['{"note": "x", "api_key": "two words"}', "two words"],
  ];
  it.each(secrets)("redacts %s", (input, leaked) => {
    const result = redactTraceText(input);
    expect(result.text).not.toContain(leaked);
    expect(result.redactions).toBeGreaterThan(0);
    expect(redactTraceText(result.text)).toEqual({ text: result.text, redactions: 0 });
  });

  it("consumes a whole quoted password and keeps the quotes", () => {
    expect(redactTraceText('password: "correct horse battery staple" next').text).toBe('password: "[redacted]" next');
  });

  it.each([
    ["ENCRYPTED PRIVATE KEY"], ["PGP PRIVATE KEY BLOCK"], ["RSA PRIVATE KEY"], ["PRIVATE KEY"],
  ])("redacts a %s block through its END line", label => {
    const body = `-----BEGIN ${label}-----\nSECRETBYTES\n-----END ${label}-----`.replace(/\\n/g, "\n");
    expect(redactTraceText(`a ${body} z`).text).toBe("a [redacted:private_key] z");
  });

  it("redacts an unterminated private key block to the end of the text", () => {
    const result = redactTraceText("log\n-----BEGIN PGP PRIVATE KEY BLOCK-----\nSECRETBYTES\nmore");
    expect(result.text).toBe("log\n[redacted:private_key]");
  });

  it.each([
    "const token = getToken();", "password: string;", "const password = process.env.PASSWORD;", "token: undefined",
    "git clone git@github.com:foo/bar.git", "max_tokens: 4096", "cd $(pwd)", "OLDPWD=/x",
  ])("leaves %s alone", input => {
    expect(redactTraceText(input)).toEqual({ text: input, redactions: 0 });
  });

  it("still redacts a real email next to a git remote", () => {
    expect(redactTraceText("git@github.com:foo/bar.git or bob@example.com").text).toBe("git@github.com:foo/bar.git or [redacted:email]");
  });

  it("removes the username from Claude Code project folder names", () => {
    expect(redactTraceText("~/.claude/projects/-Users-alice-app/s.jsonl").text).toBe("~/.claude/projects/-$HOME-app/s.jsonl");
  });

  it("redacts a password passed to mysql with -p", () => {
    expect(redactTraceText("mysql -u root -phunter2x shop").text).toBe("mysql -u root -p[redacted] shop");
  });
});
