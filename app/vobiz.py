import asyncio
import json
import logging
import os
import re
import time
import uuid
from datetime import timedelta
from decimal import Decimal

import boto3
import httpx
from botocore.exceptions import ClientError

from .db import get_pool

logger = logging.getLogger("harish.vobiz")


def _aws_client(service: str):
    region = os.environ["AWS_REGION"]
    return boto3.client(service, region_name=region)


def _download_recording(record_url: str) -> tuple[bytes, str]:
    response = httpx.get(record_url, follow_redirects=True, timeout=60)
    response.raise_for_status()
    content_type = response.headers.get("content-type", "")
    extension = "wav" if "wav" in content_type else "mp3"
    return response.content, extension


def _upload_and_transcribe(audio: bytes, extension: str) -> str:
    bucket = os.environ["VOICE_AUDIO_BUCKET"]
    object_key = f"vobiz/{uuid.uuid4()}.{extension}"

    s3 = _aws_client("s3")
    s3.put_object(Bucket=bucket, Key=object_key, Body=audio)
    transcribe = _aws_client("transcribe")
    job_name = f"vobiz-{uuid.uuid4()}"
    output_key = f"vobiz-results/{job_name}.json"
    transcribe.start_transcription_job(
        TranscriptionJobName=job_name,
        Media={"MediaFileUri": f"s3://{bucket}/{object_key}"},
        MediaFormat=extension,
        LanguageCode=os.environ.get("TRANSCRIPTION_LANGUAGE_CODE", "en-IN"),
        OutputBucketName=bucket,
        OutputKey=output_key,
    )
    while True:
        job = transcribe.get_transcription_job(TranscriptionJobName=job_name)["TranscriptionJob"]
        status = job["TranscriptionJobStatus"]
        if status == "COMPLETED":
            break
        if status == "FAILED":
            raise RuntimeError(job.get("FailureReason") or "Amazon Transcribe job failed")
        time.sleep(2)

    transcript_object = s3.get_object(Bucket=bucket, Key=output_key)
    transcript_data = json.loads(transcript_object["Body"].read())
    text = transcript_data["results"]["transcripts"][0]["transcript"]
    s3.delete_object(Bucket=bucket, Key=object_key)
    s3.delete_object(Bucket=bucket, Key=output_key)
    return text


def _parse_items_json(text: str, source: str) -> list[dict]:
    text = text.strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.I | re.DOTALL)
    text = fenced.group(1).strip() if fenced else text
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    text = text.strip()

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            logger.exception("%s returned malformed JSON; response text: %r", source, text)
            raise RuntimeError(f"{source} returned malformed JSON") from None
        try:
            parsed = json.loads(match.group(0))
        except json.JSONDecodeError as exc:
            logger.error("%s returned malformed JSON %r: %s", source, text, exc)
            raise RuntimeError(f"{source} returned malformed JSON") from exc

    items = parsed.get("items", [])
    if not isinstance(items, list):
        logger.error("%s JSON has invalid 'items' field: %r", source, parsed)
        raise RuntimeError(f"{source} items result is invalid")
    return items


