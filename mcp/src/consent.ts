import type { Server } from "@modelcontextprotocol/sdk/server/index.js";
import type { RequestOptions } from "@modelcontextprotocol/sdk/shared/protocol.js";

/** What a person is asked to approve. Every field is computed by the server, never by the model. */
export type ConsentRequest = {
  action: "export" | "submission" | "remote_processing";
  destination: string; sha256: string; records: number; conversations: number;
  intent: string; uses: string[]; details?: string[];
};
/** Resolves true only when the person explicitly approved this exact request. */
export type Confirm = (request: ConsentRequest) => Promise<boolean>;

const headings: Record<ConsentRequest["action"], string> = {
  export: "Approve this reviewed export. It is written to this computer only; nothing is sent.",
  submission: "Send this export to the review service below.",
  remote_processing: "Send this export to OpenRouter and the provider it routes to for remote optimization.",
};
const refusals: Record<ConsentRequest["action"], string> = {
  export: "No export was written.",
  submission: "Nothing was sent.",
  remote_processing: "No remote request was made.",
};

export function consentMessage(request: ConsentRequest): string {
  return [
    headings[request.action],
    `Destination: ${request.destination}`,
    `SHA-256: ${request.sha256}`,
    `Records: ${request.records} in ${request.conversations} conversation(s)`,
    `Intent: ${request.intent}`,
    `Permitted uses: ${request.uses.length ? request.uses.join(", ") : "none"}`,
    ...(request.details ?? []),
    "Approve only if you reviewed these records yourself. An assistant cannot approve this for you.",
  ].join("\n");
}

/** Throws unless the person approved; the message says that nothing happened. */
export async function requireConsent(confirm: Confirm, request: ConsentRequest): Promise<void> {
  if (!(await confirm(request))) throw new Error(`The contributor did not approve this request. ${refusals[request.action]}`);
}

/**
 * Asks the person through MCP elicitation, from the server to the client, so the model cannot answer.
 * A client without form elicitation gets a refusal, never a fallback to a model-supplied flag.
 */
export function elicitConsent(server: Server, options: RequestOptions = {}): Confirm {
  return async request => {
    if (!server.getClientCapabilities()?.elicitation?.form) throw new Error(`This MCP client does not support elicitation, so Agent-Me cannot ask you directly. ${refusals[request.action]} Use an MCP client that supports elicitation, or the Agent-Me website.`);
    const result = await server.elicitInput({
      mode: "form", message: consentMessage(request),
      requestedSchema: { type: "object", properties: { approve: { type: "boolean", title: "I approve this exact request", default: false } }, required: ["approve"] },
    }, { timeout: 15 * 60_000, ...options });
    return result.action === "accept" && result.content?.approve === true;
  };
}
