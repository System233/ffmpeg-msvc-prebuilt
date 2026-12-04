// Hosted web search is executed by the Responses API, not by Pi.
type Obj = Record<string, any>;
export default function responses(pi: {
  on: (name: string, handler: (event: any, ctx: any) => any) => void;
  registerProvider: (name: string, config: any) => void;
}) {
  // Resolve authentication only inside the pinned Pi process. Remove the
  // inherited variable before registering any model or executing any tool.
  const key = process.env.OPENAI_API_KEY;
  delete process.env.OPENAI_API_KEY;
  if (!key?.trim()) throw new Error("Pi requires OPENAI_API_KEY");
  const baseUrl = process.env.OPENAI_BASE_URL;
  const model = process.env.OPENAI_MODEL;
  if (!baseUrl || !model) throw new Error("Pi provider configuration is incomplete");
  // Pi interprets $ENV and leading ! as config expressions. Escape a
  // literal credential so it cannot become an environment or shell lookup.
  const literal = key.replaceAll("$", () => "$$").replace(/^!/, () => "$!");
  pi.registerProvider("autoheal", {
    baseUrl, api: "openai-responses", apiKey: literal,
    models: [{id: model, name: model, reasoning: false, input: ["text"],
      cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0},
      contextWindow: 128000, maxTokens: 16384}]
  });
  pi.on("before_provider_request", (event, ctx) => {
    if (ctx.model?.api !== "openai-responses") throw new Error("Responses protocol required");
    const payload = event.payload as Obj;
    if (!payload || !Array.isArray(payload.input)) throw new Error("Unexpected Responses request");
    const tools = Array.isArray(payload.tools) ? [...payload.tools] : [];
    if (!tools.some(t => t.type === "web_search")) tools.push({type: "web_search"});
    // Request only the provider's public reasoning summary, not raw reasoning.
    // Custom compatible endpoints may opt in/out independently of model naming.
    const setting = (process.env.OPENAI_REASONING_SUMMARY || "").trim().toLowerCase();
    const id = String(ctx.model?.id || "");
    const knownReasoning = /^(?:gpt-5(?:[.-]|$)|o[1-9](?:-|$))/i.test(id) && !/chat|audio|realtime|pro-search/i.test(id);
    const wantsSummary = setting === "auto" || (!setting && (knownReasoning || ctx.model?.reasoning || payload.reasoning));
    if (setting && setting !== "auto" && setting !== "off") {
      throw new Error("OPENAI_REASONING_SUMMARY must be auto or off");
    }
    const reasoning = wantsSummary ? {...payload.reasoning, summary: "auto"} : payload.reasoning;
    if (setting === "off" && reasoning) {
      const {summary: _summary, ...rest} = reasoning;
      return {...payload, tools, reasoning: rest, store: false};
    }
    return {...payload, tools, ...(reasoning ? {reasoning} : {}), store: false};
  });
}
