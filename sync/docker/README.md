# Sync (synchronous HTTP) self-hosted stack

Synchronous full-file transcription on Universal-3.6 Pro or `assemblyai-stt-3-7`:
POST audio, get the entire transcript back in one HTTP response. Run all commands from this `sync/docker/`
directory.

> Prerequisites (license, Docker, GPU runtime, ECR auth) and the shared
> license-and-usage-proxy (usage reporting, license status endpoint, proxy
> production recommendations) are documented in the [top-level README](../../README.md).

Each model has its own compose file. Both run two containers — `sync-api`
(GPU) and `license-and-usage-proxy` — with no nginx load balancer and no
separate ASR backend. Authentication and rate limiting are expected to be
handled at your own infrastructure layer (reverse proxy / API gateway); the
service does not validate credentials, but every request must still carry a
**non-empty `Authorization` header** (any value works). A missing or empty
header returns `401`, so make sure your proxy doesn't strip it.

| File | API | Models served | GPU requirement |
|------|-----|--------------|-----------------|
| `docker-compose.universal-3-6-pro.yml` | Sync (synchronous HTTP) | Universal-3.6 Pro | NVIDIA L40S, RTX PRO 4500, or RTX PRO 6000 (preferred) |
| `docker-compose.stt-3-7.yml` | Sync (synchronous HTTP) | `assemblyai-stt-3-7` | NVIDIA L40S, RTX PRO 4500, or RTX PRO 6000 (preferred) |

