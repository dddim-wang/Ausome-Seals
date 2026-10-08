# Ausome Seals Website

Bilingual company website for **Ausome Seals**, focused on heavy-duty oil seals, water seals, fabric-reinforced seals, split seals, and custom sealing products for steel rolling mills.

## Tech Stack

- Frontend: React + Vite
- Backend: FastAPI + Uvicorn
- Database: PostgreSQL (psycopg 3)
- API: REST endpoints for health check, products, contact inquiry, and chat
- AI: provider-agnostic chat service skeleton with DeepSeek and a local stub provider

## Project Structure

```text
Ausome/
  frontend/
    src/App.jsx
    src/styles.css
    package.json
  backend/
    app/main.py
    app/api/
    app/ai/
    app/models/
    run.py
    requirements.txt
```

## Run Backend

```bash
cd backend
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
# Configure DATABASE_URL in backend/.env before starting the server.
python run.py
```

Backend runs at:

```text
http://localhost:5000
```

Test:

```text
http://localhost:5000/api/health
```

Interactive API documentation:

```text
http://localhost:5000/docs
```

## Minimal Chat API

The chat service supports DeepSeek in production and a local `stub` provider for
offline development and tests. The regular endpoint returns one JSON response.

```http
POST /api/chat
Content-Type: application/json

{
  "conversation_id": "optional-client-conversation-id",
  "messages": [
    {"role": "user", "content": "How do I choose an oil seal?"}
  ]
}
```

For incremental output, send the same payload to `POST /api/chat/stream`. The
response uses Server-Sent Events with `meta`, `delta`, `done`, and `error` events.

Configure the provider in `backend/.env`:

```env
AI_PROVIDER=deepseek
DEEPSEEK_API_KEY=your_deepseek_api_key
DEEPSEEK_MODEL=deepseek-v4-pro
```

The backend separates the public chat API, request/response models, AI service,
and provider implementation so a production provider can be added without
changing the frontend API contract.

## PDF Knowledge Base (RAG)

RAG is enabled by default when `AI_PROVIDER=deepseek`. Knowledge PDFs are grouped by filename:

- `Ausome*.pdf`: Ausome company information, products, specifications, and model questions.
- `Oilseal*.pdf` or `Oilseals*.pdf`: general oil-seal principles, materials, installation, selection, and failure questions.

The service searches `backend/knowledge`, the project-level `knowledge` folder, and then `backend/tests/knowledge`. Override the location when needed:

```env
RAG_ENABLED=true
RAG_KNOWLEDGE_DIR=knowledge
RAG_RESULT_LIMIT=5
RAG_PRELOAD=true
RAG_BUILD_MISSING=false
EMBEDDING_ENABLED=true
EMBEDDING_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
EMBEDDING_CACHE_PATH=.cache/rag-vectors.json
EMBEDDING_MODEL_CACHE_DIR=.cache/fastembed
EMBEDDING_THREADS=2
EMBEDDING_BUILD_MISSING=false
```

The repository includes prebuilt text and vector indexes in `backend/.cache`.
At startup, the backend validates them with content hashes and loads the index before
serving the first RAG request. File modification times do not invalidate the cache.
With `RAG_BUILD_MISSING=false`, a missing or stale index disables RAG quickly instead
of parsing PDFs during application startup or a user request.

Knowledge text is split with the embedding model tokenizer into 112-token
windows with a 24-token overlap. Catalog specification pages also split at row
boundaries so no chunk exceeds the model's 128-token input limit.

After changing a knowledge PDF or the exported website content, rebuild the
committed index:

```bash
cd backend
python prebuild_rag.py
```

This command also downloads the local multilingual embedding model and verifies
the vector index. In Railway, include it after dependency installation in the
backend build command so the model is cached in the deployment image:

```bash
pip install -r requirements.txt && python prebuild_rag.py
```

The OCR Chinese catalog, English catalog, and all localized website copy are
searchable. Website content is exported from the eight language modules into
`backend/knowledge/Ausome_Website_Content.rag.json`.

After changing website copy, refresh and verify that RAG source:

```bash
cd frontend
npm run knowledge:export
npm run knowledge:check
```
## PostgreSQL Record Storage

