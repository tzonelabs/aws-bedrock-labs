# LAB 1: Serverless GenAI Chat API

## Objective

Build an HTTP chat API on Amazon Bedrock that remembers the conversation, can stream its answer, and has a request throttle to limit cost. Everything runs on managed AWS services from the console, with no servers to manage.

Region for the whole lab: **us-east-1 (N. Virginia)**. Set it in the console before you start.

## What you will build

- An API Gateway HTTP API with one route, `POST /chat`, in front of a Lambda function.
- The Lambda (`chat-handler`) loads recent turns from DynamoDB, calls the Bedrock Converse API, saves the reply and returns it.
- A second Lambda (`chat-stream`) behind a Function URL that streams tokens with `ConverseStream`.
- Throttling on the API stage to cap request rate.
- CloudWatch Logs Insights queries to see token usage per session.

Architecture diagram: [serverless-genai-chat-api.drawio](serverless-genai-chat-api.drawio) (open it at app.diagrams.net). Written guide: [serverless-genai-chat-api.md](serverless-genai-chat-api.md).

## Flow diagram

```text
 STANDARD PATH
┌────────┐   POST /chat   ┌──────────────────┐        ┌──────────────────┐
│ Client ├───────────────►│   API Gateway    ├───────►│ Lambda           │
└────────┘                │   (HTTP API)     │        │ chat-handler     │
                          │   throttle 5/10  │        └──┬────────────┬──┘
                          └──────────────────┘   history │            │ Converse
                                                         ▼            ▼
                                          ┌──────────────────┐ ┌─────────────────┐
                                          │ DynamoDB         │ │ Bedrock Runtime │
                                          │ chat-sessions    │ │ Nova Lite       │
                                          └──────────────────┘ └─────────────────┘

 STREAMING PATH
┌────────┐   ┌──────────────────────────┐ ConverseStream ┌─────────────────┐
│ Client ├──►│ Lambda Function URL      ├───────────────►│ Bedrock Runtime │
│        │◄──┤ chat-stream              │◄───────────────┤                 │
└────────┘   └──────────────────────────┘     tokens     └─────────────────┘
```

## What you will learn

- The Converse multi-turn message format and system prompts.
- Model IDs and IAM ARNs: Nova Lite takes the plain model ID, while newer Claude models need an inference profile ID (see the appendix).
- How the Lambda timeout, the API Gateway 29 s limit and response streaming relate.
- Storing conversation history and trimming it to control token cost.
- Throttling as a cost control.
- Handling `ThrottlingException` and `ModelTimeoutException`, with retries and backoff.
- Reading token usage from CloudWatch Logs Insights.

## Before you start

1. Sign in to the AWS console and switch the region to **US East (N. Virginia) us-east-1**.
2. Open **Amazon Bedrock → Model catalog**, search for `Nova Lite`, and confirm it is listed as available in us-east-1 and not marked Legacy. This lab uses **Amazon Nova Lite**, an Amazon model, so there is no subscription or use case form to fill in.
3. Keep your 12 digit **account ID** handy (top right menu in the console). You need it in the IAM policy.

## Which model this lab uses: Amazon Nova Lite

This lab uses **Amazon Nova Lite** (`amazon.nova-lite-v1:0`). It is an Amazon model, so there is no subscription or one-time use case form. It is cheap enough for a lab that has no authentication, and it accepts on-demand calls with the plain model ID, so there is no inference profile to set up.

Nova Lite answers are shorter and less detailed than a large Claude model's, but memory, streaming and throttling behave the same.

