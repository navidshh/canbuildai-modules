# OpenStudio Module (H2K → OSM + AI model editing)

Converts a HOT2000 (`.h2k`) file into a simulation-ready OpenStudio model (`.osm`). After that, users can inspect and change the model in plain language ("lower the night setback to 17 °C", "replace the furnace with a cold-climate heat pump"). Every model operation is an **MCP tool**, and the same tools serve the chat agent, the REST API, and external MCP clients (VS Code, Claude Desktop, other agents).

## Architecture

```mermaid
flowchart LR
    UI[frontend/osm-assistant.html] -->|REST + SSE| API[FastAPI app.main]
    EXT[MCP clients<br/>VS Code / Claude] -->|streamable HTTP /mcp/ or stdio| MCP
    API -->|upload| CONV[converter.pipeline<br/>deterministic, 0 tokens]
    API -->|chat| AGENT[agent.bedrock_agent]
    API -->|buttons| TOOLS
    AGENT -->|route| ROUTER[agent.router<br/>heuristic or Haiku]
    AGENT -->|Converse API| BR[(Amazon Bedrock<br/>Haiku / Sonnet / Opus)]
    AGENT -->|MCP session| MCP[app.mcp_server<br/>FastMCP]
    MCP --> TOOLS[osm_tools.tools<br/>24 tools]
    CONV --> STORE[(project_store<br/>versioned OSMs)]
    TOOLS --> STORE
    TOOLS --> EP[EnergyPlus]
```

**Why it's cheap:** the H2K → OSM conversion is deterministic Python and uses no LLM. The LLM is only used for user requests. A request goes to the cheapest suitable model tier and gets a roughly 300-token model snapshot instead of the OSM. Tool results are truncated. The system prompt and tool list use Bedrock prompt caching. UI buttons (simulate, undo, download, direct tool calls) don't use the LLM at all.

| Tier | Default model | Used for | Tools |
|---|---|---|---|
| `query` | Claude Haiku 4.5 | questions about the model | read-only + `escalate` |
| `edit` | Claude Sonnet 4.5 | normal edits (schedules, setpoints, HVAC swap) | all |
| `complex` | Claude Opus 4.5 | multi-step retrofits, long or ambiguous requests | all |

`OSM_ROUTER_MODE=llm` triages each message with Haiku using a 5-token answer. `heuristic` uses keyword rules and costs no tokens. When a query-tier turn turns out to need edits, it escalates to `edit` by itself.

## Layout

| Path | Purpose |
|---|---|
| `app/converter/` | `h2k_parser` (H2K → spec), `weather` (CWEC2020 lookup/download), `geometry_brief` + `geometry_agent` (LLM designs the footprint/massing from the H2K data), `massing` (footprint polygons, wings, garage, party walls, rule-based fallback), `builder` (spec → OSM), `pipeline` (`create_from_h2k`) |
| `app/osm_tools/` | `tools` (tool registry), `schedules`, `envelope`, `hvac` (6 templates), `simulate` (EnergyPlus, hourly/monthly meters, results), `report` (dashboard JSON, hourly CSV, printable HTML report), `project_store` (versions, owners) |
| `app/mcp_server.py` | FastMCP server: per-project bound (for the agent), unbound (HTTP/stdio) |
| `app/agent/` | `bedrock_agent` (Converse tool loop), `router` (tiers), `prompts` |
| `app/main.py` | REST API, SSE chat, `/mcp` mount |
| `app/auth.py` | Cognito JWT verification (same user pool as the platform) |
| `tests/test_module.py` | offline tests (fake Bedrock) |

Deployment files live in the rest of the repo: `surrogate-app/Dockerfile.openstudio`, `.github/workflows/deploy-openstudio.yml`, `infrastructure/openstudio/template.yaml`, and the frontend page `frontend/osm-assistant.{html,js,css}` (linked from `hub.html`).

## Run locally

```powershell
cd surrogate-app\OpenStudio-Module
.\run.ps1          # creates .venv, finds EnergyPlus, serves http://127.0.0.1:8010
```

Then serve `frontend/` on `http://localhost:8080` (for example `python -m http.server 8080`) and open `osm-assistant.html`. On localhost the page talks to `http://localhost:8010`. Auth is off when `COGNITO_USER_POOL_ID` is empty. Bedrock uses the normal AWS credential chain (`AWS_PROFILE` and so on).

## Configuration (environment variables)

