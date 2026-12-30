// streaming via Lambda Function URL (invoke mode RESPONSE_STREAM). Runtime: Node.js 20+.
// Env: MODEL_ID (default amazon.nova-lite-v1:0). For Claude use the us. inference profile ID, see the PLAYBOOK appendix.
// Role needs bedrock:InvokeModelWithResponseStream (use chat-lambda-role).
// Test: curl -N -X POST <function-url> -H "Content-Type: application/json" -d '{"message":"Explain HPA"}'
import { BedrockRuntimeClient, ConverseStreamCommand } from "@aws-sdk/client-bedrock-runtime";

const client = new BedrockRuntimeClient({});
const MODEL_ID = process.env.MODEL_ID || "amazon.nova-lite-v1:0";

function reply(responseStream, statusCode, text) {
  const out = awslambda.HttpResponseStream.from(responseStream, {
    statusCode,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
  out.write(text);
  out.end();
}

export const handler = awslambda.streamifyResponse(async (event, responseStream) => {
  let message;
  try {
    // Function URLs base64-encode the body when the request has no JSON content type.
    const raw = event.isBase64Encoded
      ? Buffer.from(event.body || "", "base64").toString("utf8")
      : event.body || "{}";
    message = JSON.parse(raw).message || "hello";
  } catch {
    return reply(responseStream, 400, 'Body must be JSON, for example {"message":"Explain HPA"}\n');
  }

  let result;
  try {
    result = await client.send(
      new ConverseStreamCommand({
        modelId: MODEL_ID,
        messages: [{ role: "user", content: [{ text: message }] }],
        inferenceConfig: { maxTokens: 500, temperature: 0.3 },
      })
    );
  } catch (err) {
    console.error(JSON.stringify({ error: err.name, message: err.message }));
    return reply(responseStream, 502, `Model call failed: ${err.name}\n`);
  }

  const out = awslambda.HttpResponseStream.from(responseStream, {
    statusCode: 200,
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
  try {
    for await (const chunk of result.stream) {
      const text = chunk.contentBlockDelta?.delta?.text;
      if (text) out.write(text);
    }
  } catch (err) {
    console.error(JSON.stringify({ error: err.name, message: err.message }));
    out.write(`\n[stream error: ${err.name}]\n`);
  } finally {
    out.end();
  }
});