Want Claude instead? See [Appendix: use Claude Sonnet 4.6 instead](#appendix-use-claude-sonnet-46-instead) at the end. It needs a different `MODEL_ID` and a longer IAM policy.

## Cost

Prices below are on-demand rates for us-east-1, taken from the AWS Price List API on 2026-12-01. Check the Bedrock pricing page before you rely on them, because prices change.

| Model | Input per 1M tokens | Output per 1M tokens |
|---|---|---|
| Amazon Nova Lite (this lab) | $0.06 | $0.24 |
| Claude Sonnet 4.6 (`us.` profile), for comparison | $3.30 | $16.50 |

A real example from this lab: the three-turn test in Step 6 used 350 input tokens and 227 output tokens in total. Each model has its own tokenizer, so counts on Nova Lite will be close to this but not identical.

| Model | Cost of that conversation | Cost of 1,000 such conversations |
|---|---|---|
| Amazon Nova Lite | about $0.00008 | about $0.08 |
| Claude Sonnet 4.6 | about $0.005 (half a cent) | about $5 |

Input tokens grow with every turn, because each request sends the earlier history again. `MAX_TURNS` caps that growth.

The other services (Lambda, API Gateway, DynamoDB, CloudWatch) stay within the free tier or cost cents at lab volume.

The throttle caps request rate but not total spend, and this lab has no authentication. If someone found your URL and kept the API at its limit of 5 requests per second, that is 18,000 requests an hour. My rough estimate on Nova Lite is a few dollars to about $15 an hour, depending on how long the history and replies get. That is arithmetic from the prices above, not a measurement. The same traffic on Claude Sonnet would cost roughly 50 to 70 times more. Keep the throttle low, delete the API and the Function URL when you finish, and set a billing alarm in **Billing → Budgets**.

## Steps in console

### Step 1: Create the DynamoDB table

1. Open **DynamoDB → Tables → Create table**.
2. Table name: `chat-sessions`.
3. Partition key: `session_id`, type **String**.
4. Sort key: `ts`, type **Number**. Pick Number, not String. A wrong type here causes an error in Step 4 that cannot be fixed without recreating the table.
5. Table settings: **Customize settings**, capacity mode **On-demand**.
6. Click **Create table** and wait for the status to become Active.
7. Open the table, go to **Additional settings → Time to Live (TTL) → Turn on**. Attribute name: `expires_at`. Save.

### Step 2: Create the IAM role

1. Open **IAM → Roles → Create role**.
2. Trusted entity type: **AWS service**, use case **Lambda**. Next.
3. Attach the managed policy **AWSLambdaBasicExecutionRole** (this gives the Lambda permission to write logs). Next.
4. Role name: `chat-lambda-role`. Create role.
5. Open the new role, then **Add permissions → Create inline policy → JSON**.
6. Paste the policy below and replace `<ACCOUNT_ID>` with your account ID.
7. Policy name: `chat-bedrock-ddb`. Create policy.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "BedrockNova",
      "Effect": "Allow",
      "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
      "Resource": "arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-lite-v1:0"
    },
    {
      "Sid": "History",
      "Effect": "Allow",
      "Action": ["dynamodb:PutItem", "dynamodb:Query"],
      "Resource": "arn:aws:dynamodb:us-east-1:<ACCOUNT_ID>:table/chat-sessions"
    }
  ]
}
```

Why one Bedrock ARN: Nova Lite accepts on-demand calls with the plain model ID, so IAM only needs the foundation model ARN. The `MODEL_ID` you set in Step 3 must match this ARN. The DynamoDB statement still needs your account ID. Using Claude? The Bedrock statement is longer, see the appendix.

### Step 3: Create the chat-handler Lambda

1. Open **Lambda → Create function → Author from scratch**.
2. Function name: `chat-handler`. Runtime: **Python 3.12**.
3. Expand **Change default execution role**, choose **Use an existing role**, and select `chat-lambda-role`. Create function.
4. In the **Code** tab, open `lambda_function.py`, delete the sample code and paste the contents of [artifacts/chat_handler.py](artifacts/chat_handler.py). Click **Deploy**.
5. In the **Code** tab, scroll to **Runtime settings → Edit** and set **Handler** to `lambda_function.handler`. The console file is named `lambda_function.py` and our function is named `handler`, so the default `lambda_function.lambda_handler` fails. Save.
6. Go to **Configuration → Environment variables → Edit** and add:

   | Key | Value |
   |---|---|
   | `TABLE` | `chat-sessions` |
   | `MODEL_ID` | `amazon.nova-lite-v1:0` |
   | `MAX_TURNS` | `10` |

   `MODEL_ID` is the plain Nova Lite model ID. There is no `us.` prefix, and it must match the model ARN in your IAM policy. For Claude, see the appendix.
7. Go to **Configuration → General configuration → Edit** and set **Timeout** to `28` seconds. Save.
8. Go to the **Test** tab, create a test event named `chat1` with this JSON, and click **Test**:

```json
{"body": "{\"session_id\":\"t1\",\"message\":\"hi\"}"}
```

You should see `statusCode: 200` and a reply. If you see an error, check the Troubleshooting section at the end.

### Step 4: Create the HTTP API and the route

1. Open **API Gateway → Create API → HTTP API → Build**.
2. Click **Add integration**, choose **Lambda**, pick `chat-handler` in us-east-1. Leave payload format at **2.0**.
3. API name: `chat-api`. Next.
4. Configure routes: Method `POST`, Resource path `/chat`, integration target `chat-handler`. Next.
5. Stages: keep the `$default` stage with **Auto-deploy** on. Next, then **Create**.
6. Open the API and copy the **Invoke URL**. It looks like `https://<API_ID>.execute-api.us-east-1.amazonaws.com`.