| Variable | Default | Notes |
|---|---|---|
| `OSM_ENERGYPLUS_EXE` | `energyplus` on PATH | required for simulations |
| `OSM_RUNTIME_DIR` | `./runtime` | projects + weather cache |
| `OSM_WEATHER_AUTO_DOWNLOAD` | `1` | closest CWEC2020 EPW/DDY from climate.onebuilding.org |
| `OSM_BEDROCK_REGION` | `ca-central-1` | |
| `OSM_MODEL_ROUTER` / `_FAST` / `_MAIN` / `_COMPLEX` | `global.anthropic.claude-*` | set to the model or inference-profile IDs enabled in your account |
| `OSM_ROUTER_MODE` | `llm` | `llm` or `heuristic` |
| `OSM_PROMPT_CACHE` | `1` | Bedrock cache points on system prompt and tools |
| `OSM_AGENT_MAX_STEPS` / `_MAX_TOKENS` / `_HISTORY_TURNS` | `14` / `2048` / `6` | cost guards |
| `OSM_MCP_SERVER_URL` | empty | agent uses a remote MCP server instead of in-process |
| `OSM_ENABLE_MCP_HTTP` | `1` | mount `/mcp/` |
| `OSM_ALLOW_PYTHON_TOOL` | `0` | `run_python` escape hatch (trusted use only) |
| `OSM_ALLOW_PATH_TOOLS` | `0` | local-path tools for stdio MCP (`create_project_from_h2k`, `export_osm`) |
| `COGNITO_USER_POOL_ID` / `COGNITO_APP_CLIENT_ID` / `COGNITO_REGION` | empty | enable auth |
| `OSM_GEOMETRY_AGENT` / `_MAX_TURNS` | `1` / `8` | LLM massing design on upload; `0` uses the rule-based rectangle |
| `OSM_CORS_ORIGINS` | Amplify app + `localhost:8080` | comma separated |

## REST API

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | health check |
| GET / POST | `/api/osm/projects` | list / create (multipart `h2k`, optional `epw`, `ddy`, `name`); the build runs in the background (`meta.status`: `building` → `ready` / `error`) |
| GET / DELETE | `/api/osm/projects/{id}` | metadata, conversion report, model summary, last run |
| GET / POST | `/api/osm/projects/{id}/chat` | history / chat turn (`{message, tier?}`) streamed as SSE events `route, tool, tool_result, text, usage, done, error` |
| GET | `/api/osm/tools` | tool catalogue |
| POST | `/api/osm/projects/{id}/tools/{name}` | call a tool directly (JSON args, no LLM) |
| GET | `/api/osm/projects/{id}/geometry` | surfaces for the 3D viewer |
| POST / GET | `/api/osm/projects/{id}/simulate` | start a run `{period: "design_days" \| "annual", wait?: false}` / poll its status |
| GET | `/api/osm/projects/{id}/results` | dashboard: building facts, systems, envelope, KPIs, monthly end uses, loads, unmet hours |
| GET | `/api/osm/projects/{id}/results/hourly` (`.csv`) | 8760 hourly fuel use, heating/cooling delivered, outdoor and zone temperatures |
| GET | `/api/osm/projects/{id}/results/eplustbl.htm` | EnergyPlus tabular report |
| GET | `/api/osm/projects/{id}/report.html` | printable results report (save as PDF from the browser) |
| POST | `/api/osm/projects/{id}/undo` | `{to_version?}` |
| POST | `/api/osm/projects/{id}/weather` | upload EPW/DDY |
| GET | `/api/osm/projects/{id}/download?version=` | OSM file |
| GET | `/api/osm/projects/{id}/weather.epw` | EPW file |

Every edit creates a new version, so `undo` and `diff_versions` always work.

## MCP

Tools: `model_summary, list_objects, get_object, list_schedules, get_schedule, get_hvac, check_model, list_versions, diff_versions, search_weather, set_schedule, create_schedule, set_thermostat, set_internal_loads, set_infiltration, set_envelope, set_hrv, replace_hvac, set_object_fields, rename_object, set_weather, run_simulation, undo` (+ `run_python` when enabled, `list_projects` on unbound servers).

**HTTP** (deployed or local): `http://127.0.0.1:8010/mcp/`. When auth is enabled, send `Authorization: Bearer <Cognito id token>`.

**stdio** (local, e.g. VS Code `mcp.json`):

```json
{
  "servers": {
    "openstudio": {
      "command": "D:/.../OpenStudio-Module/.venv/Scripts/python.exe",
      "args": ["-m", "app.mcp_server"],
      "cwd": "D:/.../OpenStudio-Module",
      "env": { "OSM_ALLOW_PATH_TOOLS": "1", "OSM_ENERGYPLUS_EXE": "C:/openstudio.../EnergyPlus/energyplus.exe" }
    }
  }
}
```

