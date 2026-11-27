import os
import uuid

from fastapi import BackgroundTasks, FastAPI, HTTPException, APIRouter, Depends, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, UUID4
from typing import Literal
from datetime import datetime
from contextlib import asynccontextmanager
from textwrap import dedent # for fastAPI formatting of multi-line strings
import firebase_admin
from firebase_admin import auth
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from google.auth.credentials import AnonymousCredentials
import secrets
import langcodes


from database import init_db, create_job, set_job, get_job, return_voice, list_user_voices
from main import (
    create_ringtone,
    get_object_bytes,
    get_reference_audio_stream,
    PUBLIC_VOICE_PREFIX
)



@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db() # Before the app starts
    yield # This is where the app runs
    # Nothing happens on app shutdown, since I am not using a database connection pool.

app = FastAPI(
    lifespan=lifespan,
    title="Create Ringtone API",
    description="""
Generate personalized ringtones using text-to-speech.

## Workflow

1. `GET /voices` — Retrieve available voices and clips.
2. `GET /voice-preview` — Preview a selected voice clip.
3. `POST /generate` — Submit a ringtone generation job.
4. `GET /status/{job_id}` — Monitor generation progress.
5. `GET /download/{job_id}` — Download the completed WAV file.

Generation is asynchronous. Jobs transition through
`queued`, `running`, and either `done` or `failed`.

A client may provide its own UUID4 job ID to prevent duplicate submissions.
""",
)

class CreateRingtoneRequest(BaseModel): # the following is nice for docs
    receiver: str = Field(
        min_length=1,
        description="Name of the person receiving the call.",
        examples=["Viktor"],
    )
    caller: str = Field(
        min_length=1,
        description="Name of the person calling.",
        examples=["John"],
    )
    voice_id: str = Field(
        min_length=1,
        description="Voice ID returned by GET /voices.",
        examples=["seth_rogan"],
    )
    clip_id: str = Field(
        min_length=1,
        description="Clip ID returned by GET /voices.",
        examples=["clip1.wav"],
    )
    job_id: UUID4 | None = Field(
        default=None,
        description="Optional UUID4. Reusing an existing ID returns the existing job.",
    )
    language: str = Field(
        default="auto",
        min_length=2,
        max_length=50,
        description="Target language for the ringtone. 'auto' uses the detected voice language.",
        examples=["auto", "da", "en", "ja", "es", "fr"],
    )

