import logging
import os
import time
import uuid
from datetime import datetime, timezone

import boto3
import psycopg
import requests
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from database import close_legacy_jobs, connect, next_job, set_job

logger = logging.getLogger(__name__)
QUEUE_LOCK_ID = 726466840
POLL_INTERVAL = 5


class GenerationFailed(Exception):
    pass


class WorkerStopping(Exception):
    pass


# RustFS is the local object storage. Voice-upload is the bucket for uploaded reference audio.
RUSTFS_BUCKET_IN = "voice-upload"
RUSTFS_BUCKET_OUT = "created-ringtones"
# This is the enpoint for a signed URL the TTS model will use for reference audio.
RUSTFS_ENDPOINT = "http://rustfs.create-ringtone.svc.viktor.cluster:9000"
# Get an access key and secret since I will be accessing RustFS from this pod. Both reading and writing.
RUSTFS_ACCESS_KEY = os.environ["RUSTFS_ACCESS_KEY"]
RUSTFS_SECRET_KEY = os.environ["RUSTFS_SECRET_KEY"]
GPU_ORCHESTRATOR_URL = "http://gpu-orchestrator.gpu-orchestrator.svc.viktor.cluster:8000"
# Prefix for public voices in RustFS.
PUBLIC_VOICE_PREFIX = "famous_people/"
AUDIO_EXTENSIONS = {".wav", ".mp3"}


# Create a S3 client for RustFS
s3 = boto3.client(
    "s3",
    endpoint_url=RUSTFS_ENDPOINT,
    aws_access_key_id=RUSTFS_ACCESS_KEY,
    aws_secret_access_key=RUSTFS_SECRET_KEY,
    region_name="us-east-1", # this is just silly RustFS requirement. It is obviously not true... (local storage)
    config=Config(
        signature_version="s3v4",
        s3={"addressing_style": "path"},
    ),
)

# Ensure that the RustFS Output bucket exists. If it does not exist, create it.
try:
    s3.head_bucket(Bucket=RUSTFS_BUCKET_OUT)
except ClientError as exc:
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status == 404:
        s3.create_bucket(Bucket=RUSTFS_BUCKET_OUT)
        print(f"Created RustFS bucket: {RUSTFS_BUCKET_OUT}")
    else:
        raise

# ---------------------------------------------------------------------------
# RustFS helpers
# ---------------------------------------------------------------------------
def object_exists(object_key: str) -> bool:
    """Check whether the audio file exists in object storage."""
    try:
        s3.head_object(Bucket=RUSTFS_BUCKET_IN, Key=object_key)
        return True
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == 404:
            raise FileNotFoundError(f"RustFS object does not exist: s3://{RUSTFS_BUCKET_IN}/{object_key}")
        raise


def create_read_signed_url(
    object_key: str,
    expires_in: int = 1800, # 30 minutes
) -> str:
    """
    Create a short-lived S3 SigV4 GET URL for a RustFS object.
    """
    object_exists(object_key) # Check object exists (we should have already checked though)
    return s3.generate_presigned_url(
        ClientMethod="get_object",
        Params={
            "Bucket": RUSTFS_BUCKET_IN,
            "Key": object_key,
        },
        ExpiresIn=expires_in,
        HttpMethod="GET",
    )


def save_ringtone(wav_bytes: bytes, job_id: str) -> str:
    """Use a stable key so recovery can repeat the final write."""
    output_key = f"jobs/{job_id}.wav"
    s3.put_object(
        Bucket=RUSTFS_BUCKET_OUT,
        Key=output_key,
        Body=wav_bytes,
        ContentType="audio/wav",
    )
    return output_key


def get_object_bytes(object_key: str) -> bytes:
    """
    Read an object from RustFS into memory. 
    Used to let end user download finished ringtone...
    """
    return s3.get_object(Bucket=RUSTFS_BUCKET_OUT, Key=object_key)["Body"].read()


