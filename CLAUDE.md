# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

AI Brand Automator is a **multi-tenant SaaS platform** for AI-powered brand building, live at **zorven.ai** (GCP Cloud Run, project `zorven-503517` / `us-central1`). Django REST Framework backend + Next.js 15 frontend + 27 Python FastAPI microservices, connected via Kafka event streaming and HTTP callbacks. AI powered by Google Gemini (default `gemini-3.5-flash`, set in `ai_services/services.py`) and Anthropic Claude.

**Social platform integrations** (all 5 complete): LinkedIn, Twitter/X, Facebook, Instagram, Google Business Profile — each with full OAuth, posting, scheduling, media upload, and analytics. Stripe subscriptions: Basic $29 / Pro $79 / Enterprise $199.

## Monorepo Layout

```
ai-brand-automator/              # Django 4.2 backend (DRF, JWT, django-tenants)
ai-brand-automator-frontend/     # Next.js 15 + React 19 + TypeScript + Tailwind v4
pipeline-orchestrator-svc/       # FastAPI — sequential pipeline execution (port 8010)
discovery-agent-svc/             # port 8020
market-research-agent-svc/       # port 8021
competitor-intel-agent-svc/      # port 8022
audience-persona-agent-svc/      # port 8023 (Claude Sonnet 4)
trend-cultural-agent-svc/        # port 8024
voc-agent-svc/                   # port 8025 (Claude Sonnet 4)
intelligence-agent-svc/          # port 8030
brand-positioning-agent-svc/     # port 8031 (Claude Sonnet 4, WF2)
brand-architecture-agent-svc/    # port 8032 (Claude Sonnet 4, WF2)
brand-personality-agent-svc/     # port 8033 (Claude Sonnet 4, WF2)
brand-naming-agent-svc/          # port 8034 (Claude Sonnet 4, WF2)
brand-story-agent-svc/           # port 8035 (Claude Sonnet 4, WF2)
chat-titling-worker/             # port 8040
campaign-architecture-agent-svc/ # port 8041 (Claude Sonnet 4, WF3)
creative-generation-agent-svc/   # port 8042 (Claude Sonnet 4, WF3)
ad-publishing-agent-svc/         # port 8043 (Claude Sonnet 4, WF3)
campaign-optimization-agent-svc/ # port 8044 + Celery Beat (Claude Sonnet 4, WF3)
intelligence-loop-agent-svc/     # port 8045 (WF3.5)
content-agent-service/           # port 8050
social-agent-service/            # port 8060
rag-uploader-agent-service/      # port 8070
brand-equity-calculator-svc/     # port 8090 (Anthropic Claude, public/unauthenticated)
odoo-mcp-server-svc/             # port 8095 (101 tools, RBAC)
odoo-worker-agent-svc/           # port 8100
prompt-optimization-svc/         # port 8110 (MLflow + GEPA)
onboarding-intelligence-agent-svc/ # port 8120 (STT + OCR + Gemini)
vendor/odoo/community/           # Git submodule — Odoo CE 19.0
deployment/                      # Docker Compose, Kong, GCP (has its own CLAUDE.md)
tests/integration/               # Cross-service integration tests (3 phases)
scripts/                         # One-off tooling (skill YAML validation, e2e scripts, prompt seeding)
spike-stt-v2/, spike-ws-gateway/ # Throwaway OIA spikes — not deployed, not in CI
```

Each microservice has its own `CLAUDE.md` — read it before modifying that service. The instruction file closest to the code you're editing wins. `.github/copilot-instructions.md` is unmaintained and out of date (e.g. it still says Gemini 2.0 and 22 services) — don't trust it.

## Build, Run, and Test Commands

### Backend (Django)

