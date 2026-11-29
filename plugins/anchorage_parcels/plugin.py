"""Anchorage Parcels plugin implementation for OpenContext.

Read-only, domain-shaped access to the Municipality of Anchorage
property/assessment records (PropertyInformation, Addresses and
Subdivisions Feature Layers on MOAGIS / ArcGIS Online). The schema is
baked into the tools so a model can answer "who owns 144 W 15th Ave and
what's it assessed at?" in one call, with no schema pre-flight.

For arbitrary MOA GIS layers (zoning polygons, trails, flood zones,
spatial overlays), use the Anchorage GIS MCP server instead -- this
server only wraps the assessment/property layers.

Forkability: every layer URL comes from plugin config
(config_schema.py) and every field name funnels through
``DEFAULT_FIELD_MAP`` below. To point this plugin at another city's
assessor layer, override the URLs in config and the differing field
names via the ``field_map`` config key -- no other code changes.
"""

import asyncio
import contextvars
import difflib
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

import httpx

from core.interfaces import (
    MCPPlugin,
    PluginType,
    ToolDefinition,
    ToolInputError,
    ToolResult,
)
from arcgis_hub.where_validator import (
    OrderByValidator,
    OutFieldsValidator,
    WhereValidator,
)
from plugins.anchorage_parcels import moa
from plugins.anchorage_parcels.config_schema import AnchorageParcelsPluginConfig

logger = logging.getLogger(__name__)

# When the tool call in progress must stop waiting on ArcGIS, as a
# time.monotonic() value; None outside a tool call. A context variable so
# the queries a tool runs concurrently all share the one deadline.
_DEADLINE: contextvars.ContextVar[Optional[float]] = contextvars.ContextVar(
    "anchorage_parcels_deadline", default=None
)

# Parcel-ID normalization follows the same rules as the Anchorage GIS
# server (see moa.py). It turns any of the four MOA parcel formats
# ('002-151-32', '00215132', '00215132000', '002-151-32-000') into the
# full variant set for a WHERE ... IN (...) lookup.
_normalize_parcel_variants = moa.normalize_parcel_variants
_parcel_base_and_sub = moa.parcel_base_and_sub
_parcel_digits = moa.parcel_digits

_PARCEL_ID_HELP = (
    "Pass the parcel number on its own (5 to 11 digits, hyphens "
    "optional). An address is not a parcel number: use "
    "search_by_address for that."
)

# Layer-extent vs municipality-area coverage, computed as the GIS server
# computes it so the two report the same figure for the same layer (both
# wrap PropertyInformation). Returns None when coverage cannot be computed
# honestly, in which case the caveat stays silent.
_anchorage_coverage_pct = moa.anchorage_coverage_pct

# Logical -> physical field-name map for the property layer (plus the
# two supporting layers at the bottom). THIS IS THE ONE BLOCK a forker
# edits (or overrides per-key via the `field_map` config option) to
# adapt the plugin to another city's assessor layer.
DEFAULT_FIELD_MAP: Dict[str, str] = {
    # Identity -- the parcel number in its four stored variants.
    "parcel_id": "Parcel_ID",  # 11-digit unformatted, e.g. 00215132000
    "parcel8": "GIS_ParcelNum8",
    "parcel8_formatted": "GIS_ParcelNum8Formatted",  # e.g. 002-151-32
    "parcel11": "GIS_ParcelNum11",
    "parcel11_formatted": "GIS_ParcelNum11Formatted",  # 002-151-32-000
    "category": "GIS_Category",  # 'Parcel' | 'Lease' | 'Economic'
    "parcel_id_count": "Parcel_ID_Count",
    "condo_unit": "Condo_Unit_Number",
    "datalet_url": "Parcel_ID_URL",  # assessor Datalet deep link
    # Situs / legal
    "situs_address": "Parcel_Address",
    "legal_description": "Legal_Description",
    "zoning": "Zoning_District",
    "land_use": "Land_Use",
    "property_class": "Class",
    "property_type": "Property_Type",
    "lot_size": "Lot_Size",  # sq ft
    "acreage": "CAMA_Acreage",
    "living_units": "Total_Living_Units",
    "year_built": "YearBuilt",
    "grid_map": "Grid_Map",
    "tax_district": "Tax_District",
    # Owner (mailing)
    "owner_name": "Owner_Name",
    "owner_address": "Owner_Address",
    "owner_city": "Owner_City",
    "owner_state": "Owner_State",
    "owner_zip": "Owner_Zip",
    # Valuation (current + two prior years)
    "appraisal_year": "Appraisal_Year",
    "appraised_land": "Appraised_Land_Value",
    "appraised_building": "Appraised_Building_Value",
    "appraised_total": "Appraised_Total_Value",
    "taxable_value": "Taxable_Value",
    "net_taxable": "NetTaxableValue",
    "land_prev": "Land_Value_Previous",
    "building_prev": "Building_Value_Previous",
    "total_prev": "Total_Value_Previous",
    "land_prev2": "Land_Value_Previous_2",
    "building_prev2": "Building_Value_Previous_2",
    "total_prev2": "Total_Value_Previous_2",
    # Exemptions
    "total_exemptions": "Total_Exemptions",
    "exemption_types": "Exemption_Types_All",
    "exemption_1_type": "Exemption_1_Type",
    "exemption_1_amount": "Exemption_1_Amount",
    "exemption_2_type": "Exemption_2_Type",
    "exemption_2_amount": "Exemption_2_Amount",
    "exemption_5_type": "Exemption_5_Type",
    "exemption_5_amount": "Exemption_5_Amount",
    "exemption_6_type": "Exemption_6_Type",
    "exemption_6_amount": "Exemption_6_Amount",
    # Deed / plat
    "deed_book": "Deed_Book",
    "deed_page": "Deed_Page",
    "deed_date": "Deed_Date",
    "plat_number": "Plat_Number",
    # Misc
    "economic_unit": "GIS_Economic_Unit",
    "mean_slope": "GIS_MeanPercentSlope",
    "pub_date": "PUBDATE",
    # Addresses supporting layer (address-point fallback)
    "address_full": "FULL_ADDRESS",
    # Subdivisions supporting layer
    "subdivision_name": "SUBDIVISION_NAME",
}

# Logical names whose physical fields make up the SUMMARY out_fields set
# used by every list-style tool.
SUMMARY_LOGICAL_FIELDS = (
    "parcel_id",
    "parcel8_formatted",
    "owner_name",
    "situs_address",
    "legal_description",
    "zoning",
    "land_use",
    "lot_size",
    "acreage",
    "appraised_total",
    "taxable_value",
    "year_built",
    "category",
    "datalet_url",
)

# GIS_Category discriminator values in the MOA layer. A forker whose
# layer has no category concept can leave these; category='All' skips
# the filter entirely.
CATEGORY_VALUES = ("Parcel", "Lease", "Economic")
# The categories that ARE the property, and the name the `category`
# argument gives the pair. An 'Economic' record is not stacked on a
# 'Parcel' record: on 2026-11-28 a point inside each of 60 sampled had
# no Parcel record under it, 757 of the 774 carry a Lot_Size, 313 are
# single-family homes and Anchorage City Hall is one. Defaulting to
# 'Parcel' alone left all of them out of every owner search, query and
# statistic. 'Lease' records are the stacked ones. Four numbers are
# filed under both Parcel and Economic.
LAND_CATEGORIES = ("Parcel", "Economic")
DEFAULT_CATEGORY = "Land"
CATEGORY_CHOICES = (DEFAULT_CATEGORY, *CATEGORY_VALUES, "All")

CASE_SENSITIVE_NOTE = "Field names are case-sensitive."

# Stable machine-readable codes for the warnings a tool response carries.
# A caller branches on `code` instead of pattern-matching prose that may
# be reworded. The prose banner and the structured entry are generated
# from ONE list (see `_Caveats`), so the two cannot drift apart.
CAVEAT_CODES = (
    "limit_clamped",  # requested limit exceeded the tool maximum
    "results_truncated",  # more records match than were returned
    "list_truncated",  # the disambiguation list itself was cut short
    "more_pages_available",  # page on with offset=
    "no_results",  # nothing matched
    "fuzzy_match",  # rows are LIKE candidates, NOT exact matches
    "no_fuzzy_candidates",  # not even a fuzzy fallback hit
    "fuzzy_search_failed",  # the fallback search errored: NOT "no parcel"
    "base_number_match",  # the sub-parcel asked for does not exist
    "other_category_match",  # found, but not in the category searched
    "multiple_records",  # the ID resolves to several records (condos)
    "multipart_parcel",  # one record drawn as several polygons; shown once
    "unassessed_record",  # the number names geometry with no assessment data
    "owner_names_not_normalized",  # groups are spellings, not entities
    "address_point_fallback",  # resolved via address layer + point-in-polygon
    "no_address_match",  # neither situs nor address-point matched
    "point_outside_parcels",  # the point falls in no property polygon
    "stacked_categories",  # Parcel/Lease/Economic polygons overlap here
    "unassessed_included",  # geometry-only shell records were NOT filtered out
    "all_fields_null",  # every requested field is empty on every row
    "empty_columns_dropped",  # columns null across the whole page, omitted
    "limited_coverage",  # layer extent covers well under the whole muni
    "zoning_variants_matched",  # hyphenated/unhyphenated zoning twin folded in
    "zoning_variants_split",  # grouped by zoning: twins are separate groups
)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _Caveats:
    """Warnings for one tool response, rendered into BOTH output forms.

    Every warning is added here exactly once. The prose banner and the
    ``caveats`` array in structuredContent are both derived from this
    list, which is what stops the human-readable text and the
    machine-readable contract from drifting apart as either is edited.
    """

    def __init__(self) -> None:
        self._items: List[Dict[str, str]] = []

    def add(self, code: str, message: Optional[str]) -> None:
        """Record a warning. A falsy message is ignored, so callers can
        pass an optional notice straight through."""
        if message:
            self._items.append({"code": code, "message": message})

    def add_first(self, code: str, message: Optional[str]) -> None:
        """Like `add`, but placed ahead of everything already recorded."""
        if message:
            self._items.insert(0, {"code": code, "message": message})

    @property
    def messages(self) -> List[str]:
        """The prose lines, in order."""
        return [item["message"] for item in self._items]

    def as_list(self) -> List[Dict[str, str]]:
        return [dict(item) for item in self._items]

    def __len__(self) -> int:
        return len(self._items)


class _ToolOutput(NamedTuple):
    """What a tool handler returns: prose for the model, data for code."""

    text: str
    structured: Optional[Dict[str, Any]] = None


# ── Output schemas ────────────────────────────────────────────────────
#
# A declared outputSchema is BINDING -- the spec says servers MUST return
# conforming structured results. These are deliberately loose where the
# real data is loose: rows carry whatever out_fields the caller asked
# for, statistic values can come back as strings (min/max over a text
# field) or null, and record counts are null when the count endpoint
# fails. A schema written from the happy path would make the server
# violate its own contract on live data.

_CAVEATS_SCHEMA: Dict[str, Any] = {
    "type": "array",
    "description": (
        "Warnings about this result. Branch on `code` rather than "
        "parsing the prose; every entry here also appears verbatim in "
        "the text content."
    ),
    "items": {
        "type": "object",
        "properties": {
            "code": {"type": "string", "enum": list(CAVEAT_CODES)},
            "message": {"type": "string"},
        },
        "required": ["code", "message"],
        "additionalProperties": False,
    },
}

_ROW_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "description": (
        "One record: RAW layer attributes keyed by physical field name. "
        "Which fields are present depends on out_fields. Date fields are "
        "epoch milliseconds -- summary.date_fields_epoch_ms names them."
    ),
    "additionalProperties": True,
}

_SUMMARY_BASE_PROPS: Dict[str, Any] = {
    "date_fields_epoch_ms": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "Fields in `rows`/`result` whose raw value is epoch "
            "milliseconds. The prose renders these as ISO dates; the "
            "structured values are left raw."
        ),
    },
}

_NULLABLE_COUNT: Dict[str, Any] = {
    "type": ["integer", "null"],
    "description": (
        "Null when the count could not be established (the count "
        "endpoint failed or was not consulted) -- which is NOT the same "
        "as zero."
    ),
}