# create a way to authenticate users with firebase.
firebase_admin.initialize_app(
    AnonymousCredentials(),
    {"projectId": os.environ["FIREBASE_PROJECT_ID"]}
)
security = HTTPBearer()
def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> str:
    try:
        decoded = auth.verify_id_token(credentials.credentials)
        return decoded["uid"]
    except auth.ExpiredIdTokenError:
        raise HTTPException(status_code=401, detail="Token expired")
    except (auth.InvalidIdTokenError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid Firebase token")
    except auth.CertificateFetchError:
        raise HTTPException(status_code=503, detail="Authentication unavailable")
router = APIRouter()

optional_security = HTTPBearer(auto_error=False)

def get_generation_uid(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(optional_security),
) -> str:
    # Trusted internal worker
    worker_token = request.headers.get("X-Worker-Token")
    if worker_token is not None:
        expected = os.environ["INTERNAL_WORKER_TOKEN"]
        if not secrets.compare_digest(worker_token, expected):
            raise HTTPException(status_code=401, detail="Invalid worker token")
        uid = request.headers.get("X-User-ID")
        if not uid:
            raise HTTPException(status_code=400, detail="Missing user ID")
        return uid
    # Normal Firebase user
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return get_current_user(credentials)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@router.post(
    "/generate",
    status_code=202,
    summary="Submit a ringtone generation job",
    description=dedent("""
    If a job ID already exists, the original job is returned, even 
    if the new request contains different parameters.

    **Response (HTTP 202):**

    ```json
    {
      "job_id": "32-character hexadecimal UUID",
      "status": "queued",
      "status_url": "/status/<job_id>",
      "download_url": "/download/<job_id>"
    }
    ```

    The status may also be `running`, `done`, or `failed` when an existing 
    job ID is supplied. Please use the `status_url` and `download_url` to 
    check check if the job is complete and to download the generated ringtone.
    """),
)
def generate(
    request: CreateRingtoneRequest, 
    background_tasks: BackgroundTasks,
    uid: str = Depends(get_generation_uid),
    ):
    # 1. Generate a job ID (or use the provided one)
    job_id = request.job_id.hex if request.job_id else uuid.uuid4().hex

    # 2. Look up the recording in Postgres.
    recording = return_voice(request.clip_id, uid)
    if recording is None:
        raise HTTPException(status_code=404, detail="Voice clip not found")
    voice_clip_path = recording["file_path"]
    language_code = recording["language"] if request.language == "auto" else request.language

    if not language_code:
        raise HTTPException(status_code=422, detail=f"No language available for clip {request.clip_id}")
    if not langcodes.tag_is_valid(language_code):
        raise HTTPException(status_code=422, detail=f"Invalid language code: {language_code}")
    
    language = langcodes.Language.get(language_code).display_name("en")

    # 3. Create a job in Postgres. Will return False if the job ID already exists.
    created = create_job(
        job_id, 
        uid,
        {
            "status": "queued",
            "receiver": request.receiver,
            "caller": request.caller,
            "voice_clip_path": voice_clip_path,
        },
    )

    # 4. If the job was created, start the background task to generate the ringtone.
    if created:
        background_tasks.add_task(
            create_ringtone,
            job_id,
            request.receiver,
            request.caller,
            voice_clip_path,
            language = language
        )

    return {
        "job_id": job_id,
        "status": "queued" if created else get_job(job_id, uid)["status"],
        "status_url": f"/status/{job_id}",
        "download_url": f"/download/{job_id}",
    }

@router.get(
    "/status/{job_id}",
    summary="Get ringtone generation status",
    description=dedent("""
    Retrieve the current job status and generation details.

    **Job statuses:**
    - `queued`: Waiting to start.
    - `running`: Generation in progress.
    - `done`: Ringtone ready at `/download/{job_id}`.
    - `failed`: Generation failed; see `error`.

    **Generation details:**
    - `llm_status`, `llama_status`, `tts_status`: Progress of the LLM and TTS stages.
    - `llm_job_id`, `tts_job_id`: GPU job identifiers.
    - `llama_duration_seconds`, `tts_duration_seconds`: Stage durations in seconds.

    **Job metadata:**
    - `receiver`, `caller`: Names used in the ringtone.
    - `voice_clip_path`: Reference audio path.
    - `script`: Generated ringtone script.
    - `output_key`: Completed ringtone storage path.
    - `created_at`: Job creation timestamp.
    - `error`: Failure details, if applicable.

    The **Generation details** become available as generation progresses.
    """),
)
def status(
    job_id: str, 
    uid: str = Depends(get_current_user),
    ):
    job = get_job(job_id, uid) # checks if the user has access to the job. if not, returns None

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job not found",
        )
    return job

@router.get(
    "/voices",
    summary="List available voices and their associated audio clips",
    description=dedent("""
    Returns available voices grouped into `Public` and `Your Uploads`.

    Each group contains voices indexed by contact name, with a `clips` array containing:
    - `id`: Unique clip identifier.
    - `name`: Audio file path.
    - `created_at`: Clip creation timestamp (ISO 8601).

    Use the returned clip IDs with `/voice-preview` and `/generate`.
    """),
)
def voices(uid: str = Depends(get_current_user)):
    return list_user_voices(uid)

@router.get(
    "/voice-preview",
    summary="Preview a voice clip",
    description=dedent("""
    Use `voice_id` and `clip_id` values returned by `GET /voices`.
    Returns WAV or MP3 audio depending on the clip format.
    """),
    responses={
        200: {
            "description": "Reference audio stream.",
            "content": {
                "audio/wav": {},
                "audio/mpeg": {},
            },
        },
    },
)
def voice_preview(
    voice_id: str, 
    clip_id: str,
    uid: str = Depends(get_current_user),
    ):
    voice = return_voice(clip_id, uid)
    voice_clip_path = voice["file_path"]

    audio = get_reference_audio_stream(voice_clip_path)

    if clip_id.lower().endswith(".mp3"):
        media_type = "audio/mpeg"
    else:
        media_type = "audio/wav"

    return StreamingResponse(
        audio.iter_chunks(chunk_size=64 * 1024),
        media_type=media_type,
    )

@router.get(
    "/download/{job_id}",
    summary="Download a completed ringtone",
    description=dedent("""
    The job must have reached `done` status before downloading.

    succesful responses returns the WAV file (`audio/wav`).
    """),
)
def download(job_id: str, uid: str = Depends(get_current_user)):
    job = get_job(job_id, uid)

    if job is None:
        raise HTTPException(
            status_code=404,
            detail="Job not found",
        )
    if job["status"] != "done":
        raise HTTPException(
            status_code=409,
            detail=f"Job is not complete. Current status: {job['status']}",
        )

    wav_bytes = get_object_bytes(job["output_key"])
    filename = job["output_key"].split("/")[-1]

    return Response(
        content=wav_bytes,
        media_type="audio/wav",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/", include_in_schema=False)
def index():
    return FileResponse("static/index.html")

app.include_router(router)

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8080")),
        reload=False,
    )
