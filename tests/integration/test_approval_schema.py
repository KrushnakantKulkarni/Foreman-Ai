import pytest
from sqlalchemy import DateTime, text

from app.db.models import Approval


# FR-069, FR-070
@pytest.mark.parametrize(
    "column_name",
    ["decided_at", "executed_at"],
)
def test_approval_orm_timestamp_definition(column_name):
    column = Approval.__table__.columns[column_name]

    assert column.nullable is True
    assert isinstance(column.type, DateTime)
    assert column.type.timezone is True
    assert column.default is None
    assert column.server_default is None


# FR-072
@pytest.mark.asyncio
async def test_approval_database_timestamp_columns(db_session):
    result = await db_session.execute(
        text(
            """
            SELECT column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_schema = 'public'
              AND table_name = 'approvals'
              AND column_name IN ('decided_at', 'executed_at')
            """
        )
    )

    columns = {
        row.column_name: (row.data_type, row.is_nullable)
        for row in result
    }

    assert columns == {
        "decided_at": ("timestamp with time zone", "YES"),
        "executed_at": ("timestamp with time zone", "YES"),
    }