# ---------------------------------------------------------------------------
# GPU orchestrator helpers
# ---------------------------------------------------------------------------
def run_stage(job_id, details, stage, job_type, payload, stop):
    """Resume a Kubernetes Job using its stable per-stage identity."""
    stage_id = uuid.uuid5(uuid.NAMESPACE_URL, f"ringtone:{job_id}:{stage}").hex
    job_name = f"{job_type}-{stage_id}"
    url = f"{GPU_ORCHESTRATOR_URL}/jobs/{job_type}"
    if stop.is_set():
        raise WorkerStopping
    response = requests.post(url, params={"request_id": stage_id}, json=payload, timeout=15)
    if response.status_code in (400, 404, 422):
        raise GenerationFailed(f"{stage} submission was rejected (HTTP {response.status_code})")
    response.raise_for_status()
    set_job(job_id, {"status": "running", f"{stage}_job_id": job_name})

    previous_status = details.get(f"{stage}_status")
    started_polling = time.monotonic()
    while not stop.is_set():
        response = requests.get(f"{url}/{job_name}", timeout=15)
        if response.status_code == 200:
            set_job(job_id, {
                "status": "running",
                f"{stage}_status": "completed",
                f"{stage}_duration_seconds": round(time.monotonic() - started_polling, 2),
            })
            result = response.content if job_type == "tts" else response.text.strip()
            if not result:
                raise GenerationFailed(f"{stage} returned an empty result")
            return result
        if response.status_code == 500 and response.headers.get("content-type", "").startswith("application/json"):
            result = response.json()
            if result.get("status") == "failed":
                set_job(job_id, {"status": "running", f"{stage}_status": "failed"})
                raise GenerationFailed(f"{stage} failed: {result.get('reason') or 'GPU job failed'}")
        if response.status_code == 410:
            raise GenerationFailed(f"{stage} result is no longer available")
        response.raise_for_status()
        result = response.json()
        status = result["status"]
        if status != previous_status:
            set_job(job_id, {"status": "running", f"{stage}_status": status})
            previous_status = status
        timestamp = result.get("running_since") if status == "running" else result.get("submitted_at")
        if timestamp:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)).total_seconds()
            limit = 1200 if status == "running" else 3600
            if elapsed >= limit:
                set_job(job_id, {"status": "running", f"{stage}_status": "timeout"})
                raise GenerationFailed(f"{stage} exceeded its {status} deadline ({limit // 60} minutes)")
        stop.wait(POLL_INTERVAL)
    raise WorkerStopping


def get_reference_audio_stream(object_key: str):
    """
    Open reference audio from RustFS for streaming to the browser.
    """
    response = s3.get_object(
        Bucket=RUSTFS_BUCKET_IN,
        Key=object_key,
    )
    return response["Body"]


# ---------------------------------------------------------------------------
# Full creation pipeline
# ---------------------------------------------------------------------------
def translation_prompt(receiver: str, caller: str, language: str) -> str:
    return (
            f"Please translate the following prompt to {language}:\n"
            "Preserve all personal names exactly as written.\n \n"

            "You are a ringtone script writer. Generate a short, cute phone call script.\n\n"
            "CONTEXT:\n"
            f"- Caller: {caller}\n"
            f"- Receiver: {receiver}\n"
            f"- Narrator/Voice: {caller}\n\n"
            "INSTRUCTIONS:\n"
            f"- Output ONLY the script text (nothing else)\n"
            f"- The script is meta - it discusses the call itself and the fact that someone is calling\n"
            f"- Include the caller's name ({caller}) and receiver's name ({receiver}) naturally in the dialogue\n"
            f"- Keep it around 100 words\n"
            f"- Write it to be heard by the receiver ({receiver})\n"
            f"NARRATOR:\n"
            f"The script is narrated by {caller} (the caller) in 1st person.\n"
            f"{caller} describes their situation calling {receiver}."
        )


def create_ringtone(job_id, details, stop):
    set_job(job_id, {"status": "running"})
    script = details.get("script")
    if not script:
        prompt = details.get("translated_prompt")
        if not prompt:
            prompt = run_stage(job_id, details, "llm_translate", "llama", {
                "prompt": translation_prompt(details["receiver"], details["caller"], details["language"]),
            }, stop)
            set_job(job_id, {"status": "running", "translated_prompt": prompt})
        script = run_stage(job_id, details, "script_generation", "llama", {"prompt": prompt}, stop)
        set_job(job_id, {"status": "running", "script": script})

    wav_bytes = run_stage(job_id, details, "tts", "tts", {
        "prompt": script,
        "reference_audio_url": create_read_signed_url(details["voice_clip_path"], expires_in=7200),
    }, stop)
    output_key = save_ringtone(wav_bytes, job_id)
    set_job(job_id, {"status": "done", "output_key": output_key, "translated_prompt": None})


def run_queue(stop):
    """Drain the PostgreSQL queue one ringtone at a time for the shared GPU."""
    while not stop.is_set():
        try:
            with connect() as conn:
                conn.autocommit = True
                locked = conn.execute("SELECT pg_try_advisory_lock(%s)", (QUEUE_LOCK_ID,)).fetchone()[0]
                if locked:
                    closed = close_legacy_jobs(conn)
                    if closed:
                        logger.info("Closed %s interrupted legacy jobs", closed)
                    while not stop.is_set():
                        job = next_job(conn)
                        if job is None:
                            stop.wait(2)
                            continue
                        job_id, details = job
                        try:
                            create_ringtone(job_id, details, stop)
                        except (GenerationFailed, FileNotFoundError) as exc:
                            error = str(exc) if isinstance(exc, GenerationFailed) else "Reference audio is missing."
                            set_job(job_id, {"status": "failed", "error": error, "translated_prompt": None})
        except WorkerStopping:
            return
        except (psycopg.Error, requests.RequestException, BotoCoreError, ClientError) as exc:
            logger.warning("Generation queue will retry after %s", type(exc).__name__)
        except Exception:
            logger.exception("Unexpected generation queue error")
        stop.wait(POLL_INTERVAL)