```bash
cd ai-brand-automator && source ../.venv/bin/activate

python manage.py runserver 0.0.0.0:8001

pytest -v                                    # All tests
pytest automation/tests/ -v                  # Single app
pytest media_curation/tests/test_views.py -v # Single file
pytest -k "test_my_function" -v              # Single test by name
pytest -m unit                               # Unit tests only
pytest -m property                           # Hypothesis property tests
pytest --cov=. --cov-report=term-missing     # With coverage

black .                                      # Format (must pass before committing) — black==23.12.1, see below
flake8 .                                     # Lint (must pass before committing)
pytest -m "not property"                     # What CI runs (property tests run in a separate job)

# Migrations (NEVER use plain `migrate`)
python manage.py makemigrations
python manage.py migrate_schemas --shared --noinput

# Seed data (idempotent)
python manage.py seed_manifests              # Pipeline manifests
python manage.py seed_metrics                # Analytics MetricDefinitions
python manage.py seed_subscription_plans     # Stripe plans
python manage.py seed_sandbox_recommendations
python manage.py provision_data_stores       # Per-tenant data stores
python manage.py cache_health                # Redis cache health check

# Celery (6 queues: celery, high_priority, low_priority, orchestration, ingestion, curation)
celery -A brand_automator worker -l info
celery -A brand_automator worker -Q orchestration -l info
celery -A brand_automator beat -l info       # Schedule: CELERY_BEAT_SCHEDULE in settings.py (DatabaseScheduler)
```

Beat jobs: `publish_scheduled_posts` (60s), `check_stale_jobs` (5m), `sync_calendars` (3m), `refresh_calendar_tokens` (1h), `reconcile_rollups_task` (02:00 UTC). Kafka consumer tasks are only registered when `KAFKA_CONSUMERS_ENABLED=true`.

**Two Black versions.** The backend pins `black==23.12.1`; the microservices require `black>=24`. They format differently, so running the wrong one produces spurious diffs and fails CI's `black --check`. Use the version pinned in the requirements file of the directory you're working in.

### Frontend (Next.js)

```bash
cd ai-brand-automator-frontend

npm run dev          # Dev server on :3000
npm run build        # Production build (also type checks)
npm run lint         # ESLint
npm test             # Jest (60% coverage threshold)
npm test -- path/to/file.test.tsx   # Single test file
npm run test:e2e     # Playwright end-to-end
npx tsc --noEmit     # TypeScript check only

# Live-stack e2e: need the local docker stack + `npm run dev`; not in CI
E2E_LIVE_STACK=1 npx playwright test e2e/session-select.spec.ts
```

**Jest and ESM.** `jest.setup.js` replaces `react-markdown`, `remark-gfm` and `rehype-highlight` with stand-ins for every suite. A suite that asserts on rendered markdown opts out with `jest.unmock('react-markdown'); jest.unmock('remark-gfm');` (see `ProvenanceCard.test.tsx`). If a new ESM-only package fails to load under Jest, add it to `ESM_PACKAGES` in `jest.config.js`. Frontend property tests use `fast-check` (a dev dependency).

**Live-stack Playwright specs** (`review-display`, `session-select`, `structured-field-edit`) are listed in `playwright.config.ts` only when `E2E_LIVE_STACK` is set, because CI has no backend. They sign in without a password: the spec mints a JWT inside the backend container with `TenantAwareRefreshToken.for_user(user)` and sets `t["active_tenant_id"] = tenant_id`. The server reads the workspace from that claim, not from the `X-Tenant-ID` header. They default to OIA session 6 (`E2E_REVIEW_SESSION` overrides). The local stack uses the **production** Neon DB (see Full Stack), so:
- read-only specs are the default;
- a spec that writes must snapshot the rows it touches and restore them before each test and afterwards (`structured-field-edit.spec.ts` also keeps the snapshot in `$TMPDIR` so a killed run is repaired by the next one);
- it must refuse to run when Kafka is enabled (Django `ONBOARDING_KAFKA_ENABLED`, OIA `OIA_KAFKA_BOOTSTRAP_SERVERS`), because EVT-109 and golden-dataset candidates can't be restored.

### Microservices (all FastAPI + Python 3.12)