If you want to add a route to an existing API later, go to **Develop → Routes → Create**, set method `POST` and path `/chat`, then open the route, choose **Attach integration → Create and attach an integration**, pick Lambda, select `chat-handler` and keep payload format 2.0.

### Step 5: Set throttling

1. In the API, open **in left panel under **Default route throttling**.
2. Turn it on. Rate: `5` requests per second. Burst: `10`. Save.
3. The `$default` stage auto-deploys, so nothing else is needed.

HTTP APIs have no API keys or usage plans, so this throttle is the only cost control. Keep it low.

### Step 6: Test the API and conversation memory

Open **CloudShell** (the terminal icon in the top bar of the console) and run: (you can use your terminal also)

```bash
API=https://<API_ID>.execute-api.us-east-1.amazonaws.com/chat

for m in "My name is chris" "I work on EKS" "What is my name and what do I work on?"; do
  curl -s -X POST $API -H "Content-Type: application/json" \
    -d "{\"session_id\":\"s1\",\"message\":\"$m\"}"; echo
done
```

What to check:
- All three calls return a JSON reply with `usage` token counts.
- The third reply mentions your name and EKS. That proves memory works, because the Lambda sent the earlier turns to the model.
- `inputTokens` grows with each turn as history accumulates.

Also try a bad request, which should return HTTP 400:

```bash
curl -s -X POST $API -H "Content-Type: application/json" -d '{"foo":1}'
```

### Step 7: Look at the stored data

1. Open **DynamoDB → Tables → chat-sessions → Explore table items**.
2. You should see one item per message, with `role` (user or assistant), `text`, `ts` and `expires_at`.

### Step 8: Test the throttle

Goal: show that traffic under the limit passes, traffic over the limit gets a 429, and the 429s never reach your Lambda.

All requests below send the body `{"foo":1}` on purpose. The handler rejects it with a 400 before it calls Bedrock, so the test uses no tokens and costs nothing. Do not run a burst test with real chat messages, because every one that passes the throttle would call the model and cost money.

Run these in CloudShell. `$API` is the variable from Step 6.

**8a. Baseline: stay under the limit**

Send 20 requests, one every half second (about 2 per second, below the limit of 5):

```bash
for i in $(seq 1 20); do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST $API \
    -H "Content-Type: application/json" -d '{"foo":1}'
  sleep 0.5
done | sort | uniq -c
```

Expected: `20 400`. Every request got through to the Lambda, and the handler rejected the bad body. There are no 429s.

**8b. Burst: go over the limit**

Send 300 requests, 60 at a time:

```bash
seq 1 300 | xargs -P 60 -I{} curl -s -o /dev/null -w "%{http_code}\n" \
  -X POST $API -H "Content-Type: application/json" -d '{"foo":1}' | sort | uniq -c
```

Expected: a mix of `400` and `429`, and the two counts add up to 300. In one real run the result was 208 × `400` and 92 × `429`. Your numbers will differ.
- `400` means the request passed the throttle, reached the Lambda, and the handler rejected the body.
- `429` means API Gateway turned the request away before it reached the Lambda.

API Gateway applies limits approximately. A small burst (25 or 60 requests) can pass without a single 429, so if you see none, send the full 300 or raise `-P` to 100.

**8c. See what a throttled response looks like**

```bash
seq 1 200 | xargs -P 80 -I{} curl -s -w " [%{http_code}]\n" -X POST $API \
  -H "Content-Type: application/json" -d '{"foo":1}' | grep 429 | head -1
```

Expected: `{"message":"Too Many Requests"} [429]`. This message comes from API Gateway. Your Lambda code never produced it.

**8d. Prove the 429s never reach the Lambda**

1. Wait about 3 minutes. CloudWatch metrics lag.
2. Open **CloudWatch → Metrics → All metrics → Lambda → By Function Name** and select `Invocations` for `chat-handler`.
3. Set the statistic to **Sum** and the period to **1 minute**, and set the time range to cover your test.
4. Add up the invocations. They should match the number of requests that were not throttled (the `400` count), not the total you sent.

Throttled requests are rejected at the API, so they never start a Lambda and never bill for one.

**8e. Tighten the limit and repeat**

1. Go to **Stages → $default → Edit** under **Default route throttling** and set Rate `1`, Burst `2`. Save.
2. Wait 30 seconds, then rerun 8b. You should see far more `429` responses.
3. Set the throttle back to Rate `5`, Burst `10` and save.

