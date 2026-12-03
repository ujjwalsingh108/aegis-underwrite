"""
Defines the Modal container environment, installs CUDA drivers, PyTorch,
and vLLM, and sets up network volumes.

Modal application definition and container environment configuration for GPU
accelerated serverless workloads. All ML inference is strictly constrained to GPUs.
"""

import modal
from modal import asgi_app

from src.common.config import settings

app_volume = modal.Volume.from_name(settings.modal_volume_name, create_if_missing=True)

# 1. Ultra-Lean Image for Web Gateways
gateway_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "fastapi==0.112.2",
        "starlette==0.38.2",
        "pydantic>=2.7.0",
        "pydantic-settings>=2.2.0",
        "python-multipart==0.0.9",  # REQUIRED for FastAPI UploadFile (PDFs)
        "pypdf>=4.2.0",             # /underwrite/document text extraction
        "pdfplumber>=0.11.0",       # /underwrite/document table extraction
        "asyncpg==0.30.0",          # PostgreSQL decision ledger (DATABASE_URL)
        "httpx>=0.27.0",            # External sanctions and PEP screening
        "boto3>=1.35.0",            # Private Neon Object Storage
        "Pillow>=10.3.0",            # Image validation and page rendering
        "pypdfium2>=4.30.0",        # PDF pages to images for Qwen2-VL
    )
    .add_local_python_source("src")
)

# 2. Heavy ML Image strictly for GPU Inference Workers
gpu_image = (
    modal.Image.debian_slim(python_version="3.11")
    .pip_install(
        "vllm==0.8.5.post1",
        "torch==2.6.0",
        "transformers>=4.51.1,<4.54.0",
        "accelerate>=0.33.0",
        "peft>=0.10.0",
        "datasets>=2.18.0",
        "pypdf>=4.2.0",
        "pdfplumber>=0.11.0",
        "huggingface_hub>=0.24.0",
        "tensorboard",
        "pydantic>=2.7.0",          
        "pydantic-settings>=2.2.0"  
    )
    # Matching Python 3.11 / PyTorch 2.6 / CUDA 12 FlashAttention wheel.
    .pip_install(
        "https://github.com/Dao-AILab/flash-attention/releases/download/v2.7.4.post1/"
        "flash_attn-2.7.4.post1%2Bcu12torch2.6cxx11abiFALSE-cp311-cp311-linux_x86_64.whl"
    )
    # vLLM's V1 engine core runs in a child process. With the default "fork" it fails with
    # "Cannot re-initialize CUDA in forked subprocess" once CUDA was touched in the parent
    # (seen live in VisionDocumentExtractor). "spawn" starts a clean process instead.
    .env({"VLLM_WORKER_MULTIPROC_METHOD": "spawn"})
    # Model settings read inside the GPU containers, copied from the deploying machine's .env so
    # that .env controls them. GPU containers deliberately get no aegis-app-config: with
    # ENVIRONMENT=production, settings validation would demand API keys and DATABASE_URL there.
    .env({
        "BASE_MODEL_NAME": settings.base_model_name,
        "VISION_MODEL_NAME": settings.vision_model_name,
        "LORA_OUTPUT_DIR": settings.lora_output_dir,
        "MAX_DOCUMENT_PAGES": str(settings.max_document_pages),
    })
    .add_local_python_source("src")
)

app = modal.App(name=settings.app_name)

# Non-secret runtime settings (ENVIRONMENT, ALLOWED_ORIGINS, limits, timeouts, policy thresholds)
# for the gateway and cleanup job. Recreate it from .env after edits, then redeploy.
app_config_secret = modal.Secret.from_name("aegis-app-config", required_keys=["ENVIRONMENT"])

def _document_storage_secrets() -> list[modal.Secret]:
    """Attach `aegis-document-storage` when it exists.

    Without it the gateway still serves cases and decisions; document uploads return 503 and the
    cleanup job removes snapshots while reporting document cleanup failures.
      modal secret create aegis-document-storage NEON_STORAGE_BUCKET=... AWS_ENDPOINT_URL_S3=... \
        AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... AWS_REGION=...
    then redeploy.
    """
    secret = modal.Secret.from_name(
        "aegis-document-storage",
        required_keys=[
            "NEON_STORAGE_BUCKET",
            "AWS_ENDPOINT_URL_S3",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_REGION",
        ],
    )
    if modal.is_local():  # only the deploying machine decides what gets attached
        try:
            secret.hydrate()
        except modal.exception.NotFoundError:
            print("WARNING: Modal secret 'aegis-document-storage' not found; "
                  "deploying without document storage (uploads will return 503).")
            return []
    return [secret]