def _envelope_schema(
    description: str,
    query_props: Dict[str, Any],
    summary_props: Dict[str, Any],
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Build one tool's output schema around the shared envelope.

    `payload` names the result-carrying keys (rows, or result +
    candidates) so a model learns one shape across the whole server.
    """
    properties: Dict[str, Any] = {
        "query": {
            "type": "object",
            "description": "What was asked, as the server resolved it.",
            "properties": query_props,
            "additionalProperties": True,
        },
        "summary": {
            "type": "object",
            "description": "Counts and outcome flags for this result.",
            "properties": {**_SUMMARY_BASE_PROPS, **summary_props},
            "additionalProperties": True,
        },
        "caveats": _CAVEATS_SCHEMA,
    }
    properties.update(payload)
    return {
        "type": "object",
        "description": description,
        "properties": properties,
        # Every declared key is required on every code path; extra keys
        # stay legal so a later addition is not a contract violation.
        "required": ["query", "summary", "caveats", *payload],
        "additionalProperties": True,
    }


class AnchorageParcelsPlugin(MCPPlugin):
    """Plugin for Municipality of Anchorage property/assessment records.

    Wraps the public MOA PropertyInformation Feature Layer (parcels,
    leases, economic units; ~99.7k polygons, republished frequently)
    plus the Addresses and Subdivisions layers, exposing 7 read-only
    domain tools with the layer schema baked in.
    """

    plugin_name = "anchorage_parcels"
    plugin_type = PluginType.OPEN_DATA
    plugin_version = "1.0.0"

    # Retry policy for transient ArcGIS failures (same policy as the GIS
    # servers' `_request_json_with_retry`).
    ARCGIS_MAX_ATTEMPTS = 3
    ARCGIS_RETRY_BACKOFF_S = 0.5

    # Server maxRecordCount on the MOA layers (verified). A single
    # query page can never exceed this; query_parcels pages with
    # resultOffset when the caller's limit is larger.
    SERVER_PAGE_SIZE = 2000
    # parcel_stats group orderings: by the group_by value, or by the
    # statistic itself.
    STAT_ORDERS = ("group", "value_desc", "value_asc")
    # Hard cap on records in one tool response.
    MAX_LIMIT = 1000
    # Above this many records, _format_records switches from per-record
    # blocks to a compact pipe-delimited table.
    COMPACT_FORMAT_THRESHOLD = 20
    # Max stacked polygons returned for one point-in-polygon lookup.
    POINT_QUERY_LIMIT = 20
    # How many near-miss addresses search_by_address names when the
    # address asked for does not exist.
    NEAR_ADDRESS_LIMIT = 5
    # Below this share of the municipality, warn that the layer does not
    # cover the whole muni. Same threshold as the GIS server.
    COVERAGE_THRESHOLD = moa.COVERAGE_THRESHOLD

    # One plugin object serves a warm Lambda container for hours
    # (opencontext-core 1.5.0 keeps it between invocations), so what it
    # learns about the layer needs a lifetime. The assessor republishes
    # the layer frequently; an hour bounds how long a renamed field or a
    # new zoning spelling goes unnoticed.
    LAYER_FACTS_TTL_S = 3600.0
    # After a failed read, how long before the next attempt. Without it a
    # slow upstream would cost every tool call a second slow request.
    LAYER_FACTS_RETRY_S = 60.0
    # The most one tool call (or startup) waits on the layer metadata.
    # The read is a convenience: field validation and the coverage
    # caveat. It must not eat the budget of the query the caller asked for.
    LAYER_META_BUDGET_S = 5.0

    SCHEMA_SNAPSHOT_PATH = Path(__file__).parent / "schema" / "propertyinformation.json"

    def __init__(self, config: Dict[str, Any]) -> None:
        super().__init__(config)
        self.plugin_config: Optional[AnchorageParcelsPluginConfig] = None
        self.client: Optional[httpx.AsyncClient] = None
        self.field_map: Dict[str, str] = dict(DEFAULT_FIELD_MAP)
        # Live layer metadata captured at initialize(); None when the
        # startup fetch failed (plugin still starts -- degraded > down).
        self._live_fields: Optional[set] = None
        self._date_fields: set = set()
        # Share of the municipality the layer's extent covers, or None
        # when it could not be computed.
        self._coverage_pct: Optional[float] = None
        # Lazily-built map of de-hyphenated zoning code -> stored spellings.
        self._zoning_variants: Optional[Dict[str, List[str]]] = None
        # time.monotonic() values after which each is read again; None
        # means "not read yet". See LAYER_FACTS_TTL_S.
        self._layer_meta_due: Optional[float] = None
        self._zoning_variants_due: Optional[float] = None

    # ── Lifecycle ─────────────────────────────────────────────────────

    async def initialize(self) -> bool:
        try:
            self.plugin_config = AnchorageParcelsPluginConfig(**self.config)
        except Exception as e:
            # Misconfiguration is fatal -- fail fast so the deploy is
            # fixed rather than serving broken tools.
            logger.error(
                f"Failed to validate anchorage_parcels config: {e}",
                exc_info=True,
            )
            return False

        self.field_map = dict(DEFAULT_FIELD_MAP)
        self.field_map.update(self.plugin_config.field_map)
        self.client = httpx.AsyncClient(timeout=self.plugin_config.timeout)

        # Reachability + schema-drift check. A failure here is logged
        # loudly but does NOT block startup: the layer is republished
        # frequently and a transient blip at cold start must not take
        # the whole server down (degraded > down). The read is tried
        # again from the next tool call (`_refresh_layer_meta`).
        await self._refresh_layer_meta()

        self._initialized = True
        logger.info(
            f"Anchorage Parcels plugin initialized for {self.plugin_config.city_name}"
        )
        return True

    async def _refresh_layer_meta(self) -> None:
        """Read the property layer's metadata when it is due.

        Called at startup and at the top of every tool call. It used to
        be read once, in initialize(), with no time limit and no second
        try. That was survivable while a plugin object lived for one
        request; kept across invocations, one failed read at cold start
        left field validation and the coverage caveat switched off for
        the life of the container, and a successful one was never
        refreshed however often the layer was republished.

        A failed read keeps whatever was known before and is retried
        after LAYER_FACTS_RETRY_S.
        """
        now = time.monotonic()
        first_read = self._layer_meta_due is None
        if not first_read and now < self._layer_meta_due:
            return
        # Set before the request, so a failure cannot leave it due.
        self._layer_meta_due = now + self.LAYER_FACTS_RETRY_S
        cap = now + self.LAYER_META_BUDGET_S
        outer = _DEADLINE.get()
        token = _DEADLINE.set(cap if outer is None else min(outer, cap))
        try:
            meta = await self._layer_query(
                self.plugin_config.property_layer_url, {"f": "json"}
            )
        except Exception as e:
            logger.warning(
                "anchorage_parcels: property layer unreachable at startup; "
                "starting anyway (queries will retry per call)"
                if first_read
                else "anchorage_parcels: could not refresh the property "
                "layer metadata; keeping what was read before",
                extra={"error": str(e)},
            )
            return
        finally:
            _DEADLINE.reset(token)
        if not isinstance(meta, dict) or not isinstance(meta.get("fields"), list):
            # A 200 that is not layer metadata. Trusting it would empty
            # the field list and switch validation off.
            logger.warning(
                "anchorage_parcels: property layer metadata has no field "
                "list; keeping what was read before"
            )
            return
        before = self._live_fields
        self._capture_layer_meta(meta)
        if self._live_fields != before:
            # Once per change, not once per refresh.
            self._check_schema_drift(meta)
        self._layer_meta_due = time.monotonic() + self.LAYER_FACTS_TTL_S

    def _capture_layer_meta(self, meta: Dict[str, Any]) -> None:
        self._coverage_pct = _anchorage_coverage_pct(meta.get("extent"))
        fields = meta.get("fields") or []
        self._live_fields = {f.get("name") for f in fields if f.get("name")}
        self._date_fields = {
            f.get("name")
            for f in fields
            if f.get("type") == "esriFieldTypeDate" and f.get("name")
        }

    def _check_schema_drift(self, meta: Dict[str, Any]) -> None:
        """Diff live field names against the vendored schema snapshot.

        On drift, log a loud structured warning naming missing/renamed
        fields -- but keep serving (degraded > down). Also verify that
        every physical field in the active field map still exists.
        """
        live = self._live_fields or set()
        try:
            with open(self.SCHEMA_SNAPSHOT_PATH, encoding="utf-8") as fh:
                snapshot = json.load(fh)
            snapshot_fields = {
                f.get("name") for f in snapshot.get("fields", []) if f.get("name")
            }
        except Exception as e:
            logger.warning(
                "anchorage_parcels: could not load vendored schema snapshot; "
                "skipping drift check",
                extra={"path": str(self.SCHEMA_SNAPSHOT_PATH), "error": str(e)},
            )
            return

        missing = sorted(snapshot_fields - live)
        added = sorted(live - snapshot_fields)
        if missing or added:
            logger.warning(
                "anchorage_parcels: SCHEMA DRIFT DETECTED on the property "
                "layer -- live fields differ from the vendored snapshot. "
                "Tools referencing missing fields will fail; refresh the "
                "snapshot and review DEFAULT_FIELD_MAP.",
                extra={
                    "layer_url": self.plugin_config.property_layer_url,
                    "missing_fields": missing,
                    "added_fields": added,
                },
            )

        unmapped = sorted(
            f"{logical} -> {physical}"
            for logical, physical in self.field_map.items()
            # Supporting-layer fields aren't on the property layer.
            if logical not in ("address_full", "subdivision_name")
            and physical not in live
        )
        if unmapped:
            logger.warning(
                "anchorage_parcels: field map references fields missing "
                "from the live property layer",
                extra={"unmapped_fields": unmapped},
            )

    async def shutdown(self) -> None:
        if self.client:
            await self.client.aclose()
            self.client = None
        self._initialized = False
        logger.info("Anchorage Parcels plugin shut down")

    async def health_check(self) -> bool:
        try:
            resp = await self.client.get(
                self.plugin_config.property_layer_url, params={"f": "json"}
            )
            return resp.status_code == 200
        except Exception as e:
            logger.error(f"Health check failed: {e}")
            return False

    # ── Field-map helpers ─────────────────────────────────────────────

    def _f(self, logical: str) -> str:
        """Physical field name for a logical field-map key."""
        return self.field_map[logical]

    @property
    def _summary_fields(self) -> str:
        return ",".join(self._f(k) for k in SUMMARY_LOGICAL_FIELDS)

    @property
    def _schema_hint(self) -> str:
        """Recovery hint for an unknown field in a WHERE clause.

        The shared WhereValidator's default says "Call
        get_layer_schema", which is a tool on the GIS servers, not this
        one -- a caller following that advice here gets -32602 Unknown
        tool. Point at what exists on this server instead.
        """
        return (
            f"{CASE_SENSITIVE_NOTE} The summary fields are: "
            f"{self._summary_fields}. Use query_parcels with "
            f"out_fields='*' and limit=1 to see every field."
        )

    def _validate_where_fields(self, where: str) -> None:
        """Refuse a WHERE clause naming a field the layer does not have.

        The check and its did-you-mean are the shared validator's; the
        closing sentence is this server's own (see `_schema_hint`).
        """
        WhereValidator.validate_against_schema(
            where, self._live_fields, schema_hint=self._schema_hint
        )

    @property
    def _parcel_id_fields(self) -> List[str]:
        """The five columns a parcel number may be stored in."""
        return [
            self._f(k)
            for k in (
                "parcel_id",
                "parcel8",
                "parcel8_formatted",
                "parcel11",
                "parcel11_formatted",
            )
        ]

    # ── WHERE helpers ─────────────────────────────────────────────────

    @staticmethod
    def _sql_quote(value: str) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    @staticmethod
    def _like(expr: str, text: str, prefix: str = "%", suffix: str = "%") -> str:
        """`expr LIKE '<prefix>text<suffix>'` with `text` matched LITERALLY.

        `%` and `_` typed by a caller are data, not wildcards: an owner
        search for '_' used to match every record, and '100%' matched
        '100TH AVENUE'. They are escaped, and the ESCAPE clause is only
        added when there was something to escape.
        """
        quoted = str(text).replace("'", "''")
        if not any(ch in quoted for ch in "%_\\"):
            return f"{expr} LIKE '{prefix}{quoted}{suffix}'"
        escaped = quoted.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"{expr} LIKE '{prefix}{escaped}{suffix}' ESCAPE '\\'"

    @classmethod
    def _address_like(cls, expr: str, needle: str) -> Tuple[str, bool]:
        """LIKE clause for an address fragment; (clause, anchored).

        A fragment that begins with a digit must begin a word of the
        stored address: '44 W 15TH AVE' matched '144 W 15TH AVE' and
        '444 W 15TH AVE' as a plain substring, and '15TH AVE' matched
        '115TH AVE'. Neither layer stores a leading space or a doubled
        one, so "at the start, or after a space" is the whole rule. A
        fragment that begins with a letter is still a substring.
        """
        if not needle[:1].isdigit():
            return cls._like(expr, needle), False
        at_start = cls._like(expr, needle, prefix="")
        after_space = cls._like(expr, needle, prefix="% ")
        return f"({at_start} OR {after_space})", True

    def _assessed_clause(self, include_unassessed: Any) -> Optional[str]:
        """Exclude geometry-only shell records unless asked not to.

        ~1,000 features on this layer carry geometry and a formatted
        parcel number but NO assessment join: an empty Parcel_ID (it was
        null until 2026; both are filtered) and null Legal_Description,
        Land_Use and Appraised_Total_Value. They are
        indistinguishable from real parcels in a count, so every
        "how many parcels" answer was inflated by ~1% (98,391 -> 97,368
        for GIS_Category='Parcel'). Filtered out by default; pass
        include_unassessed=True to get them back.
        """
        if include_unassessed:
            return None
        field = self._f("parcel_id")
        return f"{field} IS NOT NULL AND {field} <> ''"

    async def _zoning_variant_map(self) -> Dict[str, List[str]]:
        """De-hyphenated zoning code -> every spelling stored on the layer.

        This field is NOT normalized: `B2C` (680 records) and `B-2C` (1)
        are distinct stored values, likewise `CER1A`/`CE-R1A` and
        `I2`/`I-2`. A caller filtering on one spelling silently misses the
        other. Fetched lazily, so queries that never mention zoning pay
        nothing, and kept for LAYER_FACTS_TTL_S. A failure degrades to
        the previous map, or to "no expansion", rather than breaking the
        query -- and is tried again after LAYER_FACTS_RETRY_S. It used to
        be remembered as "this layer has no variants" for as long as the
        container lived.
        """
        now = time.monotonic()
        if self._zoning_variants_due is not None and now < self._zoning_variants_due:
            return self._zoning_variants or {}
        variants: Dict[str, List[str]] = {}
        field = self._f("zoning")
        try:
            data = await self._layer_query(
                f"{self.plugin_config.property_layer_url}/query",
                {
                    "f": "json",
                    "where": "1=1",
                    "outFields": field,
                    "returnDistinctValues": "true",
                    "returnGeometry": "false",
                    "resultRecordCount": "2000",
                },
            )
            for feature in data.get("features") or []:
                value = ((feature.get("attributes") or {}).get(field) or "").strip()
                if value:
                    variants.setdefault(value.replace("-", "").upper(), []).append(
                        value
                    )
        except Exception:
            # Never let this optional convenience break a real query.
            logger.warning("Could not fetch %s variants; skipping expansion", field)
            self._zoning_variants_due = now + self.LAYER_FACTS_RETRY_S
            return self._zoning_variants or {}
        self._zoning_variants = variants
        self._zoning_variants_due = now + self.LAYER_FACTS_TTL_S
        return variants

    async def _expand_zoning_variants(self, where: str, caveats: "_Caveats") -> str:
        """Rewrite `Zoning_District = 'X'` to cover every stored spelling."""
        field = self._f("zoning")
        pattern = re.compile(re.escape(field) + r"\s*=\s*'([^']*)'")
        if not pattern.search(where):
            return where
        variant_map = await self._zoning_variant_map()
        if not variant_map:
            return where

        folded: List[str] = []
        # (what the caller wrote, the stored spellings used instead)
        corrected: List[Tuple[str, List[str]]] = []

        def replace(m: "re.Match[str]") -> str:
            value = m.group(1)
            siblings = variant_map.get(value.replace("-", "").upper(), [])
            others = [v for v in siblings if v != value]
            if not others:
                return m.group(0)
            if value in siblings:
                folded.extend(others)
            else:
                # 'ro' for 'RO': nothing is stored under the caller's own
                # spelling, so this is a correction, not a twin folded in.
                corrected.append((value, sorted(siblings)))
            quoted = ",".join(self._sql_quote(v) for v in sorted(siblings))
            return f"{field} IN ({quoted})"

        rewritten = pattern.sub(replace, where)
        for value, stored in corrected:
            caveats.add(
                "zoning_variants_matched",
                f"**{field} VALUE ADJUSTED:** nothing is stored as "
                f"{value!r}; matched the stored "
                f"spelling{'s' if len(stored) > 1 else ''} "
                f"{', '.join(repr(v) for v in stored)} instead (same code, "
                f"different case or hyphenation).",
            )
        if folded:
            caveats.add(
                "zoning_variants_matched",
                f"**{field} IS NOT NORMALIZED:** also matched "
                f"{', '.join(repr(v) for v in sorted(set(folded)))}, which "
                f"differ only by hyphenation. Filtering on one spelling "
                f"alone would have silently missed those records.",
            )
        return rewritten

    def _coverage_caveat(self) -> Optional[str]:
        """Warn when the layer does not cover the whole municipality.

        The GIS server emits this for the SAME layer, from the same
        maths (moa.py). PropertyInformation itself covers ~95% of the
        municipality's bounding box, so for the MOA layer this stays
        silent; it is here for a layer that really is partial (a fork, or
        a republish gone wrong). Silent, too, when coverage could not be
        computed, rather than guessed.
        """
        if self._coverage_pct is None or self._coverage_pct >= self.COVERAGE_THRESHOLD:
            return None
        pct_int = max(1, int(round(self._coverage_pct * 100)))
        return (
            f"**LIMITED COVERAGE:** this layer's extent covers "
            f"~{pct_int}% of Anchorage. Confirm the question's area of "
            f"interest falls inside the layer's coverage."
        )

    @staticmethod
    def _unassessed_caveat(include_unassessed: Any) -> Optional[str]:
        """Banner shown when the shell records are deliberately included."""
        if not include_unassessed:
            return None
        return (
            "**UNASSESSED RECORDS INCLUDED:** results contain "
            "geometry-only records with no assessment data (empty "
            "Parcel_ID; no legal description, land use or valuation). "
            "They inflate counts by ~1% and their assessment fields "
            "will be empty. Omit include_unassessed to exclude them."
        )

    def _category_clause(self, category: Optional[str]) -> Optional[str]:
        """Build the GIS_Category filter; None means no filter."""
        if category is None:
            category = DEFAULT_CATEGORY
        normalized = str(category).strip().title()
        if normalized == "All" or normalized == "":
            return None
        if normalized == DEFAULT_CATEGORY:
            both = ",".join(self._sql_quote(c) for c in LAND_CATEGORIES)
            return f"{self._f('category')} IN ({both})"
        if normalized not in CATEGORY_VALUES:
            raise ToolInputError(
                f"category must be one of {list(CATEGORY_CHOICES)} "
                f"(got {category!r}). 'Land' is every property: 'Parcel' "
                f"and 'Economic' records together. 'Lease' is a leasehold "
                f"stacked on the land it occupies; 'All' adds those."
            )
        return f"{self._f('category')} = {self._sql_quote(normalized)}"

    @staticmethod
    def _combine_where(*clauses: Optional[str]) -> str:
        parts = [c for c in clauses if c and c.strip() and c.strip() != "1=1"]
        if not parts:
            return "1=1"
        if len(parts) == 1:
            return parts[0]
        return " AND ".join(f"({p})" for p in parts)

    def _validate_out_fields(self, out_fields: Optional[str]) -> str:
        if not out_fields or not str(out_fields).strip():
            return self._summary_fields
        return OutFieldsValidator.validate(str(out_fields))

    def _clamp_limit(
        self, args: Dict[str, Any], default: int, maximum: int
    ) -> Tuple[int, Optional[str]]:
        """Clamp the limit argument to [1, maximum].

        Returns (limit, notice); the notice is a visible banner when the
        request exceeded the maximum -- silent clamping would leave the
        caller with no signal that records were withheld.
        """
        raw_limit = args.get("limit", default)
        try:
            requested = int(raw_limit)
        except (TypeError, ValueError, OverflowError):
            # OverflowError: JSON `1e999` / `Infinity` parse to float inf.
            raise ToolInputError(
                f"limit must be an integer (got {raw_limit!r})."
            ) from None
        limit = max(1, min(requested, maximum))
        note = None
        if requested > maximum:
            note = (
                f"**LIMIT CLAMPED:** requested limit={requested} exceeds "
                f"the maximum of {maximum}; returning at most {maximum}."
            )
        elif requested < 1:
            note = (
                f"**LIMIT CLAMPED:** requested limit={requested} is below "
                f"the minimum of 1; returning at most 1."
            )
        return limit, note

    @staticmethod
    def _parse_offset(args: Dict[str, Any]) -> int:
        raw_offset = args.get("offset", 0)
        try:
            return max(0, int(raw_offset))
        except (TypeError, ValueError, OverflowError):
            raise ToolInputError(
                f"offset must be an integer (got {raw_offset!r})."
            ) from None

    @staticmethod
    def _parse_flag(args: Dict[str, Any], name: str) -> bool:
        """A true/false argument, read as what the caller wrote.

        It used to be `bool(value)`, so the string "false" -- which a
        client that serialises every argument as text sends -- was true,
        and switched ON the thing it was meant to switch off. Text and
        0/1 spellings are accepted; anything else is refused rather than
        guessed at.
        """
        raw = args.get(name)
        if raw is None:
            return False
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            text = raw.strip().lower()
            if text in ("true", "1", "yes"):
                return True
            if text in ("false", "0", "no", ""):
                return False
        elif isinstance(raw, (int, float)) and raw in (0, 1):
            return bool(raw)
        raise ToolInputError(f"{name} must be true or false (got {raw!r}).")

    def _check_field_exists(self, field: str, arg_name: str) -> str:
        """Validate a single field-name argument against the live schema."""
        field = (field or "").strip()
        if not _IDENT_RE.match(field):
            raise ToolInputError(
                f"{arg_name} must be a single field name "
                f"(got {field!r}). {CASE_SENSITIVE_NOTE}"
            )
        if self._live_fields and field not in self._live_fields:
            suggestion = difflib.get_close_matches(
                field, sorted(self._live_fields), n=1, cutoff=0.6
            )
            hint = f" Did you mean {suggestion[0]!r}?" if suggestion else ""
            raise ToolInputError(
                f"{arg_name} {field!r} is not a field on the property "
                f"layer.{hint} {CASE_SENSITIVE_NOTE}"
            )
        return field

    # ── HTTP / query plumbing ─────────────────────────────────────────

    @staticmethod
    def _arcgis_error_text(err: Any) -> str:
        """Non-empty message from an ArcGIS error object."""
        if not isinstance(err, dict):
            return str(err) or "unknown ArcGIS error"
        parts: List[str] = []
        code = err.get("code")
        if code is not None:
            parts.append(f"code {code}")
        msg = (err.get("message") or "").strip()
        if msg:
            parts.append(msg)
        details = [str(d) for d in (err.get("details") or []) if d]
        if details:
            parts.append("; ".join(details))
        return " -- ".join(parts) or (
            "ArcGIS returned an error with no message (usually a transient "
            "server blip -- retry the request)"
        )

    @classmethod
    def _is_transient_arcgis_error(cls, err: Any) -> bool:
        """5xx-class codes and empty-message errors are transient."""
        if not isinstance(err, dict):
            return False
        if err.get("code") in (500, 502, 503, 504):
            return True
        return not (err.get("message") or "").strip()

    async def _layer_query(self, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """GET a layer endpoint, retrying transient upstream failures.

        Retries httpx transport/timeout errors, HTTP 5xx, and transient
        ArcGIS error bodies; raises immediately (with a rewritten,
        actionable message) on real errors. The transport retry is also
        what recovers a pooled connection that went stale while the
        Lambda container was frozen between invocations.

        Inside a tool call every attempt draws on ONE time budget (see
        `execute_tool`). The retries used to get a full HTTP timeout
        each -- three times 20s against a 28s Lambda -- so a hung
        upstream had the Lambda killed mid-retry and the caller handed
        an opaque gateway error instead of a tool error it could read.
        """
        last_desc = "unknown error"
        attempt = 0
        deadline = _DEADLINE.get()
        out_of_time = False
        while attempt < self.ARCGIS_MAX_ATTEMPTS:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                out_of_time = True
                break
            attempt += 1
            transient = False
            try:
                request = self.client.get(url, params=params)
                if remaining is None:
                    resp = await request
                else:
                    resp = await asyncio.wait_for(request, timeout=remaining)
            except asyncio.TimeoutError:
                out_of_time = True
                last_desc = "no response before the time budget ran out"
                break
            except (httpx.TransportError, httpx.TimeoutException) as e:
                transient, last_desc = True, f"network error: {e!r}"
            else:
                status = resp.status_code
                if status >= 500:
                    transient, last_desc = True, f"upstream HTTP {status}"
                elif status >= 400:
                    raise RuntimeError(
                        f"Feature Service error (HTTP {status}): {resp.text[:200]}"
                    )
                else:
                    try:
                        payload = resp.json()
                    except Exception as e:
                        raise ValueError(
                            "Feature Service returned non-JSON "
                            f"(content-type "
                            f"{resp.headers.get('content-type', '?')})"
                        ) from e
                    err = payload.get("error") if isinstance(payload, dict) else None
                    if not err:
                        return payload
                    if self._is_transient_arcgis_error(err):
                        transient = True
                        last_desc = self._arcgis_error_text(err)
                    else:
                        raise RuntimeError(
                            self._rewrite_arcgis_error(
                                self._arcgis_error_text(err),
                                has_where="where" in params,
                                has_out_fields="outFields" in params,
                            )
                        )
            if not transient or attempt >= self.ARCGIS_MAX_ATTEMPTS:
                break
            backoff = self.ARCGIS_RETRY_BACKOFF_S * attempt
            if deadline is not None and time.monotonic() + backoff >= deadline:
                out_of_time = True
                break
            await asyncio.sleep(backoff)
        if out_of_time:
            raise RuntimeError(
                f"The Feature Service did not answer within the "
                f"{self.plugin_config.timeout}s this server allows for one "
                f"tool call (after {attempt} attempt(s); last: {last_desc}). "
                f"The upstream is slow or unreachable -- this is NOT 'no "
                f"results'. Retry shortly."
            )
        raise RuntimeError(
            f"Feature Service request failed after {attempt} attempt(s): {last_desc}"
        )

    def _rewrite_arcgis_error(
        self,
        full: str,
        has_where: bool = False,
        has_out_fields: bool = False,
    ) -> str:
        """Turn raw ArcGIS REST errors into actionable instructions.

        Same pattern as the GIS servers' `_rewrite_arcgis_error`,
        adapted to this plugin's fixed layer:
        there is no get_layer_schema tool here, so recovery hints name
        the closest real field (difflib) and point at out_fields='*'.
        """
        m = re.search(r"[Ii]nvalid\s+field\s*:?\s*([A-Za-z0-9_]+)", full)
        if m:
            bad = m.group(1)
            suggestion = ""
            if self._live_fields:
                close = difflib.get_close_matches(
                    bad, sorted(self._live_fields), n=1, cutoff=0.6
                )
                if close:
                    suggestion = f" Did you mean '{close[0]}'?"
            return (
                f"Field '{bad}' does not exist on the property layer."
                f"{suggestion} Field names are CASE-SENSITIVE. The "
                f"summary fields are: {self._summary_fields}. Use "
                f"query_parcels with out_fields='*' and limit=1 to see "
                f"every field. (Underlying error: {full})"
            )
        if "Invalid query parameters" in full:
            hint_parts = []
            if has_out_fields:
                hint_parts.append(
                    "out_fields may reference a field that does not exist "
                    "(ArcGIS does not name it in the error). Try "
                    "out_fields='*' to confirm, then narrow."
                )
            if has_where:
                hint_parts.append(
                    "the WHERE clause may reference a missing field or use "
                    "the wrong type (string values must be single-quoted)."
                )
            hint_parts.append(
                "Field names are CASE-SENSITIVE. The summary fields are: "
                f"{self._summary_fields}."
            )
            return f"{full}\n\nLikely cause: " + " ".join(hint_parts)
        return full

    async def _fetch_count(self, where: str) -> Optional[int]:
        """Total records matching a WHERE clause (returnCountOnly)."""
        try:
            data = await self._layer_query(
                f"{self.plugin_config.property_layer_url}/query",
                {"f": "json", "where": where, "returnCountOnly": "true"},
            )
            return data.get("count")
        except Exception as e:
            logger.warning(f"count query failed for where={where!r}: {e}")
            return None

    async def _total_for_page(
        self,
        where: str,
        records: List[Dict[str, Any]],
        limit: int,
        exceeded: bool,
    ) -> Optional[int]:
        """Total records matching `where`, for a page already fetched.

        A page shorter than the limit IS the whole result, so the count
        endpoint is only consulted when the page came back full -- the
        one case where more may exist. None means the count could not be
        established, which is not the same as "no more".
        """
        if len(records) < limit and not exceeded:
            return len(records)
        return await self._fetch_count(where)

    async def _fetch_distinct_count(self, where: str, field: str) -> Optional[int]:
        """How many distinct values `field` takes under a WHERE clause.

        The server counts distinct NON-NULL values, so this can be one
        short of the number of groups a statistics query returns."""
        try:
            data = await self._layer_query(
                f"{self.plugin_config.property_layer_url}/query",
                {
                    "f": "json",
                    "where": where,
                    "outFields": field,
                    "returnDistinctValues": "true",
                    "returnCountOnly": "true",
                    "returnGeometry": "false",
                },
            )
            return data.get("count")
        except Exception as e:
            logger.warning(f"distinct count failed for {field}: {e}")
            return None

    async def _query_property_layer(
        self,
        where: str,
        out_fields: str,
        limit: int,
        offset: int = 0,
        order_by: Optional[str] = None,
        extra_params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """Fetch up to `limit` attribute rows, paging past the server's
        maxRecordCount with resultOffset.

        Returns (records, exceeded_transfer_limit) where the flag is
        True when the server reported more rows remain past the last
        page fetched.
        """
        records: List[Dict[str, Any]] = []
        exceeded = False
        while len(records) < limit:
            want = min(self.SERVER_PAGE_SIZE, limit - len(records))
            params: Dict[str, Any] = {
                "f": "json",
                "where": where,
                "outFields": out_fields,
                "returnGeometry": "false",
                "resultRecordCount": str(want),
                "resultOffset": str(offset + len(records)),
            }
            if order_by:
                params["orderByFields"] = order_by
            if extra_params:
                params.update(extra_params)
            data = await self._layer_query(
                f"{self.plugin_config.property_layer_url}/query", params
            )
            feats = data.get("features") or []
            records.extend(f.get("attributes") or {} for f in feats)
            exceeded = bool(data.get("exceededTransferLimit"))
            if not feats or (len(feats) < want and not exceeded):
                break
        return records[:limit], exceeded

    # ── Formatting (same conventions as the GIS servers) ──────────────

    @staticmethod
    def _with_retrieved_footer(text: str) -> str:
        # Stamp every tool response with a UTC retrieval timestamp so
        # models can tell stale outputs from fresh ones. Skip when a
        # provenance header already carries a Retrieved: line.
        if not text or "Retrieved:" in text:
            return text
        retrieved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return f"{text}\n\n_Retrieved: {retrieved_at}_"

    @staticmethod
    def _ms_to_iso_smart(ms: Any) -> Any:
        # Midnight UTC -> date-only; non-midnight -> full ISO; on
        # failure return the raw value (losing data is worse than
        # showing epoch ms). Ported from anchorage_gis.
        if ms is None or ms == "":
            return ms
        try:
            dt = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
        except (ValueError, TypeError, OSError, OverflowError):
            return ms
        if dt.hour == dt.minute == dt.second == dt.microsecond == 0:
            return dt.strftime("%Y-%m-%d")
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    def _provenance(
        self,
        where: Optional[str] = None,
        out_fields: Optional[str] = None,
        limit: Optional[int] = None,
        source_url: Optional[str] = None,
    ) -> List[str]:
        lines = [f"Source: {source_url or self.plugin_config.property_layer_url}"]
        query_parts = []
        if where is not None:
            query_parts.append(f"where={where!r}")
        if out_fields is not None:
            query_parts.append(f"outFields={out_fields!r}")
        if limit is not None:
            query_parts.append(f"resultRecordCount={limit}")
        if query_parts:
            lines.append(f"Query: {', '.join(query_parts)}")
        retrieved_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        lines.append(f"Retrieved: {retrieved_at}")
        return lines

    def _date_field_names(self) -> List[str]:
        """Fields whose RAW value is epoch milliseconds.

        Structured output carries raw values; this is the decode map a
        consumer needs to turn them into dates. The prose rendering
        converts them to ISO, the structured rows deliberately do not.
        """
        if self._date_fields:
            return sorted(self._date_fields)
        return sorted({self._f("deed_date"), self._f("pub_date")})

    def _envelope(
        self,
        query: Dict[str, Any],
        summary: Dict[str, Any],
        caveats: "_Caveats",
        **payload: Any,
    ) -> Dict[str, Any]:
        """Assemble the {query, summary, <payload>, caveats} envelope.

        One shape across every tool, so a model that learns it once can
        read any of them. `payload` is `rows=` for list tools, or
        `result=` + `candidates=` for the single-record tool.
        """
        envelope: Dict[str, Any] = {
            "query": query,
            "summary": {
                "date_fields_epoch_ms": self._date_field_names(),
                **summary,
            },
            "caveats": caveats.as_list(),
        }
        envelope.update(payload)
        return envelope

    @staticmethod
    def _render_caveats(lines: List[str], caveats: "_Caveats") -> None:
        """Render every caveat into the prose.

        Called on EVERY return path so that anything in structured
        `caveats` is also visible to a model reading the text.
        """
        lines.extend(caveats.messages)

    def _render_value(self, key: str, value: Any) -> Any:
        if value is None or value == "":
            return value
        if key in self._date_fields or (
            not self._date_fields and key in (self._f("deed_date"), self._f("pub_date"))
        ):
            return self._ms_to_iso_smart(value)
        return value

    def _format_records(
        self,
        records: List[Dict[str, Any]],
        limit: int,
        total_count: Optional[int] = None,
        where: Optional[str] = None,
        out_fields: Optional[str] = None,
        heading: Optional[str] = None,
        caveats: Optional["_Caveats"] = None,
        truncation_advice: Optional[str] = None,
        more_exist: bool = False,
        last_page: bool = False,
    ) -> str:
        """List records with provenance header, TOTAL COUNT line, and a
        truncation banner (conventions from anchorage_gis
        `_format_query_results`).

        All banners -- the truncation notice raised here and any the
        caller already recorded (LIMIT CLAMPED, MORE PAGES, ...) -- come
        from the single `caveats` list, which is also what structured
        output serialises. Text and structuredContent therefore cannot
        disagree about what went wrong."""
        caveats = caveats if caveats is not None else _Caveats()
        lines = self._provenance(where=where, out_fields=out_fields, limit=limit)
        # `last_page`: a paged caller reached the end. The page is then
        # fewer records than the total without anything being withheld.
        truncated = (
            not last_page
            and total_count is not None
            and len(records) > 0
            and total_count > len(records)
        )
        advice = truncation_advice or (
            "Use the TOTAL COUNT line below for 'how many?' questions, or "
            "page with offset / narrow the WHERE clause."
        )
        if truncated:
            caveats.add_first(
                "results_truncated",
                f"**TRUNCATED:** returned {len(records)} of "
                f"{total_count:,} matching records (limit={limit}). The "
                f"records below are a SAMPLE -- do not generalize counts "
                f"or totals from them. {advice}",
            )
        elif total_count is None and more_exist and records:
            # The server said more rows remain but the count could not be
            # fetched: still say so, rather than present a full page as
            # the whole answer.
            caveats.add_first(
                "results_truncated",
                f"**TRUNCATED:** returned the first {len(records)} matching "
                f"records (limit={limit}); MORE EXIST, but the total could "
                f"not be counted. The records below are a SAMPLE -- do not "
                f"generalize counts or totals from them. {advice}",
            )
        self._render_caveats(lines, caveats)
        lines.append("")
        if heading:
            lines.append(heading)
        if not records:
            lines.append("No records returned.")
            return "\n".join(lines)
        count_part = f"{len(records)}"
        if total_count is not None:
            count_part += f" of {total_count:,} total"
        lines.append(f"Returned {count_part} record(s) (limit: {limit}).")
        if total_count is not None:
            lines.append(
                f"TOTAL COUNT (records matching the WHERE clause): "
                f"{total_count:,}. This is the answer to 'how many?' -- "
                f"use it directly instead of counting the records below."
            )
        lines.append("")

        columns = self._ordered_columns(records)
        empty_columns = self._all_null_columns(records, columns)
        # The category discriminator is structural -- it is populated on
        # every row including the unassessed shells, so it must not on its
        # own make a page of empty records look informative.
        category_field = self._f("category")
        substantive = [c for c in columns if c != category_field]

        if substantive and all(c in empty_columns for c in substantive):
            # Every field the caller actually asked for is empty on every
            # row. Rendering the grid would cost thousands of tokens to say
            # nothing; say it in one line instead.
            message = (
                f"{len(records):,} record(s) matched but ALL requested "
                f"fields ({', '.join(substantive)}) are null for every "
                f"record on this page."
            )
            if total_count is not None:
                message += f" TOTAL COUNT: {total_count:,}."
            message += (
                " Try different out_fields, or see `include_unassessed` "
                "in the tool description -- these are most likely "
                "geometry-only records with no assessment data."
            )
            caveats.add("all_fields_null", message)
            lines.append(message)
            return "\n".join(lines)

        if empty_columns:
            # Drop columns that are null on every row rather than
            # rendering an all-empty column once per record.
            columns = [c for c in columns if c not in empty_columns]
            caveats.add(
                "empty_columns_dropped",
                f"Columns omitted because they are null for every record "
                f"on this page: {', '.join(empty_columns)}.",
            )
            lines.append(caveats.messages[-1])
            lines.append("")

        if len(records) > self.COMPACT_FORMAT_THRESHOLD:
            # Large result sets: pipe-delimited table (header row +
            # one row per record) instead of per-record blocks, which
            # cost ~3x the bytes of the data they carry.
            lines.append(
                f"(Compact format: {len(records)} records, one "
                f"pipe-delimited row each; the first row is the header.)"
            )
            lines.append(" | ".join(columns))
            for record in records:
                lines.append(
                    " | ".join(
                        self._table_cell(self._render_value(k, record.get(k)))
                        for k in columns
                    )
                )
            lines.append("")
        else:
            for i, record in enumerate(records, 1):
                lines.append(f"Record {i}:")
                for key in columns:
                    lines.append(f"  {key}: {self._render_value(key, record.get(key))}")
                lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _ordered_columns(records: List[Dict[str, Any]]) -> List[str]:
        """Union of keys across records, preserving first-seen order."""
        columns: List[str] = []
        seen = set()
        for record in records:
            for key in record:
                if key not in seen:
                    seen.add(key)
                    columns.append(key)
        return columns

    @staticmethod
    def _all_null_columns(
        records: List[Dict[str, Any]], columns: List[str]
    ) -> List[str]:
        """Columns whose value is null/empty on EVERY row of this page."""
        return [
            c for c in columns if all(record.get(c) in (None, "") for record in records)
        ]

    @staticmethod
    def _table_cell(value: Any) -> str:
        if value is None:
            return ""
        return str(value).replace("|", "\\|")

    def _no_data_hint(self, where_clause: str) -> str:
        """Recovery hints appended after an empty result (pattern from
        anchorage_gis `_no_data_hint`, specialized for this layer)."""
        normalized = (where_clause or "").strip()
        if not normalized or normalized == "1=1":
            return ""
        return (
            "\n\n_If you expected matches:_\n"
            f"- Records are split by {self._f('category')} "
            f"('Parcel', 'Lease', 'Economic') -- the default leaves "
            f"'Lease' records out; retry with category='All'.\n"
            f"- Parcel IDs: {self._f('parcel_id')} stores 11 digits with "
            f"no hyphens (e.g. '00215132000'); "
            f"{self._f('parcel8_formatted')} stores '002-151-32'. Try "
            f"dropping/adding hyphens, or use find_parcel which tries "
            f"all four formats automatically.\n"
            f"- Owner names and addresses are stored UPPERCASE (e.g. "
            f"'MUNICIPALITY OF ANCHORAGE', '144 W 15TH AVE').\n"
            "- For TEXT fields, exact `=` is strict; try "
            "`Field LIKE '%substring%'` (% is the wildcard).\n"
            f"- {CASE_SENSITIVE_NOTE}"
        )

    @staticmethod
    def _fmt_money(value: Any) -> str:
        if value is None or value == "":
            return "--"
        try:
            return f"${float(value):,.0f}"
        except (TypeError, ValueError):
            return str(value)

    # ── Tool: find_parcel ─────────────────────────────────────────────

    FUZZY_CANDIDATES_SHOWN = 5
    FUZZY_CANDIDATE_ROWS = 50

    def _parcel_number_wheres(
        self, parcel_id: str, variants: List[str]
    ) -> Tuple[str, Optional[str], Optional[str]]:
        """The WHERE for a parcel-number lookup; then, for an 11-digit
        number, the base-number WHERE to fall back to when it matches
        nothing, and the note to attach if that fallback finds rows.

        A base number ('002-151-32') means every record under it. An
        11-digit number ('012-182-04-001') names ONE record, but the
        lookup used to add the base number to the same IN list, so
        asking for unit 001 of a condominium returned all 24 units as an
        exact match, and get_parcel_details answered "which unit?" to a
        caller who had just said which. Now the 11-digit number is
        tried alone first; only when no record carries it does the base
        number apply, and the result says so.
        """
        fields = self._parcel_id_fields

        def where_for(values: List[str]) -> str:
            in_list = ",".join(self._sql_quote(v) for v in values)
            return "(" + " OR ".join(f"{f} IN ({in_list})" for f in fields) + ")"

        digits = _parcel_digits(parcel_id)
        if digits is None or len(digits) < 9:
            return where_for(variants), None, None
        base8, sub3 = _parcel_base_and_sub(parcel_id)
        base_forms = [base8, f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}"]
        exact_forms = [v for v in variants if v not in base_forms]
        note = (
            f"No record numbered `{base8}{sub3}` was found. What follows "
            f"matched on the base number `{base_forms[1]}`, not the "
            f"sub-parcel `{sub3}`: check it is the parcel meant."
        )
        return where_for(exact_forms), where_for(base_forms), note

    async def _find_parcel(self, args: Dict[str, Any]) -> _ToolOutput:
        parcel_id = str(args.get("parcel_id") or "").strip()
        if not parcel_id:
            raise ToolInputError("parcel_id is required")
        limit, clamp_note = self._clamp_limit(args, default=10, maximum=100)
        out_fields = self._validate_out_fields(args.get("out_fields"))
        category_clause = self._category_clause(args.get("category"))

        variants = _normalize_parcel_variants(parcel_id)
        if not variants:
            raise ToolInputError(
                f"Could not extract a parcel number from {parcel_id!r}. "
                f"Provide an ID like '002-151-32', '00215132', "
                f"'00215132000', or '002-151-32-000'. {_PARCEL_ID_HELP}"
            )
        number_where, base_where, fallback_note = self._parcel_number_wheres(
            parcel_id, variants
        )
        where = self._combine_where(number_where, category_clause)

        caveats = _Caveats()
        caveats.add("limit_clamped", clamp_note)
        query = {
            "parcel_id": parcel_id,
            "category": args.get("category"),
            "out_fields": out_fields,
            "limit": limit,
            "where": where,
            "variants_tried": variants,
        }

        # The number as given, in the category asked for; then the same
        # number in ANY category; only then the base-number fallback, in
        # the same two steps. A Lease or Economic record carries its own
        # number, and the default leaves Lease records out: without the second
        # step `01030203001` (a Lease) read as "no such parcel" to a
        # caller who had the right number and never named a category.
        attempts = [(number_where, category_clause, None)]
        if category_clause:
            attempts.append((number_where, None, None))
        if base_where:
            attempts.append((base_where, category_clause, fallback_note))
            if category_clause:
                attempts.append((base_where, None, fallback_note))
        records, exceeded, base_note, widened = [], False, None, False
        for number_clause, category_part, note in attempts:
            where = self._combine_where(number_clause, category_part)
            records, exceeded = await self._query_property_layer(
                where, out_fields, limit
            )
            if records:
                base_note = note
                widened = bool(category_clause) and category_part is None
                query["where"] = where
                break
        if records and widened:
            searched = str(args.get("category") or DEFAULT_CATEGORY).strip().title()
            cat_field = self._f("category")
            found_in = sorted(
                {str(r[cat_field]) for r in records if r.get(cat_field) is not None}
            )
            caveats.add(
                "other_category_match",
                f"**NOT A '{searched}' RECORD:** nothing under category "
                f"'{searched}' has this number"
                + (
                    ""
                    if args.get("category")
                    else " (the default: 'Parcel' and 'Economic' records)"
                )
                + ". What follows was found under "
                + (
                    " / ".join(f"'{c}'" for c in found_in)
                    if found_in
                    else "another category"
                )
                + ". A 'Lease' record is a leasehold on land that usually "
                "has its own record; an 'Economic' record is a property "
                "the assessor files without a 'Parcel' record. "
                "Pass that category to get_parcel_details.",
            )
        if records:
            # A base number can name a whole condominium: without a count
            # the first `limit` units read as the complete answer.
            total = await self._total_for_page(where, records, limit, exceeded)
            caveats.add_first("base_number_match", base_note)
            how = (
                "matched on the base number, not the sub-parcel"
                if base_note
                else "exact match"
            )
            shown = f"{len(records)}"
            if total is not None and total > len(records):
                shown += f" of {total:,}"
            heading = (
                f"## Parcel lookup: `{parcel_id}` -> "
                f"{shown} record(s) ({how})\n"
                f"Variants tried ({len(variants)}): "
                + ", ".join(f"`{v}`" for v in variants)
                + "\n"
            )
            text = self._format_records(
                records,
                limit,
                total_count=total,
                where=where,
                out_fields=out_fields,
                heading=heading,
                caveats=caveats,
                truncation_advice=(
                    "Raise `limit` (maximum 100), or page through all of "
                    "them with query_parcels and offset."
                ),
                more_exist=exceeded,
            )
            return _ToolOutput(
                text,
                self._envelope(
                    query,
                    {
                        "returned_count": len(records),
                        "total_count": total,
                        "truncated": bool(
                            (total is not None and total > len(records))
                            or (total is None and exceeded)
                        ),
                        "exact_match": base_note is None,
                    },
                    caveats,
                    rows=records,
                ),
            )

        # Zero exact hits -> near misses, clearly labelled as fuzzy.
        #
        # The search is for the 8-digit BASE the lookup itself used. It
        # used to take the first six digits of whatever was typed, text
        # and all; fetch five rows in no order, so one condo complex
        # could fill the list; and treat a failed search as "no
        # candidates", which reads as "no such parcel".
        #
        # Parcel_ID is stored without hyphens, so the digits alone are
        # the whole search. A second clause used to look for the
        # hyphenated form in the same column, where it can never occur.
        id_field = self._f("parcel_id")
        base8 = (_parcel_base_and_sub(parcel_id) or ("",))[0]
        compact = base8.lstrip("0")
        candidates: List[Dict[str, Any]] = []
        more_candidates = False
        search_failed = ""
        # Three digits match thousands of parcels: no shortlist drawn
        # from them means anything.
        if len(compact) >= 4:
            like_where = self._combine_where(
                f"{id_field} LIKE '%{compact}%'",
                category_clause,
            )
            try:
                found, exceeded = await self._query_property_layer(
                    like_where,
                    self._summary_fields,
                    self.FUZZY_CANDIDATE_ROWS,
                    order_by=id_field,
                )
            except Exception as e:
                logger.warning("find_parcel fuzzy search failed: %s", type(e).__name__)
                search_failed = str(e) or type(e).__name__
            else:
                seen: set = set()
                for row in found:
                    key = row.get(id_field)
                    if key in seen:
                        continue
                    seen.add(key)
                    candidates.append(row)
                more_candidates = (
                    len(candidates) > self.FUZZY_CANDIDATES_SHOWN
                    or len(found) >= self.FUZZY_CANDIDATE_ROWS
                    or exceeded
                )
                candidates = candidates[: self.FUZZY_CANDIDATES_SHOWN]

        lines = [
            f"## Parcel lookup: no exact match for `{parcel_id}`",
            f"Variants tried ({len(variants)}): "
            + ", ".join(f"`{v}`" for v in variants),
            "",
        ]
        if candidates:
            caveats.add(
                "fuzzy_match",
                f"**FUZZY candidates** (LIKE '%{compact}%' on "
                f"{id_field} -- these are NOT exact matches, "
                f"verify before using):",
            )
            if more_candidates:
                caveats.add(
                    "list_truncated",
                    f"Only the first {len(candidates)} fuzzy candidates "
                    "are listed; other parcel numbers containing these "
                    "digits may exist.",
                )
        elif search_failed:
            caveats.add(
                "fuzzy_search_failed",
                "The search for near matches could not be completed "
                f"({search_failed}). That is NOT evidence the parcel is "
                "absent: try again, or retry with category='All'.",
            )
        else:
            caveats.add(
                "no_fuzzy_candidates",
                "No fuzzy candidates either. The parcel may not exist, "
                "or it may be filed under a different category -- retry "
                "with category='All'.",
            )
        # Render every caveat, so nothing in structured output is absent
        # from the text a model actually reads.
        self._render_caveats(lines, caveats)
        if candidates:
            lines.append("")
            for c in candidates:
                pid = c.get(self._f("parcel_id"))
                addr = c.get(self._f("situs_address"))
                owner = c.get(self._f("owner_name"))
                lines.append(f"- `{pid}` -- {addr} -- {owner}")
            lines.append("")
            lines.append(
                "_Pick the right candidate and call get_parcel_details "
                "with its exact ID._"
            )
        return _ToolOutput(
            "\n".join(lines),
            self._envelope(
                query,
                {
                    "returned_count": len(candidates),
                    "total_count": 0,
                    "truncated": False,
                    "exact_match": False,
                },
                caveats,
                rows=candidates,
            ),
        )

    # ── Tool: get_parcel_details ──────────────────────────────────────

    async def _get_parcel_details(self, args: Dict[str, Any]) -> _ToolOutput:
        parcel_id = str(args.get("parcel_id") or "").strip()
        if not parcel_id:
            raise ToolInputError("parcel_id is required")
        variants = _normalize_parcel_variants(parcel_id)
        if not variants:
            raise ToolInputError(
                f"Could not extract a parcel number from {parcel_id!r}. "
                f"Provide an ID like '002-151-32' or '00215132000'. "
                f"{_PARCEL_ID_HELP}"
            )
        where, base_where, fallback_note = self._parcel_number_wheres(
            parcel_id, variants
        )
        # Unlike the list tools, no category filter unless one is asked
        # for: a parcel number names its record whatever it is filed as.
        # The argument exists for the few numbers filed under two
        # categories at once, which nothing else can tell apart.
        category = args.get("category")
        category_clause = (
            self._category_clause(category) if category not in (None, "") else None
        )
        # Geometry-only records (no assessment join: an empty Parcel_ID
        # and nothing else) are left out, as every other tool leaves them
        # out. About 90 parcel numbers carry one beside a real record,
        # and the lookup then asked "which record?" offering a candidate
        # with an empty ID that could not be passed back -- when there
        # was only one record with anything in it. They are looked at
        # only when the number names nothing else (below).
        assessed = self._assessed_clause(False)
        number_where = self._combine_where(where, category_clause)
        where = self._combine_where(where, category_clause, assessed)
        if base_where:
            base_where = self._combine_where(base_where, category_clause, assessed)

        caveats = _Caveats()
        query = {
            "parcel_id": parcel_id,
            "category": category,
            "where": where,
            "variants_tried": variants,
        }

        records, _ = await self._query_property_layer(where, "*", 2)
        base_note = None
        shell_count = 0
        if not records:
            # Before falling back to the base number: the number may be
            # that of a geometry-only record. Answering "no such record,
            # here is its neighbour" would be wrong; it exists.
            records, _ = await self._query_property_layer(number_where, "*", 2)
            if records:
                shell_count = len(records)
                if shell_count > 1:
                    shell_count = await self._fetch_count(number_where) or shell_count
                where = number_where
                query["where"] = where
                records = records[:1]
        if not records and base_where:
            records, _ = await self._query_property_layer(base_where, "*", 2)
            if records:
                where, base_note = base_where, fallback_note
                query["where"] = where
        if not records:
            # Zero-result branch: it MUST still emit conforming
            # structured content, not short-circuit past it.
            caveats.add(
                "no_results",
                f"No property record found for `{parcel_id}`. "
                f"Try `find_parcel('{parcel_id}')` -- it adds a fuzzy "
                f"fallback and can search Lease/Economic records with "
                f"category='All'."
                + (
                    f" This lookup was limited to category={category!r}; "
                    f"omit it to search every category."
                    if category_clause
                    else ""
                ),
            )
            return _ToolOutput(
                "\n".join(caveats.messages),
                self._envelope(
                    query,
                    {
                        "match_count": 0,
                        "match_count_is_lower_bound": False,
                        "resolved": False,
                    },
                    caveats,
                    result=None,
                    candidates=[],
                ),
            )
        # Set only when rows came back for the base number instead of
        # the sub-parcel asked for; a miss above needs no such note.
        caveats.add("base_number_match", base_note)
        if shell_count:
            polygons = f" ({shell_count} polygons carry it)" if shell_count > 1 else ""
            base8 = _parcel_base_and_sub(parcel_id)[0]
            base_formatted = f"{base8[0:3]}-{base8[3:6]}-{base8[6:8]}"
            caveats.add(
                "unassessed_record",
                f"**NO ASSESSMENT RECORD:** `{parcel_id}` is on the layer as "
                f"geometry only{polygons}. No owner, address, valuation or "
                f"legal description is joined to it, which is why the "
                f"fields below are empty: the lookup worked, the assessment "
                f"roll has nothing under this number. Other records can "
                f"share its base number: try find_parcel('{base_formatted}', "
                f"category='All').",
            )
        match_count, is_lower_bound = max(1, shell_count), False
        full_record = records[0]
        same_record = False
        categories: List[str] = []
        if len(records) > 1:
            # Condos share a parcel root; Parcel_ID_Count > 1 marks it.
            # Refetch slim columns so every unit is listed -- large
            # complexes have far more units than one detail page's worth.
            slim_fields = ",".join(
                self._f(k)
                for k in (
                    "parcel_id",
                    "category",
                    "condo_unit",
                    "situs_address",
                    "owner_name",
                )
            )
            (records, exceeded), total = await asyncio.gather(
                self._query_property_layer(
                    where,
                    slim_fields,
                    self.MAX_LIMIT,
                    order_by=self._f("parcel_id"),
                ),
                self._fetch_count(where),
            )
            if total is None:
                total = f"{len(records)}+" if exceeded else len(records)
            # `total` is a "N+" string when the count endpoint failed and
            # the page was capped. Structured output keeps the number and
            # the fact that it is only a lower bound in separate fields
            # rather than shipping a string where a count belongs.
            if isinstance(total, int):
                match_count, is_lower_bound = total, False
            else:
                match_count, is_lower_bound = len(records), True
            id_field, cat_field = self._f("parcel_id"), self._f("category")
            distinct_ids = {r.get(id_field) for r in records}
            categories = sorted({str(r.get(cat_field)) for r in records})
            # Every row carrying ONE parcel number: there is no "exact
            # 11-digit ID" left to ask for. Asking anyway sent the caller
            # round in a circle -- the ID they had just passed came back
            # as a list of itself.
            same_record = (
                not exceeded
                and len(distinct_ids) == 1
                and bool(next(iter(distinct_ids)))
            )
        if len(records) > 1 and same_record and len(categories) == 1:
            # A multipart parcel: one assessment record drawn as several
            # polygons. The parts differ only in their geometry fields.
            caveats.add(
                "multipart_parcel",
                f"**MULTIPART PARCEL:** `{full_record.get(id_field)}` is one "
                f"assessment record drawn as {match_count} separate polygons. "
                f"It is shown once: the assessment fields are the same on "
                f"every part, while geometry fields such as Shape__Area "
                f"describe ONE polygon, not the whole parcel. Count it as "
                f"one parcel, not {match_count}.",
            )
        elif len(records) > 1:
            if same_record:
                caveats.add(
                    "multiple_records",
                    f"`{parcel_id}` is filed under {len(categories)} "
                    f"categories at once ({', '.join(categories)}) with the "
                    f"same parcel number. Call get_parcel_details again "
                    f"with category= one of those:",
                )
            else:
                caveats.add(
                    "multiple_records",
                    f"`{parcel_id}` matches {total} records (condo "
                    f"units and lease records share parcel roots). "
                    f"Which unit do you want? Pass the exact 11-digit "
                    f"{self._f('parcel_id')} to get_parcel_details:",
                )
            lines: List[str] = []
            self._render_caveats(lines, caveats)
            lines.append("")
            for r in records:
                lines.append(
                    f"- `{r.get(self._f('parcel_id'))}` "
                    f"[{r.get(self._f('category'))}] "
                    f"unit={r.get(self._f('condo_unit')) or '--'} -- "
                    f"{r.get(self._f('situs_address'))} -- "
                    f"{r.get(self._f('owner_name'))}"
                )
            if exceeded or (isinstance(total, int) and total > len(records)):
                truncation = (
                    f"**LIST TRUNCATED:** showing the first "
                    f"{len(records)} of {total} matching records. Page "
                    f"through the rest with query_parcels using the "
                    f"same parcel number and an offset."
                )
                caveats.add("list_truncated", truncation)
                lines.append("")
                lines.append(truncation)
            return _ToolOutput(
                "\n".join(lines),
                self._envelope(
                    query,
                    {
                        "match_count": match_count,
                        "match_count_is_lower_bound": is_lower_bound,
                        "resolved": False,
                    },
                    caveats,
                    result=None,
                    candidates=records,
                ),
            )

        r = full_record

        def v(logical: str) -> Any:
            physical = self._f(logical)
            return self._render_value(physical, r.get(physical))

        def line(label: str, logical: str, money: bool = False) -> str:
            raw = v(logical)
            shown = self._fmt_money(raw) if money else raw
            if shown is None or shown == "":
                shown = "--"
            return f"- {label}: {shown}"

        appraisal_year = v("appraisal_year")
        prev_year = prev2_year = ""
        try:
            prev_year = f" ({int(appraisal_year) - 1})"
            prev2_year = f" ({int(appraisal_year) - 2})"
        except (TypeError, ValueError):
            pass

        lines = self._provenance(where=where, out_fields="*", limit=1)
        if len(caveats):
            lines.append("")
            self._render_caveats(lines, caveats)
        lines += [
            "",
            f"# Parcel {v('parcel_id')} -- {v('situs_address') or 'no situs address'}",
            "",
            "## Identity & legal",
            line("Parcel ID (11-digit)", "parcel_id"),
            line("Parcel ID (formatted)", "parcel8_formatted"),
            line("Category", "category"),
            line("Legal description", "legal_description"),
            line("Property type", "property_type"),
            line("Class", "property_class"),
            line("Condo unit", "condo_unit"),
            "",
            "## Situs & land",
            line("Address", "situs_address"),
            line("Zoning district", "zoning"),
            line("Land use", "land_use"),
            line("Lot size (sq ft)", "lot_size"),
            line("Acreage (CAMA)", "acreage"),
            line("Living units", "living_units"),
            line("Year built", "year_built"),
            "",
            "## Owner (mailing address of record)",
            line("Owner", "owner_name"),
            f"- Mailing: {v('owner_address') or '--'}, "
            f"{v('owner_city') or '--'}, {v('owner_state') or '--'} "
            f"{v('owner_zip') or ''}".rstrip(),
            "",
            f"## Valuation (appraisal year {appraisal_year or '--'})",
            line("Appraised land", "appraised_land", money=True),
            line("Appraised building", "appraised_building", money=True),
            line("Appraised total", "appraised_total", money=True),
            line("Taxable value", "taxable_value", money=True),
            line("Net taxable value", "net_taxable", money=True),
            f"- Prior year{prev_year}: land "
            f"{self._fmt_money(v('land_prev'))}, building "
            f"{self._fmt_money(v('building_prev'))}, total "
            f"{self._fmt_money(v('total_prev'))}",
            f"- Two years prior{prev2_year}: land "
            f"{self._fmt_money(v('land_prev2'))}, building "
            f"{self._fmt_money(v('building_prev2'))}, total "
            f"{self._fmt_money(v('total_prev2'))}",
            "",
            "## Exemptions",
            line("Total exemptions", "total_exemptions", money=True),
            line("Exemption types", "exemption_types"),
        ]
        for slot in ("1", "2", "5", "6"):
            ex_type = v(f"exemption_{slot}_type")
            ex_amount = v(f"exemption_{slot}_amount")
            if ex_type or ex_amount:
                lines.append(
                    f"- Exemption {slot}: {ex_type or '--'} "
                    f"({self._fmt_money(ex_amount)})"
                )
        lines += [
            "",
            "## Deed & plat",
            line("Deed book", "deed_book"),
            line("Deed page", "deed_page"),
            line("Deed date", "deed_date"),
            line("Plat number", "plat_number"),
            "",
            "## Misc",
            line("Tax district", "tax_district"),
            line("Grid map", "grid_map"),
            line("Economic unit", "economic_unit"),
            line("Mean slope (%)", "mean_slope"),
            line("Assessment published", "pub_date"),
        ]
        datalet = r.get(self._f("datalet_url"))
        if datalet:
            lines += [
                "",
                f"**Full assessor record (Datalet):** {datalet}",
            ]
        return _ToolOutput(
            "\n".join(lines),
            self._envelope(
                query,
                {
                    "match_count": match_count,
                    "match_count_is_lower_bound": is_lower_bound,
                    "resolved": True,
                },
                caveats,
                # The RAW record, every field the layer returned -- not
                # the subset the prose above chose to render.
                result=r,
                candidates=[],
            ),
        )

    # ── Tool: search_by_owner ─────────────────────────────────────────

    async def _search_by_owner(self, args: Dict[str, Any]) -> _ToolOutput:
        name = str(args.get("name") or "").strip()
        if not name:
            raise ToolInputError("name is required")
        limit, clamp_note = self._clamp_limit(args, default=20, maximum=self.MAX_LIMIT)
        category_clause = self._category_clause(args.get("category"))
        owner_field = self._f("owner_name")
        include_unassessed = self._parse_flag(args, "include_unassessed")
        assessed_clause = self._assessed_clause(include_unassessed)
        match = str(args.get("match") or "contains").strip().lower()
        if match not in self.OWNER_MATCH_MODES:
            raise ToolInputError(
                f"match must be one of {list(self.OWNER_MATCH_MODES)} (got {match!r})."
            )
        needle = name.upper()
        upper_owner = f"UPPER({owner_field})"
        if match == "starts_with":
            owner_clause = self._like(upper_owner, needle, prefix="")
        elif match == "surname":
            # Names are stored surname-first, so the surname is the text
            # before the first space -- or the whole value when it is the
            # only token.
            owner_clause = (
                f"({self._like(upper_owner, needle + ' ', prefix='')} "
                f"OR {upper_owner} = {self._sql_quote(needle)})"
            )
        else:
            owner_clause = self._like(upper_owner, needle)
        where = self._combine_where(
            owner_clause,
            category_clause,
            assessed_clause,
        )
        order_by = f"{self._f('appraised_total')} DESC"
        records_task = self._query_property_layer(
            where, self._summary_fields, limit, order_by=order_by
        )
        (records, exceeded), total = await asyncio.gather(
            records_task, self._fetch_count(where)
        )
        caveats = _Caveats()
        caveats.add("limit_clamped", clamp_note)
        caveats.add("unassessed_included", self._unassessed_caveat(include_unassessed))
        if not records:
            caveats.add(
                "no_results",
                f"No parcel has an owner name matching `{name}`.",
            )
        text = self._format_records(
            records,
            limit,
            total_count=total,
            where=where,
            out_fields=self._summary_fields,
            heading=(
                f"## Parcels with owner matching `{name}` "
                f"(ordered by appraised value, highest first)\n"
            ),
            caveats=caveats,
            truncation_advice=(
                "Use the TOTAL COUNT line below for 'how many?' questions; "
                "raise `limit` (maximum 1000), narrow the name, or page "
                "through all of them with query_parcels and offset."
            ),
            # The count can fail while the page comes back full: the
            # server's own "more rows remain" is then all there is.
            more_exist=exceeded,
        )
        if not records:
            text += self._no_data_hint(where)
        return _ToolOutput(
            text,
            self._envelope(
                {
                    "name": name,
                    "match": match,
                    "category": args.get("category"),
                    "include_unassessed": include_unassessed,
                    "where": where,
                    "out_fields": self._summary_fields,
                    "order_by": order_by,
                    "limit": limit,
                },
                {
                    "returned_count": len(records),
                    "total_count": total,
                    "truncated": bool(
                        records
                        and (
                            (total is not None and total > len(records))
                            or (total is None and exceeded)
                        )
                    ),
                },
                caveats,
                rows=records,
            ),
        )

    # ── Tool: search_by_address ───────────────────────────────────────

    async def _search_by_address(self, args: Dict[str, Any]) -> _ToolOutput:
        address = str(args.get("address") or "").strip()
        if not address:
            raise ToolInputError("address is required")
        limit, clamp_note = self._clamp_limit(args, default=10, maximum=100)
        needle = address.upper()
        situs_field = self._f("situs_address")
        include_unassessed = self._parse_flag(args, "include_unassessed")
        assessed_clause = self._assessed_clause(include_unassessed)
        situs_like, anchored = self._address_like(situs_field, needle)
        where = self._combine_where(situs_like, assessed_clause)

        caveats = _Caveats()
        caveats.add("limit_clamped", clamp_note)
        caveats.add("unassessed_included", self._unassessed_caveat(include_unassessed))
        query = {
            "address": address,
            "include_unassessed": include_unassessed,
            "where": where,
            "out_fields": self._summary_fields,
            "limit": limit,
        }

        records, exceeded = await self._query_property_layer(
            where, self._summary_fields, limit
        )
        if records:
            # A street name alone matches every parcel on the street:
            # without a count the first `limit` read as all of them.
            total = await self._total_for_page(where, records, limit, exceeded)
            text = self._format_records(
                records,
                limit,
                total_count=total,
                where=where,
                out_fields=self._summary_fields,
                heading=(
                    f"## Parcels matching address `{address}` "
                    f"(matched directly on {situs_field})\n"
                ),
                caveats=caveats,
                truncation_advice=(
                    "Give a more specific address (house number + street), "
                    "raise `limit` (maximum 100), or page through all of "
                    "them with query_parcels and offset."
                ),
                more_exist=exceeded,
            )
            return _ToolOutput(
                text,
                self._envelope(
                    query,
                    {
                        "returned_count": len(records),
                        "total_count": total,
                        "truncated": bool(
                            (total is not None and total > len(records))
                            or (total is None and exceeded)
                        ),
                        "match_method": "situs",
                        "matched_address_point": None,
                        "address_point": None,
                    },
                    caveats,
                    rows=records,
                ),
            )

        # Fallback: resolve via the address-point layer, then
        # point-in-polygon against the property layer.
        addr_field = self._f("address_full")
        addr_where, _ = self._address_like(addr_field, needle)
        addr_data = await self._layer_query(
            f"{self.plugin_config.addresses_layer_url}/query",
            {
                "f": "json",
                "where": addr_where,
                "outFields": addr_field,
                "returnGeometry": "true",
                "outSR": "4326",
                "resultRecordCount": "5",
            },
        )
        addr_feats = addr_data.get("features") or []
        if not addr_feats:
            near = (
                await self._addresses_containing(situs_field, needle, assessed_clause)
                if anchored
                else []
            )
            near_note = (
                (
                    f"\nDIFFERENT addresses that contain `{address}` inside "
                    f"a longer number: {', '.join(repr(a) for a in near)}. "
                    f"None is the address asked for; search one of them "
                    f"only if it is the one meant."
                )
                if near
                else ""
            )
            caveats.add(
                "no_address_match",
                f"No parcel has a situs address matching `{address}`, and "
                f"the address-point layer has no match either.\n"
                f"Hints: use the abbreviated street type ('AVE', 'ST', "
                f"'DR'); drop unit/apartment numbers; addresses are "
                f"stored UPPERCASE (handled automatically); try just the "
                f"house number + street name (e.g. '144 W 15TH')." + near_note,
            )
            return _ToolOutput(
                "\n".join(caveats.messages),
                self._envelope(
                    query,
                    {
                        "returned_count": 0,
                        "total_count": 0,
                        "truncated": False,
                        "match_method": "none",
                        "matched_address_point": None,
                        "address_point": None,
                    },
                    caveats,
                    rows=[],
                ),
            )

        point = addr_feats[0].get("geometry") or {}
        matched_addr = (addr_feats[0].get("attributes") or {}).get(addr_field)
        lon, lat = point.get("x"), point.get("y")
        if lon is None or lat is None:
            raise RuntimeError(
                "Address point found but no usable geometry returned; "
                "retry, or use parcels_at_point with known coordinates."
            )
        pip_records, pip_total = await self._parcels_intersecting_point(
            lat, lon, assessed_clause
        )
        pip_truncated = bool(pip_records) and self._point_truncation_caveat(
            caveats, len(pip_records), pip_total
        )
        caveats.add(
            "address_point_fallback",
            f"No direct {situs_field} match; resolved via the "
            f"address-point layer (matched `{matched_addr}`, point "
            f"lon={lon:.6f} lat={lat:.6f}) -> point-in-polygon on the "
            f"property layer.",
        )
        summary = {
            "returned_count": len(pip_records),
            # The point lookup is capped; a full page may not be all of it.
            "total_count": pip_total,
            "truncated": pip_truncated,
            "match_method": "address_point",
            "matched_address_point": matched_addr,
            "address_point": {"lon": lon, "lat": lat},
        }
        lines = [f"## Parcels at address `{address}`"]
        self._render_caveats(lines, caveats)
        if len(addr_feats) > 1:
            others = [
                (f.get("attributes") or {}).get(addr_field) for f in addr_feats[1:]
            ]
            lines.append(
                f"(Other address-point candidates not used: "
                f"{', '.join(str(o) for o in others)})"
            )
        lines.append("")
        if not pip_records:
            outside = (
                "The address point falls inside no property polygon -- "
                "it may sit on a right-of-way or unassessed land."
            )
            caveats.add("point_outside_parcels", outside)
            lines.append(outside)
            return _ToolOutput(
                "\n".join(lines),
                self._envelope(query, summary, caveats, rows=[]),
            )
        body = self._format_records(
            pip_records,
            # The point lookup has its own cap, not the caller's `limit`:
            # printing the latter gave "Returned 20 record(s) (limit: 10)".
            self.POINT_QUERY_LIMIT,
            out_fields=self._summary_fields,
            heading=None,
            # Caveats are already rendered above; pass a fresh list so
            # the shared formatter does not repeat them.
            caveats=_Caveats(),
        )
        return _ToolOutput(
            "\n".join(lines) + "\n" + body,
            self._envelope(query, summary, caveats, rows=pip_records),
        )

    async def _addresses_containing(
        self, situs_field: str, needle: str, assessed_clause: Optional[str]
    ) -> List[str]:
        """Up to NEAR_ADDRESS_LIMIT stored addresses holding `needle` anywhere.

        Asked only after the word-anchored search found nothing, to name
        what a plain substring match would have returned ('144 W 15TH
        AVE' for '44 W 15TH AVE'). It is a courtesy: if it fails, the
        "no match" answer stands without it.
        """
        where = self._combine_where(self._like(situs_field, needle), assessed_clause)
        try:
            records, _ = await self._query_property_layer(where, situs_field, 50)
        except Exception as exc:
            logger.warning("near-address lookup failed: %s", exc)
            return []
        found = sorted({r[situs_field] for r in records if r.get(situs_field)})
        return found[: self.NEAR_ADDRESS_LIMIT]

    # ── Tool: parcels_at_point ────────────────────────────────────────

    async def _parcels_intersecting_point(
        self,
        lat: float,
        lon: float,
        assessed_clause: Optional[str] = None,
    ) -> Tuple[List[Dict[str, Any]], Optional[int]]:
        """Point-in-polygon on the property layer, all categories.

        Returns (records, total). At most POINT_QUERY_LIMIT records come
        back; total is how many polygons contain the point, counted
        separately when the page is full (a condominium stacks one
        polygon per unit: 207 at one complex). None means the page was
        full and the count could not be fetched, so more MAY exist.
        """
        spatial = {
            "f": "json",
            "where": self._combine_where(assessed_clause),
            "geometry": f"{lon},{lat}",
            "geometryType": "esriGeometryPoint",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
        }
        url = f"{self.plugin_config.property_layer_url}/query"
        data = await self._layer_query(
            url,
            {
                **spatial,
                "outFields": self._summary_fields,
                "returnGeometry": "false",
                "resultRecordCount": str(self.POINT_QUERY_LIMIT),
            },
        )
        records = [f.get("attributes") or {} for f in data.get("features") or []]
        if len(records) < self.POINT_QUERY_LIMIT and not data.get(
            "exceededTransferLimit"
        ):
            return records, len(records)
        try:
            counted = await self._layer_query(
                url, {**spatial, "returnCountOnly": "true"}
            )
            total = counted.get("count")
        except Exception as e:
            logger.warning("point count query failed: %s", type(e).__name__)
            total = None
        return records, total if isinstance(total, int) else None

    def _point_truncation_caveat(
        self, caveats: "_Caveats", shown: int, total: Optional[int]
    ) -> bool:
        """Record that a point lookup returned only part of what is
        there. Returns whether it did."""
        if total is not None and total <= shown:
            return False
        how_many = (
            f"{shown} of {total:,} records"
            if total is not None
            else f"the first {shown} records; MORE EXIST, but the total "
            f"could not be counted"
        )
        caveats.add_first(
            "results_truncated",
            f"**TRUNCATED:** returned {how_many} whose polygon contains "
            f"this point (limit={self.POINT_QUERY_LIMIT}). This is usually "
            f"a condominium or other stacked ownership: one polygon per "
            f"unit on the same ground. The records below are a SAMPLE -- "
            f"do not treat them as every record here, and do not count "
            f"categories from them. For the full list, take the base "
            f"parcel number from a record below and call find_parcel or "
            f"query_parcels with it.",
        )
        return True

    async def _parcels_at_point(self, args: Dict[str, Any]) -> _ToolOutput:
        try:
            lat = float(args["lat"])
            lon = float(args["lon"])
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ToolInputError(
                "lat and lon are required numbers (WGS84 decimal degrees, "
                "e.g. lat=61.209, lon=-149.894)"
            )
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            raise ToolInputError(
                f"lat/lon out of range (got lat={lat}, lon={lon}). "
                f"lat must be in [-90, 90] and lon in [-180, 180]; "
                f"Anchorage is roughly lat 61, lon -149."
            )
        include_unassessed = self._parse_flag(args, "include_unassessed")
        assessed_clause = self._assessed_clause(include_unassessed)
        records, total = await self._parcels_intersecting_point(
            lat, lon, assessed_clause
        )
        caveats = _Caveats()
        caveats.add("unassessed_included", self._unassessed_caveat(include_unassessed))
        query = {
            "lat": lat,
            "lon": lon,
            "include_unassessed": include_unassessed,
            "out_fields": self._summary_fields,
            "limit": self.POINT_QUERY_LIMIT,
        }
        lines = self._provenance(
            where=f"point intersect lon={lon}, lat={lat} (all categories)",
            out_fields=self._summary_fields,
            limit=self.POINT_QUERY_LIMIT,
        )
        lines.append("")
        if not records:
            caveats.add(
                "point_outside_parcels",
                f"No property polygons contain point (lat={lat}, "
                f"lon={lon}). The point may be on a right-of-way, water, "
                f"or outside the Municipality of Anchorage.",
            )
            self._render_caveats(lines, caveats)
            return _ToolOutput(
                "\n".join(lines),
                self._envelope(
                    query,
                    {
                        "returned_count": 0,
                        "total_count": 0,
                        "truncated": False,
                        "by_category": {},
                    },
                    caveats,
                    rows=[],
                ),
            )
        cat_field = self._f("category")
        counts: Dict[str, int] = {}
        for r in records:
            counts[str(r.get(cat_field))] = counts.get(str(r.get(cat_field)), 0) + 1
        truncated = self._point_truncation_caveat(caveats, len(records), total)
        shown = f"{len(records)}"
        if truncated:
            shown += f" of {total:,}" if total is not None else " (of more)"
        lines.append(f"## {shown} record(s) contain point (lat={lat}, lon={lon})")
        caveats.add(
            "stacked_categories",
            "Records can STACK at one point (a Lease on the land it "
            "occupies) -- each hit is labeled with its category. By category"
            + (" (of the records SHOWN, not of all)" if truncated else "")
            + ": "
            + ", ".join(f"{k}={n}" for k, n in sorted(counts.items())),
        )
        self._render_caveats(lines, caveats)
        lines.append("")
        for i, r in enumerate(records, 1):
            lines.append(f"Record {i} [{r.get(cat_field)}]:")
            for key, value in r.items():
                lines.append(f"  {key}: {self._render_value(key, value)}")
            lines.append("")
        return _ToolOutput(
            "\n".join(lines),
            self._envelope(
                query,
                {
                    "returned_count": len(records),
                    "total_count": total,
                    "truncated": truncated,
                    "by_category": counts,
                },
                caveats,
                rows=records,
            ),
        )

    # ── Tool: query_parcels ───────────────────────────────────────────

    async def _query_parcels(self, args: Dict[str, Any]) -> _ToolOutput:
        raw_where = str(args.get("where") or "").strip()
        if not raw_where:
            raise ToolInputError("where is required (use '1=1' to match everything)")
        where = WhereValidator.validate(raw_where)
        self._validate_where_fields(where)
        out_fields = self._validate_out_fields(args.get("out_fields"))
        order_by = OrderByValidator.validate(str(args.get("order_by") or ""))
        limit, clamp_note = self._clamp_limit(args, default=100, maximum=self.MAX_LIMIT)
        if clamp_note:
            clamp_note += " Page with offset= for more."
        offset = self._parse_offset(args)
        category_clause = self._category_clause(args.get("category"))
        include_unassessed = self._parse_flag(args, "include_unassessed")
        # Caveats are collected from here on, because the zoning expansion
        # below needs somewhere to report what it folded in.
        caveats = _Caveats()
        where = await self._expand_zoning_variants(where, caveats)
        full_where = self._combine_where(
            where, category_clause, self._assessed_clause(include_unassessed)
        )

        records_task = self._query_property_layer(
            full_where,
            out_fields,
            limit,
            offset=offset,
            order_by=order_by or None,
        )
        (records, exceeded), total = await asyncio.gather(
            records_task, self._fetch_count(full_where)
        )
        caveats.add("limit_clamped", clamp_note)
        caveats.add("unassessed_included", self._unassessed_caveat(include_unassessed))
        caveats.add("limited_coverage", self._coverage_caveat())

        remaining = None
        if total is not None:
            remaining = total - (offset + len(records))
        has_more = (remaining is not None and remaining > 0) or (
            remaining is None and exceeded
        )
        next_offset = offset + len(records) if has_more else None
        if has_more:
            caveats.add(
                "more_pages_available",
                f"**MORE PAGES AVAILABLE:** call query_parcels again "
                f"with offset={next_offset} (same where/order_by) for the "
                f"next page.",
            )
        # An offset past the last record is not "nothing matches": only a
        # count of zero says that. It used to read "No records matched
        # the WHERE clause", with hints for fixing a clause that was
        # fine, beside a total_count in the hundreds.
        past_the_end = not records and bool(offset) and total != 0
        if past_the_end:
            only = (
                f": only {total:,} record(s) match"
                if total
                else " (the number of matching records could not be counted)"
            )
            caveats.add(
                "no_results",
                f"No records at offset={offset:,}{only}. Use a smaller offset.",
            )
        elif not records:
            caveats.add(
                "no_results",
                "No records matched the WHERE clause.",
            )

        text = self._format_records(
            records,
            limit,
            total_count=total,
            where=full_where,
            out_fields=out_fields,
            caveats=caveats,
            # The last page of several is short of the total without
            # being a sample of anything.
            last_page=not has_more,
        )
        if not records and not past_the_end:
            text += self._no_data_hint(full_where)
        return _ToolOutput(
            text,
            self._envelope(
                {
                    "where": full_where,
                    "requested_where": raw_where,
                    "category": args.get("category"),
                    "include_unassessed": include_unassessed,
                    "out_fields": out_fields,
                    "order_by": order_by or None,
                    "limit": limit,
                    "offset": offset,
                },
                {
                    "returned_count": len(records),
                    "total_count": total,
                    # Records FOLLOW this page. It used to be "the total
                    # exceeds this page", which was also true of the last
                    # page: truncated, with nowhere further to go.
                    "truncated": bool(records and has_more),
                    "next_offset": next_offset,
                    "exceeded_transfer_limit": bool(exceeded),
                },
                caveats,
                rows=records,
            ),
        )

    # ── Tool: parcel_stats ────────────────────────────────────────────

    # search_by_owner matching modes. Owner names are stored
    # surname-first and UPPERCASE, so a surname search is expressible --
    # but only if the caller knows the storage convention.
    OWNER_MATCH_MODES = ("contains", "starts_with", "surname")

    STAT_TYPES = (
        "count",
        "sum",
        "avg",
        "min",
        "max",
        "stddev",
        "var",
        "percentile_cont",
    )

    async def _parcel_stats(self, args: Dict[str, Any]) -> _ToolOutput:
        stat_type = str(args.get("stat_type") or "").strip().lower()
        if stat_type not in self.STAT_TYPES:
            raise ToolInputError(
                f"stat_type must be one of {list(self.STAT_TYPES)} "
                f"(got {stat_type!r}). Median = percentile_cont with "
                f"percentile=0.5."
            )
        stat_field = self._check_field_exists(
            str(args.get("stat_field") or ""), "stat_field"
        )
        group_by = str(args.get("group_by") or "").strip()
        if group_by:
            group_by = self._check_field_exists(group_by, "group_by")
        order_by = str(args.get("order_by") or "group").strip().lower()
        if order_by not in self.STAT_ORDERS:
            raise ToolInputError(
                f"order_by must be one of {list(self.STAT_ORDERS)} "
                f"(got {order_by!r}). 'value_desc' lists the groups with the "
                f"largest statistic first."
            )
        # Ordering and paging apply to groups. Refused, not ignored, on
        # an ungrouped statistic: there the result is one number, and a
        # caller who passed them meant to group.
        #
        # Only a value that would change something counts. The schema
        # advertises offset=0 and limit=2000 as defaults, and a client
        # that fills defaults in was refused for sending them.
        limit, clamp_note = self._clamp_limit(
            args, default=self.SERVER_PAGE_SIZE, maximum=self.SERVER_PAGE_SIZE
        )
        offset = self._parse_offset(args)
        paging_args = []
        if order_by != "group":
            paging_args.append("order_by")
        if args.get("limit") is not None and limit != self.SERVER_PAGE_SIZE:
            paging_args.append("limit")
        if offset:
            paging_args.append("offset")
        if paging_args and not group_by:
            raise ToolInputError(
                f"{' / '.join(paging_args)} can only be used with a grouped "
                f"statistic: pass group_by as well (e.g. "
                f"group_by='Owner_Name', order_by='value_desc', limit=10 for "
                f"the ten owners with the largest value)."
            )
        if not group_by:
            # Nothing is paged, so there is nothing to have clamped.
            clamp_note = None
        if clamp_note:
            clamp_note += " Page with offset= for more."
        raw_where = str(args.get("where") or "").strip()
        where = WhereValidator.validate(raw_where or "1=1")
        self._validate_where_fields(where)
        category_clause = self._category_clause(args.get("category"))
        include_unassessed = self._parse_flag(args, "include_unassessed")
        caveats = _Caveats()
        caveats.add("limit_clamped", clamp_note)
        where = await self._expand_zoning_variants(where, caveats)
        full_where = self._combine_where(
            where, category_clause, self._assessed_clause(include_unassessed)
        )

        out_name = f"{stat_type}_{stat_field}"
        stat_entry: Dict[str, Any] = {
            "statisticType": stat_type,
            "onStatisticField": stat_field,
            "outStatisticFieldName": out_name,
        }
        percentile = None
        if stat_type == "percentile_cont":
            raw_percentile = args.get("percentile", 0.5)
            try:
                percentile = float(raw_percentile)
            except (TypeError, ValueError, OverflowError):
                raise ToolInputError(
                    f"percentile must be a number between 0 and 1 "
                    f"(got {raw_percentile!r}); 0.5 is the median."
                ) from None
            if not (0.0 <= percentile <= 1.0):
                raise ToolInputError(
                    f"percentile must be between 0 and 1 "
                    f"(got {percentile}); 0.5 is the median"
                )
            stat_entry["statisticParameters"] = {"value": percentile}

        params: Dict[str, Any] = {
            "f": "json",
            "where": full_where,
            "outStatistics": json.dumps([stat_entry], separators=(",", ":")),
            "returnGeometry": "false",
        }
        if group_by:
            params["groupByFieldsForStatistics"] = group_by
            if order_by == "group":
                params["orderByFields"] = group_by
            else:
                # The group is the tie-break, so that groups with equal
                # values keep one order from page to page.
                direction = "DESC" if order_by == "value_desc" else "ASC"
                params["orderByFields"] = f"{out_name} {direction},{group_by} ASC"
            params["resultRecordCount"] = str(limit)
            if offset:
                params["resultOffset"] = str(offset)
        data = await self._layer_query(
            f"{self.plugin_config.property_layer_url}/query", params
        )
        rows = [f.get("attributes") or {} for f in data.get("features") or []]

        # A grouped statistic comes back one page at most. Grouping on a
        # high-cardinality field (owner, address) used to return the first
        # page -- alphabetically -- as if it were every group.
        groups_truncated = bool(group_by and rows and data.get("exceededTransferLimit"))
        next_offset = offset + len(rows) if groups_truncated else None
        total_groups: Optional[int] = None
        if group_by and not offset and not groups_truncated:
            total_groups = len(rows)
        elif group_by and (rows or offset):
            # A later page, or a cut one: this page does not say how many
            # groups there are.
            total_groups = await self._fetch_distinct_count(full_where, group_by)
            if rows and total_groups is not None and total_groups < offset + len(rows):
                # The server counts distinct NON-NULL values, so it can be
                # one short of the groups; never report fewer than seen.
                total_groups = None if groups_truncated else offset + len(rows)
        if groups_truncated and order_by == "group":
            of_total = f" of about {total_groups:,}" if total_groups else ""
            which = (
                f"groups {offset + 1:,}-{offset + len(rows):,}"
                if offset
                else f"the first {len(rows):,}"
            )
            caveats.add(
                "results_truncated",
                f"**GROUPS TRUNCATED:** only {which}{of_total} "
                f"groups are returned, in {group_by} order -- NOT the largest "
                f"or smallest. Any ranking, total or 'how many groups' read "
                f"from this list is incomplete. For a ranking pass "
                f"order_by='value_desc' (or 'value_asc') with a limit; "
                f"otherwise narrow it with `where`, group by a coarser "
                f"field, or page on with offset={next_offset}.",
            )
        elif groups_truncated:
            of_total = f" of about {total_groups:,} groups" if total_groups else ""
            end = "largest" if order_by == "value_desc" else "smallest"
            caveats.add(
                "more_pages_available",
                f"**MORE GROUPS EXIST:** these are ranks {offset + 1:,}-"
                f"{offset + len(rows):,}{of_total}, {end} {stat_type} first. "
                f"Call parcel_stats again with offset={next_offset} (same "
                f"arguments) for the next ones. A total or 'how many groups' "
                f"read from this list alone is incomplete.",
            )

        if rows and group_by == self._f("owner_name"):
            caveats.add(
                "owner_names_not_normalized",
                f"**OWNER NAMES ARE NOT NORMALIZED:** each distinct spelling "
                f"of {group_by} is its own group, so this ranks or lists "
                f"SPELLINGS, not owners. One owner can be split across "
                f"several: the Municipality is filed under separate "
                f"department names, and a care-of line is part of the name "
                f"('STATE OF ALASKA  % ...'). Read a group's figure as a "
                f"floor for that owner, and add up its other spellings "
                f"(search_by_owner finds them) before quoting a total or "
                f"calling anyone the largest owner.",
            )
        if rows and group_by == self._f("zoning"):
            # A filter on one spelling is widened to its twin
            # (`_expand_zoning_variants`); a grouping cannot be, so say
            # which groups are one district under two spellings.
            spellings: Dict[str, List[str]] = {}
            for row in rows:
                value = row.get(group_by)
                if isinstance(value, str) and value.strip():
                    spellings.setdefault(
                        value.strip().replace("-", "").upper(), []
                    ).append(value)
            twins = [sorted(v) for v in spellings.values() if len(v) > 1]
            if twins:
                caveats.add(
                    "zoning_variants_split",
                    f"**{group_by} IS NOT NORMALIZED:** these groups are one "
                    f"district stored under two spellings: "
                    + "; ".join(" and ".join(repr(s) for s in t) for t in sorted(twins))
                    + ". Each spelling is its own group below. Read them "
                    "together, and for one figure across both filter instead "
                    f"(where=\"{group_by} = '{sorted(twins)[0][-1]}'\" matches "
                    "both spellings).",
                )
        stat_label = stat_type
        if percentile is not None:
            stat_label = f"percentile_cont({percentile})"
        caveats.add("unassessed_included", self._unassessed_caveat(include_unassessed))
        caveats.add("limited_coverage", self._coverage_caveat())
        query = {
            "stat_type": stat_type,
            "include_unassessed": include_unassessed,
            "stat_field": stat_field,
            "group_by": group_by or None,
            "order_by": order_by if group_by else None,
            "limit": limit if group_by else None,
            "offset": offset if group_by else None,
            "percentile": percentile,
            "where": full_where,
            "category": args.get("category"),
        }
        lines = self._provenance(where=full_where)
        lines += [
            "",
            f"## {stat_label} of {stat_field}"
            + (f" by {group_by}" if group_by else ""),
            "",
        ]
        if not rows:
            # Zero-result branch: still emits conforming structured
            # content rather than short-circuiting past the envelope.
            # An offset past the last group is not "nothing matches":
            # only a count of zero groups says that.
            past_the_end = bool(offset) and total_groups != 0
            if past_the_end:
                only = (
                    f": there are only {total_groups:,}"
                    if total_groups
                    else " (the number of groups could not be counted)"
                )
                message = f"No groups at offset={offset:,}{only}. Use a smaller offset."
            else:
                message = "No statistics returned (0 matching records)."
            caveats.add("no_results", message)
            self._render_caveats(lines, caveats)
            return _ToolOutput(
                "\n".join(lines)
                + ("" if past_the_end else self._no_data_hint(full_where)),
                self._envelope(
                    query,
                    {
                        "group_count": 0,
                        "total_group_count": (
                            (total_groups if offset else 0) if group_by else None
                        ),
                        "truncated": False,
                        "next_offset": None,
                    },
                    caveats,
                    rows=[],
                ),
            )
        # Render caveats on the SUCCESS path too. The zero-result branch
        # above already does; without this, a caveat could exist in
        # structuredContent and be invisible in the text.
        self._render_caveats(lines, caveats)
        if len(caveats):
            lines.append("")

        # Structured rows carry the RAW statistic value; the prose below
        # applies thousands separators and float->int tidying, which
        # would be lossy for a caller doing arithmetic.
        structured_rows = [
            {
                "group": row.get(group_by) if group_by else None,
                "value": row.get(out_name),
            }
            for row in rows
        ]
        for row in rows:
            value = row.get(out_name)
            if isinstance(value, float) and value == int(value):
                value = int(value)
            shown = f"{value:,}" if isinstance(value, (int, float)) else value
            if group_by:
                lines.append(f"- {row.get(group_by)}: {shown}")
            else:
                lines.append(f"- {shown}")
        if group_by:
            ordered_by = {
                "group": group_by,
                "value_desc": f"{stat_label} of {stat_field}, largest first",
                "value_asc": f"{stat_label} of {stat_field}, smallest first",
            }[order_by]
            lines += [
                "",
                f"({len(rows)} group(s)"
                + (" shown, MORE EXIST" if groups_truncated else "")
                + f"; groups are ordered by {ordered_by}.)",
            ]
        return _ToolOutput(
            "\n".join(lines),
            self._envelope(
                query,
                {
                    "group_count": len(structured_rows),
                    "total_group_count": total_groups,
                    "truncated": groups_truncated,
                    "next_offset": next_offset,
                },
                caveats,
                rows=structured_rows,
            ),
        )

    # ── Tool definitions ──────────────────────────────────────────────

    def get_tools(self) -> List[ToolDefinition]:
        # Every tool here is a read-only wrapper over an external ArcGIS
        # service: readOnlyHint lets a client skip per-call confirmation,
        # openWorldHint says the result set is not a closed domain.
        # idempotentHint is deliberately ABSENT -- the schema documents it
        # as meaningful only when readOnlyHint is false, so setting it
        # here would be noise.
        annotations = {"readOnlyHint": True, "openWorldHint": True}
        city = (
            self.plugin_config.city_name
            if self.plugin_config
            else "Municipality of Anchorage"
        )
        summary_note = (
            f"Returns the SUMMARY fields by default ({self._summary_fields}); "
            f"pass out_fields='*' for everything. {CASE_SENSITIVE_NOTE}"
        )
        routing_note = (
            "This server covers ONLY property/assessment records; for "
            "other MOA layers (zoning polygons, trails, flood zones, "
            "spatial analysis), use the Anchorage GIS MCP server."
        )
        unassessed_note = (
            "Excludes ~1,000 geometry-only records with no assessment "
            "data; pass include_unassessed=True to include them."
        )
        counting_traps_note = (
            "COUNTING TRAPS: (1) Total_Living_Units cannot be summed "
            "naively -- every condo parcel repeats its whole building's "
            "unit total and Land_Use='Lease Master' rows duplicate "
            "apartment entries; count condo parcels as one unit each and "
            "sum Total_Living_Units only where Land_Use NOT LIKE 'Condo%' "
            "AND Land_Use <> 'Lease Master'. (2) Property_Type='Residential' "
            "UNDERCOUNTS dwellings -- apartment buildings are classified "
            "'Commercial'. (3) Miscoded outliers exist (a mini-warehouse at "
            "10880 Mausel St carries 423 'living units'; a single-family "
            "home at 20490 Icefall Dr carries 101) -- cross-validate "
            "against Land_Use. (4) Land_Use is an ASSESSOR CLASSIFICATION, "
            "not a use survey: 'Religious' includes parsonages, vacant "
            "hold-land and parking remnants, not just sanctuaries."
        )
        owner_match_schema = {
            "type": "string",
            "enum": list(AnchorageParcelsPlugin.OWNER_MATCH_MODES),
            "default": "contains",
            "description": (
                "How to match the name. Owner names are stored "
                "SURNAME-FIRST and UPPERCASE. 'contains' (default) is best "
                "for discovery but matches longer surnames sharing the "
                "prefix -- 'Babb' also returns Babbitt, Babbie and Babbe. "
                "'starts_with' anchors at the start. 'surname' matches the "
                "surname token exactly ('BABB ...' or exactly 'BABB')."
            ),
        }
        include_unassessed_schema = {
            "type": "boolean",
            "default": False,
            "description": (
                "Include geometry-only records that carry NO assessment "
                "data (Parcel_ID is the empty string '', not null; no "
                "legal description, land use or valuation). ~1,000 such "
                "shells exist and are "
                "EXCLUDED by default because they inflate every count by "
                "about 1%. Pass true only when you specifically want the "
                "unjoined geometry."
            ),
        }
        category_schema = {
            "type": "string",
            "enum": list(CATEGORY_CHOICES),
            "default": DEFAULT_CATEGORY,
            "description": (
                "Record category. 'Land' (the default) is every property: "
                "GIS_Category 'Parcel' (~97,400 records) and 'Economic' "
                "(~770) together. An Economic record is a property the "
                "assessor files with NO 'Parcel' record (Anchorage City "
                "Hall and about 300 single-family homes), so 'Parcel' "
                "alone silently leaves those out. 'Lease' (~560) is a "
                "leasehold stacked on the land it occupies; the default "
                "leaves leases out so the same ground is not counted "
                "twice. 'All' is all three. Parcel_ID is NOT unique: a "
                "parcel drawn in several pieces is several records, and "
                "four numbers are filed under both Parcel and Economic."
            ),
        }
        rows_payload = {
            "rows": {
                "type": "array",
                "description": "Matching records, RAW layer attributes.",
                "items": _ROW_SCHEMA,
            }
        }

        find_parcel_output = _envelope_schema(
            "Parcels matching a parcel number -- or FUZZY candidates when "
            "nothing matched exactly (check summary.exact_match).",
            {
                "parcel_id": {"type": "string"},
                "category": {"type": ["string", "null"]},
                "out_fields": {"type": "string"},
                "limit": {"type": "integer"},
                "where": {"type": "string"},
                "variants_tried": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Every parcel-number format tried.",
                },
            },
            {
                "returned_count": {"type": "integer"},
                "total_count": _NULLABLE_COUNT,
                "truncated": {
                    "type": "boolean",
                    "description": (
                        "True when more records match than `rows` holds "
                        "(a base number can name a whole condominium)."
                    ),
                },
                "exact_match": {
                    "type": "boolean",
                    "description": (
                        "False when `rows` are fuzzy LIKE candidates, "
                        "or matched only on the base number of a "
                        "sub-parcel that does not exist (see the "
                        "caveats) -- verify before using."
                    ),
                },
            },
            rows_payload,
        )

        details_output = _envelope_schema(
            "One parcel's full assessment record, or the candidate list "
            "when the ID is ambiguous (condo units share parcel roots).",
            {
                "parcel_id": {"type": "string"},
                "category": {"type": ["string", "null"]},
                "where": {"type": "string"},
                "variants_tried": {"type": "array", "items": {"type": "string"}},
            },
            {
                "match_count": {
                    "type": "integer",
                    "description": (
                        "Features matching the number. Above 1 with "
                        "resolved=true means a multipart parcel: one "
                        "record drawn as several polygons."
                    ),
                },
                "match_count_is_lower_bound": {
                    "type": "boolean",
                    "description": (
                        "True when the true total is unknown and "
                        "match_count is only the number listed."
                    ),
                },
                "resolved": {
                    "type": "boolean",
                    "description": "True only when `result` is populated.",
                },
            },
            {
                "result": {
                    "type": ["object", "null"],
                    "description": (
                        "The full RAW assessment record -- every field the "
                        "layer returned, not the subset the prose renders. "
                        "Null when the ID matched nothing or was ambiguous."
                    ),
                    "additionalProperties": True,
                },
                "candidates": {
                    "type": "array",
                    "items": _ROW_SCHEMA,
                    "description": (
                        "Records sharing this parcel root when the ID is "
                        "ambiguous; empty on every other path."
                    ),
                },
            },
        )

        owner_output = _envelope_schema(
            "Parcels whose owner name matches, highest appraised value first.",
            {
                "name": {"type": "string"},
                "category": {"type": ["string", "null"]},
                "where": {"type": "string"},
                "out_fields": {"type": "string"},
                "order_by": {"type": "string"},
                "limit": {"type": "integer"},
            },
            {
                "returned_count": {"type": "integer"},
                "total_count": _NULLABLE_COUNT,
                "truncated": {"type": "boolean"},
            },
            rows_payload,
        )

        address_output = _envelope_schema(
            "Parcels at an address, matched on situs or via the "
            "address-point layer (check summary.match_method).",
            {
                "address": {"type": "string"},
                "where": {"type": "string"},
                "out_fields": {"type": "string"},
                "limit": {"type": "integer"},
            },
            {
                "returned_count": {"type": "integer"},
                "total_count": _NULLABLE_COUNT,
                "truncated": {
                    "type": "boolean",
                    "description": (
                        "True when more parcels match the address than `rows` holds."
                    ),
                },
                "match_method": {
                    "type": "string",
                    "enum": ["situs", "address_point", "none"],
                    "description": (
                        "'situs' = direct match on the parcel's own "
                        "address; 'address_point' = resolved through the "
                        "address layer then point-in-polygon, so the "
                        "result is inferred; 'none' = no match at all."
                    ),
                },
                "matched_address_point": {"type": ["string", "null"]},
                "address_point": {
                    "type": ["object", "null"],
                    "properties": {
                        "lon": {"type": "number"},
                        "lat": {"type": "number"},
                    },
                    "additionalProperties": True,
                },
            },
            rows_payload,
        )

        point_output = _envelope_schema(
            "Every property polygon containing a coordinate. Records "
            "STACK (a Lease on the land it occupies, the units of a "
            "condominium), so one point can return several records for "
            "the same ground.",
            {
                "lat": {"type": "number"},
                "lon": {"type": "number"},
                "out_fields": {"type": "string"},
                "limit": {"type": "integer"},
            },
            {
                "returned_count": {"type": "integer"},
                "total_count": {
                    "type": ["integer", "null"],
                    "description": (
                        "How many records' polygons contain the point. "
                        "null: the page was full and the count could not "
                        "be fetched."
                    ),
                },
                "truncated": {
                    "type": "boolean",
                    "description": (
                        "True when `rows` is only part of what is at the "
                        "point (the lookup returns at most 20)."
                    ),
                },
                "by_category": {
                    "type": "object",
                    "description": (
                        "Record count per GIS_Category, of the rows returned."
                    ),
                    "additionalProperties": {"type": "integer"},
                },
            },
            rows_payload,
        )

        query_output = _envelope_schema(
            "Records matching an arbitrary WHERE clause, with the total "
            "match count and paging state.",
            {
                "where": {"type": "string"},
                "requested_where": {"type": "string"},
                "category": {"type": ["string", "null"]},
                "out_fields": {"type": "string"},
                "order_by": {"type": ["string", "null"]},
                "limit": {"type": "integer"},
                "offset": {"type": "integer"},
            },
            {
                "returned_count": {"type": "integer"},
                "total_count": _NULLABLE_COUNT,
                "truncated": {
                    "type": "boolean",
                    "description": (
                        "True when records follow this page (next_offset "
                        "is then set). False on the last page, even though "
                        "total_count exceeds returned_count there."
                    ),
                },
                "next_offset": {
                    "type": ["integer", "null"],
                    "description": "Null when there is no further page.",
                },
                "exceeded_transfer_limit": {"type": "boolean"},
            },
            rows_payload,
        )

        stats_output = _envelope_schema(
            "One statistic over the matching parcels, optionally grouped.",
            {
                "stat_type": {"type": "string"},
                "stat_field": {"type": "string"},
                "group_by": {"type": ["string", "null"]},
                "order_by": {
                    "type": ["string", "null"],
                    "description": "How the groups are ordered; null when ungrouped.",
                },
                "limit": {"type": ["integer", "null"]},
                "offset": {"type": ["integer", "null"]},
                "percentile": {"type": ["number", "null"]},
                "where": {"type": "string"},
                "category": {"type": ["string", "null"]},
            },
            {
                "group_count": {"type": "integer"},
                "total_group_count": {
                    "type": ["integer", "null"],
                    "description": (
                        "Groups that exist. Equals group_count when `rows` "
                        "is every group; on a cut or later page an "
                        "approximate total, or null when it could not be "
                        "counted. Null when ungrouped."
                    ),
                },
                "truncated": {
                    "type": "boolean",
                    "description": (
                        "True when more groups follow those in `rows`. "
                        "With order_by='group' `rows` is then a page in "
                        "group_by order, not a ranking; with 'value_desc' "
                        "/ 'value_asc' it is the top of the ranking."
                    ),
                },
                "next_offset": {
                    "type": ["integer", "null"],
                    "description": (
                        "The offset that returns the next groups, or null "
                        "when there are no more."
                    ),
                },
            },
            {
                "rows": {
                    "type": "array",
                    "description": "One entry per group (one entry total when ungrouped).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "group": {
                                "type": ["string", "number", "boolean", "null"],
                                "description": (
                                    "The group_by value, null when "
                                    "ungrouped. Its type follows the "
                                    "grouped field -- grouping on a "
                                    "numeric field yields numbers."
                                ),
                            },
                            "value": {
                                "type": ["number", "string", "boolean", "null"],
                                "description": (
                                    "RAW statistic value, unformatted. A "
                                    "STRING for min/max over a text field, "
                                    "and null when the statistic is "
                                    "undefined for the group (e.g. avg "
                                    "over no non-null values) -- which is "
                                    "NOT the same as zero."
                                ),
                            },
                        },
                        "required": ["group", "value"],
                        "additionalProperties": True,
                    },
                }
            },
        )

        return [
            ToolDefinition(
                name="find_parcel",
                output_schema=find_parcel_output,
                title="Find Parcel by Number",
                description=(
                    f"Look up {city} parcels by parcel number in ANY of "
                    f"the four MOA formats -- '002-151-32', '00215132', "
                    f"'00215132000', or '002-151-32-000' -- with a "
                    f"fuzzy fallback when nothing matches exactly. "
                    f"Example: find_parcel(parcel_id='002-151-32') "
                    f"returns the parcel at 144 W 15TH AVE with owner "
                    f"and assessed value. {summary_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "parcel_id": {
                            "type": "string",
                            "description": (
                                "Parcel number in any format: the 8-digit "
                                "base or the full 11 digits, hyphens and "
                                "leading zeros optional. The base number "
                                "matches every record under it (all units "
                                "of a condominium); 11 digits name one."
                            ),
                        },
                        "category": category_schema,
                        "out_fields": {
                            "type": "string",
                            "description": (
                                "Comma-separated field names or '*'; "
                                "defaults to the SUMMARY set. " + CASE_SENSITIVE_NOTE
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "default": 10,
                            "description": "Max records (1-100)",
                        },
                    },
                    "required": ["parcel_id"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="get_parcel_details",
                output_schema=details_output,
                title="Parcel Detail Report",
                description=(
                    f"Full assessment record for one {city} parcel: "
                    f"identity/legal, situs, owner mailing address, "
                    f"valuation (current + 2 prior years), exemptions, "
                    f"deed/plat, and the assessor Datalet link. If the "
                    f"ID matches multiple records (condo units share "
                    f"parcel roots) it lists them so you can pick the "
                    f"unit. A multipart parcel (one record drawn as "
                    f"several polygons) is returned once. Example: "
                    f"get_parcel_details(parcel_id='00215132000'). "
                    f"{CASE_SENSITIVE_NOTE}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "parcel_id": {
                            "type": "string",
                            "description": (
                                "Parcel number in any format: the 8-digit "
                                "base or the full 11 digits, hyphens and "
                                "leading zeros optional. The base number "
                                "matches every record under it (all units "
                                "of a condominium); 11 digits name one."
                            ),
                        },
                        "category": {
                            "type": "string",
                            "enum": list(CATEGORY_CHOICES),
                            "description": (
                                "Optional, and rarely needed: by default "
                                "every category is searched. Pass it only "
                                "when the response says one parcel number "
                                "is filed under several categories."
                            ),
                        },
                    },
                    "required": ["parcel_id"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="search_by_owner",
                output_schema=owner_output,
                title="Search Parcels by Owner",
                description=(
                    f"Find {city} parcels by owner name (substring "
                    f"match, case-insensitive), ordered by appraised "
                    f"value (highest first). Results are public-record "
                    f"assessment data published by the Municipality. "
                    f"Example: search_by_owner(name='municipality of "
                    f"anchorage') lists MOA-owned parcels. {summary_note} "
                    f"{unassessed_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": (
                                "Owner name or fragment (case-"
                                "insensitive; stored UPPERCASE)"
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "default": 20,
                            "description": "Max records (1-1000)",
                        },
                        "match": owner_match_schema,
                        "category": category_schema,
                        "include_unassessed": include_unassessed_schema,
                    },
                    "required": ["name"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="search_by_address",
                output_schema=address_output,
                title="Search Parcels by Address",
                description=(
                    f"Find {city} parcels by street address. Tries the "
                    f"parcel situs address first; on zero hits it "
                    f"resolves the address via the municipal address-"
                    f"point layer and runs point-in-polygon against the "
                    f"property layer (the response says which path was "
                    f"used). Example: search_by_address(address='144 W "
                    f"15th Ave'). Use abbreviated street types (AVE, "
                    f"ST, DR). A fragment is enough ('W 15TH AVE' lists the "
                    f"street, in no particular order), but one that starts "
                    f"with a number must start a word of the stored "
                    f"address: '44 W 15TH AVE' does not return 144 or 444 "
                    f"W 15TH AVE, and '15TH AVE' does not return 115TH "
                    f"AVE. Unlike the other search tools it "
                    f"looks in EVERY category (Parcel, Lease, Economic), so "
                    f"one address can return several records; GIS_Category "
                    f"says which each is. {summary_note} {unassessed_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "address": {
                            "type": "string",
                            "description": (
                                "Street address or fragment (case-"
                                "insensitive; stored UPPERCASE, e.g. "
                                "'144 W 15TH AVE')"
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "default": 10,
                            "description": (
                                "Max records (1-100). Applies to the direct "
                                "address match; the address-point fallback "
                                "returns up to 20."
                            ),
                        },
                        "include_unassessed": include_unassessed_schema,
                    },
                    "required": ["address"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="parcels_at_point",
                output_schema=point_output,
                title="Parcels at Coordinates",
                description=(
                    f"Find every {city} property record whose polygon "
                    f"contains a WGS84 point, in every category -- a "
                    f"Lease record stacks on the land it occupies, and each "
                    f"hit is labeled with its category. Example: "
                    f"parcels_at_point(lat=61.2091, lon=-149.8944). "
                    f"{CASE_SENSITIVE_NOTE} {unassessed_note} {routing_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "lat": {
                            "type": "number",
                            "description": "Latitude, WGS84 decimal degrees",
                        },
                        "lon": {
                            "type": "number",
                            "description": (
                                "Longitude, WGS84 decimal degrees "
                                "(negative in Anchorage, ~-149.9)"
                            ),
                        },
                        "include_unassessed": include_unassessed_schema,
                    },
                    "required": ["lat", "lon"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="query_parcels",
                output_schema=query_output,
                title="Query Parcels",
                description=(
                    f"Escape hatch: run a SQL WHERE clause against the "
                    f"{city} property layer with pagination. Example: "
                    f"query_parcels(where=\"Zoning_District='RO' AND "
                    f'Appraised_Total_Value > 1000000", order_by='
                    f"'Appraised_Total_Value DESC'). Text values are "
                    f"stored UPPERCASE; {CASE_SENSITIVE_NOTE} "
                    f"{summary_note} {unassessed_note} {counting_traps_note} "
                    f"{routing_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "where": {
                            "type": "string",
                            "description": (
                                "SQL WHERE clause ('1=1' matches "
                                "everything). " + CASE_SENSITIVE_NOTE
                            ),
                        },
                        "out_fields": {
                            "type": "string",
                            "description": (
                                "Comma-separated field names or '*'; "
                                "defaults to the SUMMARY set."
                            ),
                        },
                        "category": category_schema,
                        "include_unassessed": include_unassessed_schema,
                        "limit": {
                            "type": "integer",
                            "default": 100,
                            "description": "Max records this call (1-1000)",
                        },
                        "offset": {
                            "type": "integer",
                            "default": 0,
                            "description": ("Skip this many records (pagination)"),
                        },
                        "order_by": {
                            "type": "string",
                            "description": ("e.g. 'Appraised_Total_Value DESC'"),
                        },
                    },
                    "required": ["where"],
                },
                annotations=annotations,
            ),
            ToolDefinition(
                name="parcel_stats",
                output_schema=stats_output,
                title="Parcel Statistics",
                description=(
                    f"Aggregate statistics over {city} property records: "
                    f"count, sum, avg, min, max, stddev, var, or "
                    f"percentile_cont (median = percentile_cont with "
                    f"percentile=0.5), optionally grouped. Groups come "
                    f"back in group_by order unless order_by says "
                    f"otherwise, {self.SERVER_PAGE_SIZE:,} at most per call; "
                    f"the response says when more exist. Examples -- "
                    f"median assessed value by zoning district: "
                    f"parcel_stats(stat_type='percentile_cont', "
                    f"stat_field='Appraised_Total_Value', "
                    f"group_by='Zoning_District'); the ten owners with the "
                    f"most parcels: parcel_stats(stat_type='count', "
                    f"stat_field='Parcel_ID', group_by='Owner_Name', "
                    f"order_by='value_desc', limit=10). {CASE_SENSITIVE_NOTE} "
                    f"{unassessed_note} {counting_traps_note} {routing_note}"
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "stat_type": {
                            "type": "string",
                            "enum": list(self.STAT_TYPES),
                            "description": (
                                "Statistic to compute; percentile_cont "
                                "uses the `percentile` parameter "
                                "(default 0.5 = median)"
                            ),
                        },
                        "stat_field": {
                            "type": "string",
                            "description": (
                                "Field to aggregate, e.g. "
                                "'Appraised_Total_Value'. " + CASE_SENSITIVE_NOTE
                            ),
                        },
                        "group_by": {
                            "type": "string",
                            "description": (
                                "Optional field to group by, e.g. "
                                "'Zoning_District' or 'GIS_Category'"
                            ),
                        },
                        "order_by": {
                            "type": "string",
                            "enum": list(self.STAT_ORDERS),
                            "default": "group",
                            "description": (
                                "Order of the groups (needs group_by). "
                                "'group' (default) sorts by the group_by "
                                "value. 'value_desc' / 'value_asc' sort by "
                                "the statistic, largest / smallest first: "
                                "use these with `limit` for a top-N or "
                                "bottom-N ranking, which is the only way "
                                "to rank a field with more groups than one "
                                "call returns (owners, addresses)."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "default": self.SERVER_PAGE_SIZE,
                            "minimum": 1,
                            "maximum": self.SERVER_PAGE_SIZE,
                            "description": ("Most groups to return (needs group_by)."),
                        },
                        "offset": {
                            "type": "integer",
                            "default": 0,
                            "minimum": 0,
                            "description": (
                                "Groups to skip, for paging (needs "
                                "group_by): pass the previous response's "
                                "next_offset with the same arguments."
                            ),
                        },
                        "where": {
                            "type": "string",
                            "description": (
                                "Optional SQL WHERE filter applied before aggregating"
                            ),
                        },
                        "category": category_schema,
                        "include_unassessed": include_unassessed_schema,
                        "percentile": {
                            "type": "number",
                            "default": 0.5,
                            "description": (
                                "For percentile_cont only: 0-1 (0.5 = median)"
                            ),
                        },
                    },
                    "required": ["stat_type", "stat_field"],
                },
                annotations=annotations,
            ),
        ]

    # ── Dispatch ──────────────────────────────────────────────────────

    async def execute_tool(
        self, tool_name: str, arguments: Dict[str, Any]
    ) -> ToolResult:
        handlers = {
            "find_parcel": self._find_parcel,
            "get_parcel_details": self._get_parcel_details,
            "search_by_owner": self._search_by_owner,
            "search_by_address": self._search_by_address,
            "parcels_at_point": self._parcels_at_point,
            "query_parcels": self._query_parcels,
            "parcel_stats": self._parcel_stats,
        }
        handler = handlers.get(tool_name)
        if handler is None:
            return ToolResult(
                content=[],
                success=False,
                error_message=f"Unknown tool: {tool_name}",
            )
        # `timeout` is the budget for the WHOLE call -- every query and
        # retry the tool makes -- which is what keeps it under the Lambda
        # timeout as the config's timeout ladder promises.
        budget = self.plugin_config.timeout if self.plugin_config else None
        deadline_token = _DEADLINE.set(time.monotonic() + budget if budget else None)
        try:
            await self._refresh_layer_meta()
            output = await handler(arguments)
            return ToolResult(
                content=[
                    {
                        "type": "text",
                        "text": self._with_retrieved_footer(output.text),
                    }
                ],
                structured_content=output.structured,
                success=True,
            )
        except ToolInputError as e:
            # The caller passed something invalid. WARNING, no traceback:
            # a stack trace here is noise that buries real faults, and the
            # message alone already tells the caller how to fix the call.
            logger.warning(f"Invalid arguments for tool {tool_name}: {e}")
            return ToolResult(
                content=[],
                success=False,
                error_message=str(e) if str(e) else "Invalid tool arguments",
            )
        except Exception as e:
            # Everything else IS a server or upstream fault -- keep the
            # traceback, that is what these logs are for.
            logger.error(f"Error executing tool {tool_name}: {e}", exc_info=True)
            return ToolResult(
                content=[],
                success=False,
                error_message=str(e) if str(e) else "Tool execution failed",
            )
        finally:
            _DEADLINE.reset(deadline_token)
