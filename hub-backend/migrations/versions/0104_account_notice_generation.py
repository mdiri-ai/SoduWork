"""Track account notice pagination generations in the source transaction."""

import sqlalchemy as sa
from alembic import op

revision = "0104_account_notice_generation"
down_revision = "0103_project_sidebar_sync"
branch_labels = None
depends_on = None

_GENERATION = "account_notice_generation"
_EPOCH = "account_notice_generation_epoch"
_PENDING = "account_notice_generation_pending"
_NOTICE = "account_work_notice"
_TASK_INDEX = "ix_account_work_notice_task_owner"
_FLUSH = "soduwork_flush_account_notice_generation"


def _changed(columns, postgres):
    operator = "IS DISTINCT FROM" if postgres else "IS NOT"
    return "(" + " OR ".join(f"OLD.{column} {operator} NEW.{column}" for column in columns) + ")"


def _message_owner(row, changed="TRUE"):
    # Match the lifecycle exclusion in account_notices._feed.
    return f"""SELECT {row}.sender_id AS user_id WHERE {changed}
        AND NOT ({row}.conversation_id LIKE 'plugin-lifecycle:%'
                 AND {row}.client_message_id LIKE 'plugin-lifecycle:%')"""


def _notice_owner(row, changed="TRUE"):
    # A receipt read marker does not change its position or membership.
    # Conservative bumps for changed dismissal levels and handoff references
    # also cover concurrent writes to the joined message/task rows.
    return f"""SELECT {row}.user_id AS user_id WHERE {changed}
        AND (({row}.task_id IS NOT NULL AND {row}.dismissed_level < 1)
             OR ({row}.dismissed_level > 0 AND SUBSTR({row}.id, 1, 13) = 'mate_receipt_'))"""


def _handoff_visible(row, owner="notice.user_id"):
    return f"""(COALESCE({row}.origin, '') NOT IN ('cloud-conversation', 'conversation-handoff')
                AND ({row}.created_by = {owner} OR {row}.requester_user_id = {owner})) IS TRUE"""


def _task_owners(event, changed="TRUE"):
    # A missing task is a deleted-task stub. Insert and delete can change its
    # payload as well as the visibility of historical notices.
    if event == "INSERT":
        match, difference = "notice.task_id = NEW.id", "TRUE"
    elif event == "DELETE":
        match, difference = "notice.task_id = OLD.id", "TRUE"
    else:
        match = "(notice.task_id = OLD.id OR notice.task_id = NEW.id)"
        before = f"(CASE WHEN notice.task_id = OLD.id THEN {_handoff_visible('OLD')} ELSE TRUE END)"
        after = f"(CASE WHEN notice.task_id = NEW.id THEN {_handoff_visible('NEW')} ELSE TRUE END)"
        difference = f"{before} <> {after}"
    return f"""SELECT DISTINCT notice.user_id FROM {_NOTICE} AS notice
        WHERE {changed} AND {match} AND notice.dismissed_level < 1 AND ({difference})"""


def _changed_task_actors(changed):
    # A concurrent reconcile may insert a notice under the old Task view after
    # this trigger scans stored notices. Include actors whose eligibility changes
    # even when they currently have no matching row.
    before = _handoff_visible("OLD", "actor.user_id")
    after = _handoff_visible("NEW", "actor.user_id")
    return f"""SELECT actor.user_id FROM (
            SELECT OLD.created_by AS user_id UNION SELECT OLD.requester_user_id
            UNION SELECT NEW.created_by UNION SELECT NEW.requester_user_id
        ) AS actor WHERE {changed}
        AND (OLD.id IS DISTINCT FROM NEW.id OR ({before}) <> ({after}))"""


def _deleted_task_actors():
    return f"""SELECT actor.user_id FROM (
            SELECT OLD.created_by AS user_id UNION SELECT OLD.requester_user_id
        ) AS actor WHERE {_handoff_visible('OLD', 'actor.user_id')}"""


def _writers(postgres):
    message_columns = ("id", "sender_id", "created_at", "delivered_at", "read_at",
                       "conversation_id", "client_message_id")
    notice_columns = ("id", "user_id", "task_id", "at", "dismissed_level")
    task_columns = ("id", "origin", "created_by", "requester_user_id")
    for table, columns, owner in (
        ("mate_message", message_columns, _message_owner),
        (_NOTICE, notice_columns, _notice_owner),
    ):
        changed = _changed(columns, postgres)
        yield table, "INSERT", (), owner("NEW")
        yield table, "UPDATE", columns, f"{owner('OLD', changed)} UNION {owner('NEW', changed)}"
        yield table, "DELETE", (), owner("OLD")

    yield "task", "INSERT", (), _task_owners("INSERT")
    changed = _changed(task_columns, postgres)
    task_owners = _task_owners("UPDATE", changed)
    if postgres:
        task_owners += " UNION " + _changed_task_actors(changed)
    yield "task", "UPDATE", task_columns, task_owners
    task_owners = _task_owners("DELETE")
    if postgres:
        task_owners += " UNION " + _deleted_task_actors()
    yield "task", "DELETE", (), task_owners


