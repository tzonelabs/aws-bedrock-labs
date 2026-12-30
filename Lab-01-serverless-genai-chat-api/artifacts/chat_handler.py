"""chat handler for API Gateway HTTP API (payload v2) + DynamoDB history.
Env: TABLE, MODEL_ID, MAX_TURNS (default 10), SESSION_TTL_SECONDS (default 86400)
Request body: {"session_id": "abc", "message": "hello"}
"""
import json
import os
import time
import boto3
from botocore.config import Config

TABLE = os.environ["TABLE"]
MODEL_ID = os.environ.get("MODEL_ID", "amazon.nova-lite-v1:0")
MAX_TURNS = int(os.environ.get("MAX_TURNS", "10"))
TTL = int(os.environ.get("SESSION_TTL_SECONDS", "86400"))

brt = boto3.client(
    "bedrock-runtime",
    config=Config(retries={"max_attempts": 5, "mode": "adaptive"}, read_timeout=25),
)
table = boto3.resource("dynamodb").Table(TABLE)

SYSTEM = [{"text": "You are a helpful DevOps assistant. Keep answers short and accurate."}]


def load_history(session_id):
    r = table.query(
        KeyConditionExpression="session_id = :s",
        ExpressionAttributeValues={":s": session_id},
        ScanIndexForward=False,
        Limit=MAX_TURNS * 2,
    )
    items = list(reversed(r["Items"]))
    msgs = [{"role": i["role"], "content": [{"text": i["text"]}]} for i in items]
    while msgs and msgs[0]["role"] != "user":  # Converse needs first message from user
        msgs.pop(0)
    return msgs


def save(session_id, role, text):
    table.put_item(
        Item={
            "session_id": session_id,
            "ts": int(time.time() * 1000),
            "role": role,
            "text": text,
            "expires_at": int(time.time()) + TTL,
        }
    )


def resp(code, body):
    return {
        "statusCode": code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def handler(event, context):
    try:
        body = json.loads(event.get("body") or "{}")
        session_id = body["session_id"]
        message = body["message"]
    except (KeyError, json.JSONDecodeError):
        return resp(400, {"error": "need session_id and message"})

    messages = load_history(session_id)
    messages.append({"role": "user", "content": [{"text": message}]})

    try:
        r = brt.converse(
            modelId=MODEL_ID,
            system=SYSTEM,
            messages=messages,
            inferenceConfig={"maxTokens": 600, "temperature": 0.3},
        )
    except brt.exceptions.ThrottlingException:
        return resp(429, {"error": "model busy, retry shortly"})
    except brt.exceptions.ModelTimeoutException:
        return resp(504, {"error": "model timeout"})

    reply = r["output"]["message"]["content"][0]["text"]
    save(session_id, "user", message)
    time.sleep(0.002)  # keep ts ordering strict
    save(session_id, "assistant", reply)

    print(json.dumps({"session_id": session_id, "usage": r["usage"], "latencyMs": r["metrics"]["latencyMs"]}))
    return resp(200, {"reply": reply, "usage": r["usage"]})

