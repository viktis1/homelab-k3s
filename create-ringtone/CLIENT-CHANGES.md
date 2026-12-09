# Phone changes for ringtone reliability

- Upload each recording to `users/<uid>/<recording-uuid>/<contact-name>.wav`. Use the same UUID in the existing `uuid` metadata and when retrying that recording. Give a new recording a new UUID, even for the same contact. Keep the existing contact filename normalization so the server can group clips by contact.
- Keep the existing generation request path `users/<uid>/<job-id>.json` and reuse that UUID for API retries and cloud fallback. The server takes the job ID and Firebase user ID from the object path. Use a fresh job ID when the user explicitly chooses **Generate again**.
- Show `queued` as waiting for GPU capacity and keep polling with backoff. For progress, read `llm_translate_status`, `script_generation_status`, and `tts_status`. Once a job is `failed`, show its error and the option to generate again. Keep **Uploading** or **Processing voice** distinct from **Ready** until `/voices` reports a language for the clip.