The backend requires PostgreSQL. Install the backend dependencies and set the
connection string in `backend/.env` (or the backend service's environment):

```env
DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE
```

Use your database provider's SSL settings in the connection URL. Never put this
URL in frontend variables or commit credentials. On Railway, attach a PostgreSQL
service and reference its `DATABASE_URL` from the backend service. The database
service must have persistent storage and backups configured.

On startup, the backend creates the following tables and indexes if missing;
startup fails if the database is not configured or reachable:

| Table | Saved data |
| --- | --- |
| `contact_inquiries` | Name, company, email, message, UTC timestamps, email status (`pending`, `sent`, `failed`) |
| `chat_records` | Conversation ID, submitted message context as JSONB, generated reply, model, UTC timestamps, status (`pending`, `completed`, `failed`, `interrupted`) |

Each chat API request creates one record containing its context snapshot. A
multi-turn conversation therefore has several records with the same conversation
ID; prior messages may appear in multiple snapshots. Client-supplied history is
stored as submitted, separately from the reply generated by the server. No public
history endpoint is exposed, and a conversation ID is not an authenticated user ID.

Inquiries are committed before email sending begins. `sent` means the email
provider accepted the send, not confirmed inbox delivery. Failed email attempts
retain the inquiry. Streaming chat saves partial output on a handled interruption.
An abrupt process crash or database failure can leave a `pending` record; email
delivery and database writes are not a single transaction. Check such records
before retrying email delivery. Submission retries create separate records.

Read records using an authorized PostgreSQL client:

```sql
SELECT id, name, email, message, status, created_at
FROM contact_inquiries ORDER BY created_at DESC LIMIT 100;

SELECT conversation_id, request_messages, assistant_content, status, created_at
FROM chat_records ORDER BY created_at DESC LIMIT 100;
```

Run backend tests with `python -m unittest discover -s tests` from `backend`.
API tests use a mock record store. Set `TEST_DATABASE_URL` to a **dedicated test
database** to additionally run the PostgreSQL round-trip test; it creates tables
and deletes only its own inserted records. Without that variable the database
integration tests are skipped.

### Automatic retention

The backend deletes **chat request records older than 180 days** and **contact
inquiries older than 60 days**, measured from `created_at` using the database's
UTC time. Records exactly at the cutoff are retained until a later pass. Cleanup
runs in the background on backend startup, then every 24 hours after each run.
No Railway cron service or extra environment variable is required. The backend
must be running; if Railway sleeps/stops it, cleanup resumes on the next startup.

Expired records are permanently deleted regardless of status. Recent records
are not deleted due to storage pressure. Cleanup commits in batches of 1,000,
up to 100,000 records per table per run; a larger backlog drains across runs.
A PostgreSQL advisory lock prevents simultaneous cleanup by multiple workers.
Errors are logged and retried on the next scheduled pass without stopping the API.

Standard VACUUM runs on tables that had deletions so future writes can reuse
space. It may not lower Railway's used-disk display. Leave PostgreSQL autovacuum
enabled. Time-based retention does not guarantee that the volume cannot fill
within the retention period.

This policy applies to stored request snapshots: a newer chat snapshot may
contain earlier conversation text. It does not remove delivered emails from
mailboxes or records from existing database backups.

## Contact Form Email

The contact form sends every inquiry to:

```text
support@ausomeseals.com
```

Copy `backend/.env.example` to `backend/.env`, then fill in the Resend sender settings:

```env
CONTACT_TO_EMAIL=support@ausomeseals.com
RESEND_API_KEY=re_your_api_key
RESEND_FROM_EMAIL=Ausome Seals <onboarding@resend.dev>
```

For Railway, Resend is recommended because it sends through HTTPS instead of blocked SMTP ports. If you verify your own domain in Resend, set `RESEND_FROM_EMAIL` to an address on that domain.

## Run Frontend

Open a new terminal:

```bash
cd frontend
npm install
npm run dev
```

Frontend runs at:

```text
http://localhost:5173
```

## Frontend Environment Variable

Create `frontend/.env` if backend is not local:

```env
VITE_API_BASE=http://localhost:5000
```

For Railway or other deployment, set:

```env
VITE_API_BASE=https://your-backend-domain.up.railway.app
```

## Railway Deployment Checklist

If frontend and backend are deployed as separate Railway services, the frontend must use the backend's public domain.

Backend service variables:

```env
CONTACT_TO_EMAIL=support@ausomeseals.com
RESEND_API_KEY=re_your_api_key
RESEND_FROM_EMAIL=Ausome Seals <onboarding@resend.dev>
FRONTEND_ORIGIN=https://your-frontend-domain
```

Frontend service variables:

```env
VITE_API_BASE=https://your-backend-domain.up.railway.app
```

After changing `VITE_API_BASE`, redeploy the frontend service. Vite reads this value during build, so changing it after the build does not update the already-built JavaScript.

Check the backend in a browser:

```text
https://your-backend-domain.up.railway.app/api/health
```

It should return a small JSON response with `"status": "ok"`.

## Production Notes

Before production deployment:

1. Configure Resend or SMTP credentials and a strict FRONTEND_ORIGIN.
2. Use Redis for RATELIMIT_STORAGE_URI when running multiple backend instances.
3. Run the backend tests and frontend production build before deployment.
4. Monitor email delivery, rate-limit events, domain SSL, and Search Console indexing.


## Logo Update

The frontend now includes the official Ausome logo in:

- Header
- Hero section
- Footer

Logo file path:

```text
frontend/src/assets/logo.png
```

Main brand blue used in the UI:

```text
#234F9A
```
"# Ausome-Seals" 
