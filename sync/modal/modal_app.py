"""Run the self-hosted sync (full-file HTTP) stack on Modal, standalone.

`modal deploy modal_app.py` brings up the whole stack in one command. Compose's
two services become two Modal services in one App, so nothing here depends on
any other deployment:

  license_proxy  (CPU)  -> license-and-usage-proxy, a web-server class
  sync_api       (L40S) -> sync-api, a Modal Server that resolves the proxy's
                           URL at startup

Not yet tested with the current images.

Deploy:
  modal deploy modal_app.py                               # assemblyai-stt-3-7
  SYNC_MODEL=universal-3-6-pro modal deploy modal_app.py  # Universal-3.6 Pro
Tear down: modal app stop aai-sync-stt-3-7 (or aai-sync-u3pro)

Prerequisites (see README "Deploying on Modal"):
  modal secret create aai-ecr-credentials AWS_ACCESS_KEY_ID=... \
      AWS_SECRET_ACCESS_KEY=... AWS_SESSION_TOKEN=... AWS_REGION=us-west-2
  modal secret create aai-license LICENSE_JWT="$(cat license.jwt)" \
      USAGE_TRACKING_API_KEY=...   # usage-based licenses only
"""

import os
import signal
import subprocess
import threading

import modal

# Each model is its own Modal App, so both can run side by side. "start" is the
# image's ENTRYPOINT (see below).
MODELS = {
    "universal-3-6-pro": {
        "app": "aai-sync-u3pro",
        "tag": "universal-3-6-pro-release-v1.5.2",
        "start": "/opt/assemblyai/engineering/projects/realtime/asr_sync_u3pro/self_hosted_u3_6_pro_bin",
        "env": {},
        "memory": 16384,
        "max_audio_duration_ms": "3600000",
        "inference_timeout_seconds": "300",
    },
    "stt-3-7": {
        "app": "aai-sync-stt-3-7",
        "tag": "stt-3-7-release-v1.7.0",
        # Selects the CUDA libraries for the host's driver, then starts SYNC_BIN.
        # Starting SYNC_BIN directly fails on drivers older than R595.
        "start": "/opt/assemblyai/engineering/projects/stt/sync/stt_3_7_entrypoint.sh",
        "env": {
            "SYNC_BIN": "/opt/assemblyai/engineering/projects/stt/sync/self_hosted_stt_3_7_bin"
        },
        "memory": 32768,
        "max_audio_duration_ms": "7200000",
        "inference_timeout_seconds": "120",
    },
}
# Set in the shell that runs `modal deploy`; the images pass it to the containers.
SYNC_MODEL = os.environ.get("SYNC_MODEL", "stt-3-7")
MODEL = MODELS[SYNC_MODEL]

APP_NAME = MODEL["app"]
REGISTRY = "344839248844.dkr.ecr.us-west-2.amazonaws.com"
PROXY_TAG = "release-v1.3.1"

# The API's public endpoint requires a Modal proxy-auth token by default, so a
# guessed URL alone cannot reach it. Set to False for a throwaway test endpoint
# that accepts any non-empty Authorization header (see README "Authentication").
REQUIRE_MODAL_AUTH = os.environ.get("AAI_REQUIRE_MODAL_AUTH", "1") != "0"

# Warm proxy containers. 1 (the default) keeps the proxy always on, which the
# usage-billed path needs: the sync API POSTs one usage record per request with
# a short timeout, and the proxy holds queued usage in memory with no shutdown
# flush, so a cold-started or scaled-down proxy loses usage. Flat-billed
# licenses never send usage, so they can set PROXY_MIN_CONTAINERS=0 and let the
# proxy scale to zero (cold start is ~10 s; the sync API's license poll retries
# through it). See README "Cost and teardown".
PROXY_MIN_CONTAINERS = int(os.environ.get("PROXY_MIN_CONTAINERS", "1"))