The examples below use Universal-3.6 Pro. For `assemblyai-stt-3-7`, use its compose
file and image, and read [assemblyai-stt-3-7](#assemblyai-stt-3-7) for what is different.

## Setup

Complete the [shared prerequisites](../../README.md#prerequisites-all-services)
(GPU runtime, ECR authentication, license file) first, then configure images:

```bash
cp .env.example .env
# Set SYNC_API_IMAGE (one image per model) + LICENSE_AND_USAGE_PROXY_IMAGE in .env
```

Place your `license.jwt` in this directory (or repoint `LICENSE_FILE_PATH` in the compose file).
If your license uses usage-based billing, also set `USAGE_TRACKING_API_KEY` in `.env` to any API key from your AssemblyAI dashboard, or the license-and-usage-proxy shuts down at startup (see [Usage reporting](../../README.md#usage-reporting)).

## Run

```bash
docker compose -f docker-compose.universal-3-6-pro.yml up -d
docker compose -f docker-compose.universal-3-6-pro.yml logs -f

# Stop
docker compose -f docker-compose.universal-3-6-pro.yml down
```

The `sync-api` container is ready once the model is warm. Every start takes about
7 to 8 minutes on an RTX PRO 6000, about 12 minutes on an RTX PRO 4500, and about
12 minutes on an L40S with 4 vCPU, while weights load and the engine compiles and
warms up. Give the container at least 8 CPUs. It exposes
`GET /readyz` (returns `200` once warm, `503` during cold start), which the
container uses as its Docker healthcheck — point your load balancer's readiness
probe at it so requests are only routed once the model is warm.

## Verify

```bash
# License proxy state (Connected / Ready / TrustBased / Failed)
curl -fsS http://localhost:8082/v1/status

# Sync API readiness — 200 once the model is warm, 503 during cold start
curl -fsS http://localhost:8080/readyz
```

## Transcribe

`POST /v1/transcribe` takes `multipart/form-data` with a required `audio` part
and an optional `config` JSON part. The same routes are also served unprefixed
(`POST /transcribe`) for clients written against earlier releases; `/v1` is the
canonical path for new integrations.

Accepted audio formats: **16-bit PCM WAV** (`audio/wav`), **raw S16LE PCM**
(`audio/pcm`, with `sample_rate` and `channels` in the config part), and the
compressed formats **AAC, MP3, M4A, OGG, WebM, and FLAC**. Audio constraints:
80 ms – 1 h (2 h on `assemblyai-stt-3-7`) and ≤ 256 MB by default (both configurable — see
[Audio limits](#audio-limits)), 16-bit, mono or stereo (up to 4 channels with
[multichannel](#multichannel)), sample rate one of
`{8000, 16000, 22050, 24000, 32000, 44100, 48000}`.

```bash
curl -F 'config={"language_code":"en"};type=application/json' \
  -F 'audio=@example/example_audio_file.wav;type=audio/wav' \
  -H 'Authorization: any value works' \
  http://localhost:8080/v1/transcribe
```

The optional `config` part also accepts `language_code`, `prompt`,
`keyterms_prompt`, `conversation_context`, and `timestamps` (see
[Word timestamps](#word-timestamps)). `keyterms_prompt` is also accepted as
`keyterms` or `word_boost`; passing more than one of those names returns `400`.
Unknown fields are rejected with `400`, so a misspelled option fails loudly
rather than being ignored. For transcription options and further help, see the
[AssemblyAI documentation](https://www.assemblyai.com/docs) or reach out to your
AssemblyAI contact.

`GET /v1/warm` returns `{"warm": "toasty"}` once the model is loaded. Use it to
pre-warm a connection before a latency-sensitive request; use `/readyz` for
health and readiness probes.

## assemblyai-stt-3-7

```bash
# In .env:
# SYNC_API_IMAGE=344839248844.dkr.ecr.us-west-2.amazonaws.com/self-hosted-sync-asr-3:stt-3-7-release-v1.7.0
docker compose -f docker-compose.stt-3-7.yml up -d
```

Requests and responses have the same shape as on Universal-3.6 Pro. These points are
different:

- **Transcription starts during the upload.** Send the `config` part before the `audio`
  part. If `audio` comes first, or the file is MP4 or M4A, transcription starts after the
  upload ends.
- **One endpoint.** `POST /v1/transcribe` also takes audio that you send while you record
  it. `/v1/transcribe/live` returns `404`.
- **Errors can arrive before the upload ends**, so read the response while you send.
- **Word timestamps are on by default.** Set `"timestamps": false` if you do not need them.
- **Send each part once.** A second `config` or `audio` part returns `400`.
- **Longer audio.** The default limit is 2 h; see [Audio limits](#audio-limits).
- **Multichannel.** See below.

A start takes about 8 minutes on an RTX PRO 6000 and about 11 minutes on an L40S.

### Multichannel

Set `"multichannel": true` to transcribe each channel of a file separately, for up to 4
channels. Without it, stereo audio is mixed down to mono.

```bash
curl -F 'config={"multichannel":true};type=application/json' \
  -F 'audio=@call.wav;type=audio/wav' \
  -H 'Authorization: any value works' \
  http://localhost:8080/v1/transcribe
```

Each word has a `channel` (`"1"` is the first channel of the file), and the response adds
`utterances`, `multichannel` and `audio_channels`. The channels share the duration limit:
with the default 2 h, a file with 2 channels can be 1 h long. Word timestamps are always
on for these requests.

## Word timestamps

Set `"timestamps": true` in the `config` part to get per-word `start`/`end`
values in milliseconds alongside each word's `text` and `confidence`.

No container setting is needed. On Universal-3.6 Pro, timestamps are off unless the
request sets `"timestamps": true`. On `assemblyai-stt-3-7` they are on unless it sets
`"timestamps": false`. Timing words adds a small
latency cost under load.

```bash
curl -F 'config={"timestamps":true};type=application/json' \
  -F 'audio=@example/example_audio_file.wav;type=audio/wav' \
  -H 'Authorization: any value works' \
  http://localhost:8080/v1/transcribe
```

## Audio limits

The accepted audio length and request size are controlled by environment
variables on the `sync-api` container. The compose file passes them through, so
set them in `.env`:

| Variable | Universal-3.6 Pro | `assemblyai-stt-3-7` | Meaning |
|----------|---------|---------|---------|
| `MAX_AUDIO_DURATION_MS` | `3600000` (1 h) | `7200000` (2 h) | Longest accepted audio; longer requests return `413`. |
| `MIN_AUDIO_DURATION_MS` | `80` | `80` | Shortest accepted audio; shorter requests return `400`. |
| `MAX_REQUEST_BYTES` | `268435456` (256 MB) | `268435456` (256 MB) | Request-body cap; larger requests return `413`. |
| `INFERENCE_TIMEOUT_SECONDS` | `300` | `120` | Universal-3.6 Pro: per-request deadline, including the upload; requests that exceed it return `504`. `assemblyai-stt-3-7`: limit of each model call on one segment of the audio. |

On `assemblyai-stt-3-7`, `MAX_AUDIO_DURATION_MS` can go up to 4 h (`14400000`). A whole
request must finish within 2 h, and an upload that sends nothing for 120 s returns `504`.
These limits are fixed.

When raising `MAX_AUDIO_DURATION_MS`, adjust the other limits to match:

- **`MAX_REQUEST_BYTES`** — the 256 MB default fits ~20 min of 48 kHz stereo WAV.
  Size the cap to your longest audio at your highest sample rate / channel
  count (`bytes ≈ seconds × sample_rate × channels × 2`, plus a small WAV
  header).
- **`INFERENCE_TIMEOUT_SECONDS`** (Universal-3.6 Pro) — longer audio takes longer to transcribe,
  especially under concurrent load; raise the deadline to keep long requests
  from timing out.

On Universal-3.6 Pro, longer audio also holds one of the container's request slots for
longer, which lowers the throughput a container can sustain (see [Scaling](#sync-api-service)). Load-test at your chosen limit before relying on
it in production.

## Running the sync example

A Python example is provided in `example/`:

```bash
cd example
python3 -m venv sync_venv && source sync_venv/bin/activate
pip install -r requirements.txt
python transcribe_file.py                    # uses the bundled example_audio_file.wav
python transcribe_file.py path/to/audio.wav  # or your own 16-bit PCM WAV
```

## Deploying on Modal (serverless GPU)

This stack also runs on Modal's serverless GPUs as a self-contained,
single-`modal deploy` Modal App. It has not been tested yet with the current
images. See [`../modal/`](../modal/).

## Production deployment recommendations

See the [top-level README](../../README.md#production-recommendations-license-and-usage-proxy)
for the license-and-usage-proxy.

### sync-api service

- **Hardware Requirements**: NVIDIA L40S, RTX PRO 4500, or RTX PRO 6000, and at least 8 CPUs. The container uses about 25 GB of GPU memory on Universal-3.6 Pro and about 39 GB on `assemblyai-stt-3-7` (measured on an RTX PRO 6000), but needs about 90% of the GPU free when it starts, so do not share the GPU with another service that starts first. Allow ~55 GB of disk for the ~41 GB Docker image (~16 GB compressed pull) plus working space. See [Performance by GPU](../../README.md#performance-by-gpu) for start time, latency and throughput on each GPU.
- **Host memory**: For `assemblyai-stt-3-7`, use a machine with at least 32 GB; 64 GB is better.
- **Deployment Strategy**: Sync requests are short-lived HTTP calls, so rolling deployments work well. Drain in-flight requests before stopping a container.
- **Scaling**: On Universal-3.6 Pro, a container serves up to 16 requests at once. A request beyond that waits up to 10 s for a slot and then returns `503` with `capacity_exceeded`. More GPU memory does not raise this limit, so scale by adding containers, using concurrent in-flight `/transcribe` requests as the signal. `assemblyai-stt-3-7` has 64 slots, and one slot holds one segment of audio, not one request. If no slot is free for the first segment in 60 s, the request returns `503` with a `Retry-After` header.
- **Authentication & rate limiting**: Handle these at your own reverse proxy / API gateway — the service does not validate credentials (though every request must carry a non-empty `Authorization` header).
- **Health Checks**: Use `GET /readyz` (200 once warm) as the target-group health check; `GET /healthz` is always 200.
- **Monitoring**: Monitor logs during deployment and watch for warning-level messages.
- **Logging**: The compose file sets two variables on `sync-api`. `USE_STRUCTURED_LOGGING` selects the format: `True` writes JSON, `False` writes plain text. Keep `LOGGING_LEVEL` at `INFO` or higher in production, because `DEBUG` logs the prompt, key terms and conversation context of requests.

## Troubleshooting

- **`deep_gemm` `AssertionError` traceback during warmup**: harmless. The
  inference engine probes for an optional GEMM kernel at startup and falls
  back when the probe fails; the traceback is noisy but does not affect
  readiness or transcription quality. The container is healthy once
  `GET /readyz` returns `200`.
