# ArchiteX AI

**An AI-Powered Software Engineering Intelligence Platform for Repository-Level Technical Debt Analysis and Safe Code Repair.**

ArchiteX ingests Python repositories (via `.zip` upload or Git URL), parses source files with Python's Abstract Syntax Tree (`ast`), constructs an interactive Software Knowledge Graph, detects and scores technical debt across Low/Medium/High severities, routes AI reasoning across multiple LLM providers with deterministic offline fallback, generates dependency-aware repair plans (`M5`) and test-validated automatic patches (`M6`), and records every change in an immutable SQLite audit ledger with conflict-checked rollback (`M7`).

---

## Project Team

* **Authors:** Nishtha Gupta (`240562`), Prateek Garg (`240588`), Rayna Manchanda (`240601`)
* **Faculty Mentor:** Dr. Meenakshi Malik (Professor, Department of Computer Science Engineering)
* **Institution:** School of Engineering and Technology, BML Munjal University, Gurugram

---

## Architecture & Modules (`M1`–`M7`)

| Module | Name | Core Responsibility |
| :--- | :--- | :--- |
| **M1** | **Codebase Ingestion & Workspace Manager** | Accepts `.zip` uploads and Git URLs, filters irrelevant folders (`.git`, `venv`, `node_modules`, `__pycache__`), validates Python syntax, and manages isolated workspaces. |
| **M2** | **Knowledge Graph Builder & Codebase Explainer** | Parses Python files via AST into nodes (files, classes, functions) and edges (imports, calls, inheritance), visualizes them in React Flow, generates architectural summaries/onboarding docs, and powers grounded codebase Q&A. |
| **M3** | **Bug & Technical Debt Analyzer** | Detects security flaws, runtime bugs, circular import cycles, excessive cyclomatic complexity, God classes, deep nesting, code clones, and style smells; computes blast radius and assigns `Low` / `Medium` / `High` severity. |
| **M4** | **Multi-Model AI Router** | Ranks and routes tasks across OpenAI, Google Gemini, Anthropic Claude, OpenRouter, and a deterministic offline fallback (`architex-local-engine`) with cooldown tracking and automatic failover. |
| **M5** | **Medium/High-Severity Repair Planner** | Produces ordered, dependency-aware remediation plans showing affected downstream modules, execution phases, and pre-change contract checks for human-reviewed repair. |
| **M6** | **Low-Severity Automatic Repair Engine** | Applies targeted AST/token fixes for approved Low-severity issues and gates persistence on syntax parsing (`ast.parse`), compilation (`py_compile`/`compileall`), and `pytest` checks. |
| **M7** | **Change History, Attribution & Rollback** | Stores file snapshots and SHA-256 hashes in SQLite, attributes edits (`AI` vs. `User`), and executes issue-specific rollbacks with HTTP `409` conflict detection if intervening edits touched the file. |

---

## Tech Stack

* **Backend:** FastAPI, Uvicorn, Pydantic, Python `ast`, SQLite3, Pytest
* **AI Orchestration:** LiteLLM + Tenacity (supports OpenAI GPT-4o / GPT-4o Mini, Google Gemini 1.5 Pro / Flash / 2.5 Flash, Anthropic Claude 3.5 Sonnet / 3 Haiku, OpenRouter, plus `architex-local-engine` deterministic offline mode)
* **Frontend:** React 19, TypeScript 5.7, Vite 6, React Flow (`reactflow`), Axios, Lucide React, Vanilla CSS

---

## File ownership and study guide

The table below turns the ArchiteX architecture (`M1`–`M7`) into a file-by-file study guide. Files that appear across multiple areas are shared integration points; coordinate changes to their data schemas, graph payloads, and API contracts.

