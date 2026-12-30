"""Let a user have data sources of several types

Revision ID: f3a91c5d7e20
Revises: e872b1143fef
Create Date: 2026-12-22 12:00:00.000000

Data posted by a user may be recorded under a source of another type than user, such as forecaster,
which keeps the user's id, so that the data stays traceable to who posted it.
A user then has one source per type, which the unique constraint on `data_source.user_id` refuses.
The type is already part of what identifies a source (see `DATA_SOURCE_IDENTITY_EXPRESSIONS`),
so the unique index over a source's identity still refuses two sources of the same type for one user.
The constraint is replaced by a plain index, to keep looking up a user's sources fast.

This ends the one-to-one relationship between users and data sources that the constraint enforced since 2018.
The downgrade recreates the constraint, so it fails while any user has more than one data source:
it refuses with a count of such users, whose data should first be moved to one source and their other sources deleted.
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "f3a91c5d7e20"
down_revision = "e872b1143fef"
branch_labels = None
depends_on = None

INDEX_NAME = "data_source_user_id_idx"
CONSTRAINT_NAME = "data_source_user_id_key"


def upgrade():
    # Find the constraint by what it covers, as its name depends on how the database was set up.
    inspector = sa.inspect(op.get_bind())
    for constraint in inspector.get_unique_constraints("data_source"):
        if constraint["column_names"] == ["user_id"]:
            op.drop_constraint(constraint["name"], "data_source", type_="unique")
    op.create_index(INDEX_NAME, "data_source", ["user_id"], unique=False)


def downgrade():
    connection = op.get_bind()
    n_users_with_several_sources = connection.execute(
        sa.text(
            "SELECT count(*) FROM ("
            " SELECT user_id FROM data_source WHERE user_id IS NOT NULL"
            " GROUP BY user_id HAVING count(*) > 1"
            ") AS several"
        )
    ).scalar()
    if n_users_with_several_sources:
        raise RuntimeError(
            f"{n_users_with_several_sources} user(s) have data sources of several types, such as a user source and a forecaster source. "
            "Each user may have only one data source before this downgrade; "
            "move their data to one source and delete the others first."
        )
    op.drop_index(INDEX_NAME, table_name="data_source")
    op.create_unique_constraint(CONSTRAINT_NAME, "data_source", ["user_id"])
