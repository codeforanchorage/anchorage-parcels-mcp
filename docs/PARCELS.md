# Anchorage Parcels MCP (`anchorage_parcels` plugin)

Read-only MCP server over the Municipality of Anchorage
property/assessment records — the public MOA **PropertyInformation**
Feature Layer (~98k property records plus about 600 leases,
republished frequently by the assessor), with the **Addresses** and
**Subdivisions** layers as supporting data. No auth, no writes.

The layer schema is baked into the tools, so a model answers "who owns
144 W 15th Ave and what's it assessed at?" in one call — no schema
pre-flight. For **any other MOA layer** (zoning polygons, trails,
flood zones) or spatial analysis, use the **Anchorage GIS MCP**
server; the tool descriptions and server instructions route models
there automatically.

## Tools

All tools are read-only (`readOnlyHint`) and return provenance headers
(source URL, query, `Retrieved:` timestamp). Field names are
case-sensitive everywhere.

| Tool | What it does |
| ---- | ------------ |
| `find_parcel(parcel_id, category, out_fields, limit)` | Looks a parcel up by number in **any** of the four MOA formats (`002-151-32`, `00215132`, `00215132000`, `002-151-32-000`), exact-matching across all five stored ID columns; falls back to clearly-labeled fuzzy candidates on a miss. |
| `get_parcel_details(parcel_id, category)` | Full record in sections: identity/legal, situs, owner mailing address, valuation (current + 2 prior years), exemptions, deed/plat, misc — ending with the assessor **Datalet** deep link. Lists condo units and asks which one when the ID matches several records. Searches every category; `category` is only for the few numbers filed under two at once. |
| `search_by_owner(name, limit, match, category, include_unassessed)` | Owner search (input uppercased automatically), ordered by appraised value. `match` is `contains` (default), `starts_with`, or `surname` (names are stored surname-first). Public-record assessment data. |
| `search_by_address(address, limit, include_unassessed)` | Situs-address search across **all** categories; on zero hits it resolves the address via the municipal address-point layer and runs point-in-polygon, reporting which path was used. A fragment is enough (`W 15TH AVE` lists the street), but one that starts with a number must start a word of the stored address: `44 W 15TH AVE` does not return 144 or 444 W 15TH AVE. |
| `parcels_at_point(lat, lon, include_unassessed)` | Every property polygon containing a WGS84 point, across **all** categories (Parcel/Lease/Economic polygons can stack); each hit labeled. At most 20 records, with the full count when there are more (a condominium stacks one polygon per unit). |
| `query_parcels(where, out_fields, category, include_unassessed, limit, offset, order_by)` | Escape hatch: validated SQL WHERE with pagination (`resultOffset`), a TOTAL COUNT line, and next-offset hints. |
| `parcel_stats(stat_type, stat_field, group_by, where, category, include_unassessed, percentile, order_by, limit, offset)` | `count/sum/avg/min/max/stddev/var/percentile_cont` with optional grouping. Median = `percentile_cont` with `percentile=0.5` (e.g. median `Appraised_Total_Value` by `Zoning_District`). Groups come back in `group_by` order, 2,000 at most per call; `order_by='value_desc'` / `'value_asc'` with `limit` ranks them instead (e.g. the ten owners with the most parcels), and `offset` pages on. |

Data notes baked into the tools: owner names/addresses are stored
UPPERCASE; `Lot_Size` is sq ft and `CAMA_Acreage` acres (prefer these
over Web-Mercator `Shape__Area`).

Records carry a `GIS_Category` of `Parcel` (about 97,400), `Economic`
(about 770) or `Lease` (about 560). An Economic record is a property
the assessor files with no Parcel record: Anchorage City Hall and about
300 single-family homes are recorded this way, and none of 60 sampled
had a Parcel record under it. So the tools that take `category` default
to `Land`, which is Parcel and Economic together, and leave out Lease
records, which are leaseholds stacked on the land they occupy. Pass
`category='All'` to add them, or name one category. Until 2026-11-28
the default was `Parcel` alone, so counts recorded before then are
about 770 lower.

About 1,000 records are geometry
only, with no assessment data joined (`Parcel_ID` is the empty string);
they are left out unless `include_unassessed=true` is passed. Every
response carries a `caveats` list (truncation, fuzzy matches, spelling
variants) in both the text and the structured output.

## Configuration

`config-anchorage-parcels.yaml` is the reference deployment config:
it enables only this plugin, carries the model-facing `instructions:`
block, and names its own Lambda
(`anchorage-parcels-mcp-staging`, us-west-2, 512 MB / 28 s).