| Module / area | File(s) to study | Task and connection to the workflow |
| :--- | :--- | :--- |
| **M1 — Ingestion, scanning & workspaces** | `backend/services/project_scanner.py`, `backend/services/workspace_manager.py` | Implement ZIP safety limits, directory filtering (`IRRELEVANT_DIRS`, `.gitignore`), Git cloning, repository root detection, and isolated workspace creation/download/cleanup. Shared integration point with `ast_parser.py` and `repair_engine.py`. |
| **M2 — AST parsing & Knowledge Graph** | `backend/services/ast_parser.py` | Walk Python ASTs to extract files, classes, functions, call targets, and resolved module imports into React Flow nodes and edges (`GraphPayload`). Feeds directly into `debt_detector.py`, `architecture_explainer.py`, and `ArchitectureCanvas.tsx`. |
| **M2 — Architecture Explainer & Codebase Q&A** | `backend/services/architecture_explainer.py` | Analyze graph dependencies to detect technologies, architectural layers, file responsibilities, and end-to-end data flows; generate onboarding docs and answer grounded user Q&A using `llm_router.py` with deterministic fallback. |
| **M3 — Technical Debt & Severity Engine** | `backend/services/debt_detector.py` | Run the static `ASTCodeAuditor` (`CyclomaticComplexityVisitor`, security rules, runtime bugs, God classes), detect circular import cycles and AST-hashed code clones, classify `Low` / `Medium` / `High` severity, and attach blast-radius context. |
| **M4 — Multi-Model AI Router** | `backend/services/llm_router.py` | Score configured LLM profiles across `balanced`, `cost_optimized`, `speed_optimized`, and `quality_optimized` strategies; track health/cooldowns via `ModelHealthTracker`; handle automatic failover to backup providers or `architex-local-engine`. |
| **M5 — Guided Repair Planning & Validation** | `backend/services/repair_planner.py` | Build dependency-ordered `GuidedRepairPlan` steps for Medium/High issues using topological ordering over upstream/downstream graph edges, and run sandboxed syntax/compilation/`pytest` checks (`validate_repair_with_tests`). |
| **M6 — Gated Automatic Repair Engine** | `backend/services/repair_engine.py`, `docs/MODULE_6_7_IMPLEMENTATION.md` | Apply deterministic/token-safe automatic patches for approved Low-severity issues inside the workspace, verify via `repair_planner.py`, and commit snapshots to `database/ledger.py`. |
| **M7 — Immutable Audit Ledger & Rollback** | `backend/database/ledger.py`, `docs/MODULE_6_7_IMPLEMENTATION.md` | Maintain the SQLite audit log (`ledger.db`) with before/after snapshots, SHA-256 content hashes, and actor attribution (`AI` / `User`); detect overlapping intervening edits (HTTP `409`) before restoring files on rollback. |
| **Backend API Gateway & Configuration** | `backend/main.py`, `backend/requirements.txt`, `backend/.env.example` | Expose FastAPI REST endpoints (`/api/upload-repo`, `/api/clone-repo`, `/api/analyze-debt`, `/api/repair/*`, `/api/ledger/*`, `/api/router/*`, `/api/explain-architecture`, `/api/ask-codebase`), CORS middleware, and environment loading. Shared contract with `frontend/src/lib/api.ts`. |
| **Frontend Shared Types & API Client** | `frontend/src/lib/types.ts`, `frontend/src/lib/api.ts` | Define TypeScript contracts (`GraphPayload`, `DebtFinding`, `GuidedRepairPlan`, `LedgerEntry`, `RouterResponse`) and Axios wrappers matching FastAPI Pydantic models. Shared integration point across all React UI components. |
| **Frontend Core Dashboard & Ingestion UI** | `frontend/src/App.tsx`, `frontend/src/main.tsx`, `frontend/src/index.css`, `frontend/index.html` | Manage application state, ZIP/Git ingestion, linked local folder writes (`showDirectoryPicker`), severity tabs (`High` / `Medium` / `Low`), dark/light theme, and modal/drawer orchestration. |
| **Frontend Graph & Architecture Views** | `frontend/src/components/ArchitectureCanvas.tsx`, `frontend/src/components/ArchNode.tsx`, `frontend/src/components/ArchitectureView.tsx`, `frontend/src/components/OnboardingModal.tsx` | Render the interactive React Flow dependency graph, node inspection details, architectural layer/data-flow overview, and downloadable developer onboarding guide. |
| **Frontend AI Chat, Router & Repair UI** | `frontend/src/components/CodebaseChatDrawer.tsx`, `frontend/src/components/ModelRouterModal.tsx`, `frontend/src/components/ResolutionView.tsx`, `frontend/src/components/MarkdownRenderer.tsx` | Provide grounded repository Q&A drawer with Gemini key setup, interactive multi-model router comparison modal, and step-by-step guided/automatic repair review & verification UI. |
| **Frontend Change History & Rollback UI** | `frontend/src/components/LedgerPanel.tsx`, `frontend/src/components/LedgerHistory.tsx` | Display chronological `AI` / `User` change history, conflict warnings (`409`), verification badges, and one-click issue rollback triggers connected to `/api/ledger/rollback`. |
| **Backend Automated Test Suite** | `backend/tests/test_api_endpoints.py`, `backend/tests/test_project_scanner.py`, `backend/tests/test_workspace_manager.py`, `backend/tests/test_architecture_explainer.py`, `backend/tests/test_repair_engine.py`, `backend/tests/test_ledger_rollback.py` | Verify ingestion limits, workspace isolation, graph/architecture explanation, gated Low-severity auto-repair, SHA-256 conflict detection during rollback, and FastAPI HTTP contracts (`pytest`). |

---

## Project Structure

