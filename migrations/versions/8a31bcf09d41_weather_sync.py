"""Add weather poll state, unique current/day rows and retain decimal values."""

import sqlalchemy as sa
from alembic import op

revision = "8a31bcf09d41"
down_revision = "6c7cc0368689"
branch_labels = None
depends_on = None

WEATHER_TABLES = {
    "current_weather": (
        "ux_current_weather_resort",
        ["resort_id"],
        ("temperature", "wind_speed", "visibility"),
    ),
    "weather": (
        "ux_weather_resort_date",
        ["resort_id", "date"],
        ("temp_low", "temp_high", "wind_speed", "visibility"),
    ),
}


def upgrade():
    conn = op.get_bind()
    # The original app also calls create_all(). Handle both a fresh database
    # and one that predates these tables, without deleting ambiguous rows.
    for name, (_, keys, _) in WEATHER_TABLES.items():
        tbl = sa.Table(name, sa.MetaData(), autoload_with=conn)
        columns = [tbl.c[k] for k in keys]
        if conn.execute(
            sa.select(*columns).group_by(*columns).having(sa.func.count() > 1).limit(1)
        ).first():
            raise RuntimeError(f"Resolve duplicate {name} rows before migration")
    for table, (index, keys, fields) in WEATHER_TABLES.items():
        inspector = sa.inspect(conn)
        types = {c["name"]: c["type"] for c in inspector.get_columns(table)}
        with op.batch_alter_table(table) as batch:
            for col in fields:
                if isinstance(types[col], sa.Integer):
                    batch.alter_column(col, type_=sa.Float(), existing_type=types[col])
            if index not in {i["name"] for i in inspector.get_indexes(table)}:
                batch.create_index(index, keys, unique=True)
    if not sa.inspect(conn).has_table("weather_sync"):
        op.create_table(
            "weather_sync",
            sa.Column("resort_id", sa.String(32), sa.ForeignKey("resorts.id"), primary_key=True),
            sa.Column("last_attempt_at", sa.DateTime()),
            sa.Column("next_run_at", sa.DateTime()),
            sa.Column("lease_until", sa.DateTime()),
            sa.Column("lease_token", sa.String(32)),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("error_code", sa.String(192)),
            sa.Column("current_meta", sa.JSON()),
            sa.Column("forecast_meta", sa.JSON()),
            sa.Column("periods", sa.JSON()),
        )


def downgrade():
    op.drop_table("weather_sync")
    for table, (index, _, fields) in WEATHER_TABLES.items():
        with op.batch_alter_table(table) as batch:
            batch.drop_index(index)
            for field in fields:
                batch.alter_column(field, type_=sa.Integer(), existing_type=sa.Float())
