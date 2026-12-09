import logging
import os
import uuid
from pathlib import PurePosixPath

import boto3
from botocore.config import Config
from google.api_core.exceptions import NotFound
from google.cloud import pubsub_v1, storage

import time
import requests

from database import init_db, register_voice, update_voice_language

PROJECT = os.environ["GOOGLE_CLOUD_PROJECT"]
SUBSCRIPTION = os.environ["PUBSUB_SUBSCRIPTION"]
RUSTFS_BUCKET = os.environ["RUSTFS_BUCKET"]
logger = logging.getLogger(__name__)


GPU_ORCHESTRATOR_URL = "http://gpu-orchestrator.gpu-orchestrator.svc.viktor.cluster:8000" # is this correct? 
RUSTFS_INTERNAL_URL = "http://rustfs.create-ringtone.svc.viktor.cluster:9000"

class InvalidUploadError(Exception):
    """An upload that cannot be processed."""
    pass

gcs = storage.Client()

s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["RUSTFS_ENDPOINT"],
    aws_access_key_id=os.environ["RUSTFS_ACCESS_KEY"],
    aws_secret_access_key=os.environ["RUSTFS_SECRET_KEY"],
    region_name="us-east-1", # Region is required for S3 SigV4 signing
    config=Config(s3={"addressing_style": "path"}),
)

def classify_language(object_key: str) -> str:
    # Signed URL for the GPU pod to download the recording
    signed_s3 = boto3.client(
        "s3",
        endpoint_url=RUSTFS_INTERNAL_URL,
        aws_access_key_id=os.environ["RUSTFS_ACCESS_KEY"],
        aws_secret_access_key=os.environ["RUSTFS_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )

    audio_url = signed_s3.generate_presigned_url(
        "get_object",
        Params={"Bucket": RUSTFS_BUCKET, "Key": object_key},
        ExpiresIn=7200,
    )

    # Submit GPU job
    response = requests.post(
        f"{GPU_ORCHESTRATOR_URL}/jobs/lid",
        json={"audio_url": audio_url},
        timeout=30,
    )
    response.raise_for_status()
    job_name = response.json()["job"]

    # Wait for classification
    deadline = time.monotonic() + 3600

    while time.monotonic() < deadline:
        response = requests.get(
            f"{GPU_ORCHESTRATOR_URL}/jobs/lid/{job_name}",
            timeout=30,
        )

        if response.status_code == 200:
            return response.json()["lang"]

        if response.status_code != 202:
            response.raise_for_status()

        time.sleep(12)

    raise TimeoutError(f"LID job {job_name} timed out")

def ensure_bucket():
    buckets = {b["Name"] for b in s3.list_buckets().get("Buckets", [])}
    if RUSTFS_BUCKET not in buckets:
        print(f"\nBUCKET WAS NOT FOUND IN RUSTFS, CREATING IT: {RUSTFS_BUCKET}\n")
        s3.create_bucket(Bucket=RUSTFS_BUCKET)


def copy_object(bucket, name, generation):
    blob = gcs.bucket(bucket).blob(
        name,
        generation=int(generation),
    )
    try:
        blob.reload()
    except NotFound as exc:
        raise InvalidUploadError("Source object generation is no longer available") from exc

    gcs_path = PurePosixPath(name)
    if name.startswith("famous_people/"):
        # Public recordings: deterministic UUID from original path
        voice_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"ringtone:{name}"))
        user_id = None
        voice_name = gcs_path.parent.name
        rustfs_path = f"famous_people/{voice_name}/{voice_uuid}{gcs_path.suffix}"
        public = True
    else:
        # Personal recordings: UUID supplied by Android client
        parts = name.split("/")
        if len(parts) not in (3, 4) or parts[0] != "users" or not parts[1]:
            raise InvalidUploadError("Invalid upload path")
        user_id = parts[1]
        voice_name = gcs_path.stem
        try:
            voice_uuid = str(uuid.UUID(blob.metadata["uuid"]))
        except (KeyError, ValueError, TypeError):
            raise InvalidUploadError("Missing or invalid recording UUID") from None
        if len(parts) == 4 and parts[2] != voice_uuid:
            raise InvalidUploadError("Recording UUID does not match the object path")
        rustfs_path = f"users/{user_id}/{voice_uuid}{gcs_path.suffix}"
        public = False

    # Copy recording from GCS to RustFS
    try:
        data = blob.download_as_bytes()
    except NotFound as exc:
        raise InvalidUploadError("Source object generation disappeared during download") from exc
    s3.put_object(
        Bucket=RUSTFS_BUCKET,
        Key=rustfs_path,
        Body=data,
    )

    # Register recording
    registered = register_voice(
        voice_uuid=voice_uuid,
        user_id=user_id,
        contact=voice_name,
        file_path=rustfs_path,
        public=public,
    )

    # Classify language
    language = classify_language(rustfs_path)

    update_voice_language(voice_uuid, language)


def callback(message):
    try:
        attrs = message.attributes
        if (attrs.get("eventType") != "OBJECT_FINALIZE" or
                attrs.get("bucketId") != f"voice-upload-{PROJECT}" or
                not attrs.get("objectId") or not attrs.get("objectGeneration", "").isdigit()):
            raise InvalidUploadError("Invalid storage event")
        copy_object(
            attrs["bucketId"], #The bucket ID comes in the message
            attrs["objectId"], # The object ID comes in the message
            attrs["objectGeneration"], # The object generation comes in the message
        )
        message.ack()
    except InvalidUploadError as e:
        logger.warning("Discarded voice upload (message %s): %s", message.message_id, e)
        message.ack()
    except Exception as e:
        logger.warning("Voice upload will retry after %s (message %s)", type(e).__name__, message.message_id)
        message.nack()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    while True:
        try:
            init_db()
            ensure_bucket()
            break
        except Exception as exc:
            logger.warning("Ingest startup will retry after %s", type(exc).__name__)
            time.sleep(5)
    with pubsub_v1.SubscriberClient() as subscriber:
        subscription = subscriber.subscription_path(PROJECT, SUBSCRIPTION)
        future = subscriber.subscribe(
            subscription,
            callback=callback,
            flow_control=pubsub_v1.types.FlowControl(max_messages=1, max_lease_duration=3900),
        )
        print(f"Listening on {subscription}")
        try:
            future.result()
        except KeyboardInterrupt:
            future.cancel()