What this shows: the throttle limits request rate. It does not limit total spend, and it does not stop one caller from using the whole allowance. See the Security note.

### Step 9: Create the streaming Lambda

**Why a second Lambda?** The API in Steps 4 to 8 already returns answers, so you could skip this step. We add it to show a different delivery model.

| | Standard path (API Gateway) | Streaming path (Function URL) |
|---|---|---|
| How the answer arrives | All at once, after the model finishes | In chunks, as the model generates them |
| User sees the first word | After the full answer is ready | Within a second or two |
| Time limit | API Gateway cuts requests off at about 29 to 30 seconds | Up to the Lambda timeout (the lab uses 60 s, the maximum is 15 minutes) |
| Throttle, authorizers, WAF | Yes, from API Gateway | None in this lab |
| Conversation memory | Yes, through DynamoDB | No, this demo handles one question per call |

The gap is small on short answers. In one test the first token arrived at about 3.3 s and the whole answer at 4.3 s. That test was run before this playbook switched to Nova Lite, so measure again with Nova Lite before you quote it. On a long answer the standard path leaves the user waiting for the full generation, while streaming still shows words almost at once.

Use the standard path for backend calls, short answers, and anything that needs throttling and authentication in front. Use streaming for user-facing chat, where people watch the answer appear and long generations might hit the API Gateway time limit. The HTTP API we built does not support response streaming. Newer REST APIs may offer it, so check the current AWS documentation if you want to put streaming behind API Gateway.

The trade-off is protection. The Function URL in this lab is public and unthrottled, so delete it when you finish.

1. Open **Lambda → Create function → Author from scratch**.
2. Function name: `chat-stream`. Runtime: **Node.js 22.x** (20.x also works).
3. Under **Change default execution role**, choose **Use an existing role** and select `chat-lambda-role`. If you leave the default, Lambda creates a new role with no Bedrock permission and every request fails with `AccessDeniedException`. If you already created the function with the default role, go to **Configuration → Permissions → Edit** and switch it to `chat-lambda-role`.
4. Create function. In the **Code** tab, open `index.mjs`, replace it with [artifacts/stream/index.mjs](artifacts/stream/index.mjs), and click **Deploy**. The handler stays `index.handler`.
5. **Configuration → Environment variables:** add `MODEL_ID` = `amazon.nova-lite-v1:0`.
6. **Configuration → General configuration:** set **Timeout** to `60` seconds.
7. **Configuration → Function URL → Create function URL:**
   - Auth type: `NONE` (lab only).
   - Expand **Additional settings** and set **Invoke mode** to **RESPONSE_STREAM**.
   - Save and copy the Function URL.

### Step 10: Test streaming

In CloudShell:

```bash
URL=<FUNCTION_URL>
curl -N -X POST $URL -H "Content-Type: application/json" \
  -d '{"message":"Explain HPA in 3 sentences"}'
```

- `-N` turns off curl buffering so you see tokens as they arrive.
- Add `-w "\nttfb=%{time_starttransfer}s total=%{time_total}s\n"` to see the time to first token against the total time. With streaming the first token arrives well before the answer finishes.
- If the whole answer appears at once, check that the invoke mode is `RESPONSE_STREAM`.
- Keep the `Content-Type: application/json` header. Without it the Function URL sends the body base64 encoded. The code in `index.mjs` decodes that case, so it still works, but the header is the clean way to call it.
- Try a bad body such as `-d 'not json'`. You should get HTTP 400 and a short message. Errors from Bedrock come back as HTTP 502 with the error name, instead of leaving the request hanging.

### Step 11: Read token usage in CloudWatch Logs Insights

1. Open **CloudWatch → Logs → Logs Insights**.
2. Select the log group `/aws/lambda/chat-handler`.
3. Set a time range that covers your tests and run:

```text
SOURCE "/aws/lambda/chat-handler" START=2026-12-01T12:22:53.000Z END=2026-12-01T13:22:53.000Z |
fields @timestamp, session_id, usage.inputTokens as inT, usage.outputTokens as outT
| filter ispresent(usage.inputTokens)
| filter session_id = "s1"
```

This shows tokens per session per day, which is the number you multiply by the model price to estimate cost.

## Security note