document_storage_secrets = _document_storage_secrets()


def _outbox_webhook_secrets() -> list[modal.Secret]:
    secret = modal.Secret.from_name(
        "aegis-outbox-webhook",
        required_keys=["OUTBOX_WEBHOOK_URL"],
    )
    if modal.is_local():
        try:
            secret.hydrate()
        except modal.exception.NotFoundError:
            return []
    return [secret]


outbox_webhook_secrets = _outbox_webhook_secrets()


@app.function(
    image=gateway_image,
    # The gateway needs no model weights; it only calls the GPU class remotely.
    secrets=[
        app_config_secret,
        modal.Secret.from_name("underwriting_hf_token"),
        modal.Secret.from_name("aegis-rbac-keys"),
        # Managed PostgreSQL for the decision ledger. Create it once with:
        #   modal secret create aegis-database DATABASE_URL='postgresql://...?sslmode=require'
        # The decision ledger is PostgreSQL only (Neon); the gateway refuses to start without it.
        modal.Secret.from_name("aegis-database", required_keys=["DATABASE_URL"]),
        *document_storage_secrets,
    ],
    # Uploads wait for the vision worker (VISION_TIMEOUT_SECONDS, 540 s) and evaluation for the
    # LLM (LLM_TIMEOUT_SECONDS, 300 s), including GPU cold starts. Modal's 300 s default killed
    # cold-start uploads before the app's own timeout could return a clean 504.
    timeout=900,
)
@asgi_app()
def web_endpoint():
    from src.api.main import app as fastapi_app
    return fastapi_app


@app.function(
    image=gateway_image,
    schedule=modal.Cron("0 2 * * *"),
    secrets=[
        app_config_secret,
        # Not used by the job, but settings validation in staging/production requires real keys.
        modal.Secret.from_name("aegis-rbac-keys"),
        modal.Secret.from_name("aegis-database", required_keys=["DATABASE_URL"]),
        *document_storage_secrets,
    ],
    timeout=3600,
    memory=1024,
)
def cleanup_expired_documents():
    """Reconcile expired metadata and private source objects after their retention period."""
    import asyncio
    from datetime import datetime, timezone

    from src.engine.decision_store import create_decision_store
    from src.vision.document_service import DocumentService, create_document_storage

    async def run_cleanup() -> dict:
        store = create_decision_store()
        await store.aopen()
        try:
            storage = create_document_storage()
            cutoff = datetime.now(timezone.utc)
            retention = await DocumentService.cleanup_expired_artifacts(
                store, storage, now=cutoff
            )
            orphans = await DocumentService.reconcile_orphan_objects(
                store, storage, grace_period_minutes=60, now=cutoff
            )
            return {
                "snapshots_deleted": retention.snapshots_deleted,
                "documents_deleted": retention.documents_deleted,
                "objects_deleted": retention.objects_deleted + orphans.objects_deleted,
                "orphans_deleted": orphans.orphans_deleted,
                "failed_items": retention.failed_items + orphans.failed_items,
            }
        finally:
            await store.aclose()

    report = asyncio.run(run_cleanup())
    print(
        {
            "event": "document_retention_cleanup_complete",
            **report,
            "ran_at": datetime.now(timezone.utc).isoformat(),
        }
    )


@app.function(
    image=gateway_image,
    schedule=modal.Cron("*/1 * * * *"),
    secrets=[
        app_config_secret,
        modal.Secret.from_name("aegis-rbac-keys"),
        modal.Secret.from_name("aegis-database", required_keys=["DATABASE_URL"]),
        *outbox_webhook_secrets,
    ],
    timeout=300,
    memory=512,
)
def dispatch_outbox_events():
    """Deliver committed outbox records; the database claim commits before sink I/O."""
    import asyncio
    from datetime import datetime, timezone

    from src.engine.decision_store import create_decision_store
    from src.engine.outbox import OutboxDispatcher, create_outbox_sink

    async def dispatch() -> dict[str, int]:
        store = create_decision_store()
        await store.aopen()
        try:
            return await OutboxDispatcher(store, create_outbox_sink()).dispatch_due(
                now=datetime.now(timezone.utc)
            )
        finally:
            await store.aclose()

    result = asyncio.run(dispatch())
    print({"event": "outbox_dispatch_complete", **result})