# Vendor image ENTRYPOINTs, launched explicitly at container start. Modal
# prepends an image's ENTRYPOINT to its own runtime command, so both images
# clear it with .entrypoint([]); otherwise the vendor binary consumes Modal's
# arguments, starts with default env, and this code never runs.
PROXY_BIN = "/opt/assemblyai/engineering/projects/realtime/license_and_usage_proxy/bin"

LICENSE_PATH = "/var/aai_license.jwt"
PROXY_PORT = 8080
SYNC_PORT = 8080

ecr_secret = modal.Secret.from_name("aai-ecr-credentials")
license_secret = modal.Secret.from_name("aai-license")

app = modal.App(APP_NAME)


def _vendor_image(repo: str, tag: str) -> modal.Image:
    """A Modal-runnable image from an AssemblyAI ECR image.

    Every vendor image needs the same three adjustments: clear the ENTRYPOINT,
    inject an interpreter Modal can find (the images keep theirs inside Bazel
    runfiles, invisible to Modal), and install the Modal client into it (the
    runtime-mounted client deps do not land on these images' sys.path).
    """
    return (
        modal.Image.from_aws_ecr(
            f"{REGISTRY}/{repo}:{tag}", secret=ecr_secret, add_python="3.12"
        )
        .entrypoint([])
        .pip_install(f"modal=={modal.__version__}")
    )


proxy_image = _vendor_image(
    "self-hosted-streaming-license-and-usage-proxy", PROXY_TAG
).env(
    {
        "HTTP_PORT": str(PROXY_PORT),
        "LOGGING_LEVEL": "INFO",
        "USE_STRUCTURED_LOGGING": "False",
        "LICENSE_FILE_PATH": LICENSE_PATH,
        "SYNC_MODEL": SYNC_MODEL,
    }
)
sync_image = _vendor_image("self-hosted-sync-asr-3", MODEL["tag"]).env(
    {"SYNC_MODEL": SYNC_MODEL}
)


# Set by each @modal.exit stop() so the fate-share reaper can tell an intentional
# teardown from an unexpected vendor exit (one service per container).
_stopping = threading.Event()


def _launch(argv: list[str], env: dict[str, str]) -> subprocess.Popen:
    """Start a vendor binary and fate-share it with the container.

    A bare Popen leaves the container 'up' if the binary later exits, so Modal
    keeps routing to a process that is gone. The watcher exits the container on
    the binary's death, turning a silent black hole into a normal replacement.
    """
    proc = subprocess.Popen(argv, env={**os.environ, **env})

    def _reap() -> None:
        proc.wait()
        # An exit while we are not intentionally stopping means the vendor
        # process died on its own; fail so Modal replaces the container. A clean
        # @modal.exit teardown sets _stopping first, so stay quiet and let the
        # exit handler finish (the container then exits 0).
        if not _stopping.is_set():
            os._exit(proc.returncode if (proc.returncode or 0) > 0 else 1)

    threading.Thread(target=_reap, daemon=True).start()
    return proc


def _wait_http_ok(url: str, timeout_s: int) -> None:
    import time
    import urllib.request

    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
                last = f"HTTP {resp.status}"
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)
        time.sleep(3)
    raise RuntimeError(f"{url} not ready after {timeout_s}s (last: {last})")