This lab has no authentication. Anyone who knows the API URL or the Function URL can call Bedrock on your account. The 5 rps throttle limits the damage on `/chat`, and the Function URL has no throttle at all. Delete both when you finish. For a real service, add authentication (Cognito JWT authorizer, IAM auth or a Lambda authorizer) and set a billing alarm.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `{"message":"Internal Server Error"}` from the API | Lambda raised an error | Open `/aws/lambda/chat-handler` in CloudWatch Logs and read the latest error |
| `Handler 'lambda_handler' missing` or `Runtime.HandlerNotFound` | Handler setting does not match the code | Set handler to `lambda_function.handler` |
| `Type mismatch for key ts expected: S actual: N` | Table was created with `ts` as String | Delete the table, recreate it with `ts` as Number, turn TTL back on |
| `AccessDeniedException ... bedrock:InvokeModel` | The IAM policy does not cover the model, or `MODEL_ID` and the policy ARN disagree | The policy Resource must be `arn:aws:bedrock:us-east-1::foundation-model/amazon.nova-lite-v1:0` and `MODEL_ID` must be `amazon.nova-lite-v1:0`. Check the Lambda is in us-east-1 |
| `ValidationException` about the model identifier | Typo in `MODEL_ID` | Set it to exactly `amazon.nova-lite-v1:0` |
| `Access denied. This Model is marked by provider as Legacy` | The model is retired for your account | Pick another Active model in the Bedrock model catalog and update `MODEL_ID` and the IAM policy |
| `ValidationException ... on-demand throughput isn't supported` | Claude only: plain model ID used | Use the `us.` inference profile ID, see the appendix |
| Streaming call returns `Model call failed: AccessDeniedException` (HTTP 502) | `chat-stream` is not using `chat-lambda-role`, or the policy is missing | Under **Configuration → Permissions**, change the execution role to `chat-lambda-role` |
| Streaming call returns HTTP 400 `Body must be JSON` | Request body is not valid JSON | Send `-d '{"message":"..."}'` with the JSON content type header |
| Streaming call returns nothing or hangs for 60 s | You are running an older copy of `index.mjs` without error handling | Paste the current [artifacts/stream/index.mjs](artifacts/stream/index.mjs) and deploy again |
| `Unexpected token 'e', "eyJ..."` in stream logs | Older `index.mjs` and a request with no JSON content type | Use the current `index.mjs`, which decodes base64 bodies, and add `-H "Content-Type: application/json"` |
| HTTP 429 | Throttle is working | Slow down, or raise the stage throttle |
| Throttle test shows no 429 at all | Burst too small, or the limit was not saved | Send the full 300 requests, check **Stages → $default** shows rate 5 and burst 10, and make sure you called the `$default` stage URL |

## Cleanup

Delete in this order so nothing keeps running or billing:

1. API Gateway: delete `chat-api`.
2. Lambda: delete the Function URL, then delete `chat-handler` and `chat-stream`.
3. IAM: delete `chat-lambda-role`.
4. CloudWatch: delete the log groups `/aws/lambda/chat-handler` and `/aws/lambda/chat-stream`.
5. DynamoDB: delete `chat-sessions` (or keep it, an empty on-demand table costs almost nothing).

## Appendix: use Claude Sonnet 4.6 instead

The code does not change. Three things do, and each one is a place people get stuck.

1. **Model access.** In Bedrock → Model catalog, confirm Claude Sonnet 4.6 is listed and not marked Legacy. Anthropic models may ask for a one-time use case form. A Legacy model returns `Access denied. This Model is marked by provider as Legacy` and no IAM change fixes that.
2. **IAM policy.** Replace the `BedrockNova` statement in Step 2 with this one:

```json
{
  "Sid": "BedrockProfile",
  "Effect": "Allow",
  "Action": ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"],
  "Resource": [
    "arn:aws:bedrock:us-east-1:<ACCOUNT_ID>:inference-profile/us.anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-1::foundation-model/anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-east-2::foundation-model/anthropic.claude-sonnet-4-6",
    "arn:aws:bedrock:us-west-2::foundation-model/anthropic.claude-sonnet-4-6"
  ]
}
```

   Why four ARNs: the `us.` inference profile spreads requests across three US regions, so IAM must allow the profile and the model in each of those regions. Miss one and you get an `AccessDeniedException` that looks random.
3. **MODEL_ID.** In Step 3 and Step 9 set `MODEL_ID` to `us.anthropic.claude-sonnet-4-6`. It must be the inference profile ID (it starts with `us.`). The plain model ID `anthropic.claude-sonnet-4-6` is rejected for on-demand calls with `on-demand throughput isn't supported`.

Cost: see the comparison rows in the Cost section. The same traffic costs roughly 50 to 70 times more than on Nova Lite, so the lab's no-authentication warning matters more.
