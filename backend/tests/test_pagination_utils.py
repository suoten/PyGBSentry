import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, insert, select
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession

from app.utils.pagination import paginate_with_window


@pytest.mark.asyncio
async def test_paginate_with_window_returns_rows_and_filtered_total():
    metadata = MetaData()
    items = Table(
        "pagination_items",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("category", String, nullable=False),
        Column("label", String, nullable=False),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(
                insert(items),
                [
                    {"id": 1, "category": "keep", "label": "one"},
                    {"id": 2, "category": "skip", "label": "two"},
                    {"id": 3, "category": "keep", "label": "three"},
                ],
            )

        async with AsyncSession(engine) as db:
            rows, total = await paginate_with_window(
                db,
                select(items.c.label),
                [items.c.category == "keep"],
                [items.c.id],
                page=1,
                count=1,
            )

        assert rows == [("one",)]
        assert total == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_paginate_with_window_keeps_total_for_out_of_range_page():
    metadata = MetaData()
    items = Table(
        "pagination_items",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("category", String, nullable=False),
        Column("label", String, nullable=False),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(
                insert(items),
                [
                    {"id": 1, "category": "keep", "label": "one"},
                    {"id": 2, "category": "keep", "label": "two"},
                    {"id": 3, "category": "skip", "label": "three"},
                ],
            )

        async with AsyncSession(engine) as db:
            rows, total = await paginate_with_window(
                db,
                select(items.c.label),
                [items.c.category == "keep"],
                [items.c.id],
                page=8,
                count=1,
            )
            empty_rows, empty_total = await paginate_with_window(
                db,
                select(items.c.label),
                [items.c.category == "missing"],
                [items.c.id],
                page=8,
                count=1,
            )

        assert rows == []
        assert total == 2
        assert empty_rows == []
        assert empty_total == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_paginate_with_window_normalizes_page_size_and_page_number():
    metadata = MetaData()
    items = Table(
        "pagination_items",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("label", String, nullable=False),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
            await conn.execute(
                insert(items),
                [{"id": index, "label": str(index)} for index in range(1, 5)],
            )

        async with AsyncSession(engine) as db:
            rows, total = await paginate_with_window(
                db,
                select(items.c.label),
                [],
                [items.c.id],
                page=0,
                count=100,
                max_count=2,
            )

        assert rows == [("1",), ("2",)]
        assert total == 4
    finally:
        await engine.dispose()