def _trigger_name(table, event):
    return f"soduwork_notice_revision_{table}_{event.lower()}"


def _bump_from(owner_query):
    return f"""INSERT INTO {_GENERATION} (user_id, revision)
        SELECT user_id, 1 FROM ({owner_query}) AS affected
        WHERE user_id IS NOT NULL ORDER BY user_id
        ON CONFLICT (user_id) DO UPDATE SET revision = {_GENERATION}.revision + 1"""


def _create_postgres_queue(connection):
    connection.execute(sa.text(f"""CREATE TABLE IF NOT EXISTS {_PENDING} (
        transaction_id BIGINT NOT NULL,
        user_id VARCHAR(36) NOT NULL,
        PRIMARY KEY (transaction_id, user_id)
    )"""))
    # Source writes never lock one another's revision rows. Batch transactions
    # publish all affected accounts in the same order after their source writes.
    flush = _bump_from("SELECT user_id FROM affected_accounts")
    connection.execute(sa.text(f"""CREATE OR REPLACE FUNCTION {_FLUSH}() RETURNS trigger
        LANGUAGE plpgsql AS $notice$
        BEGIN
            WITH affected_accounts AS (
                DELETE FROM {_PENDING} WHERE transaction_id = NEW.transaction_id
                RETURNING user_id
            )
            {flush};
            RETURN NULL;
        END;
        $notice$"""))
    connection.execute(sa.text(f"DROP TRIGGER IF EXISTS {_FLUSH} ON {_PENDING}"))
    connection.execute(sa.text(f"""CREATE CONSTRAINT TRIGGER {_FLUSH}
        AFTER INSERT ON {_PENDING} DEFERRABLE INITIALLY DEFERRED FOR EACH ROW
        EXECUTE FUNCTION {_FLUSH}()"""))


def install_triggers(connection):
    """Install after the source tables and generation metadata have been created."""
    postgres = connection.dialect.name == "postgresql"
    random_epoch = "replace(CAST(gen_random_uuid() AS TEXT), '-', '')" if postgres else "lower(hex(randomblob(16)))"
    connection.execute(sa.text(f"INSERT INTO {_EPOCH} (id, value) VALUES (1, {random_epoch}) "
                               "ON CONFLICT (id) DO NOTHING"))
    connection.execute(sa.text(
        f"CREATE INDEX IF NOT EXISTS {_TASK_INDEX} ON {_NOTICE} (task_id, user_id)"))
    if postgres:
        _create_postgres_queue(connection)
    for table, event, columns, owners in _writers(postgres):
        name = _trigger_name(table, event)
        operation = event + (" OF " + ", ".join(columns) if columns else "")
        if postgres:
            connection.execute(sa.text(f"DROP TRIGGER IF EXISTS {name} ON {table}"))
            connection.execute(sa.text(f"""CREATE OR REPLACE FUNCTION {name}() RETURNS trigger
                LANGUAGE plpgsql AS $notice$
                BEGIN
                    INSERT INTO {_PENDING} (transaction_id, user_id)
                    SELECT txid_current(), user_id FROM ({owners}) AS affected
                    WHERE user_id IS NOT NULL ON CONFLICT DO NOTHING;
                    RETURN NULL;
                END;
                $notice$"""))
            connection.execute(sa.text(f"""CREATE TRIGGER {name} AFTER {operation} ON {table}
                FOR EACH ROW EXECUTE FUNCTION {name}()"""))
        else:
            connection.execute(sa.text(f"""CREATE TRIGGER IF NOT EXISTS {name}
                AFTER {operation} ON {table} FOR EACH ROW
                BEGIN {_bump_from(owners)}; END"""))


def upgrade():
    op.create_table(
        _GENERATION,
        sa.Column("user_id", sa.String(36), primary_key=True),
        sa.Column("revision", sa.BigInteger(), nullable=False),
    )
    op.create_table(
        _EPOCH,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("value", sa.String(32), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_account_notice_generation_epoch_singleton"),
    )
    install_triggers(op.get_bind())


def downgrade():
    connection = op.get_bind()
    postgres = connection.dialect.name == "postgresql"
    for table, event, _, _ in _writers(postgres):
        name = _trigger_name(table, event)
        connection.execute(sa.text(f"DROP TRIGGER IF EXISTS {name}" + (f" ON {table}" if postgres else "")))
        if postgres:
            connection.execute(sa.text(f"DROP FUNCTION IF EXISTS {name}()"))
    if postgres:
        op.drop_table(_PENDING)
        connection.execute(sa.text(f"DROP FUNCTION IF EXISTS {_FLUSH}()"))
    connection.execute(sa.text(f"DROP INDEX IF EXISTS {_TASK_INDEX}"))
    op.drop_table(_EPOCH)
    op.drop_table(_GENERATION)
