import hashlib
import json
import logging
import os
import uuid

import requests
from google.api_core.exceptions import NotFound
from google.cloud import pubsub_v1, storage

PROJECT = os.environ["GOOGLE_CLOUD_PROJECT"]
SUBSCRIPTION = os.environ["PUBSUB_SUBSCRIPTION"]
ORCHESTRATOR_URL = os.environ["ORCHESTRATOR_URL"]
REQUEST_BUCKET = f"ringtone-generation-request-{PROJECT}"
REQUEST_LIMIT = 16 * 1024
logger = logging.getLogger(__name__)


def decode_request(message, storage_client):
    attributes = message.attributes
    if "eventType" not in attributes:
        # Keep support for direct publication by the authorized Pub/Sub publisher.
        payload = json.loads(message.data)
        if not isinstance(payload, dict):
            raise ValueError("Invalid direct request")
        uid = payload.pop("uid", None)
        if not isinstance(uid, str) or not uid:
            raise ValueError("Missing user ID")
        if not payload.get("job_id"):
            digest = hashlib.sha256(f"{PROJECT}:{SUBSCRIPTION}:{message.message_id}".encode()).digest()
            payload["job_id"] = str(uuid.UUID(bytes=digest[:16], version=4))
        return uid, payload

    if attributes["eventType"] != "OBJECT_FINALIZE" or attributes.get("bucketId") != REQUEST_BUCKET:
        raise ValueError("Unexpected storage event")

    name = attributes["objectId"]
    parts = name.split("/")
    if len(parts) != 3 or parts[0] != "users" or not parts[1] or not parts[2].endswith(".json"):
        raise ValueError("Invalid request object path")
    job_id = uuid.UUID(parts[2][:-5])
    if job_id.version != 4 or f"{job_id}.json" != parts[2]:
        raise ValueError("Invalid request UUID")

    generation = int(attributes["objectGeneration"])
    blob = storage_client.bucket(REQUEST_BUCKET).blob(name, generation=generation)
    blob.reload(timeout=15)
    if blob.content_type != "application/json" or not 0 < blob.size < REQUEST_LIMIT:
        raise ValueError("Invalid request object type or size")

    payload = json.loads(blob.download_as_bytes(if_generation_match=generation, timeout=15))
    if not isinstance(payload, dict):
        raise ValueError("Invalid request body")
    # The bucket's Firebase rules restrict creation to the authenticated user's path.
    payload.pop("uid", None)
    payload["job_id"] = str(job_id)
    return parts[1], payload


def callback(message, storage_client):
    try:
        uid, payload = decode_request(message, storage_client)
    except (ValueError, KeyError, TypeError, NotFound):
        logger.warning("Discarded invalid or missing generation request (message %s)", message.message_id)
        message.ack()
        return
    except Exception as exc:
        logger.warning("Generation request read will retry after %s", type(exc).__name__)
        message.nack()
        return

    try:
        response = requests.post(
            f"{ORCHESTRATOR_URL}/generate",
            json=payload,
            headers={
                "X-Worker-Token": os.environ["INTERNAL_WORKER_TOKEN"],
                "X-User-ID": uid,
            },
            timeout=30,
        )
        if response.status_code in (400, 404, 409, 422):
            logger.warning("Generation request rejected (message %s, HTTP %s)",
                           message.message_id, response.status_code)
        else:
            response.raise_for_status()
            logger.info("Generation request accepted (message %s)", message.message_id)
        message.ack()
    except Exception as exc:
        logger.warning("Generation submission will retry after %s", type(exc).__name__)
        message.nack()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    storage_client = storage.Client(project=PROJECT)
    with pubsub_v1.SubscriberClient() as subscriber:
        subscription = subscriber.subscription_path(PROJECT, SUBSCRIPTION)
        future = subscriber.subscribe(
            subscription,
            callback=lambda message: callback(message, storage_client),
            flow_control=pubsub_v1.types.FlowControl(max_messages=1, max_lease_duration=3600),
        )
        logger.info("Listening on %s", subscription)
        try:
            future.result()
        except KeyboardInterrupt:
            future.cancel()