## Tests

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -t .
```

The tests run offline using a fake Bedrock client. They cover the parser, a corpus sample, edits/undo/diff, HVAC swaps, owner isolation, routing, the agent loop over MCP, escalation, and the API. Set `OSM_TEST_EPW` and `OSM_ENERGYPLUS_EXE` to include a design-day simulation. The CI workflow runs these tests before building the image.

Validation so far: 995/995 representative H2K files convert, and 40/40 sampled design-day runs finish with 0 severe errors. For 1A1HD00029 (annual), space heating is 90.1 GJ against HOT2000's 109.4 GJ.

## Deployment (Bedrock account)

This module runs in a separate AWS account that has Bedrock access: `765017559068`, an NRCan Landing Zone account in `ca-central-1`. The other platform modules stay in the old account. The frontend calls this API over CORS, and Cognito tokens from the platform pool are verified using the pool's public JWKS.

```text
browser -> API Gateway REST API (regional, response streaming) -> VPC link v2 -> internal ALB -> Fargate (EFS at runtime/)
```

- **Network:** the landing zone blocks internet gateways (by SCP) and sends egress through the Transit Gateway. The stack therefore reuses the existing VPC `vpc-0e2da05a95e4492a5` and the `Dev-App-A`/`Dev-App-B` subnets, with no public IPs.
- **Streaming:** the REST API integrations use `ResponseTransferMode: STREAM`. SSE chat can run up to 15 minutes, with a 5-minute idle limit. The first byte must arrive within 29 s.
- **Access:** only members of the Cognito group `openstudio-users` (`AllowedGroups`) or listed emails (`AllowedEmails`) can use the module. Everyone else gets 403. Add users to the group in the platform's user pool. They must sign in again before the group appears in their token.
- **Models (verified):**
  - fast: `global.anthropic.claude-haiku-4-5-20251001-v1:0`
  - main: `ca.anthropic.claude-sonnet-5-5`
  - complex: `global.anthropic.claude-opus-5-5`
  - Haiku 5.5 is blocked by the private marketplace. Sonnet/Opus 5.x reject `temperature`, so `OSM_AGENT_TEMPERATURE` is unset by default.

Files in `infrastructure/openstudio/`:

- `template.yaml` creates ECR, ECS, ALB, EFS, IAM roles (execution and task with Bedrock access), the VPC link and the REST API.
- `deploy.ps1` with `deploy.config.json` (gitignored; copy it from `deploy.config.example.json`). The script checks the account, deploys the stack, builds and pushes the image, rolls the service, and runs a smoke test on `/health`.

```powershell
cd surrogate-app\infrastructure\openstudio
copy deploy.config.example.json deploy.config.json   # fill in AccountId, credentials, VPC/subnets
.\deploy.ps1                      # full deploy
.\deploy.ps1 -SkipBuild -DesiredCount 0 -ImageTag <current tag>   # scale to zero
```

Credentials are short-term SSO keys. Refresh the profile before each deploy. The running service uses its task role and does not depend on them.

Endpoint: `https://hlge1fhvjf.execute-api.ca-central-1.amazonaws.com/dev`. It is already set as `OSM_API` in `frontend/osm-assistant.js`. MCP over HTTP is served at `<endpoint>/mcp`.

## Deployment notes / open items

- **Simulation:** `/simulate` starts a background run and the client polls `GET /simulate` (an annual run takes about 15 s locally), so the 29 s API Gateway limit does not apply. `{"wait": true}` keeps the old synchronous behaviour for scripts. The last 3 runs are kept per project.
- **Storage:** projects persist on EFS. The EFS file system is retained if the stack is deleted.
- **Egress:** Bedrock, Cognito JWKS and climate.onebuilding.org are reached through the landing-zone Transit Gateway. Its firewall re-signs outbound TLS, so the image trusts the landing-zone CA bundle from `s3://openstudio-config-765017559068/certs/nrcan-ca-certificates.crt` (see `certs/README.md`). If the weather download is blocked, upload the EPW instead.
- **Scaling:** projects are file-based on a shared EFS. Keep `DesiredCount` at 1 until per-project locking exists.
- **CI/CD:** `.github/workflows/deploy-openstudio.yml` runs the tests, builds and pushes the image, then rolls the stack by changing only `ImageTag` and smoke-tests `/health`. Trigger it by pushing a tag `openstudio-vX.Y.Z` or with "Run workflow" (version input). It assumes `openstudio-dev-github-actions` through GitHub OIDC (secret `OSM_AWS_ROLE_ARN`). That role can only push to the `openstudio-agent` ECR repo and update the `openstudio-dev` stack. CloudFormation does the update through its service role `openstudio-dev-cfn-execution`. Both roles come from `infrastructure/openstudio/github-ci-role.yaml`, deployed once as stack `openstudio-github-ci`. Dependency versions are pinned in `constraints.txt`.