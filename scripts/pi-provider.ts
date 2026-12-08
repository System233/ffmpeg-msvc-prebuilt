// Configure the native Pi Responses provider without exposing the API key to tools.
export default function (pi: any) {
  const key = process.env.OPENAI_API_KEY;
  delete process.env.OPENAI_API_KEY;
  const model = process.env.OPENAI_MODEL;
  if (!key || !model) throw new Error("Missing OpenAI provider configuration");
  pi.registerProvider("ffmpeg", {
    baseUrl: process.env.OPENAI_BASE_URL || "https://api.openai.com/v1",
    api: "openai-responses",
    apiKey: key.replaceAll("$", () => "$$").replace(/^!/, () => "$!"),
    models: [{id: model, name: model, reasoning: false, input: ["text"],
      cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0},
      contextWindow: 128000, maxTokens: 16384}]
  });
  // Keep print-mode stdout reserved for the final response (including audit JSON).
  // Trace the native Pi events on stderr, without dumping provider requests or credentials.
  const secrets = [key, ...Object.entries(process.env)
    .filter(([name]) => /(?:TOKEN|SECRET|API_KEY|PASSWORD|PRIVATE_KEY|CREDENTIALS?)/i.test(name))
    .map(([, value]) => value)].filter((value): value is string => Boolean(value));
  const log = (event: string, data: unknown) => {
    let line = JSON.stringify({event, data});
    for (const secret of secrets) {
      line = line.replaceAll(JSON.stringify(secret).slice(1, -1), "[redacted]");
    }
    // JSON escapes preserve the original text without interpreting Actions commands.
    process.stderr.write(line.replaceAll("::", "\\u003a\\u003a") + "\n");
  };
  pi.on("message_end", (event: any) => {
    const message = event.message;
    if (message.role !== "assistant") return;
    log("assistant", {
      stopReason: message.stopReason,
      errorMessage: message.errorMessage,
      content: message.content.map((block: any) =>
        block.type === "thinking" ? {type: block.type, thinking: block.thinking} :
        block.type === "text" ? {type: block.type, text: block.text} : block)
    });
  });
  for (const name of ["tool_execution_start", "tool_execution_update", "tool_execution_end"]) {
    pi.on(name, (event: any) => log(name, event));
  }
  pi.on("before_provider_request", (event: any) => {
    const payload = event.payload;
    const tools = [...(payload.tools || [])];
    if (!tools.some(t => t.type === "web_search")) tools.push({type: "web_search"});
    return {...payload, store: false, tools};
  });
}
