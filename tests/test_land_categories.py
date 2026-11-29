"""An 'Economic' record is a property, not something stacked on one.

The list tools defaulted to ``GIS_Category = 'Parcel'``, on the belief
that Lease and Economic records both sit on top of a Parcel record.
Measured on the live layer 2026-11-28 (and first found in the Anchorage
GIS server the same day): of the 774 assessed Economic records, a point
inside each of 60 sampled had no Parcel record under it, 757 carry a
Lot_Size, 313 are single-family homes, and Anchorage City Hall
(632 W 6TH AVE, 00211398000) is one. The default left every one of them
out of owner searches, queries and statistics.

The default is now 'Land': Parcel and Economic together. Lease records
are still left out; those are the stacked ones.
"""

import pytest
import yaml

from plugins.anchorage_parcels.config_schema import AnchorageParcelsPluginConfig
from plugins.anchorage_parcels.plugin import (
    CATEGORY_CHOICES,
    DEFAULT_CATEGORY,
    LAND_CATEGORIES,
    AnchorageParcelsPlugin,
)
from tests.test_anchorage_parcels_plugin import (
    SAMPLE_RECORD,
    SNAPSHOT_FIELDS,
    assert_conforms,
    codes,
    feat,
    install_client,
    is_count,
    is_feature_query,
    run_tool,
)
from tests.test_touch_ups import REPO

LAND = "GIS_Category IN ('Parcel','Economic')"
CITY_HALL = {
    **SAMPLE_RECORD,
    "Parcel_ID": "00211398000",
    "GIS_Category": "Economic",
    "Parcel_Address": "632 W 6TH AVE",
    "Owner_Name": "MUNICIPALITY OF ANCHORAGE REAL ESTATE SERVICES",
}
LIST_TOOLS = [
    ("search_by_owner", {"name": "municipality"}),
    ("query_parcels", {"where": "Land_Use = 'Religious'"}),
    ("parcel_stats", {"stat_type": "count", "stat_field": "Parcel_ID"}),
]


def is_stats(url, params):
    return "outStatistics" in params


def sent_where(calls):
    return next(
        p["where"] for u, p in calls if is_feature_query(u, p) or is_stats(u, p)
    )


@pytest.fixture
def plugin():
    p = AnchorageParcelsPlugin({})
    p.plugin_config = AnchorageParcelsPluginConfig()
    p._live_fields = set(SNAPSHOT_FIELDS)
    p._layer_meta_due = float("inf")
    p._initialized = True
    return p


def routes():
    return [
        (is_stats, {"features": [feat(count_Parcel_ID=98158)]}),
        (is_count, {"count": 1}),
        (is_feature_query, {"features": [feat(**CITY_HALL)]}),
    ]


class TestTheDefault:
    def test_land_is_parcel_and_economic(self):
        assert LAND_CATEGORIES == ("Parcel", "Economic")
        assert DEFAULT_CATEGORY == "Land"
        assert CATEGORY_CHOICES == ("Land", "Parcel", "Lease", "Economic", "All")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool, args", LIST_TOOLS)
    async def test_no_category_means_land(self, plugin, tool, args):
        calls = install_client(plugin, routes=routes())
        result = await run_tool(plugin, tool, args)
        assert_conforms(plugin, tool, result)
        where = sent_where(calls)
        assert LAND in where
        assert "GIS_Category = 'Parcel'" not in where

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool, args", LIST_TOOLS)
    @pytest.mark.parametrize("spelling", ["Land", "land", " LAND "])
    async def test_land_can_be_named(self, plugin, tool, args, spelling):
        calls = install_client(plugin, routes=routes())
        result = await run_tool(plugin, tool, {**args, "category": spelling})
        assert_conforms(plugin, tool, result)
        assert LAND in sent_where(calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool, args", LIST_TOOLS)
    @pytest.mark.parametrize("category", ["Parcel", "Economic", "Lease"])
    async def test_one_category_is_still_exactly_that(
        self, plugin, tool, args, category
    ):
        calls = install_client(plugin, routes=routes())
        await run_tool(plugin, tool, {**args, "category": category})
        where = sent_where(calls)
        assert f"GIS_Category = '{category}'" in where
        assert " IN (" not in where

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool, args", LIST_TOOLS)
    async def test_all_is_still_no_filter(self, plugin, tool, args):
        calls = install_client(plugin, routes=routes())
        await run_tool(plugin, tool, {**args, "category": "All"})
        assert "GIS_Category" not in sent_where(calls)

    @pytest.mark.asyncio
    async def test_an_unknown_category_names_the_choices(self, plugin):
        calls = install_client(plugin)
        result = await run_tool(
            plugin, "search_by_owner", {"name": "smith", "category": "Condo"}
        )
        assert result.success is False
        assert "'Land', 'Parcel', 'Lease', 'Economic', 'All'" in result.error_message
        assert calls == []


class TestFindParcel:
    @pytest.mark.asyncio
    async def test_an_economic_number_is_found_without_a_warning(self, plugin):
        """City Hall's number used to come back "NOT A 'Parcel' RECORD"."""
        calls = install_client(plugin, routes=routes())
        result = await run_tool(plugin, "find_parcel", {"parcel_id": "00211398000"})
        structured = assert_conforms(plugin, "find_parcel", result)
        assert structured["rows"][0]["GIS_Category"] == "Economic"
        assert "other_category_match" not in codes(structured)
        assert LAND in calls[0][1]["where"]


class TestWhatTheCallerIsTold:
    def test_the_schema_default_is_the_one_applied(self, plugin):
        tools = {t.name: t for t in plugin.get_tools()}
        for name, _ in LIST_TOOLS:
            category = tools[name].input_schema["properties"]["category"]
            assert category["default"] == "Land"
            assert category["enum"] == list(CATEGORY_CHOICES)
            assert "NO 'Parcel' record" in category["description"]
            # Economic records are not described as stacked on parcels.
            assert "Lease/Economic records stack" not in category["description"]

    @pytest.mark.parametrize(
        "name", ["config-anchorage-parcels.yaml", "config-example.yaml"]
    )
    def test_no_config_tells_a_model_to_filter_to_parcel_alone(self, name):
        text = (REPO / name).read_text(encoding="utf-8")
        assert "default to 'Parcel'" not in text

    def test_the_instructions_give_the_rule(self):
        config = yaml.safe_load(
            (REPO / "config-anchorage-parcels.yaml").read_text(encoding="utf-8")
        )
        instructions = " ".join(config["instructions"].split())
        assert "land is Parcel OR Economic" in instructions
        assert "category='Land'" in instructions
        # The geometry-only records have '', not NULL.
        assert "`Parcel_ID IS NOT NULL` removes none of them" in instructions