```bash
cd <service-dir>
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port <PORT> --reload

pytest tests/ -v                      # All tests
pytest tests/ -m "not integration" -v # Unit only (no Redis/Kafka)
black app/ tests/
```

### Cross-Service Integration Tests

```bash
cd tests/integration
pytest phase1_contracts/ -v      # API contract tests
pytest phase2_domain/ -v         # Domain logic integration
pytest phase3_stress/ -v         # Stress/load tests
```

### Full Stack (Docker Compose)

```bash
cd deployment
docker compose up --build                                     # Core services
docker compose --profile with-kafka up --build                # + Kafka streaming
docker compose --profile with-kafka --profile with-db up      # + Local PostgreSQL
docker compose down -v                                        # Tear down
```

See `deployment/CLAUDE.md` for profiles, port mapping, and CI/CD details.

**Frontend Docker build** requires `output: "standalone"` in `next.config.ts` — without it the `COPY --from=builder /app/.next/standalone` step fails.

**Local stack facts:**
- **The local backend's `DATABASE_URL` is the production Neon DB**, shared with the live `zorven-backend`. Local writes are production writes: test read-only, or snapshot and restore. Copying data out of it needs the owner's OK.
- The backend containers bind-mount `ai-brand-automator/` at `/app`, but run gunicorn **without reload**. After changing Django code, restart the four containers that run it: `docker restart ai-brand-automator-backend ai-brand-automator-backend-ws ai-brand-automator-celery-worker ai-brand-automator-celery-beat`. No other service runs Django code.
- Run one-off Django code with `docker exec ai-brand-automator-backend python manage.py shell -c '...'`.

## Architecture

### Request Flow

```
Browser → Next.js (:3000) → apiClient (JWT auto-refresh) → Kong Gateway (:8000)
  → JWT validation, CORS, rate limiting → Django Backend (:8001) → Serializer → Model → PostgreSQL
```

### Pipeline Flow

```
Django dispatches job → pipeline-orchestrator-svc → sequential execution (Kahn's topological order)
  → WF1: discovery → market-research → competitor-intel → audience-persona → trend-cultural → voc → intelligence
  → WF2: brand-positioning → brand-architecture → brand-personality → brand-naming → brand-story
  → WF3: campaign-architecture → creative-generation → ad-publishing → campaign-optimization
  → WF3.5: intelligence-loop (extracts campaign learnings → RAG)
  → content → social → rag-uploader → odoo-worker
  → Callback → Django AnalysisJob (atomic update) → extract_metrics_task (analytics)
```

When `ORCHESTRATION_KAFKA_ENABLED=false` (default), dispatch is HTTP. When `true`, dispatch goes through `pipeline-trigger-topic`. See `deployment/CLAUDE.md` for the full Kafka topics table.

**Two pipeline modes:**
- **Chat (auto-detect)**: No manifest. `PipelineComposer` uses Gemini function-calling to dynamically compose a pipeline from the node catalog.
- **Pipeline UI (manifest-driven)**: Fixed DAG from `PipelineManifest` (`seed_manifests.py`).

**LangGraph is not used at runtime.** `app/factory/graph_builder.py` still builds a `StateGraph`, but `JobExecutor` bypasses `ainvoke`/`astream` and walks the nodes itself. Don't debug pipeline behaviour through LangGraph.

**Per-node progress**: `JobExecutor` executes nodes sequentially via for-loop, sending `running`/`done` progress callbacks per node. Django's `result_handler.py` updates DB and Redis cache. Frontend polls `/quick-status` every 3s via `usePollingJob`.

**Cancel mechanism**: Sets `cancel:{job_id}` key in Redis (1-hour TTL). Executor checks before each node.

**Dynamic skill loading**: 155 `.md` skill files in `pipeline-orchestrator-svc/skills/`. Skill router resolves and injects relevant skills per-node at execution time.

### Data Pipeline (Hexagonal Architecture)

