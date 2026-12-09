import uuid

from fastapi import Body, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from pydantic import ValidationError

from jobs import llamacpp, tts, lid


app = FastAPI()


config.load_incluster_config()

batch_api = client.BatchV1Api()
core_api = client.CoreV1Api()


# ---------------------------------------------------------
# Job registry
# ---------------------------------------------------------

JOB_TYPES = {
    module.JOB_TYPE: module
    for module in (
        llamacpp, # dictionary for this becomes {"llama": llamacpp},
        tts, # dictionary for this becomes {"tts": tts},
        lid, # dictionary for this becomes {"lid": lid},
    )
}

# Register handler-specific FastAPI endpoints
for handler in JOB_TYPES.values():
    if hasattr(handler, "router"):
        app.include_router(handler.router)

def get_job_handler(job_type: str):
    handler = JOB_TYPES.get(job_type)
    if handler is None:
        raise HTTPException(status_code=404, detail="Unknown GPU job type")
    return handler


def get_job_status(job):
    conditions = {condition.type: condition for condition in job.status.conditions or []
                  if condition.status == "True"}
    if "Failed" in conditions or "FailureTarget" in conditions:
        return "failed", (conditions.get("Failed") or conditions["FailureTarget"]).reason
    if "Complete" in conditions or job.status.succeeded:
        return "completed", None
    return "pending", None


def get_job(job_name: str, namespace: str):
    try:
        return batch_api.read_namespaced_job(
            name=job_name,
            namespace=namespace,
        )
    except ApiException as exc:
        raise HTTPException(
            status_code=404 if exc.status == 404 else 500,
            detail=f"Failed to read Kubernetes Job: {exc.reason}",
        )


def get_job_pods(job_name: str, namespace: str):
    return core_api.list_namespaced_pod(
        namespace=namespace,
        label_selector=f"batch.kubernetes.io/job-name={job_name}",
    ).items


# ---------------------------------------------------------
# Endpoint 1: Start any GPU job
# ---------------------------------------------------------

@app.post("/jobs/{job_type}", status_code=202)
def start_job(
    job_type: str,
    payload: dict = Body(...),
    request_id: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$"),
):
    handler = get_job_handler(job_type)

    try:
        request = handler.Request.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_context=False),
        )

    job_name = f"{job_type}-{request_id or uuid.uuid4().hex[:12]}"

    job = handler.build_job(
        core_api=core_api,
        request=request,
        job_name=job_name,
    )

    # main.py owns the Kubernetes Job identity.
    job.setdefault("metadata", {})
    job["metadata"]["name"] = job_name
    job["metadata"].pop("generateName", None)
    job["spec"]["activeDeadlineSeconds"] = 4800

    try:
        batch_api.create_namespaced_job(
            namespace=handler.NAMESPACE,
            body=job,
        )
    except ApiException as exc:
        # The request ID identifies one immutable stage and survives an API response loss.
        if exc.status != 409 or request_id is None:
            raise HTTPException(
                status_code=500,
                detail=f"Failed to create Kubernetes Job: {exc.reason}",
            ) from exc

    return {
        "job_type": job_type,
        "job": job_name,
        "status": "submitted",
        "result_url": f"/jobs/{job_type}/{job_name}",
    }


# ---------------------------------------------------------
# Endpoint 2: Get status or result
# ---------------------------------------------------------

@app.get("/jobs/{job_type}/{job_name}")
def get_result(
    job_type: str,
    job_name: str,
):
    handler = get_job_handler(job_type)

    job = get_job(
        job_name=job_name,
        namespace=handler.NAMESPACE,
    )

    status, reason = get_job_status(job)
    if status == "failed":
        return JSONResponse(status_code=500, content={
            "job_type": job_type, "job": job_name, "status": status, "reason": reason,
        })

    if status == "completed" and handler is tts:
        return tts.read_result(job_name)

    pods = get_job_pods(job_name, handler.NAMESPACE)
    if status == "completed":
        pod = next((pod for pod in pods if pod.status.phase == "Succeeded"), None)
        if pod is None:
            raise HTTPException(status_code=410, detail="The completed GPU pod has been removed")
        return handler.read_result(core_api=core_api, pod=pod, job_name=job_name)

    running_since = next((
        container.state.running.started_at
        for pod in pods
        for container in pod.status.container_statuses or []
        if container.state and container.state.running
    ), None)
    return JSONResponse(status_code=202, content={
        "job_type": job_type,
        "job": job_name,
        "status": "running" if running_since else "pending",
        "submitted_at": job.metadata.creation_timestamp.isoformat(),
        "running_since": running_since.isoformat() if running_since else None,
    })



@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/job-types")
def job_types():
    return {
        name: handler.Request().model_dump()
        for name, handler in JOB_TYPES.items()
    }