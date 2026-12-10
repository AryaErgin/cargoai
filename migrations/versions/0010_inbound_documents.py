"""Carrier reply documents, messaging channels and per-line evidence coordinates."""
from alembic import op
import sqlalchemy as sa

from migrations.sqlite_batch import checked_batch

revision = "0010_documents"
down_revision = "0009_replies"
branch_labels = depends_on = None


def _owned():
    return [sa.Column("id", sa.Uuid(), primary_key=True), sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.UniqueConstraint("tenant_id", "id")]


def _target(column, table):
    return sa.ForeignKeyConstraint(["tenant_id", column], [table + ".tenant_id", table + ".id"],
                                   name=f"fk_{column}_{table}_tenant")


def _enum(name, *values):
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True)


def _channels(expand):
    edits = [("carrier_reply_messages", "channel", "inbound_channel", ("EML_UPLOAD", "PASTED_TEXT"), ("CHAT_TEXT", "IMAGE_UPLOAD")),
             ("carrier_quotes", "submission_channel", "quote_channel", ("EMAIL", "MANUAL_ENTRY", "PORTAL", "API"), ("MESSAGING",))]
    for table, column, name, before, extra in edits:
        choices = before + extra if expand else before
        with op.batch_alter_table(table) as change:
            check = op.f(f"ck_{table}_{name}")
            change.drop_constraint(check, type_="check")
            change.alter_column(column, type_=sa.String(max(map(len, choices))), existing_nullable=False)
            change.create_check_constraint(check, column + " IN (" + ", ".join(repr(v) for v in choices) + ")")
            if table == "carrier_quotes":
                ref = op.f("ck_carrier_quotes_email_requires_message")
                change.drop_constraint(ref, type_="check")
                condition = "submission_channel NOT IN ('EMAIL', 'MESSAGING')" if expand else "submission_channel <> 'EMAIL'"
                change.create_check_constraint(ref, condition + " OR reply_message_id IS NOT NULL")


def upgrade():
    with checked_batch():
        _channels(True)
        t = "carrier_reply_documents"
        op.create_table(t, *_owned(), sa.Column("reply_message_id", sa.Uuid(), nullable=False),
            _target("reply_message_id", "carrier_reply_messages"),
            sa.Column("kind", _enum("document_kind", "XLSX", "PDF", "IMAGE", "UNSUPPORTED"), nullable=False),
            sa.Column("original_filename", sa.String(255)), sa.Column("sniffed_type", sa.String(100), nullable=False),
            sa.Column("size_bytes", sa.Integer(), nullable=False), sa.Column("checksum", sa.String(64), nullable=False),
            sa.Column("content", sa.LargeBinary()),
            sa.Column("parse_status", _enum("document_parse_status", "PENDING", "PARSED", "NO_TEXT_LAYER", "REJECTED", "FAILED"), nullable=False),
            sa.Column("parse_error_code", sa.String(100)), sa.Column("page_count", sa.Integer()), sa.Column("sheet_count", sa.Integer()),
            sa.Column("parsed_text", sa.Text()), sa.Column("column_mapping", sa.JSON()), sa.Column("transcript_boxes", sa.JSON()),
            sa.Column("parse_issues", sa.JSON()), sa.Column("purged_at", sa.DateTime(timezone=True)),
            sa.UniqueConstraint("tenant_id", "reply_message_id", "checksum", name="uq_reply_document_checksum"),
            sa.CheckConstraint("size_bytes >= 0", name="nonnegative_size"))
        op.create_index("ix_carrier_reply_documents_tenant_id", t, ["tenant_id"])
        op.create_index("ix_carrier_reply_documents_reply_message_id", t, ["reply_message_id"])
        t = "quote_line_sources"
        op.create_table(t, *_owned(), sa.Column("quote_line_id", sa.Uuid(), nullable=False),
            _target("quote_line_id", "carrier_quote_lines"), sa.Column("reply_message_id", sa.Uuid()),
            _target("reply_message_id", "carrier_reply_messages"), sa.Column("document_id", sa.Uuid()),
            _target("document_id", "carrier_reply_documents"),
            sa.Column("source_kind", _enum("line_source_kind", "MESSAGE_TEXT", "SHEET_CELL", "PDF_TEXT", "IMAGE_REGION", "MANUAL"), nullable=False),
            sa.Column("char_start", sa.Integer()), sa.Column("char_end", sa.Integer()), sa.Column("sheet_name", sa.String(100)),
            sa.Column("cell_ref", sa.String(20)), sa.Column("page_no", sa.Integer()), sa.Column("bbox", sa.JSON()),
            sa.Column("locator", _enum("source_locator", "EXACT", "LLM_HINT", "NOT_FOUND"), nullable=False),
            sa.UniqueConstraint("tenant_id", "quote_line_id", name="uq_line_source_quote_line"))
        op.create_index("ix_quote_line_sources_tenant_id", t, ["tenant_id"])
        op.create_index("ix_quote_line_sources_quote_line_id", t, ["quote_line_id"])


def downgrade():
    if not op.get_context().as_sql:
        for query in ("SELECT 1 FROM carrier_reply_documents", "SELECT 1 FROM quote_line_sources",
                      "SELECT 1 FROM carrier_quotes WHERE submission_channel='MESSAGING'",
                      "SELECT 1 FROM carrier_reply_messages WHERE channel IN ('CHAT_TEXT','IMAGE_UPLOAD')"):
            if op.get_bind().execute(sa.text(query + " LIMIT 1")).first():
                raise RuntimeError("Cannot downgrade while documents, messaging data or line provenance exist")
    with checked_batch():
        op.drop_table("quote_line_sources")
        op.drop_table("carrier_reply_documents")
        _channels(False)