```
Upload → data_ingestion → Kafka → media_curation → Kafka → rag_index (Vertex AI)
```

Pipeline apps (`data_ingestion/`, `media_curation/`, `rag_index/`) use **Pydantic domain models (NOT Django ORM)**, ABC ports, and concrete adapters. Never import Django ORM in these apps' domain layers.

### The `apps/` Namespace Package

`ai-brand-automator/apps/` holds the Django side of OIA (Onboarding Intelligence Agent). Two apps live here:

| Package | App label | Purpose |
|---------|-----------|---------|
| `apps.onboarding` | **`onboarding_sessions`** | OIA session state, field provenance, consent |
| `apps.integrations` | `integrations` | Calendar connections, Google Calendar OAuth |

**App-label collision warning**: The top-level `onboarding/` owns the label `onboarding`. `apps.onboarding` registers as **`onboarding_sessions`** — use that label for migrations, `apps.get_model()`, and `related_name` targets.

**URL mounting** (`brand_automator/urls.py`): wizard at `path("")`, OIA sessions at `path("onboarding/")`, integrations at `path("integrations/")`.

**Event emission** (`apps/onboarding/events.py`): Only EVT-109 (`onboarding.provenance.reviewed`). Payload carries **no field values** (privacy constraint) — only `field_name`, `action`, `edit_distance`, `classification`. Gated on `ONBOARDING_KAFKA_ENABLED`.

