export default function (pi: any) {
  const key = process.env.OPENAI_API_KEY;
  delete process.env.OPENAI_API_KEY;
  const model = process.env.OPENAI_MODEL;
  if (!key || !model) throw new Error("Missing OpenAI provider configuration");

  pi.registerProvider("ffmpeg", {
    baseUrl: process.env.OPENAI_BASE_URL || "https://api.openai.com/v1",
    api: "openai-responses",
    apiKey: key,
    models: [{
      id: model, name: model, reasoning: true, input: ["text"],
      cost: {input: 0, output: 0, cacheRead: 0, cacheWrite: 0},
      contextWindow: 1000000, maxTokens: 384000
    }]
  });
}
