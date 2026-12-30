from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.mark.parametrize(
    ("module_name", "function_name", "node_type"),
    [
        (
            "app.services.channel_placement_migration",
            "ensure_split_channel_region_parents",
            "channel",
        ),
        (
            "app.services.region_directory_split_migration",
            "ensure_split_region_directory_parents",
            "directory",
        ),
    ],
)
@pytest.mark.asyncio
async def test_catalog_split_migration_moves_region_code_and_preserves_gb_id(
    module_name, function_name, node_type
):
    module = __import__(module_name, fromlist=[function_name])
    migrate = getattr(module, function_name)
    region = SimpleNamespace(
        node_type=node_type,
        region_parent_gb_id=None,
        parent_gb_id="  440100  ",
    )
    gb_parent = SimpleNamespace(
        node_type=node_type,
        region_parent_gb_id=None,
        parent_gb_id="44010012345678901234",
    )
    blank_parent = SimpleNamespace(
        node_type=node_type,
        region_parent_gb_id=None,
        parent_gb_id="   ",
    )

    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [region, gb_parent, blank_parent])
            )
        ),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )

    updated = await migrate(db)

    assert updated == 1
    assert region.region_parent_gb_id == "440100"
    assert region.parent_gb_id is None
    assert gb_parent.region_parent_gb_id is None
    assert gb_parent.parent_gb_id == "44010012345678901234"
    assert blank_parent.region_parent_gb_id is None
    assert blank_parent.parent_gb_id == "   "
    db.commit.assert_awaited_once()
    db.rollback.assert_not_awaited()


@pytest.mark.parametrize(
    ("module_name", "function_name"),
    [
        ("app.services.channel_placement_migration", "ensure_split_channel_region_parents"),
        ("app.services.region_directory_split_migration", "ensure_split_region_directory_parents"),
    ],
)
@pytest.mark.asyncio
async def test_catalog_split_migration_is_noop_when_no_rows_need_migration(
    module_name, function_name
):
    module = __import__(module_name, fromlist=[function_name])
    migrate = getattr(module, function_name)
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []))
        ),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )

    assert await migrate(db) == 0
    db.commit.assert_not_awaited()
    db.rollback.assert_not_awaited()


@pytest.mark.parametrize(
    ("module_name", "function_name"),
    [
        ("app.services.channel_placement_migration", "ensure_split_channel_region_parents"),
        ("app.services.region_directory_split_migration", "ensure_split_region_directory_parents"),
    ],
)
@pytest.mark.asyncio
async def test_catalog_split_migration_rolls_back_and_returns_zero_on_query_error(
    module_name, function_name
):
    module = __import__(module_name, fromlist=[function_name])
    migrate = getattr(module, function_name)
    db = SimpleNamespace(
        execute=AsyncMock(side_effect=RuntimeError("query failed")),
        commit=AsyncMock(),
        rollback=AsyncMock(),
    )

    assert await migrate(db) == 0
    db.commit.assert_not_awaited()
    db.rollback.assert_awaited_once()


@pytest.mark.parametrize(
    ("module_name", "function_name"),
    [
        ("app.services.channel_placement_migration", "ensure_split_channel_region_parents"),
        ("app.services.region_directory_split_migration", "ensure_split_region_directory_parents"),
    ],
)
@pytest.mark.asyncio
async def test_catalog_split_migration_rolls_back_when_commit_fails(
    module_name, function_name
):
    module = __import__(module_name, fromlist=[function_name])
    migrate = getattr(module, function_name)
    region = SimpleNamespace(region_parent_gb_id=None, parent_gb_id="440100")
    db = SimpleNamespace(
        execute=AsyncMock(
            return_value=SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [region])
            )
        ),
        commit=AsyncMock(side_effect=RuntimeError("commit failed")),
        rollback=AsyncMock(),
    )

    assert await migrate(db) == 0
    db.commit.assert_awaited_once()
    db.rollback.assert_awaited_once()
