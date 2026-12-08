"""
api/app.py

The web API layer wrapping supplier_intel's existing pipeline and
query functions for a frontend (e.g. a Netlify-hosted UI) to call over
HTTP. Everything here is a thin wrapper -- no business logic lives in
this file; it all still lives in `pipeline/orchestrator.py` and
`storage/repository.py`, exactly as before this layer existed. This
file's only jobs are: HTTP routing, request validation, auth, and
converting between raw SQLite rows and the Pydantic models in
`api/models.py`.

Auth: every route except `/health` requires a bearer token (see
`api/auth.py`). CORS: configured from `ALLOWED_ORIGINS`, empty by
default -- a browser-based frontend can't call this at all until its
origin is explicitly added.

Long-running operations: `POST /pipeline/jobs` returns immediately
with a job id; the actual pipeline run happens in the background (see
`api/jobs.py`) and the frontend polls `GET /pipeline/jobs/{id}` for
status. A synchronous endpoint that blocked for the several minutes a
full run with capability extraction can take would time out most
HTTP clients and reverse proxies long before it finished.

Running locally:
    uvicorn api.app:app --reload

Running on Railway: see the repository README for the exact start
command and the persistent-volume setup this needs so SQLite survives
redeploys.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pathlib import Path

from api.auth import require_api_token
from api.rfq import router as rfq_router
from api.rfq_workflow import router as rfq_workflow_router
from api.customers import router as customers_router
from api.outreach import router as outreach_router
from api.planning import router as planning_router
from planning.worker import run as run_planning_worker
from outreach.worker import run as run_outreach_worker
from storage.status_repository import StatusRepository, StatusConflict
from pydantic import BaseModel, Field
from api.form_webhook import router as form_webhook_router
from rfq.workspace_worker import run as run_rfq_worker
from customers.inbox_worker import run as run_customer_inbox
from api.jobs import (
    run_batch_job,
    run_collection_job,
    run_companies_house_job,
    run_contacts_job,
    run_discovery_job,
    run_enrichment_job,
    run_factory_facts_job,
    run_pipeline_job,
    run_reverify_job,
    run_set_canonical_name_job,
    run_set_product_keywords_job,
    run_single_company_job,
    run_sourcing_job,
    run_supplier_correction_job,
    run_verification_job,
)
from api.models import (
    BuyerProfileRequest,
    BuyerProfileResponse,
    ClassifySearchInputRequest,
    ClassifySearchInputResponse,
    CollectionJobRequest,
    CommercialSearchResult,
    CompaniesHouseJobRequest,
    ContactsJobRequest,
    DiscoveryJobRequest,
    EnrichmentJobRequest,
    FactoryFactsJobRequest,
    PipelineJobRequest,
    PipelineJobResponse,
    ProcurementOutcomeRequest,
    ProcurementOutcomeResponse,
    PublicPassRequest,
    PublicPassResponse,
    PublicSupplierProfile,
    SingleCompanyEnrichRequest,
    SourcingRunRequest,
    SourcingRunResponse,
    SetCanonicalNameRequest,
    SetProductKeywordsRequest,
    SupplierCorrectionRequest,
    SupplierSearchResult,
    VerificationJobRequest,
)
from config.settings import (
    ALLOWED_ORIGINS,
    CUSTOMER_INBOX_POLL_MINUTES,
    PIPELINE_JOB_STALL_TIMEOUT_SECONDS,
    PIPELINE_JOB_WATCHDOG_INTERVAL_SECONDS,
)
from storage.database import initialise_schema
from storage.repository import SupplierRepository

logger = logging.getLogger(__name__)

_ORPHANED_JOB_REASON = "orphaned by redeploy -- process restarted while this job was still running"
_STALLED_JOB_REASON = (
    f"stalled -- no progress in over {PIPELINE_JOB_STALL_TIMEOUT_SECONDS // 60} minutes, "
    "likely an in-process hang (e.g. a stuck Playwright page or an unreleased lock), "
    "caught by the live watchdog"
)


async def _stalled_job_watchdog() -> None:
    """Background task, started in lifespan below: periodically sweeps
    for a 'running' pipeline_jobs row that's gone stale (see
    SupplierRepository.sweep_stalled_running_jobs's own docstring for
    why this exists as a SEPARATE mechanism from the startup-only
    sweep_orphaned_running_jobs above -- short version: that one can
    only catch a job orphaned by a redeploy, this one catches a job
    that hangs while the same process keeps running, with no restart
    at all). Sleeps first, then checks, on a fixed interval -- runs for
    the lifetime of the process, cancelled on shutdown by lifespan.

    Wrapped in try/except per-iteration so a transient DB hiccup (e.g.
    a momentary SQLITE_BUSY under load) logs and retries next interval
    instead of silently killing this task forever -- an uncaught
    exception in an asyncio.create_task() coroutine doesn't crash the
    process, it just ends the task with nothing to restart it."""
    while True:
        await asyncio.sleep(PIPELINE_JOB_WATCHDOG_INTERVAL_SECONDS)
        try:
            stalled = get_repo().sweep_stalled_running_jobs(
                stale_after_seconds=PIPELINE_JOB_STALL_TIMEOUT_SECONDS, reason=_STALLED_JOB_REASON
            )
            if stalled:
                logger.warning("watchdog: marked %d stalled running job(s) as failed: %s", len(stalled), stalled)
        except Exception:
            logger.exception("watchdog: stalled-job sweep failed, will retry next interval")


@asynccontextmanager
async def lifespan(app: FastAPI):
    initialise_schema()
    # Every job here runs as an in-process BackgroundTasks thread; a
    # redeploy/restart kills it mid-flight with no graceful shutdown
    # hook, and nothing else ever revisits its pipeline_jobs row --
    # without this it stays 'running' forever, indistinguishable from
    # a genuinely slow job still in progress. Real incident: 6 real
    # batch-upload jobs sat 'running' with zero progress for over 24
    # hours across a night of frequent redeploys. Safe to run on every
    # startup, not just after a crash -- any row this finds is
    # unambiguously orphaned, since THIS process hasn't created or
    # resumed any job yet at this point.
    #
    # get_repo() (a plain global-name lookup at call time), not
    # SupplierRepository() directly -- tests monkeypatch api.app.get_repo
    # to point at a temporary test database before triggering this
    # lifespan (via `with TestClient(...)`); calling SupplierRepository()
    # here directly would bypass that entirely and run a real UPDATE
    # against the real default local DB_PATH on every test run,
    # violating this codebase's own "tests never touch the real
    # database" rule. FastAPI's `dependency_overrides` mechanism (used
    # for every *route's* `Depends(get_repo)`) does NOT cover this --
    # lifespan never goes through FastAPI's DI resolution at all.
    orphaned = get_repo().sweep_orphaned_running_jobs(reason=_ORPHANED_JOB_REASON)
    if orphaned:
        logger.warning("startup: marked %d orphaned running job(s) as failed: %s", len(orphaned), orphaned)

    # The startup sweep above only ever catches a job orphaned by THIS
    # restart. This watchdog is the live counterpart, running for as
    # long as the process does, to catch a job that hangs without any
    # restart at all -- see _stalled_job_watchdog's own docstring.
    watchdog_task = asyncio.create_task(_stalled_job_watchdog())
    rfq_worker_task = asyncio.create_task(run_rfq_worker(lambda:get_repo().db_path))
    inbox_task = asyncio.create_task(run_customer_inbox(lambda: get_repo().db_path, CUSTOMER_INBOX_POLL_MINUTES))
    from customers.deal_closer import run as run_deal_closer
    deal_closer_task = asyncio.create_task(run_deal_closer(lambda: get_repo().db_path))
    planning_task = asyncio.create_task(run_planning_worker(lambda: get_repo().db_path))
    outreach_task = asyncio.create_task(run_outreach_worker(lambda: get_repo().db_path))
    try:
        yield
    finally:
        deal_closer_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await deal_closer_task
        planning_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await planning_task
        outreach_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await outreach_task
        inbox_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await inbox_task
        rfq_worker_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await rfq_worker_task
        watchdog_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog_task


app = FastAPI(
    title="Supplier Intelligence API",
    description="Search, verify, and enrich suppliers (IK Eng: house furnishing — kitchens and wardrobes first).",
    version="1.0.0",
    lifespan=lifespan,
)

app.include_router(rfq_workflow_router)
app.include_router(rfq_router)
from api.chat import router as chat_router
app.include_router(chat_router)
app.include_router(form_webhook_router)
from api.whatsapp import router as whatsapp_router
app.include_router(whatsapp_router)
app.include_router(customers_router)
from api.deal_closer import router as deal_closer_router
app.include_router(deal_closer_router)
app.include_router(outreach_router)
from api.always_on import router as always_on_router
app.include_router(always_on_router)
app.include_router(planning_router)
app.mount('/workspace', StaticFiles(directory=Path(__file__).resolve().parents[1] / 'frontend', html=True), name='workspace')

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(dict.fromkeys(ALLOWED_ORIGINS + [x.strip() for x in os.getenv('CHATBOT_ALLOWED_ORIGINS', '').split(',') if x.strip()])),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH"],
    allow_headers=["Authorization", "Content-Type"],
)


def get_repo() -> SupplierRepository:
    return SupplierRepository()


# Status uses the same injectable database path and fail-closed shared auth.
class StatusEdit(BaseModel):
    content_md: str = Field(max_length=204800)
    updated_by: str = Field(min_length=1, max_length=120)
    expected_updated_at: str | None

@app.get('/status/{doc_id}', dependencies=[Depends(require_api_token)])
def read_status(doc_id: str, repo: SupplierRepository = Depends(get_repo)):
    try:
        return StatusRepository(repo.db_path).get(doc_id)
    except KeyError:
        raise HTTPException(404, 'Status document not found') from None

@app.put('/status/{doc_id}', dependencies=[Depends(require_api_token)])
def save_status(doc_id: str, edit: StatusEdit, repo: SupplierRepository = Depends(get_repo)):
    try:
        return StatusRepository(repo.db_path).save(doc_id, **edit.model_dump())
    except StatusConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except ValueError as exc:
        raise HTTPException(413 if '200 KB' in str(exc) else 400, str(exc)) from None

@app.get('/status/{doc_id}/versions', dependencies=[Depends(require_api_token)])
def status_versions(doc_id: str, repo: SupplierRepository = Depends(get_repo)):
    try:
        return StatusRepository(repo.db_path).versions(doc_id)
    except KeyError:
        raise HTTPException(404, 'Status document not found') from None


def _to_search_result(row: Dict[str, Any]) -> SupplierSearchResult:
    """Explicit field-by-field construction, not
    `SupplierSearchResult.model_validate(row)` -- SQLite stores
    booleans as 0/1 integers, and a couple of fields genuinely need
    that coerced rather than trusting Pydantic's own type coercion to
    happen to do the right thing here. See this module's own docstring
    for the reasoning.
    """
    return SupplierSearchResult(
        id=row["id"],
        canonical_name=row["canonical_name"],
        country=row.get("country"),
        domain=row.get("domain"),
        composite_score=row.get("composite_score"),
        evidence_coverage=row.get("evidence_coverage"),
        recommendation=row.get("recommendation"),
        is_manufacturer=(
            bool(row["is_manufacturer"]) if row.get("is_manufacturer") is not None else None
        ),
        primary_email=row.get("primary_email"),
        primary_phone=row.get("primary_phone"),
        contact_form_url=row.get("contact_form_url"),
        linkedin_url=row.get("linkedin_url"),
        factory_photo_verdict=row.get("factory_photo_verdict"),
        facility_address_verified=(
            bool(row["facility_address_verified"])
            if row.get("facility_address_verified") is not None else None
        ),
        year_established=row.get("year_established"),
        alibaba_years=row.get("alibaba_years"),
        matched_capabilities=row.get("matched_capabilities") or [],
        ai_confidence_score=row.get("ai_confidence_score"),
        ai_confidence_assessed_at=_stringify(row.get("ai_confidence_assessed_at")),
        ai_summary=row.get("ai_summary"),
        ai_strengths=row.get("ai_strengths") or [],
        ai_risks=row.get("ai_risks") or [],
        ai_suitable_customer_types=row.get("ai_suitable_customer_types") or [],
        collection_status=row.get("collection_status"),
        sourcing_oem_odm_notes=row.get("sourcing_oem_odm_notes"),
        sourcing_factory_notes=row.get("sourcing_factory_notes"),
        sourcing_engineering_notes=row.get("sourcing_engineering_notes"),
        sourcing_export_notes=row.get("sourcing_export_notes"),
        sourcing_volume_suitability=row.get("sourcing_volume_suitability"),
        sourcing_payment_terms_notes=row.get("sourcing_payment_terms_notes"),
        sourcing_verification_status=row.get("sourcing_verification_status"),
        key_contacts=row.get("key_contacts") or [],
        ai_confidence_breakdown=row.get("ai_confidence_breakdown") or [],
        procurement_recommendation=row.get("procurement_recommendation"),
        procurement_recommendation_reason=row.get("procurement_recommendation_reason"),
        certificate_document_urls=row.get("certificate_document_urls") or [],
        production_lines_notes=row.get("production_lines_notes"),
        machinery_notes=row.get("machinery_notes"),
        factory_ownership=row.get("factory_ownership"),
        factory_facts_verdict=row.get("factory_facts_verdict"),
        confirmed_shipments_uk=row.get("confirmed_shipments_uk") or 0,
        confirmed_shipments_eu=row.get("confirmed_shipments_eu") or 0,
        confirmed_shipments_us=row.get("confirmed_shipments_us") or 0,
        exports_to_uk=bool(row.get("exports_to_uk")),
        exports_to_eu=bool(row.get("exports_to_eu")),
        exports_to_us=bool(row.get("exports_to_us")),
        active_export_countries=row.get("active_export_countries") or [],
        employee_count=row.get("employee_count"),
        factory_size_sqm=row.get("factory_size_sqm"),
    )


def _to_job_response(job: Dict[str, Any]) -> PipelineJobResponse:
    return PipelineJobResponse(
        id=job["id"],
        status=job["status"],
        query=job["query"],
        stats=job.get("stats"),
        progress=job.get("progress"),
        error=job.get("error"),
        created_at=_stringify(job.get("created_at")),
        started_at=_stringify(job.get("started_at")),
        completed_at=_stringify(job.get("completed_at")),
    )


def _stringify(value: Any) -> Optional[str]:
    return str(value) if value is not None else None


@app.get("/health")
def health() -> Dict[str, str]:
    """No auth -- this is what Railway (or any uptime monitor) hits to
    confirm the service is alive. Deliberately reveals nothing about
    configuration or data."""
    return {"status": "ok"}


@app.get("/dashboard/summary", dependencies=[Depends(require_api_token)])
def get_dashboard_summary(repo: SupplierRepository = Depends(get_repo)) -> Dict[str, Any]:
    """Backs frontend/dashboard.html's Dashboard page -- one call
    instead of several. All the actual aggregation lives in
    repo.get_dashboard_summary() (see its own docstring for the
    threshold/trend/bucketing decisions); this route's only job is
    converting `recent_suppliers` from raw SQLite rows to the same
    SupplierSearchResult shape every other supplier-returning endpoint
    uses, via the same _to_search_result this module already relies on
    elsewhere -- no response_model here since the rest of the payload
    (counts, trends, sparkline arrays) isn't a per-supplier shape and
    isn't worth a dedicated Pydantic model yet, same precedent as
    /audit/* below."""
    summary = repo.get_dashboard_summary()
    summary["recent_suppliers"] = [_to_search_result(r) for r in summary["recent_suppliers"]]
    return summary


@app.get(
    "/suppliers/search",
    response_model=List[SupplierSearchResult],
    dependencies=[Depends(require_api_token)],
)
def search_suppliers(
    product: Optional[str] = None,
    identity: Optional[str] = Query(default=None, min_length=1, max_length=200),
    require: List[str] = Query(default=[]),
    manufacturers_only: bool = False,
    verified_only: bool = False,
    country: Optional[str] = None,
    min_score: Optional[int] = None,
    limit: int = 25,
    include_capabilities: bool = False,
    repo: SupplierRepository = Depends(get_repo),
) -> List[SupplierSearchResult]:
    """Thin HTTP wrapper over `search_suppliers_full` -- see that
    method's own docstring for the actual matching semantics
    (`require` is AND, not OR; `country` is exact match, not fuzzy;
    `verified_only` restricts to suppliers with a non-NULL
    ai_confidence_score).

    `search_suppliers_full` only populates `matched_capabilities` when
    `require` is set (it's a byproduct of the capability-filter join,
    not a general-purpose enrichment) -- a plain browse query gets
    `matched_capabilities: []` for every result otherwise. Passing
    `include_capabilities=true` backfills it per result (same
    `repo.get_capabilities(id)` call `GET /suppliers/{id}` already
    makes), for callers that need OEM/engineering/certification
    evidence without narrowing results to a specific required term --
    the Compare/rank UI's reason for existing. Defaults to False so
    the default Search behaviour/cost profile is unchanged.
    """
    try:
        results = repo.search_suppliers_full(
            product_query=product,
            identity_query=identity,
            required_capabilities=require,
            manufacturers_only=manufacturers_only,
            verified_only=verified_only,
            country=country,
            min_score=min_score,
            limit=limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if include_capabilities and not require:
        for row in results:
            row["matched_capabilities"] = repo.get_capabilities(row["id"])
    return [_to_search_result(r) for r in results]


@app.get(
    "/suppliers/{supplier_id}",
    response_model=SupplierSearchResult,
    dependencies=[Depends(require_api_token)],
)
def get_supplier(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo)
) -> SupplierSearchResult:
    supplier = repo.get_supplier(supplier_id)
    if supplier is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    supplier["matched_capabilities"] = repo.get_capabilities(supplier_id)
    return _to_search_result(supplier)


@app.post(
    "/suppliers/rescore",
    dependencies=[Depends(require_api_token)],
)
def rescore_suppliers(repo: SupplierRepository = Depends(get_repo)) -> Dict[str, Any]:
    """The HTTP equivalent of `main.py rescore --all`
    (pipeline.orchestrator.SupplierIntelligencePipeline.run_full_rescore)
    -- re-scores every supplier via verification.scorer.SupplierScorer.
    Pure DB read/write, no external API calls (composite_score is
    computed entirely from fields already stored: product_keywords,
    domain, address, capability findings already on file -- see
    scorer.py's own module docstring), so unlike every paid-integration
    job endpoint above this runs synchronously instead of through the
    pipeline_jobs queue -- same precedent as
    POST /discovery/backfill-product-keywords. Safe to call more than
    once; re-running against an already-scored supplier just reproduces
    the same value unless SCORING_WEIGHTS or the scoring logic itself
    has changed since."""
    from pipeline.orchestrator import SupplierIntelligencePipeline

    pipeline = SupplierIntelligencePipeline(repo=repo)
    return pipeline.run_full_rescore()


@app.post(
    "/pipeline/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_pipeline_job(
    request: PipelineJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Returns 202 Accepted immediately with a job id -- the actual
    run happens in the background. Poll `GET /pipeline/jobs/{id}` for
    status. See this module's own docstring for why this can't be a
    synchronous endpoint.
    """
    job_id = str(uuid.uuid4())
    options = request.model_dump(exclude={"query"})
    repo.create_pipeline_job(job_id=job_id, query=request.query, options=options)
    background_tasks.add_task(run_pipeline_job, job_id, request.query, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/pipeline/enrichment-jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_enrichment_job(
    request: EnrichmentJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /pipeline/jobs, but for the
    standalone enrichment passes (find-websites/extract-capabilities/
    verify-facilities) that run across every existing supplier needing
    them rather than against a fresh search query."""
    job_id = str(uuid.uuid4())
    options = request.model_dump(exclude={"stage"})
    repo.create_pipeline_job(job_id=job_id, query=f"[enrichment] {request.stage}", options=options)
    background_tasks.add_task(run_enrichment_job, job_id, request.stage, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/collection/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_collection_job(
    request: CollectionJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /pipeline/jobs, but for
    collection.collection_service.CollectionService (visits supplier
    websites with a real headless browser, saves HTML/screenshots/
    extracted contact+product data) -- the HTTP equivalent of
    `main.py collect`."""
    if not request.supplier_id and not request.pending:
        raise HTTPException(status_code=422, detail="Specify either supplier_id or pending.")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    label = f"[collection] supplier #{request.supplier_id}" if request.supplier_id else "[collection] pending batch"
    repo.create_pipeline_job(job_id=job_id, query=label, options=options)
    background_tasks.add_task(run_collection_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/batch/upload",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
async def create_batch_upload_job(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    recover_dead_domains: bool = Form(
        False,
        description="Opt-in: for a row whose domain turns out to be dead/unreachable, search the "
                    "company name once more and validate the top result through the SAME real "
                    "candidate_validator gate (zero special trust). Requires recovery_product_term. "
                    "Real extra SerpAPI+fetch+OpenAI cost per dead row.",
    ),
    recovery_product_term: Optional[str] = Form(
        None,
        description="Required when recover_dead_domains is true -- the product/category term "
                    "candidate_validator's product-term gate checks a recovered candidate's page "
                    "against (a CSV row has no product concept of its own to fall back on).",
    ),
    default_region: Optional[str] = Form(
        None,
        description="ISO 3166-1 alpha-2 fallback (e.g. GB) for phone-number parsing when a "
                    "supplier's own country isn't set yet -- always true for a freshly-created "
                    "supplier, since a national-format phone number (no +44 prefix) can't be "
                    "recognised without a region hint. Same option as main.py batch-upload "
                    "--default-region -- only use this when you KNOW the batch is regionally "
                    "scoped (e.g. a UK-only category); never overrides a real, known country.",
    ),
    product_keywords: Optional[str] = Form(
        None,
        description="Comma-separated category term(s) applied to every row that doesn't have "
                    "its own CSV category/product column, e.g. 'gas cylinder manufacturer'. "
                    "Only ever fills an EMPTY product_keywords -- never overwrites an existing "
                    "value. Same option as main.py batch-upload --product-keywords.",
    ),
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Batch upload -- CSV or .xlsx, dispatched by filename extension
    (see batch.csv_parser.parse_batch_upload_file) -- one job per
    uploaded file, processed row by row through
    batch.batch_service.BatchService (each row going through the exact
    same SupplierMatcher.resolve_and_store() + CollectionService.
    collect() single-company path every other source already uses, see
    that module's own docstring). Poll
    GET /pipeline/jobs/{id} for progress/completion, same as every
    other job type; download results via GET /batch/{id}/export.csv
    once status is 'completed'. The only endpoint in this API that
    accepts a file upload -- read fully into memory before scheduling
    the background task, since an UploadFile's underlying stream isn't
    guaranteed to stay valid past this request's lifecycle."""
    csv_bytes = await file.read()
    if not csv_bytes:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")
    if recover_dead_domains and not recovery_product_term:
        raise HTTPException(
            status_code=422,
            detail="recovery_product_term is required when recover_dead_domains is true.",
        )
    job_id = str(uuid.uuid4())
    repo.create_pipeline_job(
        job_id=job_id, query=f"[batch] {file.filename or 'upload.csv'}",
        options={
            "filename": file.filename,
            "recover_dead_domains": recover_dead_domains,
            "recovery_product_term": recovery_product_term,
            "default_region": default_region,
            "product_keywords": product_keywords,
        },
    )
    background_tasks.add_task(
        run_batch_job, job_id, csv_bytes,
        recover_dead_domains=recover_dead_domains, recovery_product_term=recovery_product_term,
        default_region=default_region, product_keywords=product_keywords, filename=file.filename,
    )
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/companies/enrich",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_single_company_job(
    request: SingleCompanyEnrichRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """One company name or website -- resolves a domain first if needed
    (see api/jobs.py's run_single_company_job), then runs EXACTLY the
    existing batch-upload single-row path (SupplierMatcher.
    resolve_and_store() + CollectionService.collect(), same as
    POST /batch/upload). Same async job/poll pattern as every other job
    endpoint."""
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(
        job_id=job_id, query=f"[single-company] {request.input_text[:60]}", options=options,
    )
    background_tasks.add_task(run_single_company_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/suppliers/{supplier_id}/correct-domain",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_supplier_correction_job(
    supplier_id: int,
    request: SupplierCorrectionRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """The HTTP equivalent of `python main.py correct-supplier
    <supplier_id> --clear-domain` / `--set-domain` -- this codebase's
    production database is a SQLite file on a Railway volume, not
    network-reachable, so an already-deployed bad record (e.g. a
    false-match domain scrapers/company_website_finder.py's own
    corroboration guards later closed) can only be corrected over
    HTTP, through the running service itself. Omit `domain` in the
    request body for the search-based correction; pass it for a
    direct, already-verified set (see SupplierCorrectionRequest's own
    docstring). Same async job/poll pattern as every other job
    endpoint -- see api/jobs.py's run_supplier_correction_job for the
    full flow. 404 if the supplier doesn't exist."""
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(
        job_id=job_id, query=f"[correct-supplier] #{supplier_id}", options=options,
    )
    background_tasks.add_task(run_supplier_correction_job, job_id, supplier_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/suppliers/{supplier_id}/set-product-keywords",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_set_product_keywords_job(
    supplier_id: int,
    request: SetProductKeywordsRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """The HTTP equivalent of `python main.py correct-supplier
    <supplier_id> --set-product-keywords` -- backfills a supplier's
    category tag directly (no search, no re-collection), for the same
    reason correct-domain exists over HTTP at all: this codebase's
    production database is a SQLite file on a Railway volume, not
    network-reachable, so an already-deployed supplier missing this
    field can only be corrected through the running service itself.
    Deliberately narrow: SetProductKeywordsRequest can express ONLY
    product_keywords and a reason -- this is not a generic field-patch
    endpoint, and only ever fills a currently-empty value (see
    batch.supplier_correction.SupplierCorrectionService.
    set_product_keywords's own docstring for the trusted-value guard,
    enforced in the service, not just here). Same async job/poll
    pattern as every other job endpoint -- see api/jobs.py's
    run_set_product_keywords_job for the full flow. 404 if the
    supplier doesn't exist."""
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(
        job_id=job_id, query=f"[set-product-keywords] #{supplier_id}", options=options,
    )
    background_tasks.add_task(run_set_product_keywords_job, job_id, supplier_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/suppliers/{supplier_id}/set-canonical-name",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_set_canonical_name_job(
    supplier_id: int,
    request: SetCanonicalNameRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """The HTTP equivalent of `python main.py correct-supplier
    <supplier_id> --set-canonical-name` -- corrects an already-populated
    canonical_name directly (no search, no re-collection), same reason
    this needs an HTTP path at all as set-product-keywords above.
    Deliberately narrow: SetCanonicalNameRequest can express ONLY
    canonical_name and a reason. Unlike set-product-keywords, this is
    NOT guarded -- it always overwrites, since a name correction is a
    human-directed fix to a value already known to be wrong (see
    batch.supplier_correction.SupplierCorrectionService.
    set_canonical_name's own docstring). Same async job/poll pattern as
    every other job endpoint -- see api/jobs.py's
    run_set_canonical_name_job for the full flow. 404 if the supplier
    doesn't exist."""
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(
        job_id=job_id, query=f"[set-canonical-name] #{supplier_id}", options=options,
    )
    background_tasks.add_task(run_set_canonical_name_job, job_id, supplier_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.get("/batch/{job_id}/export.csv", dependencies=[Depends(require_api_token)])
def export_batch_csv(
    job_id: str, plain: bool = False, repo: SupplierRepository = Depends(get_repo),
) -> PlainTextResponse:
    """Flattens every row of one batch upload to CSV -- original
    spreadsheet columns preserved on the left, see
    batch/csv_exporter.py's own docstring. Works at any job status (a
    still-running batch just exports whatever rows have been written so
    far), not gated on status='completed', so a very long batch can be
    partially reviewed without waiting for the whole thing.

    `plain=true`: primary_phone is written as a plain value instead of
    an Excel-safe formula string (default: Excel-safe, since phone
    numbers otherwise open as scientific notation in Excel)."""
    from batch.csv_exporter import flatten_batch_results

    job = repo.get_pipeline_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Batch job not found")
    rows = repo.get_batch_upload_rows(job_id)
    csv_text = flatten_batch_results(rows, repo=repo, excel_safe_phone=not plain)
    return PlainTextResponse(
        csv_text, media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=batch_{job_id}.csv"},
    )


@app.post(
    "/contacts/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_contacts_job(
    request: ContactsJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /collection/jobs, but for
    verification.contact_finder_service.ContactFinderService (named
    Procurement/Sales/CEO contacts via Apollo.io). A separate, opt-in
    enrichment stage -- never triggered automatically inside a
    Sourcing Agent run."""
    if not request.supplier_id and not request.pending:
        raise HTTPException(status_code=422, detail="Specify either supplier_id or pending.")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    label = f"[contacts] supplier #{request.supplier_id}" if request.supplier_id else "[contacts] pending batch"
    repo.create_pipeline_job(job_id=job_id, query=label, options=options)
    background_tasks.add_task(run_contacts_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/factory-facts/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_factory_facts_job(
    request: FactoryFactsJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /contacts/jobs, but for
    verification.factory_facts_service.FactoryFactsService (production
    lines/machinery/factory-ownership facts extracted from the
    supplier's own website). A separate, opt-in enrichment stage --
    never triggered automatically inside a Sourcing Agent run."""
    if not request.supplier_id and not request.pending:
        raise HTTPException(status_code=422, detail="Specify either supplier_id or pending.")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    label = (
        f"[factory-facts] supplier #{request.supplier_id}"
        if request.supplier_id else "[factory-facts] pending batch"
    )
    repo.create_pipeline_job(job_id=job_id, query=label, options=options)
    background_tasks.add_task(run_factory_facts_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/companies-house/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_companies_house_job(
    request: CompaniesHouseJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """The HTTP equivalent of `main.py verify-uk-company` -- was
    CLI-only until now (see api/models.py's CompaniesHouseJobRequest
    own docstring for why). Single-supplier only, same async job/poll
    pattern as POST /factory-facts/jobs."""
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(job_id=job_id, query=f"[companies-house] supplier #{request.supplier_id}", options=options)
    background_tasks.add_task(run_companies_house_job, job_id, request.supplier_id)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/classify-search-input",
    response_model=ClassifySearchInputResponse,
    dependencies=[Depends(require_api_token)],
)
def classify_search_input_endpoint(request: ClassifySearchInputRequest) -> ClassifySearchInputResponse:
    """Synchronous (not a job/poll pattern) -- see
    api/models.py's ClassifySearchInputRequest own docstring for why.
    One tiny real OpenAI call; never raises (classify_search_input's
    own contract) -- a failure just returns kind=null, which the
    frontend treats as "couldn't tell, ask the buyer directly"."""
    from discovery.input_classifier import classify_search_input

    return ClassifySearchInputResponse(kind=classify_search_input(request.text))


@app.post(
    "/verification/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_verification_job(
    request: VerificationJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /collection/jobs, but for
    verification_ai.verification_service.VerificationService (AI
    cross-check, 0-100 ai_confidence_score, summary/strengths/risks) --
    the HTTP equivalent of `main.py verify-ai`."""
    if not request.supplier_id and not request.pending:
        raise HTTPException(status_code=422, detail="Specify either supplier_id or pending.")
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    label = f"[verification] supplier #{request.supplier_id}" if request.supplier_id else "[verification] pending batch"
    repo.create_pipeline_job(job_id=job_id, query=label, options=options)
    background_tasks.add_task(run_verification_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/discovery/jobs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_discovery_job(
    request: DiscoveryJobRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Same async job/poll pattern as POST /collection/jobs, but for
    discovery.discovery_service.DiscoveryService -- AI-assisted supplier
    discovery, grounded in either real SerpAPI search results or an
    LLM's own knowledge per `request.source` (see
    discovery/discovery_service.py's module docstring for how both
    paths converge on the same real-fetch/content-match validation
    gate). The HTTP equivalent of `main.py discover`."""
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    repo.create_pipeline_job(job_id=job_id, query=f"[discovery] {request.product}", options=options)
    background_tasks.add_task(run_discovery_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.post(
    "/discovery/backfill-product-keywords",
    dependencies=[Depends(require_api_token)],
)
def backfill_discovery_product_keywords(
    repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """One-off repair, safe to call more than once: fills product_keywords
    on suppliers discovery.DiscoveryService created before it started
    recording that field, using pipeline_jobs history to reconstruct the
    product term each was actually discovered for -- never guessed (see
    DiscoveryService.backfill_product_keywords's own docstring). Pure
    DB read/write with no external API calls, so unlike every other job
    endpoint here this runs synchronously instead of through the
    pipeline_jobs queue."""
    from discovery.discovery_service import DiscoveryService

    service = DiscoveryService(repo=repo)
    result = service.backfill_product_keywords()
    return {
        "updated_count": len(result["updated_supplier_ids"]),
        "updated_supplier_ids": result["updated_supplier_ids"],
        "already_had_keywords_count": len(result["already_had_keywords_supplier_ids"]),
        "missing_supplier_count": len(result["missing_supplier_ids"]),
    }


@app.post(
    "/sourcing/runs",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_sourcing_run(
    request: SourcingRunRequest,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """One free-text sourcing brief drives the entire discover -> collect
    -> verify -> qualify loop (see sourcing/sourcing_agent.py). Same
    async job/poll pattern as every other job endpoint -- a run can
    easily take minutes. Poll GET /pipeline/jobs/{id} for live
    incremental progress (examined/qualified/target, via `progress`),
    then GET /sourcing/runs/{run_id} once `stats.run_id` appears in the
    completed job to fetch the qualified suppliers in full."""
    job_id = str(uuid.uuid4())
    options = request.model_dump()
    label = f"[sourcing] {request.brief_text[:60]}"
    repo.create_pipeline_job(job_id=job_id, query=label, options=options)
    background_tasks.add_task(run_sourcing_job, job_id, options)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.get(
    "/sourcing/runs/{run_id}",
    response_model=SourcingRunResponse,
    dependencies=[Depends(require_api_token)],
)
def get_sourcing_run(
    run_id: int, repo: SupplierRepository = Depends(get_repo),
) -> SourcingRunResponse:
    run = repo.get_sourcing_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Sourcing run not found")
    qualified_ids = run.get("qualified_supplier_ids_json") or []
    qualified_suppliers = [_to_search_result(s) for s in repo.list_suppliers(ids=qualified_ids, limit=len(qualified_ids) or 1)]
    return SourcingRunResponse(
        id=run["id"],
        brief_text=run["brief_text"],
        structured_brief=run.get("structured_brief_json"),
        target_count=run["target_count"],
        examined_count=run["examined_count"],
        status=run["status"],
        error_message=run.get("error_message"),
        created_at=_stringify(run.get("created_at")),
        completed_at=_stringify(run.get("completed_at")),
        qualified_suppliers=qualified_suppliers,
    )


@app.get("/sourcing/runs/{run_id}/export.csv", dependencies=[Depends(require_api_token)])
def export_sourcing_run_csv(
    run_id: int, repo: SupplierRepository = Depends(get_repo),
) -> PlainTextResponse:
    """Scoped to exactly the suppliers ONE sourcing run qualified, not
    the whole database -- see storage.repository.SupplierRepository.
    list_suppliers's `ids` filter and reports.generator.
    suppliers_to_sourcing_csv_string's own column set (matching the
    brief's requested output shape), both added specifically for this."""
    from reports.generator import suppliers_to_sourcing_csv_string

    run = repo.get_sourcing_run(run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Sourcing run not found")
    qualified_ids = run.get("qualified_supplier_ids_json") or []
    suppliers = repo.list_suppliers(ids=qualified_ids, limit=len(qualified_ids) or 1)
    csv_text = suppliers_to_sourcing_csv_string(suppliers)
    return PlainTextResponse(
        csv_text, media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=sourcing_run_{run_id}.csv"},
    )


@app.post(
    "/suppliers/{supplier_id}/reverify",
    response_model=PipelineJobResponse,
    status_code=202,
    dependencies=[Depends(require_api_token)],
)
def create_reverify_job(
    supplier_id: int,
    background_tasks: BackgroundTasks,
    repo: SupplierRepository = Depends(get_repo),
) -> PipelineJobResponse:
    """Re-collect then re-verify one already-known supplier -- the HTTP
    equivalent of `main.py reverify --supplier-id`. Genuine changes are
    appended to the supplier's change log (see GET
    /suppliers/{id}/change-log), never silently overwritten."""
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    job_id = str(uuid.uuid4())
    label = f"[reverify] supplier #{supplier_id}"
    repo.create_pipeline_job(job_id=job_id, query=label, options={"supplier_id": supplier_id})
    background_tasks.add_task(run_reverify_job, job_id, supplier_id)
    job = repo.get_pipeline_job(job_id)
    return _to_job_response(job)


@app.get(
    "/suppliers/{supplier_id}/verification-history",
    dependencies=[Depends(require_api_token)],
)
def get_verification_history(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo),
) -> List[Dict[str, Any]]:
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return repo.get_verification_history(supplier_id)


@app.get(
    "/suppliers/{supplier_id}/change-log",
    dependencies=[Depends(require_api_token)],
)
def get_supplier_change_log(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo),
) -> List[Dict[str, Any]]:
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return repo.get_supplier_change_log(supplier_id)


@app.get(
    "/pipeline/jobs/{job_id}",
    response_model=PipelineJobResponse,
    dependencies=[Depends(require_api_token)],
)
def get_pipeline_job(job_id: str, repo: SupplierRepository = Depends(get_repo)) -> PipelineJobResponse:
    job = repo.get_pipeline_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return _to_job_response(job)


def _job_result_supplier_ids(stats: Dict[str, Any]) -> List[int]:
    """Every REAL match a completed Find Suppliers job produced --
    genuinely new rows, duplicates (a duplicate is a real, successful
    validation against an already-existing supplier, not a failure --
    see DiscoveryOutcome.duplicate_supplier_ids's own comment), and
    existing_supplier_ids (discover_to_target()'s Phase 0 zero-cost
    database match, found before any fresh-discovery spend -- same
    "already known" meaning as a duplicate from an export's point of
    view, just found a different way). Deduped: any of these can
    legitimately overlap (see discovery_service.py's own comment on a
    later round merging into a supplier the SAME run already created,
    or already matched in Phase 0). Covers discovery job shapes
    (discover()/discover_to_target(), via new_supplier_ids), the
    single-company enrichment job shape (resolved_supplier_id, always
    exactly one real match either way, new or pre-existing), and the
    sourcing/brief-search job shape (SourcingOutcome.qualified_supplier_ids
    -- a brief search doesn't distinguish new-vs-already-existing
    matches at all, so every qualified id is treated as one flat list,
    same as the job itself already does)."""
    ids = (
        list(stats.get("new_supplier_ids") or [])
        + list(stats.get("duplicate_supplier_ids") or [])
        + list(stats.get("existing_supplier_ids") or [])
    )
    if not ids and stats.get("resolved_supplier_id") is not None:
        ids = [stats["resolved_supplier_id"]]
    if not ids and stats.get("qualified_supplier_ids"):
        ids = list(stats["qualified_supplier_ids"])
    seen: set = set()
    deduped = []
    for supplier_id in ids:
        if supplier_id not in seen:
            seen.add(supplier_id)
            deduped.append(supplier_id)
    return deduped


@app.get("/pipeline/jobs/{job_id}/export.csv", dependencies=[Depends(require_api_token)])
def export_pipeline_job_csv(
    job_id: str, repo: SupplierRepository = Depends(get_repo),
) -> PlainTextResponse:
    """Every real match ONE Find Suppliers run produced (new AND
    duplicate -- see _job_result_supplier_ids), tracker-format CSV --
    same columns/row-order as the category tracker exports
    (build_tracker_export is category-agnostic, takes a raw id list).
    Works for a still-running job too (whatever matches have landed so
    far), same "don't gate on status='completed'" convention
    /batch/{job_id}/export.csv already follows."""
    from batch.tracker_exporter import build_tracker_export

    job = repo.get_pipeline_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    ids = _job_result_supplier_ids(job.get("stats") or {})
    csv_text = build_tracker_export(ids, repo)
    return PlainTextResponse(
        csv_text, media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=find_suppliers_{job_id}.csv"},
    )


@app.get("/pipeline/jobs/{job_id}/export.xlsx", dependencies=[Depends(require_api_token)])
def export_pipeline_job_xlsx(
    job_id: str, repo: SupplierRepository = Depends(get_repo),
) -> Response:
    """Same rows as export_pipeline_job_csv, single-sheet .xlsx (see
    build_simple_tracker_workbook)."""
    from batch.tracker_exporter import build_simple_tracker_workbook

    job = repo.get_pipeline_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    ids = _job_result_supplier_ids(job.get("stats") or {})
    excel_bytes = build_simple_tracker_workbook(ids, repo)
    return Response(
        excel_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=find_suppliers_{job_id}.xlsx"},
    )


@app.get("/pipeline/jobs", response_model=List[PipelineJobResponse], dependencies=[Depends(require_api_token)])
def list_pipeline_jobs(
    limit: int = 50, repo: SupplierRepository = Depends(get_repo)
) -> List[PipelineJobResponse]:
    return [_to_job_response(j) for j in repo.list_pipeline_jobs(limit=limit)]


@app.get("/export/csv", dependencies=[Depends(require_api_token)])
def export_csv(
    recommendation: Optional[str] = None,
    min_score: Optional[int] = None,
    limit: int = 1000,
    repo: SupplierRepository = Depends(get_repo),
) -> PlainTextResponse:
    from reports.generator import suppliers_to_csv_string

    suppliers = repo.list_suppliers(
        recommendation=recommendation, min_composite_score=min_score, limit=limit
    )
    csv_text = suppliers_to_csv_string(suppliers)
    return PlainTextResponse(
        csv_text, media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=suppliers.csv"},
    )


@app.get("/export/excel", dependencies=[Depends(require_api_token)])
def export_excel(
    recommendation: Optional[str] = None,
    min_score: Optional[int] = None,
    limit: int = 1000,
    repo: SupplierRepository = Depends(get_repo),
) -> Response:
    from reports.generator import suppliers_to_excel_bytes

    suppliers = repo.list_suppliers(
        recommendation=recommendation, min_composite_score=min_score, limit=limit
    )
    excel_bytes = suppliers_to_excel_bytes(suppliers)
    return Response(
        excel_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=suppliers.xlsx"},
    )


# ═════════════════════════════════════════════════════
# Buyer profiles + commercial compatibility search
# ═════════════════════════════════════════════════════


def _to_buyer_profile_response(profile: Dict[str, Any]) -> BuyerProfileResponse:
    return BuyerProfileResponse(
        id=profile["id"], name=profile["name"], destination_country=profile.get("destination_country"),
        required_capabilities=profile.get("required_capabilities") or [],
        preferred_incoterm=profile.get("preferred_incoterm"),
        preferred_payment_terms_days=profile.get("preferred_payment_terms_days"),
        min_company_size=profile.get("min_company_size"), target_market=profile.get("target_market"),
        min_export_experience_years=profile.get("min_export_experience_years"),
        manufacturers_only=bool(profile.get("manufacturers_only")),
        created_at=_stringify(profile.get("created_at")),
    )


@app.post(
    "/buyer-profiles", response_model=BuyerProfileResponse, status_code=201,
    dependencies=[Depends(require_api_token)],
)
def create_buyer_profile(
    request: BuyerProfileRequest, repo: SupplierRepository = Depends(get_repo)
) -> BuyerProfileResponse:
    fields = request.model_dump(exclude={"name"})
    try:
        profile_id = repo.create_buyer_profile(name=request.name, **fields)
    except Exception as e:
        raise HTTPException(status_code=409, detail=f"could not create profile: {e}") from e
    return _to_buyer_profile_response(repo.get_buyer_profile(profile_id))


@app.get(
    "/buyer-profiles", response_model=List[BuyerProfileResponse],
    dependencies=[Depends(require_api_token)],
)
def list_buyer_profiles(repo: SupplierRepository = Depends(get_repo)) -> List[BuyerProfileResponse]:
    return [_to_buyer_profile_response(p) for p in repo.list_buyer_profiles()]


@app.get(
    "/buyer-profiles/{profile_id}", response_model=BuyerProfileResponse,
    dependencies=[Depends(require_api_token)],
)
def get_buyer_profile(profile_id: int, repo: SupplierRepository = Depends(get_repo)) -> BuyerProfileResponse:
    profile = repo.get_buyer_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Buyer profile not found")
    return _to_buyer_profile_response(profile)


@app.delete("/buyer-profiles/{profile_id}", status_code=204, dependencies=[Depends(require_api_token)])
def delete_buyer_profile(profile_id: int, repo: SupplierRepository = Depends(get_repo)) -> None:
    if repo.get_buyer_profile(profile_id) is None:
        raise HTTPException(status_code=404, detail="Buyer profile not found")
    repo.delete_buyer_profile(profile_id)


@app.get(
    "/buyer-profiles/{profile_id}/search", response_model=List[CommercialSearchResult],
    dependencies=[Depends(require_api_token)],
)
def search_for_buyer_profile(
    profile_id: int, product: Optional[str] = None, limit: int = 50,
    repo: SupplierRepository = Depends(get_repo),
) -> List[CommercialSearchResult]:
    """The commercial-intelligence search: applies the profile's
    required fields as filters, scores every result against its
    preferred fields, and returns both the existing technical score
    and the new commercial-compatibility score, kept separate. See
    pipeline.buyer_profile_search's own docstring for the reasoning.
    """
    from pipeline.buyer_profile_search import search_suppliers_for_buyer_profile

    profile = repo.get_buyer_profile(profile_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Buyer profile not found")

    results = search_suppliers_for_buyer_profile(repo, profile, product_query=product, limit=limit)
    return [
        CommercialSearchResult(
            id=r["id"], canonical_name=r["canonical_name"], country=r.get("country"), domain=r.get("domain"),
            composite_score=r.get("composite_score"), evidence_coverage=r.get("evidence_coverage"),
            recommendation=r.get("recommendation"),
            is_manufacturer=bool(r["is_manufacturer"]) if r.get("is_manufacturer") is not None else None,
            commercial_compatibility_score=r.get("commercial_compatibility_score"),
            commercial_compatibility=r.get("commercial_compatibility") or {},
        )
        for r in results
    ]


# ═════════════════════════════════════════════════════
# Procurement outcomes (feedback loop) -- API only, no UI, per spec
# ═════════════════════════════════════════════════════


def _to_outcome_response(outcome: Dict[str, Any]) -> ProcurementOutcomeResponse:
    return ProcurementOutcomeResponse(
        id=outcome["id"], supplier_id=outcome["supplier_id"], buyer_profile_id=outcome.get("buyer_profile_id"),
        outcome=outcome["outcome"], notes=outcome.get("notes"), recorded_at=_stringify(outcome.get("recorded_at")),
    )


@app.post(
    "/suppliers/{supplier_id}/procurement-outcomes", response_model=ProcurementOutcomeResponse,
    status_code=201, dependencies=[Depends(require_api_token)],
)
def record_procurement_outcome(
    supplier_id: int, request: ProcurementOutcomeRequest, repo: SupplierRepository = Depends(get_repo),
) -> ProcurementOutcomeResponse:
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    outcome_id = repo.record_procurement_outcome(
        supplier_id=supplier_id, outcome=request.outcome,
        buyer_profile_id=request.buyer_profile_id, notes=request.notes,
    )
    outcome = repo.get_procurement_outcomes(supplier_id=supplier_id, limit=1000)
    return _to_outcome_response(next(o for o in outcome if o["id"] == outcome_id))


@app.get(
    "/suppliers/{supplier_id}/procurement-outcomes", response_model=List[ProcurementOutcomeResponse],
    dependencies=[Depends(require_api_token)],
)
def get_procurement_outcomes(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo)
) -> List[ProcurementOutcomeResponse]:
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return [_to_outcome_response(o) for o in repo.get_procurement_outcomes(supplier_id=supplier_id)]


# ═════════════════════════════════════════════════════
# Audit (Stage 1 -- read-only evidence view, frontend/index.html's
# "Audit" tab). Backed entirely by batch/category_roster.py and
# batch/tracker_exporter.py's own evidence-assembly logic -- no new
# business logic lives here, same "thin HTTP wrapper" discipline this
# whole file follows (see module docstring). No response_model
# declared for the dict-shaped routes, matching the existing precedent
# at backfill_discovery_product_keywords -- the evidence bundle's
# shape is still settling (Stage 2 will extend it) and isn't worth a
# a full Pydantic model yet.
# ═════════════════════════════════════════════════════


@app.get("/audit/categories", dependencies=[Depends(require_api_token)])
def list_audit_categories() -> Dict[str, Any]:
    from batch.category_roster import CATEGORY_ROSTERS, roster_dir_for_category

    return {
        "categories": [
            {"name": name, "available": roster_dir_for_category(name) is not None}
            for name in CATEGORY_ROSTERS
        ]
    }


@app.get("/audit/suppliers", dependencies=[Depends(require_api_token)])
def list_audit_suppliers(
    category: str, repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """Confirmed suppliers for `category`, sorted by evidence
    completeness (most review-ready first) -- the exact same
    evidence_score/Sort Key logic build_tracker_export's own row order
    uses, reused via batch.tracker_exporter.evidence_score rather than
    re-derived here. 404 if the category has no roster checked in
    (distinct from "roster exists but currently has zero confirmed
    suppliers," which returns an empty list, not a 404)."""
    from batch.category_roster import resolve_confirmed_suppliers, roster_dir_for_category
    from batch.tracker_exporter import evidence_score

    if roster_dir_for_category(category) is None:
        raise HTTPException(status_code=404, detail=f"No roster checked in for category {category!r}")

    resolution = resolve_confirmed_suppliers(category, repo)
    suppliers = resolution["suppliers"]
    rows = [
        {
            "supplier_id": s["id"],
            "canonical_name": s.get("canonical_name") or "",
            "domain": s.get("domain") or "",
            "country": s.get("country") or "",
            "evidence_score": evidence_score(s),
        }
        for s in suppliers
    ]
    rows.sort(key=lambda r: (-r["evidence_score"], r["canonical_name"].lower()))

    return {
        "category": category,
        "suppliers": rows,
        "drifted_to_excluded": resolution["drifted_to_excluded"],
        "missing": resolution["missing"],
    }


@app.get("/audit/suppliers/{supplier_id}", dependencies=[Depends(require_api_token)])
def get_audit_supplier(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """The full evidence bundle for one supplier -- see
    batch.tracker_exporter.build_supplier_evidence_bundle's own
    docstring for exactly what's included. Purely a read: no LLM call,
    no write, nothing inferred or summarized -- everything in the
    response is already-stored evidence, verbatim."""
    from batch.tracker_exporter import build_supplier_evidence_bundle

    bundle = build_supplier_evidence_bundle(supplier_id, repo)
    if bundle is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    return bundle


@app.put("/audit/suppliers/{supplier_id}/verdicts/{criterion}", dependencies=[Depends(require_api_token)])
def set_audit_verdict(
    supplier_id: int, criterion: str, payload: Dict[str, Any] = Body(...),
    repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """Writes one Audit tab Stage 2 verdict/notes row -- a direct,
    unmodified echo of a human's own selection in the UI, never
    computed or inferred (see storage.repository.SupplierRepository
    .upsert_audit_verdict's own docstring, and CLAUDE.md standing rule
    2). `criterion` is one of 'A'/'B'/'C'/'D'/'Qualified' (verdict, via
    `payload["value"]`) or 'Notes' (free text, via `payload["notes"]`).
    404 if the supplier doesn't exist, 400 for an unrecognised
    criterion or a value outside that criterion's allowed set."""
    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")
    try:
        repo.upsert_audit_verdict(
            supplier_id, criterion, value=payload.get("value"), notes=payload.get("notes"),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return repo.get_audit_verdicts(supplier_id).get(criterion, {})


# ═════════════════════════════════════════════════════
# Monitoring (supplier_snapshots / supplier_monitoring_settings) --
# opt-in, cadence-based re-checking of a small set of free signals. All
# business logic lives in monitoring/monitoring_service.py, same "thin
# HTTP wrapper" discipline as Audit above -- these are plain
# synchronous endpoints, not the async job/poll pattern used for
# genuinely long-running paid stages (Contacts/Collection/Factory
# Facts), since every v1 tracked field is free and a check is fast.
# ═════════════════════════════════════════════════════


@app.post("/monitoring/suppliers/{supplier_id}", dependencies=[Depends(require_api_token)])
def enable_supplier_monitoring(
    supplier_id: int, payload: Dict[str, Any] = Body(...),
    repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """Opt a supplier into recurring monitoring. `payload["cadence"]`
    must be "monthly" or "quarterly". Response includes
    `cost_disclosure` -- the real, current cost of a check
    (monitoring.monitoring_service.MONITORING_COST_DISCLOSURE) -- so
    the frontend can show it at this, the one opt-in moment, per this
    feature's own design: no per-run confirmation after that, since a
    scheduled check has no human present to confirm it."""
    from monitoring.monitoring_service import MONITORING_COST_DISCLOSURE, MonitoringService

    service = MonitoringService(repo=repo)
    try:
        result = service.enable_monitoring(supplier_id, payload.get("cadence", ""))
    except ValueError as e:
        detail = str(e)
        status = 404 if "No supplier" in detail else 400
        raise HTTPException(status_code=status, detail=detail) from e
    result["cost_disclosure"] = MONITORING_COST_DISCLOSURE
    return result


@app.delete("/monitoring/suppliers/{supplier_id}", status_code=204, dependencies=[Depends(require_api_token)])
def disable_supplier_monitoring(supplier_id: int, repo: SupplierRepository = Depends(get_repo)) -> None:
    from monitoring.monitoring_service import MonitoringService

    MonitoringService(repo=repo).disable_monitoring(supplier_id)


@app.get("/monitoring/suppliers/{supplier_id}", dependencies=[Depends(require_api_token)])
def get_supplier_monitoring(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """Current cadence settings, full snapshot history per tracked
    field, and any real diffs -- purely a read, same "verbatim,
    nothing inferred" discipline as GET /audit/suppliers/{id}."""
    from monitoring.monitoring_service import VALID_SNAPSHOT_FIELDS, MonitoringService

    if repo.get_supplier(supplier_id) is None:
        raise HTTPException(status_code=404, detail="Supplier not found")

    service = MonitoringService(repo=repo)
    return {
        "settings": repo.get_monitoring_settings(supplier_id),
        "snapshots": {field: repo.get_snapshots(supplier_id, field_name=field) for field in VALID_SNAPSHOT_FIELDS},
        "diffs": service.diff_all_fields(supplier_id),
    }


@app.post("/monitoring/jobs/run-due", dependencies=[Depends(require_api_token)])
def run_due_monitoring_checks(
    limit: Optional[int] = None, repo: SupplierRepository = Depends(get_repo),
) -> Dict[str, Any]:
    """Processes whatever's currently due (next_check_due_at <= now)
    when invoked. No new in-app scheduler exists (this codebase has no
    cron/Celery beat, only single-instance BackgroundTasks, same
    limitation every other async stage already documents) -- actual
    monthly/quarterly scheduling is an operator concern: a real OS
    cron / Railway scheduled job hitting this endpoint periodically."""
    from monitoring.monitoring_service import MonitoringService

    return MonitoringService(repo=repo).capture_snapshot_pending(limit=limit)


# ─────────────────────────────────────────────────────────────
# Public "Verified" pass -- see sharing/public_pass_service.py for what
# this is and why the public routes below carry no auth dependency.
# Authenticated management routes live under /suppliers/{id}/public-
# pass; the two GET /public/... routes deliberately do NOT depend on
# require_api_token -- they're the whole point of a QR code a stranger
# scans at a trade show with no login of their own.
# ─────────────────────────────────────────────────────────────

@app.post(
    "/suppliers/{supplier_id}/public-pass",
    response_model=PublicPassResponse,
    dependencies=[Depends(require_api_token)],
)
def create_supplier_public_pass(
    supplier_id: int, payload: PublicPassRequest = PublicPassRequest(),
    repo: SupplierRepository = Depends(get_repo),
) -> PublicPassResponse:
    """Generates a pass if this supplier doesn't have one yet, returns
    the existing active one unchanged if it does, or reinstates a
    revoked one (same token) -- see PublicPassService.create_pass's own
    docstring. `regenerate: true` always issues a brand-new token,
    permanently invalidating the old one (and whatever's printed on an
    already-handed-out card)."""
    from sharing.public_pass_service import PublicPassService

    try:
        status = PublicPassService(repo).create_pass(supplier_id, regenerate=payload.regenerate)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return PublicPassResponse(**status)


@app.get(
    "/suppliers/{supplier_id}/public-pass",
    response_model=PublicPassResponse,
    dependencies=[Depends(require_api_token)],
)
def get_supplier_public_pass(
    supplier_id: int, repo: SupplierRepository = Depends(get_repo),
) -> PublicPassResponse:
    """404 if no pass has ever been generated for this supplier -- use
    POST to the same path to create one. Returns the pass even if it's
    currently revoked (public_pass_revoked_at set), so the caller can
    tell "never generated" apart from "revoked" before deciding to
    reinstate or regenerate."""
    from sharing.public_pass_service import PublicPassService

    status = PublicPassService(repo).get_pass_status(supplier_id)
    if status is None:
        raise HTTPException(status_code=404, detail="No public pass has been generated for this supplier")
    return PublicPassResponse(**status)


@app.delete(
    "/suppliers/{supplier_id}/public-pass",
    status_code=204,
    dependencies=[Depends(require_api_token)],
)
def revoke_supplier_public_pass(supplier_id: int, repo: SupplierRepository = Depends(get_repo)) -> None:
    """Suspends the pass (the public page 404s from now on) without
    deleting the token -- a physical card already printed can be
    reinstated later via POST .../public-pass with regenerate left
    false, no reprint needed."""
    from sharing.public_pass_service import PublicPassService

    try:
        PublicPassService(repo).revoke_pass(supplier_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@app.get("/public/suppliers/{token}", response_model=PublicSupplierProfile)
def get_public_supplier_profile(token: str, repo: SupplierRepository = Depends(get_repo)) -> PublicSupplierProfile:
    """No auth -- this is the endpoint a scanned QR code's page
    (frontend/verify.html) calls. 404 for an unknown OR a revoked
    token, identically, so a revoked pass never leaks "this used to
    exist" (see SupplierRepository.get_supplier_by_public_token)."""
    from sharing.public_pass_service import PublicPassService

    profile = PublicPassService(repo).get_public_profile(token)
    if profile is None:
        raise HTTPException(status_code=404, detail="Not found")
    return PublicSupplierProfile(**profile)


@app.get("/public/suppliers/{token}/qr.png")
def get_public_supplier_qr_code(token: str, repo: SupplierRepository = Depends(get_repo)) -> Response:
    """No auth, same reasoning as the profile route above -- the QR
    image just encodes that same public URL, so serving it requires no
    more trust than serving the page it points to. 404s under the same
    condition as the profile route (checked first here) rather than
    generating an image for a token that would itself 404."""
    from sharing.public_pass_service import PublicPassService

    service = PublicPassService(repo)
    if service.get_public_profile(token) is None:
        raise HTTPException(status_code=404, detail="Not found")
    return Response(content=service.generate_qr_png(token), media_type="image/png")

# RFQ routes stay thin; sending and inbox work use the shared job lifecycle.
from api.models import (RFQAgentQuotesRequest, RFQCampaignRequest, RFQDraftRequest, RFQApproveRequest,
                        RFQSendRequest, RFQPollRequest, RFQReplyRequest, RFQFollowupsRequest)
from rfq.rfq_service import RFQService
from api.jobs import run_rfq_job

def _rfq_service():
    from storage.rfq_repository import RFQRepository
    return RFQService(repo=RFQRepository(get_repo().db_path))

def _rfq_call(method, *args, **kwargs):
    try:
        return getattr(_rfq_service(), method)(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

@app.get('/rfq/status', dependencies=[Depends(require_api_token)])
def rfq_status():
    return _rfq_call('status')

@app.post('/rfq/check', dependencies=[Depends(require_api_token)])
def rfq_check():
    """Mailbox logins from this server's own network. Sends nothing, reads nothing."""
    return _rfq_call('check')

@app.post('/rfq/campaigns', dependencies=[Depends(require_api_token)])
def rfq_create(request: RFQCampaignRequest):
    values = request.model_dump()
    options = {k: values.pop(k) for k in ('supplier_ids','query','limit','channels','all_channels')}
    campaign = _rfq_call('create_campaign', **values)
    campaign['drafting'] = _rfq_call('draft_messages', campaign['id'], **options)
    return campaign

@app.get('/rfq/campaigns', dependencies=[Depends(require_api_token)])
def rfq_list():
    return _rfq_service().repo.rows('campaigns')

@app.get('/rfq/campaigns/{campaign_id}', dependencies=[Depends(require_api_token)])
def rfq_show(campaign_id: int):
    return _rfq_call('show', campaign_id)

@app.patch('/rfq/messages/{message_id}', dependencies=[Depends(require_api_token)])
def rfq_edit(message_id: int, request: RFQDraftRequest):
    return _rfq_call('update_draft', message_id, **request.model_dump(exclude_none=True))

@app.post('/rfq/campaigns/{campaign_id}/approve', dependencies=[Depends(require_api_token)])
def rfq_approve(campaign_id: int, request: RFQApproveRequest):
    return _rfq_call('approve', campaign_id, request.message_ids)

def _rfq_job(background_tasks, action, options):
    job_id = str(uuid.uuid4())
    get_repo().create_pipeline_job(job_id=job_id, query=f'[rfq] {action}', options=options)
    background_tasks.add_task(run_rfq_job, job_id, action, options)
    return {'job_id':job_id,'status':'queued'}

@app.post('/rfq/campaigns/{campaign_id}/send', status_code=202, dependencies=[Depends(require_api_token)])
def rfq_send(campaign_id: int, request: RFQSendRequest, background_tasks: BackgroundTasks):
    _rfq_call('show',campaign_id)
    return _rfq_job(background_tasks,'send',{'campaign_id':campaign_id,**request.model_dump()})

@app.post('/rfq/poll', status_code=202, dependencies=[Depends(require_api_token)])
def rfq_poll(request: RFQPollRequest, background_tasks: BackgroundTasks):
    return _rfq_job(background_tasks,'poll',request.model_dump())

@app.post('/rfq/messages/{message_id}/mark-sent', dependencies=[Depends(require_api_token)])
def rfq_mark_sent(message_id: int):
    return _rfq_call('mark_sent',message_id)

@app.get('/rfq/replies/pending', dependencies=[Depends(require_api_token)])
def rfq_pending_replies(limit: int = Query(default=20, ge=1, le=100)):
    """Replies awaiting a Claude Code / Codex read (RFQ_QUOTE_PARSER=agent), or failed OpenAI parses."""
    return _rfq_call('pending_replies', limit)

@app.post('/rfq/replies/{reply_id}/quotes', dependencies=[Depends(require_api_token)])
def rfq_submit_agent_quotes(reply_id: int, request: RFQAgentQuotesRequest):
    """Candidate quotes from an agent session; validated against the reply's own text before storing."""
    return _rfq_call('submit_agent_quotes', reply_id, request.quotes)

@app.post('/rfq/messages/{message_id}/reply', dependencies=[Depends(require_api_token)])
def rfq_reply(message_id: int, request: RFQReplyRequest):
    return _rfq_call('record_manual_reply',message_id,request.text)

@app.post('/rfq/campaigns/{campaign_id}/followups', dependencies=[Depends(require_api_token)])
def rfq_followups(campaign_id: int, request: RFQFollowupsRequest):
    return _rfq_call('draft_followups',campaign_id,request.after_days)

@app.get('/rfq/campaigns/{campaign_id}/compare', dependencies=[Depends(require_api_token)])
def rfq_compare(campaign_id: int):
    return _rfq_call('compare',campaign_id)

from api.closer_v2 import router as closer_v2_router
app.include_router(closer_v2_router)
