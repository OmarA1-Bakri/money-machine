"""Pin the complete build spec when a product spec version is inserted.

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "product_specs",
        sa.Column("build_spec", postgresql.JSONB(none_as_null=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_product_specs_build_spec_is_object"),
        "product_specs",
        "jsonb_typeof(build_spec) = 'object'",
    )
    op.execute("""
        CREATE FUNCTION money_machine_protect_product_build_spec() RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.build_spec IS NOT NULL THEN
                    RAISE EXCEPTION 'product specs with a build spec are write-once'
                        USING ERRCODE = 'restrict_violation';
                END IF;
                RETURN OLD;
            END IF;
            IF NEW.build_spec IS DISTINCT FROM OLD.build_spec
                OR (OLD.build_spec IS NOT NULL AND NEW IS DISTINCT FROM OLD) THEN
                RAISE EXCEPTION 'product specs with a build spec are write-once'
                    USING ERRCODE = 'restrict_violation';
            END IF;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
    """)
    op.execute("""
        CREATE TRIGGER product_specs_build_spec_is_write_once
        BEFORE UPDATE OR DELETE ON product_specs
        FOR EACH ROW EXECUTE FUNCTION money_machine_protect_product_build_spec();
    """)


def downgrade() -> None:
    """Take the DDL lock before checking so a concurrent insert cannot be lost."""
    op.execute("LOCK TABLE product_specs IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM product_specs WHERE build_spec IS NOT NULL)")
    ):
        raise RuntimeError("cannot downgrade while product specs retain build specs")
    op.execute("DROP TRIGGER product_specs_build_spec_is_write_once ON product_specs")
    op.execute("DROP FUNCTION money_machine_protect_product_build_spec()")
    op.drop_constraint(
        op.f("ck_product_specs_build_spec_is_object"), "product_specs", type_="check"
    )
    op.drop_column("product_specs", "build_spec")