**OIA review (Key Findings) rules:**
- **Session ids are numbers on the wire** but `string` in the frontend types. Anything that reads session JSON must go through `normaliseSession` in `src/lib/onboarding-sessions.ts`, or `===` against a URL param silently fails (#714). Only `id` is normalised; `company` and `questionnaire` are still numbers.
- **`/onboarding?session=<id>&tab=<tab>` is the canonical link.** `OnboardingUnified` resolves it against the sidebar's list (`onSessionsLoaded`, `resolveSelection`). While a meeting records, the URL may not leave the recording session, either by click or by back/forward.
- **`POST /onboarding/provenance/{id}/edit/` validates `final_value`** with `validate_company_field` (`onboarding/serializers.py`): the same rules as a PATCH to `/companies/` (`OnboardingFieldShapesMixin` for the seven JSON fields, the model field's own rules for text). The review card and the wizard share their budget and sales-channel parse/serialise helpers in `src/lib/structured-fields.ts`; keep both callers on it.
- **Review-screen edits write `Company` only for Admins** (#719): the edit endpoint sets `FieldProvenance.final_value` and, when the reviewer is a tenant Admin (the role `PATCH /companies/` needs), the same field on `Company` in one transaction (`_write_reviewed_value`). An Editor's edit stays on the review row, and the written-only contract fields (`signatory_email`, `billing_contact_email`, `registration_number`) are never written. So a reviewed value is not always in the profile.
- **Reviewed values are protected in Django too (PG-06):** `patch_company_fields` (OIA's write path) locks the company row and skips any field whose `Company` row is `EDITED`, `CONFIRMED` or `CONFLICT`, listing them in `protected_fields`.
- **An open `CONFLICT` stays open (#723, #725):** OIA treats it as protected and doesn't raise it again; the run summary names it in `open_conflicts`. The bulk-provenance endpoint never resets it to `PENDING` or changes its values. A `CONFLICT` record for it instead adds the value to `FieldProvenance.conflict_candidates` (up to 5, no duplicates, replaced when a new dispute opens). The review card shows the candidates, and "Use this value" goes through the normal `edit` action with `from_candidate: true` (#728). The server checks that the value really is a current candidate (409 if not), records EVT-109 as `PICK` with distance 0, and sends no golden candidate. A typed edit, even of a candidate's text, is still an `EDIT`.
- **Golden-dataset candidates go out after the edit commits (#733):** `edit` registers `_queue_golden_candidate` with `db_transaction.on_commit`, so a rolled-back edit sends nothing and a broker outage only logs `golden_candidate_not_queued` (never the values). In tests, an edit that should reach the OIA stub must run inside `TestCase.captureOnCommitCallbacks(execute=True)`, because pytest-django's transaction never commits.

### Service-to-Service Authentication

| Header | Direction | Purpose |
|--------|-----------|---------|
| `X-Service-Token` | Django → Orchestrator / Content/Social → Django | Dispatch, cancel, blog/post creation |
| `X-Callback-Token` | Orchestrator → Django | Callback authentication |
| `X-Worker-Token` | Chat Titling Worker → Django | Title update |
| `X-Tenant-ID` | Content/Social/Orchestrator → Django/Odoo MCP | Tenant routing |

Brand Equity Calculator is **public/unauthenticated** — no auth headers.

### Multi-Tenancy

Schema-based via `django-tenants`. All models have a nullable `tenant` FK. The `files` app is the only app in `TENANT_APPS` (per-tenant schemas); everything else runs in the shared (public) schema.

### Microservice Layout Convention

```
{service}/app/
├── api/          # FastAPI routes + Pydantic schemas
├── core/         # Config (Pydantic BaseSettings with env prefix)
├── cache/        # RedisManager
├── logic/        # Business logic
├── messaging/    # Kafka producer/consumer + event schemas
├── services/     # Executor (main entry), API clients
└── main.py       # FastAPI application with lifespan
```

Each service has its own env var prefix (e.g., `DISCOVERY_`, `CONTENT_`, `OIA_`).

## Critical Code Patterns

### Multi-Tenancy Defensive Access (ALWAYS follow this)

```python
from django.db.models import Q
tenant = getattr(request, 'tenant', None)  # NEVER request.tenant directly
if tenant:
    qs = Model.objects.filter(Q(tenant=tenant) | Q(tenant__isnull=True))
else:
    qs = Model.objects.filter(tenant__isnull=True)

obj = Model.objects.create(tenant=getattr(request, 'tenant', None), ...)
```

### Django Models — Always Include

```python
tenant = models.ForeignKey("tenants.Tenant", on_delete=models.CASCADE, null=True, blank=True, related_name="%(class)ss")
created_at = models.DateTimeField(auto_now_add=True)
updated_at = models.DateTimeField(auto_now=True)

def __str__(self):
    return self.name

class Meta:
    ordering = ["-created_at"]
```

Use `UniqueConstraint` (not deprecated `unique_together`).

### Django Tests — Always Set SERVER_NAME

```python
@pytest.fixture
def api_client():
    client = APIClient()
    client.defaults["SERVER_NAME"] = "localhost"
    return client
```

### DRF ViewSet Conventions

```python
class MyViewSet(viewsets.ModelViewSet):
    def get_queryset(self):
        tenant = getattr(self.request, 'tenant', None)
        qs = Model.objects.select_related('company', 'tenant')  # Always select_related on FKs
        if tenant:
            return qs.filter(Q(tenant=tenant) | Q(tenant__isnull=True))
        return qs.filter(tenant__isnull=True)

    def get_serializer_class(self):
        if self.action == 'list':
            return ModelListSerializer          # Action-specific serializers
        return ModelDetailSerializer

    def perform_create(self, serializer):
        serializer.save(tenant=getattr(self.request, 'tenant', None))  # Attach tenant on create
```

For per-action permissions, use `RoleBasedPermissionMixin` (`tenants/permissions.py`) with a `role_permissions` dict that maps actions to `IsTenantViewer` / `IsTenantEditor` / `IsTenantAdmin`.

### Onboarding Wizard

Each wizard step saves with `apiClient.patch('/companies/{id}/')`, never PUT, so it doesn't wipe fields set by other steps. The company id passes between steps through `localStorage`. When the wizard finishes, `generate_onboarding_pdf` builds a PDF with `fpdf2` and Helvetica, which only handles Latin-1. Pass text through `_sanitize()` (`onboarding/views.py`) before writing it. The PDF then goes into the RAG pipeline.

### Orchestration Callbacks — Atomic Updates

```python
with transaction.atomic():
    job = AnalysisJob.objects.select_for_update().get(job_id=job_id)
    job.save(update_fields=update_fields)
```

### Celery Sends From a Request Path

A `.delay()` inside a request blocks that request on Redis, and inside an `atomic` block it also holds the locks. Measured with Redis down (#733):
- A task that stores its result waits about 19 s reconnecting to the result backend, then raises. That rolls back the transaction, and the user gets a 500.
- With `ignore_result=True`, a refused connection fails in about 0.6 s.
- A broker that drops packets (an unreachable Memorystore IP) blocks on the OS connect timeout, for minutes, because the pooled connection has no socket timeout.

For best-effort work, follow `_queue_golden_candidate` in `apps/onboarding/views.py`:
- send from `db_transaction.on_commit`;
- set `ignore_result=True` on the task if nothing reads its result;
- send over a connection with short socket timeouts;
- catch and log every exception.

```python
with app.connection_for_write(
    transport_options={"socket_connect_timeout": 1, "socket_timeout": 1}
) as conn:
    task.apply_async(kwargs=..., connection=conn, retry_policy={"max_retries": 1})
```

Don't set those timeouts in the global broker settings: the worker's long-polling reads would break. `retry=False` doesn't help, because it skips Celery's short retry policy and falls through to kombu's 4 s connect loop. EVT-109/101 (`events.py`), `process` (`dispatch_process`) and `stop` (`trigger_recording_summary`) still send inline.

### Frontend — Route Protection and API Calls

```tsx
'use client';
import { useAuth } from '@/hooks/useAuth';
import { apiClient } from '@/lib/api';  // NEVER raw fetch()

export default function MyPage() {
  useAuth();
  const [hasMounted, setHasMounted] = useState(false);
  useEffect(() => { setHasMounted(true); }, []);
  if (!hasMounted) return <LoadingSpinner />;
}
```

**File uploads**: Use `apiClient.upload()` — it omits the `Content-Type` header so the browser sets the multipart boundary automatically. Never set `Content-Type` manually for multipart requests.

### Frontend Polling (setTimeout, not setInterval)

```tsx
const poll = async () => {
  await fetchJob();
  if (status !== 'completed' && status !== 'failed') {
    timer = setTimeout(poll, intervalMs);
  }
};
```

### Input Validation

Use `sanitize_text_input()`, `sanitize_ai_prompt()`, `validate_file_upload()` from `brand_automator/validators.py`. Validate callback payloads ≤ 1 MB in `CallbackSerializer`.

### File Upload Deduplication

`UniqueConstraint(fields=["tenant", "company", "file_name"])` on `BrandAsset`. Returns HTTP 409. Frontend catches via `DuplicateFileError` from `@/lib/errors.ts`.

## Non-Negotiable Rules

### Backend
- **Env vars**: Always `decouple.config()` with defaults — NEVER `os.environ`
- **Middleware order** (positional — do not reorder):
  1. `CorsMiddleware` (MUST be first)
  2. `DefaultTenantMiddleware` (falls back to public schema)
  3. `SecurityMiddleware`
  4. `WhiteNoiseMiddleware`
  5. …standard Django…
  6. `KongAuthenticationMiddleware` (after `AuthenticationMiddleware`)
  7. `SecurityMiddleware` (custom)
  8. `RequestValidationMiddleware`
  9. `RateLimitMiddleware`
- **MIME types**: Always use explicit MIME maps — Docker containers lack `/etc/mime.types`
- **Encrypted tokens**: OAuth tokens in `_access_token` columns, exposed via `@property` using `encrypt_token()`/`decrypt_token()`
- **Format**: Black (88 char lines) + Flake8
- **Dispatch errors**: 4xx → non-retryable (mark FAILED), 5xx/timeout → retryable (leave QUEUED)
- **SSRF prevention**: External URLs validated against `ALLOWED_URL_PREFIXES`
- **Kong proxy check**: Backend verifies `X-Kong-Proxy: true` header when `KONG_ENABLED=true` — only enable behind Kong
- **DB SSL**: `sslmode=require`, `channel_binding=require` for Neon

### Frontend
- **API calls**: Always `apiClient` from `@/lib/api` — NEVER raw `fetch()`
- **TypeScript**: Strict mode, path alias `@/*` → `./src/*`, never use `any` — use `unknown` and narrow
- **ESLint only** (no Prettier)
- **Components**: Functional only, no class-based React
- **Design system**: "Digital Twilight" dark theme — `glass-card`, `bg-brand-midnight`, `text-brand-electric`, `text-brand-silver`. Icons from `lucide-react`. Charts via `recharts`. See `DESIGN_SYSTEM.md`.

## Key Files

| Purpose | Path |
|---------|------|
| Django settings | `ai-brand-automator/brand_automator/settings.py` |
| URL routing | `ai-brand-automator/brand_automator/urls.py` |
| Middleware (Kong auth) | `ai-brand-automator/brand_automator/middleware.py` |
| Input validators | `ai-brand-automator/brand_automator/validators.py` |
| AI service (Gemini) | `ai-brand-automator/ai_services/services.py` |
| OAuth encryption | `ai-brand-automator/automation/encryption.py` |
| MCP server (23 tools) | `ai-brand-automator/automation/mcp_server.py` |
| Test fixtures | `ai-brand-automator/conftest.py` |
| Celery config + routes | `ai-brand-automator/brand_automator/celery.py` |
| Orchestration dispatch | `ai-brand-automator/orchestration/services.py` |
| Pipeline result handler | `ai-brand-automator/orchestration/result_handler.py` |
| Pipeline manifest seeder | `ai-brand-automator/orchestration/management/commands/seed_manifests.py` |
| Job executor | `pipeline-orchestrator-svc/app/services/job_executor.py` |
| Pipeline composer | `pipeline-orchestrator-svc/app/nodes/internal/pipeline_composer.py` |
| Node registry | `pipeline-orchestrator-svc/app/factory/node_registry.py` |
| Skill loader + router | `pipeline-orchestrator-svc/app/skills/` |
| Analytics extractors | `ai-brand-automator/analytics/extractors/` |
| OIA models + review API | `ai-brand-automator/apps/onboarding/` |
| Auth views (login/register) | `ai-brand-automator/brand_automator/auth_views.py` |
| Frontend API client | `ai-brand-automator-frontend/src/lib/api.ts` |
| Frontend env config | `ai-brand-automator-frontend/src/lib/env.ts` |
| Frontend error types | `ai-brand-automator-frontend/src/lib/errors.ts` |
| Orchestration API (FE) | `ai-brand-automator-frontend/src/lib/orchestration.ts` |
| Orchestration types (FE) | `ai-brand-automator-frontend/src/types/orchestration.ts` |
| Tenant context | `ai-brand-automator-frontend/src/contexts/TenantContext.tsx` |
| Tenant role hook | `ai-brand-automator-frontend/src/hooks/useTenantRole.ts` |
| Job polling hook | `ai-brand-automator-frontend/src/hooks/usePollingJob.ts` |

## Key Environment Variables

```bash
# Backend (.env) — via decouple.config()
SECRET_KEY=<required>                        # Fernet encryption key derived from this
GOOGLE_API_KEY=<gemini-key>                  # Omit for mock mode in tests
STRIPE_SECRET_KEY=<stripe-key>
DATABASE_URL=<neon-postgres-url>
KONG_ENABLED=false                           # true only behind Kong
KAFKA_CONSUMERS_ENABLED=false
ORCHESTRATOR_URL=http://localhost:8010
ORCHESTRATOR_SERVICE_TOKEN=<service-token>
ORCHESTRATOR_CALLBACK_TOKEN=<callback-token>
ORCHESTRATOR_TIMEOUT=30                      # HTTP timeout for dispatch calls (seconds)
BACKEND_URL=http://localhost:8001
WORKER_TOKEN=<worker-token>
ORCHESTRATION_KAFKA_ENABLED=false            # true for Kafka dispatch (vs HTTP)

# Frontend (.env.local)
NEXT_PUBLIC_API_URL=http://localhost:8000     # Auto-detected via env.ts in browser
NEXT_PUBLIC_BRAND_EQUITY_API_URL=http://localhost:8090
```

Production domain: `zorven.ai` → frontend, `api.zorven.ai` → backend. Domain mapping is hardcoded in `src/lib/env.ts`, not via env var.

## Redis Database Allocation

DB 0: Django/Celery, DB 1: Orchestrator, DB 2: Discovery + Prompt Cache + OIA (`oia:v1:` prefix), DB 3: Intelligence, DB 4: Titling, DB 5: Content, DB 6: Social, DB 7: RAG Uploader, DB 8: Brand Equity, DB 9: Odoo MCP, DB 10: Odoo Worker, DB 11–15: Market Research/Competitor/Audience/Trend/VoC, DB 16–26: WF2/WF3/WF3.5/POI services.

Requires `databases 27` in redis.conf. **GCP Memorystore** is capped at 16 databases — services ≥ DB 16 map onto **DB 2** with distinct key prefixes (`bpa:`, `baa:`, `bpv:`, `nta:`, `bsa:`, `caa:`, `cga:`, `adpub:`, `coa:`, `ila:`, `poi:`/`prompt:`). Do not reintroduce indices ≥ 16 in GCP deploy scripts.

## Do Not Modify

- `LICENSE`, `docs/LICENSE.md`, `credentials/`, `db.sqlite3` — proprietary, all rights reserved
- `.github/workflows/ci-cd.yml` — CI pipeline (coordinate with team)
- `deployment/config/kong/` — Kong gateway config
- `vendor/` — Odoo CE submodule
- Existing migration files — never edit, always create new ones

## Modify With Caution

- `brand_automator/settings.py` — middleware order is critical
- `brand_automator/middleware.py` — security-sensitive
- `automation/encryption.py` — changes break existing encrypted OAuth tokens
- `conftest.py` — only add fixtures, never remove

## Git Workflow

Two-tier branching: feature branch → PR into `development_main` (dev tier) → PR/sync merge into `main` (production). CI runs on pushes/PRs to `main`, `develop`, `development_main`, and `bugfixes/**`.

Conventional commits: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`

## Testing Boundaries

- **Kafka**: Mocked at import time via `sys.modules` in `conftest.py`
- **Celery broker in tests**: Celery reads `CELERY_BROKER_URL` and `CELERY_RESULT_BACKEND` from `os.environ` ahead of `app.conf`, so `app.conf.broker_url = ...` is silently ignored. To point a test at a dead broker, set those env vars with `monkeypatch` and drop Celery's cached pools (see the `broker_down` fixture in `apps/onboarding/tests/test_golden_dispatch.py`). Compare the host and port, not `as_uri()`, which masks a configured password as `:**@`.
- **Gemini AI**: Falls back to mock data when `GOOGLE_API_KEY` is absent
- **GCS**: Mocked via `unittest.mock.patch`, but some tests (signed URLs in `onboarding/tests/test_file_browser.py`, `generate_onboarding_pdf` in `onboarding/tests/test_views.py`) still need Application Default Credentials locally. If they fail with "Reauthentication is needed", run `gcloud auth application-default login`; `gcloud auth login` is a separate credential and doesn't fix them.
- **Email**: Redirected to `locmem.EmailBackend` (autouse fixture)
- **Test markers**: `unit`, `integration`, `property`, `hypothesis`, `slow`, `skip_ci`, `gcp`, `asyncio`
- **Test pyramid**: 70% unit / 25% integration / 5% property