def _call_gemini(prompt: str) -> str:
    api_key = os.environ["GEMINI_API_KEY"]
    model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen")
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    response = httpx.post(
        url,
        json={
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
        timeout=30.0,
    )
    response.raise_for_status()
    data = response.json()
    return data["candidates"][0]["content"]["parts"][0]["text"]


def _extract_items(transcript: str) -> list[dict]:
    prompt = (
        "Extract medicine/order items from this transcript. Return ONLY valid JSON "
        "with this shape: "
        '{"items":[{"name":"medicine name","quantity":number}]}. '
        'If no items are found, return {"items":[]}. '
        f"Transcript: {transcript}"
    )

    model_id = os.environ.get("BEDROCK_MODEL_ID")
    if model_id:
        try:
            bedrock = _aws_client("bedrock-runtime")
            response = bedrock.converse(
                modelId=model_id,
                messages=[{"role": "user", "content": [{"text": prompt}]}],
                inferenceConfig={"temperature": 0, "maxTokens": 1000},
            )
            content = response.get("output", {}).get("message", {}).get("content", [])
            text_blocks = [
                block["text"]
                for block in content
                if isinstance(block, dict) and "text" in block and "reasoningContent" not in block
            ]
            if not text_blocks:
                logger.error("Bedrock response contained no final text blocks: %s", content)
                raise RuntimeError("Bedrock response contained no final text")
            return _parse_items_json("\n".join(text_blocks), "Bedrock")
        except ClientError as exc:
            gemini_model = os.environ.get("GEMINI_MODEL", "gemini-4-hydrogen")
            if not os.environ.get("GEMINI_API_KEY"):
                raise
            logger.warning(
                "Bedrock failed (%s); falling back to Gemini API (%s)",
                exc,
                gemini_model,
            )

    if not os.environ.get("GEMINI_API_KEY"):
        raise RuntimeError("Neither Bedrock succeeded nor GEMINI_API_KEY is configured")

    gemini_text = _call_gemini(prompt)
    return _parse_items_json(gemini_text, "Gemini")


async def process_recording(call_uuid: str, phone: str, record_url: str) -> None:
    audio, extension = await asyncio.to_thread(_download_recording, record_url)
    transcript = await asyncio.to_thread(_upload_and_transcribe, audio, extension)
    extracted = await asyncio.to_thread(_extract_items, transcript)

    pool = get_pool()
    async with pool.acquire() as conn:
        customer = await conn.fetchrow(
            "SELECT customer_id FROM customers WHERE phone = $1 ORDER BY created_at DESC LIMIT 1",
            phone,
        )
        if customer is None:
            customer_id = f"CUS-VOZ-{uuid.uuid4().hex[:12]}"
            await conn.execute(
                "INSERT INTO customers (customer_id, name, phone) VALUES ($1, $2, $3)",
                customer_id,
                f"VoBiz customer {phone}",
                phone,
            )
        else:
            customer_id = customer["customer_id"]

        matched_items = []
        for item in extracted:
            name = str(item.get("name", "")).strip()
            quantity = item.get("quantity")
            if not name or not isinstance(quantity, (int, float)) or int(quantity) <= 0:
                continue
            medicine = await conn.fetchrow(
                """
                SELECT medicine_id, name, price
                FROM medicines
                WHERE GREATEST(
                    word_similarity($1::text, name),
                    word_similarity($1::text, medicine_id)
                ) >= 0.3
                ORDER BY GREATEST(
                    word_similarity($1::text, name),
                    word_similarity($1::text, medicine_id)
                ) DESC
                LIMIT 1
                """,
                name,
            )
            if medicine is not None:
                matched_items.append((medicine["medicine_id"], int(quantity), medicine["price"]))

        order_id = None
        if matched_items:
            async with conn.transaction():
                seq = await conn.fetchval("SELECT nextval('order_number_seq')")
                order_id = f"ORD-{seq}"
                total = sum((price * quantity for _, quantity, price in matched_items), Decimal("0"))
                await conn.execute(
                    """
                    INSERT INTO orders
                    (order_id, customer_id, status, transcript, total_bill)
                    VALUES ($1, $2, 'PENDING_SHOP_APPROVAL', $3, $4)
                    """,
                    order_id,
                    customer_id,
                    transcript,
                    total,
                )
                await conn.executemany(
                    """
                    INSERT INTO order_items
                    (order_id, medicine_id, requested_qty, approved_qty, unit_price)
                    VALUES ($1, $2, $3, NULL, $4)
                    """,
                    [(order_id, medicine_id, quantity, price) for medicine_id, quantity, price in matched_items],
                )

        now = await conn.fetchval("SELECT now()")
        await conn.execute(
            """
            INSERT INTO call_sessions
            (session_id, customer_phone, draft_order_id, call_status, created_at, expires_at)
            VALUES ($1, $2, $3, 'COMPLETED', $4, $5)
            ON CONFLICT (session_id) DO UPDATE SET
                customer_phone = EXCLUDED.customer_phone,
                draft_order_id = EXCLUDED.draft_order_id,
                call_status = EXCLUDED.call_status,
                expires_at = EXCLUDED.expires_at
            """,
            call_uuid,
            phone,
            order_id,
            now,
            now + timedelta(hours=24),
        )