# agentd-insurance-clauses

A **domain extension** for [AgentD](https://github.com/edisonhsu9919/AgentD): an insurance clause library with import, review, storage, and retrieval.

This extension turns an AgentD instance into a working clause-management workbench:

- Import agent ingests raw clause sources, drafts structured clause atoms, then routes them through a review queue
- Reviewer UI surfaces drafts (left), the queue (middle), and per-clause detail / approval (right)
- Approved clauses become first-class records with master/rider classification, applicability, validity windows, and tags
- All AgentD agents (and any installed skills) gain a `clause_search` tool for retrieval

This repo holds **source files only**. It is loaded by AgentD at runtime via the v0.4.5 domain-extension substrate. It does not run as a standalone service.

---

## Requirements

- AgentD `>= v0.4.5` — provides the extension loader, agent profile registration, and frontend `ExtensionPageRenderer`
- PostgreSQL — extension tables live in the same database as AgentD

## Install

### 1. Backend

Drop this repo into the host's extension directory (matching `AGENTD_EXTENSION_DIRS`, which defaults to `<repo>/extensions/` and `/opt/agentd/extensions/`):

```bash
git clone https://github.com/edisonhsu9919/agentd-insurance-clauses.git \
  /opt/agentd/extensions/agentd-insurance-clauses
```

### 2. Migration

This extension ships its own Alembic migration. The recommended path is to layer it onto the AgentD Industry/Full migration head (do **not** add it to AgentD Public).

Copy the migration into the AgentD Industry/Full Alembic versions directory:

```bash
cp /opt/agentd/extensions/agentd-insurance-clauses/migrations/017_insurance_clause_library.py \
   /opt/agentd/current/agentd/db/alembic/versions/
```

`017_insurance_clause_library` depends on `016_sessions_is_internal` from AgentD Public. The clause import agent creates `sessions.is_internal=true` sessions to keep clause-import workflows out of the ordinary user session list — running this migration without `is_internal` would let import sessions leak.

Then run:

```bash
cd /opt/agentd/current/agentd
.venv/bin/python -m alembic upgrade head
```

### 3. Frontend overlay

The frontend overlay is currently installed as a copy/patch into the AgentD host web project (runtime dynamic frontend plugin loading is a future AgentD improvement):

```bash
cp frontend/ClauseLibraryPage.tsx       /opt/agentd/current/web/components/extensions/
cp frontend/ClauseImportWorkbench.tsx   /opt/agentd/current/web/components/extensions/
mkdir -p /opt/agentd/current/web/app/extensions/[name]/import
cp frontend/import-page.tsx             /opt/agentd/current/web/app/extensions/[name]/import/page.tsx
```

Patch `web/components/extensions/ExtensionPageRenderer.tsx` to dispatch on extension name:

```tsx
import ClauseLibraryPage from "./ClauseLibraryPage";
// ...
if (extension.name === "agentd-insurance-clauses") {
  return <ClauseLibraryPage />;
}
```

(A future AgentD release will replace this overlay step with a manifest-driven registration mechanism.)

### 4. Restart

```bash
sudo systemctl restart agentd-api agentd-worker agentd-web
```

On startup the AgentD log should print:

```
[startup] Extensions: enabled=['agentd-insurance-clauses', ...]
```

---

## Layout

```
agentd-insurance-clauses/
  agentd_extension.json           # extension manifest
  backend/
    __init__.py
    models.py                     # SQLAlchemy models for clause tables
    router.py                     # /api/extensions/agentd-insurance-clauses/*
    service.py                    # job orchestration, ingestion, review
    tools.py                      # clause_search + ingest tools
    prompt.md                     # domain extension prompt fragment
    prompts/
      clause_importer.md          # clause-import agent profile prompt
  migrations/
    017_insurance_clause_library.py
  frontend/
    ClauseLibraryPage.tsx         # main extension page
    ClauseImportWorkbench.tsx     # 3-pane import workbench
    import-page.tsx               # /extensions/agentd-insurance-clauses/import route
  tests/
    test_clause_import_extension.py
```

---

## Manifest

`agentd_extension.json` declares everything AgentD needs to mount the extension:

- Backend router, tool factory, prompt fragment, agent profiles
- Frontend page schema endpoint and nav entry (label / href / order)
- Visibility (`all` here; `admin` would restrict)

Disabling the extension is a one-line edit (`"enabled": false`) plus a backend restart.

---

## Tools provided to agents

- `clause_search(queries, top_k=5, min_confidence=0.5)` — semantic clause retrieval; returns clause atoms with confidence scores and source references
- `clause_import_items_ingest` — internal tool used by the clause-import agent profile (not exposed to user agents)

The `clause_importer` agent profile is registered with `default_permission_mode=fsd` and `prompt_mode=minimal_task`, suited for batch ingestion runs.

---

## Edition note

This extension belongs to the **AgentD Industry/Full** edition, not **AgentD Public**. The AgentD Public main repo intentionally excludes:

- This extension's source tree (`extensions/agentd-insurance-clauses/`)
- The clause migration (`017_insurance_clause_library.py`)
- The clause frontend overlay files
- Clause-specific tests

Public main installs run cleanly without ever creating any `insurance_*` tables.

---

## License

Private. Source visible to the GitHub organization; not an open-source license. Treat as "all rights reserved" pending a formal license file.