```yaml
plugins:
  anchorage_parcels:
    enabled: true
    property_layer_url: "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/PropertyInformation_Hosted/FeatureServer/0"
    addresses_layer_url: "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/Addresses_Hosted/FeatureServer/0"
    subdivisions_layer_url: "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/Subdivisions_Hosted/FeatureServer/0"
    city_name: "Municipality of Anchorage"
    field_map: {}   # logical->physical overrides; empty for MOA
    timeout: 20     # seconds for one whole tool call
```

`timeout` is the budget for one tool call, shared by every ArcGIS
request and retry it makes. Keep the ladder ordered: API Gateway's
fixed 29 s > `aws.lambda_timeout` 28 s > this 20 s. CI checks it.

### Schema drift check

The live layer schema is vendored at
`plugins/anchorage_parcels/schema/propertyinformation.json`. The
plugin reads the live field list at cold start and again every hour;
whenever that list changes it diffs it against this snapshot and
logs a loud structured warning (`SCHEMA DRIFT DETECTED`, with
`missing_fields` / `added_fields`) — but keeps serving (degraded >
down). To refresh the snapshot:

```powershell
curl.exe -s "https://services2.arcgis.com/Ce3DhLRthdwbHlfF/arcgis/rest/services/PropertyInformation_Hosted/FeatureServer/0?f=json" -o plugins/anchorage_parcels/schema/propertyinformation.json
```

## Run and test locally (Windows / PowerShell)

```powershell
# Serve the parcels config on http://localhost:8000/mcp
$env:OPENCONTEXT_CONFIG = "config-anchorage-parcels.yaml"
$env:PYTHONUTF8 = "1"   # local_server.py prints emoji; avoids cp1252 errors
python scripts/local_server.py

# Unit tests (mocked HTTP)
python -m pytest tests/test_anchorage_parcels_plugin.py -v

# Live smoke test against the real MOA layer (network; skips offline)
python scripts/smoke_parcels.py

# Full MCP lifecycle over streamable HTTP (Git Bash; requires jq)
./scripts/test_streamable_http.sh http://localhost:8000/mcp \
  anchorage_parcels__find_parcel '{"parcel_id": "002-151-32"}'
```

On macOS/Linux use `export OPENCONTEXT_CONFIG=config-anchorage-parcels.yaml`
instead of the `$env:` lines.

## Fork this for your city

The plugin is city-agnostic; the MOA specifics live in exactly two
places:

1. **Layer URLs** — point `property_layer_url` (and optionally the
   addresses/subdivisions URLs) at your assessor's ArcGIS Feature
   Layer in your config.
2. **Field map** — `DEFAULT_FIELD_MAP` in
   `plugins/anchorage_parcels/plugin.py` maps logical names
   (`owner_name`, `appraised_total`, …) to the MOA column names. Either
   edit that one block in your fork, or override individual keys via
   the `field_map:` config option (e.g. `owner_name: "OWNER"`).

Then re-vendor the schema snapshot (command above, with your layer
URL) so the drift check guards *your* schema. If your layer has no
`GIS_Category`-style discriminator, have clients pass
`category='All'` (or edit `CATEGORY_VALUES` in the same file). The
parcel-ID normalizer assumes the MOA 8+3-digit format; cities with a
different parcel-number shape should adapt
`normalize_parcel_variants` in `plugins/anchorage_parcels/moa.py`.

## Deploying to AWS Lambda

This repo deploys one server, to its own Terraform workspaces
(`anchorage-parcels-staging` and `anchorage-parcels-prod`, us-west-2).
`scripts/deploy.sh` packages the repo-root `config.yaml`, which is
gitignored; its tracked source is `config-anchorage-parcels.yaml`, so
keep the two the same.

```bash
cp config-anchorage-parcels.yaml config.yaml
bash ./scripts/deploy.sh --environment staging --yes
python scripts/smoke_http.py staging      # 56 HTTP-level checks
```

Production is the same two commands with `prod`; it is served at
`https://anchorage-parcels.codeforanchorage.org/mcp`. See
[DEPLOYMENT.md](DEPLOYMENT.md) for the Terraform details and
[SECURITY.md](SECURITY.md) for what the endpoint does and does not
protect.

A fork for another city needs its own Terraform state (see
`terraform/bootstrap/`) and its own `lambda_name` before the first
deploy, or it will replace this deployment's Lambda.
