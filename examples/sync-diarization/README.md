# Example: sync + diarization in one stack

Sync transcribes a file, and diarization tells it who said each word.
`docker-compose.sync-diarization.yml` runs both with one
license-and-usage-proxy and one `license.jwt`. Run all commands from this
`examples/sync-diarization/` directory.

> To run only diarization, use [`diarization/docker/`](../../diarization/docker/).
> Prerequisites (license, Docker, GPU runtime, ECR auth) are in the
> [top-level README](../../README.md).

The stack runs three containers: `sync-api` (GPU), `diarization-api` (GPU) and
`license-and-usage-proxy`. Set `"speaker_labels": true` in a sync request, and
sync sends the audio to `diarization-api` and returns each word with its speaker.
Both services accept up to 1 hour of audio by default. Sync needs about 90% of the
GPU free when it starts, so on one GPU `diarization-api` waits until `sync-api` is
ready; set `DIARIZATION_GPU=1` on a host with two GPUs.

## Setup

```bash
cp .env.example .env
# Set SYNC_API_IMAGE, DIARIZATION_API_IMAGE + LICENSE_AND_USAGE_PROXY_IMAGE in .env
```

Place your `license.jwt` in this directory.

Both services use GPU 0. Sync needs the GPU listed in
[`sync/docker/`](../../sync/docker/). On a host with two GPUs, set
`DIARIZATION_GPU=1` in `.env`.

## Run

```bash
docker compose -f docker-compose.sync-diarization.yml up -d
docker compose -f docker-compose.sync-diarization.yml logs -f

# Stop
docker compose -f docker-compose.sync-diarization.yml down
```

The host ports are `8080` (sync), `8090` (diarization) and `8092` (proxy), the
same as the standalone stacks. Do not run this stack together with them.

```bash
curl -fsS http://localhost:8092/v1/status   # license proxy state
curl -fsS http://localhost:8080/readyz      # sync: 200 once the model is warm
curl -fsS http://localhost:8090/readyz      # diarization: 200 once the model is loaded
```

Diarization is ready after sync. Until then, sync transcribes, but a request with
`speaker_labels` returns `502`.

## Transcribe with speaker labels

```bash
curl -F 'config={"speaker_labels":true};type=application/json' \
  -F 'audio=@../../sync/docker/example/example_audio_file.wav;type=audio/wav' \
  -H 'Authorization: any value works' \
  http://localhost:8080/v1/transcribe
```

Each entry in `words` has a `speaker` (`A`, `B`, …) and a `speaker_confidence`,
next to its `start` and `end`. In rare cases a word lacks one of these fields; see
[Speaker labels](../../sync/docker/README.md#speaker-labels) for when, and for the
errors.

The compose file connects the two services with `DIARIZATION_API_URL` on
`sync-api`. Sync passes the request's `Authorization` header on, so there is no
second key to set. If Docker sets `HTTP_PROXY` in your containers, add
`diarization-api` to `NO_PROXY`, or labelled requests go to the proxy.

The sync and diarization images must both come from a release that supports
speaker labels in sync; see the [changelog](../../README.md#changelog). With an
older sync image the request returns `400`, and with an older diarization image
`502`.

The license-and-usage-proxy reports a successful labelled request as both sync and
diarization usage, the same as the two calls below.

## Transcribe and diarize in two calls

To get `utterances` as well, or to label a transcript you already have, call
diarization yourself: ask sync for word timestamps (`"timestamps": true`), then
post its response and the same audio to `/v1/diarize`.

```bash
cd ../../diarization/docker/example
pip install -r requirements.txt
python transcribe_and_diarize.py                    # uses the sync example audio file
python transcribe_and_diarize.py path/to/audio.wav  # or your own audio
```

## Limits

The sync limits use a `SYNC_` prefix in `.env` (for example
`SYNC_MAX_AUDIO_DURATION_MS`), because both services read the same variable
names. The diarization limits keep their names. All defaults are the same as in
the standalone stacks; `.env.example` lists them.

For requests with `speaker_labels`:

- If you raise `SYNC_MAX_AUDIO_DURATION_MS`, raise `MAX_AUDIO_DURATION_MS` to at
  least the same value, or longer audio returns `502`.
- `diarization-api` handles one request at a time by default, and the others wait.
  A request returns `503` when diarization is at capacity, and `502` when its
  labels take more than 15 s, the wait included. The 15 s limit is fixed.
- Keep `MAX_CONCURRENT_REQUESTS` at `1`. Diarization's fast path (CUDA graphs)
  runs only with `1`.
