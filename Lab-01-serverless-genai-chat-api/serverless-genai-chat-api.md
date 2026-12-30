# Project 2: Serverless GenAI Chat API (architecture guide)

Companion to `serverless-chat-api.drawio`. Variant: REST API with API key and usage plan, no Cognito. Region us-east-1.

## Flow

**Standard path (JSON reply with memory)**
1. The client calls `POST /chat` on the API Gateway REST API (stage `dev`) with an `x-api-key` header.
2. API Gateway checks the key against the usage plan (5 rps, burst 10, 1000 requests/day). A missing key returns 403 and an exceeded limit returns 429.
3. Lambda proxy integration passes the request to `chat-handler`.
4. `chat-handler` reads the last N turns for the `session_id` from DynamoDB (`chat-sessions`).
5. It calls Bedrock `Converse` with the system prompt, the history and the new message.
6. It writes the user and assistant turns back to DynamoDB, with `expires_at` set for TTL.
7. It logs token usage to CloudWatch Logs and returns the reply plus usage.

**Streaming path**
1. The client calls the `chat-stream` Lambda Function URL (invoke mode `RESPONSE_STREAM`).
2. `chat-stream` calls Bedrock `ConverseStream` and writes tokens to the response as they arrive.
3. Logs go to CloudWatch Logs.

## Services

| Service | Purpose |
|---|---|
| API Gateway (REST API) | Public endpoint, API key check, usage plan throttling and quota |
| Lambda `chat-handler` (Python 3.12) | Memory, Converse call, error handling |
| Lambda `chat-stream` (Node.js 20) | Streaming responses via ConverseStream |
| Lambda Function URL | Direct streaming endpoint, bypasses the API Gateway 29 s limit |
| DynamoDB `chat-sessions` | Conversation history, key `session_id` + `ts`, TTL on `expires_at` |
| Bedrock Runtime (Nova Lite) | Model inference |
| IAM role `chat-lambda-role` | Bedrock invoke, DynamoDB Query/PutItem, CloudWatch logs |
| CloudWatch Logs / Logs Insights | Logs and token usage per session per day |

## Design decisions

- **REST API instead of HTTP API:** only REST APIs support usage plans and API keys, which gives a real quota as a cost control without Cognito.
- **API key is identification, not strong auth:** fine for a lab. For production, add Cognito, IAM auth or a Lambda authorizer.
- **Streaming bypasses API Gateway:** the REST API has a 29 s integration limit and no response streaming here, so streaming uses a Function URL. Auth type `NONE` is for the lab only. Delete it afterwards or switch to `AWS_IAM`.
- **History trimmed to `MAX_TURNS`:** keeps input tokens, latency and cost bounded.
- **TTL on `expires_at`:** old sessions delete themselves.
- **One shared role:** least privilege scoped to one model ARN and one table.