# The proxy is a web-server class rather than a Modal Server: it is a small CPU
# service whose only callers are the sync containers, and a web function can
# scale to zero (PROXY_MIN_CONTAINERS=0) while a Server answers 503 when idle.
# Called server-side by sync_api, which cannot attach Modal auth headers to its
# requests, so the endpoint stays public (web_server's default). Its URL is
# unguessable but public; see README "Authentication".
@app.cls(
    image=proxy_image,
    min_containers=PROXY_MIN_CONTAINERS,
    scaledown_window=300,
    startup_timeout=180,
    secrets=[license_secret],
)
@modal.concurrent(max_inputs=100)  # one container serves many usage POSTs
class LicenseProxy:
    @modal.web_server(port=PROXY_PORT, startup_timeout=180)
    def start_server(self) -> None:
        # Compose bind-mounts license.jwt; Modal has no bind mounts, so the JWT
        # arrives as a secret and is written to disk at startup. Accept either
        # key name so the same secret works across tooling.
        token = os.environ.get("AAI_LICENSE_JWT") or os.environ["LICENSE_JWT"]
        with open(LICENSE_PATH, "w") as fh:
            fh.write(token.strip())
        # Usage-billed licenses: add USAGE_TRACKING_API_KEY to the aai-license
        # secret and it reaches the proxy here through the environment. Nothing
        # else to change.
        self.proc = _launch([PROXY_BIN], {})
        _wait_http_ok(f"http://localhost:{PROXY_PORT}/health", 60)

    @modal.exit()
    def stop(self) -> None:
        # The proxy has no shutdown hook of its own: usage still queued in
        # memory at this point is lost, which is why usage-billed deployments
        # keep PROXY_MIN_CONTAINERS >= 1.
        _stopping.set()
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=25)
        except subprocess.TimeoutExpired:
            self.proc.kill()


@app.server(
    image=sync_image,
    gpu="L40S",
    cpu=8,  # the boot-time compile runs one worker per CPU, up to 8
    memory=MODEL["memory"],
    port=SYNC_PORT,
    unauthenticated=not REQUIRE_MODAL_AUTH,
    # Scale-out signal: concurrent in-flight /transcribe requests (GPU-bound).
    # Start conservative and tune against bench/harness.py on your hardware.
    target_concurrency=8,
    min_containers=1,  # ~10-25 min cold start; keep one warm (503 while cold)
    max_containers=4,
    scaledown_window=300,
    startup_timeout=3600,  # weights load, compile + CUDA-graph capture
    exit_grace_period=60,  # requests are short (INFERENCE_TIMEOUT_SECONDS below)
    secrets=[license_secret],
)
class SyncApi:
    @modal.enter()
    def start(self) -> None:
        # LicenseProxy is a class with a web_server method, so its URL comes from
        # the web endpoint on the bound method (Server.from_name would not
        # resolve it).
        proxy_url = (
            os.environ.get("PROXY_ENDPOINT")
            or modal.Cls.from_name(APP_NAME, "LicenseProxy")().start_server.get_web_url()
        ).rstrip("/")
        print(f"[startup] proxy={proxy_url} require_auth={REQUIRE_MODAL_AUTH}", flush=True)

        self.proc = _launch(
            [MODEL["start"]],
            {
                **MODEL["env"],
                "HTTP_PORT": str(SYNC_PORT),
                "AAI_ENV": "production",
                "LOGGING_LEVEL": "INFO",
                "USE_STRUCTURED_LOGGING": "False",
                "GPU_MONITORING_ENABLED": "False",
                "LICENSE_AND_USAGE_PROXY_ENDPOINT": proxy_url,
                # Audio limits: customer-overridable via the aai-license secret
                # (or any Server env). User value wins; the compose defaults are
                # only the fallback. See "Audio limits" in ../docker/README.md before
                # you raise MAX_AUDIO_DURATION_MS.
                "MAX_AUDIO_DURATION_MS": os.environ.get(
                    "MAX_AUDIO_DURATION_MS", MODEL["max_audio_duration_ms"]
                ),
                "MIN_AUDIO_DURATION_MS": os.environ.get("MIN_AUDIO_DURATION_MS", "80"),
                "MAX_REQUEST_BYTES": os.environ.get("MAX_REQUEST_BYTES", "268435456"),
                "INFERENCE_TIMEOUT_SECONDS": os.environ.get(
                    "INFERENCE_TIMEOUT_SECONDS", MODEL["inference_timeout_seconds"]
                ),
            },
        )
        _wait_http_ok(f"http://localhost:{SYNC_PORT}/readyz", 3540)

    @modal.exit()
    def stop(self) -> None:
        _stopping.set()
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(timeout=50)
        except subprocess.TimeoutExpired:
            self.proc.kill()
