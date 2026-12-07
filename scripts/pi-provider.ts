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
  pi.on("before_provider_request", (event: any) => {
    const payload = event.payload;
    const tools = [...(payload.tools || [])];
    if (!tools.some(t => t.type === "web_search")) tools.push({type: "web_search"});
    return {...payload, store: false, tools};
  });
}
