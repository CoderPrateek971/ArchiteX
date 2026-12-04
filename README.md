# ArchiteX AI

**An AI-Powered Software Engineering Intelligence Platform for Repository-Level Technical Debt Analysis and Safe Code Repair.**

ArchiteX ingests Python repositories (via `.zip` upload or Git URL), parses source files with Python's Abstract Syntax Tree (`ast`), constructs an interactive Software Knowledge Graph, detects and scores technical debt across Low/Medium/High severities, routes AI reasoning across multiple LLM providers with deterministic offline fallback, generates dependency-aware repair plans (`M5`) and test-validated automatic patches (`M6`), and records every change in an immutable SQLite audit ledger with conflict-checked rollback (`M7`).

---

## Project Team

* **Authors & Module Ownership:**
  * **Nishtha Gupta (`240562`)** — Modules 1 & 2 (Codebase Ingestion, Knowledge Graph Builder & Codebase Explainer)
  * **Prateek Garg (`240588`)** — Modules 3, 4 & 5 (Bug & Technical Debt Analyzer, Multi-Model AI Router & Guided Repair Planner)
  * **Rayna Manchanda (`240601`)** — Modules 6 & 7 (Low-Severity Automatic Repair Engine & Change History / Rollback Ledger)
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

The table below turns the implementation assignments (**Nishtha: Modules 1–2**, **Prateek: Modules 3–5**, **Rayna: Modules 6–7**) into a file-by-file study guide. **Common files** at the bottom are shared integration points that all three members should study; each common file also contains inline `[Nishtha | ...]`, `[Prateek | ...]`, and `[Rayna | ...]` section comments marking who owns which part.

| Person / area | File(s) to study | Task and connection to the workflow |
| :--- | :--- | :--- |
| **Nishtha — Module 1: Codebase Ingestion** | `backend/services/project_scanner.py`, `backend/services/workspace_manager.py`, `backend/tests/test_project_scanner.py`, `backend/tests/test_workspace_manager.py` | Accept ZIP uploads and Git URLs, enforce size/safety limits, filter irrelevant folders (`IRRELEVANT_DIRS`, `.gitignore`), validate Python files, and manage isolated workspaces (creation, file reads, ZIP export, cleanup). Shared boundary with `ast_parser.py` (M2) and `repair_engine.py` (M6). |
| **Nishtha — Module 2: Knowledge Graph Builder & Codebase Explainer** | `backend/services/ast_parser.py`, `backend/services/architecture_explainer.py`, `backend/tests/test_architecture_explainer.py`, `backend/tests/test_api_endpoints.py` | Parse Python source files with AST into nodes (files, classes, functions) and edges (imports, calls, inheritance) as `GraphPayload`; infer architectural layers, file responsibilities, and data flows; generate onboarding docs and answer grounded codebase questions using Prateek's `llm_router.py` with deterministic fallback. |
| **Nishtha — Module 2: Frontend Visualization & Explainer UI** | `frontend/src/components/ArchitectureCanvas.tsx`, `frontend/src/components/ArchNode.tsx`, `frontend/src/components/ArchitectureView.tsx`, `frontend/src/components/CodebaseChatDrawer.tsx`, `frontend/src/components/OnboardingModal.tsx`, `frontend/src/components/MarkdownRenderer.tsx` | Render the interactive React Flow dependency graph and custom nodes, display architectural layers and data flow, power the "Ask Codebase" Q&A drawer and Gemini key setup, and display/export the Markdown onboarding guide. |
| **Prateek — Module 3: Bug & Technical Debt Analyzer** | `backend/services/debt_detector.py` | Consume `GraphPayload` from Nishtha's M2; run `ASTCodeAuditor` (`CyclomaticComplexityVisitor`, security vulnerabilities, runtime errors, God classes), circular import cycle detection, and AST-hashed code clone detection; assign `Low` / `Medium` / `High` severity, root cause, affected files, and blast radius. |
| **Prateek — Module 4: Multi-Model AI Router** | `backend/services/llm_router.py`, `frontend/src/components/ModelRouterModal.tsx` | Score and route LLM requests across OpenAI, Google Gemini, Anthropic Claude, OpenRouter, and deterministic offline fallback (`architex-local-engine`) by quality, cost, latency, and availability; track cooldowns/failover in `ModelHealthTracker`; expose the interactive router comparison UI. Feeds AI completions to M2, M3, and M5. |
| **Prateek — Module 5: Medium- & High-Severity Repair Planner** | `backend/services/repair_planner.py`, `frontend/src/components/ResolutionView.tsx` | Build ordered, dependency-aware `GuidedRepairPlan` workflows for Medium/High issues using upstream/downstream graph topology, explain proposed changes and risks, let developers review step-by-step patches, and validate changes via syntax, compilation, and `pytest` checks (`validate_repair_with_tests`). |
| **Rayna — Module 6: Low-Severity Automatic Repair Engine** | `backend/services/repair_engine.py`, `backend/tests/test_repair_engine.py`, `docs/MODULE_6_7_IMPLEMENTATION.md` | Automatically apply approved Low-severity AST/token fixes inside Nishtha's workspace, verify every edit through Prateek's `validate_repair_with_tests` (lint/syntax/compile/`pytest`), reject or revert failed patches, and log verified modifications into Module 7's ledger. |
| **Rayna — Module 7: Change History, Attribution & Rollback** | `backend/database/ledger.py`, `backend/tests/test_ledger_rollback.py`, `frontend/src/components/LedgerPanel.tsx`, `frontend/src/components/LedgerHistory.tsx` | Maintain versioned file snapshots and SHA-256 hashes in SQLite (`ledger.db`), distinguish `AI` vs. `User` edits, track repair plans and validations, detect intervening conflicting edits (`409 ConflictError`), and run issue-specific file rollbacks with UI warnings. |
| **Common Files — All Members (Shared Integration Points)** | `backend/main.py`, `frontend/src/App.tsx`, `frontend/src/lib/api.ts`, `frontend/src/lib/types.ts`, `backend/requirements.txt`, `backend/.env.example`, `frontend/src/main.tsx`, `frontend/src/index.css`, `frontend/index.html`, `frontend/package.json`, `frontend/vite.config.ts`, `frontend/tsconfig.json` | **All members must study these shared files** (each core code file has inline person comments):<br>• **Nishtha (M1–M2):** Upload/clone/workspace/explainer/Q&A routes (`main.py`), `GraphPayload`/`ArchitectureReport` contracts (`types.ts`), ingestion/explainer API wrappers (`api.ts`), and dropzone, canvas, onboarding & Q&A wiring (`App.tsx`).<br>• **Prateek (M3–M5):** Debt analysis, router & test-validation routes (`main.py`), `DebtFinding`/`GuidedRepairPlan`/`ModelProfile` types (`types.ts`), `analyzeDebt`/router/validator wrappers (`api.ts`), and debt triage tabs, router modal & resolution guide wiring (`App.tsx`).<br>• **Rayna (M6–M7):** `/api/repair/apply` & `/api/ledger/*` routes (`main.py`), `RepairApply*`/`LedgerEntry` types (`types.ts`), auto-repair/ledger API wrappers (`api.ts`), and `handleAutoSolve`, local folder write-back & `handleLedgerRollback` (`App.tsx`). |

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