```text
ArchiteX New Idea/
├── backend/
│   ├── main.py                         # FastAPI application & REST routes
│   ├── requirements.txt                # Python dependencies
│   ├── .env.example                    # Environment variable template
│   ├── database/
│   │   └── ledger.py                   # SQLite snapshot & conflict-checked rollback ledger (M7)
│   ├── services/
│   │   ├── project_scanner.py          # Archive limits, filtering & syntax scan (M1)
│   │   ├── workspace_manager.py        # ZIP/Git workspace lifecycle (M1)
│   │   ├── ast_parser.py               # AST parsing & Knowledge Graph builder (M2)
│   │   ├── architecture_explainer.py   # Architecture overview, onboarding & Q&A (M2)
│   │   ├── debt_detector.py            # Technical debt, clones, cycles & severity (M3)
│   │   ├── llm_router.py               # Multi-model scoring, failover & health tracker (M4)
│   │   ├── repair_planner.py           # Guided repair plans & test validation (M5)
│   │   └── repair_engine.py            # Gated Low-severity automatic repair (M6)
│   └── tests/                          # Pytest test suite
├── frontend/
│   ├── index.html
│   ├── package.json
│   ├── tsconfig.json
│   ├── vite.config.ts
│   └── src/
│       ├── App.tsx                     # Main dashboard & state controller
│       ├── lib/
│       │   ├── api.ts                  # Typed Axios API client
│       │   └── types.ts                # Shared TypeScript interfaces
│       └── components/                 # React Flow graph, Q&A drawer, Router modal, Repair & Ledger UIs
├── docs/
│   └── MODULE_6_7_IMPLEMENTATION.md    # Design notes for M6 auto-repair & M7 ledger rollback
└── README.md
```

---

## Getting Started

### Prerequisites
* **Python 3.10+**
* **Node.js 18+** and **npm**
* **Git** (required only for cloning remote Git repository URLs in M1)

### 1. Backend Setup (FastAPI)

```bash
cd backend
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create your environment configuration from the template:

```bash
cp .env.example .env
```

Edit `backend/.env` and add at least one LLM key (optional — ArchiteX also includes `architex-local-engine` for deterministic offline analysis):

```env
OPENAI_API_KEY=sk-your-openai-key
GEMINI_API_KEY=your-gemini-key
PRIMARY_LLM_MODEL=gpt-4o
FALLBACK_LLM_MODEL=gemini/gemini-2.5-flash
CODEBASE_QA_MODEL=gemini/gemini-2.5-flash
```

Start the backend server on port `8000`:

```bash
uvicorn main:app --reload --port 8000
```

Interactive API docs will be available at `http://localhost:8000/docs`.

### 2. Frontend Setup (React + Vite)

In a new terminal:

```bash
cd frontend
npm install
npm run dev
```

Open **`http://localhost:3000`** in your browser. *(By default, [api.ts](frontend/src/lib/api.ts) connects to `http://localhost:8000`; set `VITE_API_URL` if running the backend on a different host/port.)*

---

## Running Tests

Run the backend test suite with `pytest` from the `backend/` directory:

```bash
cd backend
pytest
```

To verify the frontend TypeScript types and production bundle:

```bash
cd frontend
npm run build
```

---

## Key API Endpoints

| Category | Endpoint | Purpose |
| :--- | :--- | :--- |
| **Health** | `GET /health` | Service liveness check |
| **Ingestion (M1/M2)** | `POST /api/upload-repo` | Ingest a `.zip` repository and return the AST Knowledge Graph |
| **Ingestion (M1/M2)** | `POST /api/clone-repo` | Clone a Git repository URL/branch and build the graph |
| **Workspace** | `GET /api/workspace/{workspace_id}/file` | Read source file contents inside a workspace |
| **Workspace** | `GET /api/workspace/{workspace_id}/download` | Export the updated repository as a `.zip` archive |
| **Workspace** | `DELETE /api/workspace/{workspace_id}` | Remove a temporary workspace |
| **Explainer (M2)** | `POST /api/explain-architecture` | Generate architectural layers, responsibilities & data-flow report |
| **Explainer (M2)** | `POST /api/generate-onboarding` | Generate developer onboarding documentation |
| **Explainer (M2)** | `POST /api/ask-codebase` | Answer grounded natural-language questions over the codebase |
| **Debt Analysis (M3)** | `POST /api/analyze-debt` | Detect bugs/debt, classify severity, and generate repair plans |
| **AI Router (M4)** | `GET /api/llm/status` / `POST /api/llm/gemini-key` | Check active provider connection or save a Gemini API key |
| **AI Router (M4)** | `GET /api/router/models`, `POST /api/router/generate`, `POST /api/router/compare` | List model health/profiles, route completions, or benchmark candidate models |
| **Repair (M5/M6)** | `POST /api/repair/validate-tests` | Run syntax, compilation, and `pytest` verification on proposed code |
| **Repair (M6)** | `POST /api/repair/apply` | Apply gated automatic repair for Low-severity issues |
| **Audit Ledger (M7)** | `GET /api/ledger`, `POST /api/ledger/log`, `POST /api/ledger/rollback` | Inspect change history, record AI/User edits, and run conflict-checked rollback |
