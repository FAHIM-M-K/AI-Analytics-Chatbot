"""Persist progress, clarification, execution checkpoints and deadlines."""

from alembic import op

revision = "0007_job_lifecycle"
down_revision = "0006_job_permissions"


def upgrade():
    op.execute("""
        ALTER TABLE app.investigation DROP CONSTRAINT investigation_state_check,
            ADD COLUMN deadline timestamptz NOT NULL DEFAULT now() + interval '30 minutes',
            ADD COLUMN available_at timestamptz NOT NULL DEFAULT now(),
            ADD COLUMN checkpoint jsonb,
            ADD COLUMN clarifications jsonb NOT NULL DEFAULT '[]',
            ADD COLUMN event_number integer NOT NULL DEFAULT 0;
        UPDATE app.investigation SET state = CASE WHEN answer->>'status'='clarify'
            THEN 'awaiting_clarification' ELSE 'succeeded' END WHERE state='completed';
        ALTER TABLE app.investigation ADD CHECK (state IN
            ('queued','running','awaiting_clarification','succeeded','failed','expired','cancelled'));
        CREATE TABLE app.investigation_event (
            investigation_id uuid REFERENCES app.investigation ON DELETE CASCADE,
            number integer NOT NULL, stage text NOT NULL,
            PRIMARY KEY (investigation_id, number)
        );
        GRANT SELECT, INSERT ON app.investigation_event TO fin_job_store;
        CREATE INDEX investigation_recent ON app.investigation(issuer,subject,created_at);
        CREATE INDEX investigation_deadline ON app.investigation(deadline)
            WHERE state IN ('queued','running','awaiting_clarification');
        CREATE TABLE app.provider_budget (
            minute timestamptz PRIMARY KEY, requests integer NOT NULL, tokens integer NOT NULL
        );
        GRANT SELECT, INSERT, UPDATE, DELETE ON app.provider_budget TO fin_job_store;
        CREATE FUNCTION app.record_job_state() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP='INSERT' OR NEW.state IS DISTINCT FROM OLD.state THEN
                UPDATE app.investigation SET event_number=event_number+1 WHERE id=NEW.id
                    RETURNING event_number INTO NEW.event_number;
                INSERT INTO app.investigation_event VALUES (NEW.id,NEW.event_number,NEW.state);
            END IF;
            RETURN NULL;
        END $$;
        CREATE TRIGGER record_job_state AFTER INSERT OR UPDATE OF state ON app.investigation
            FOR EACH ROW EXECUTE FUNCTION app.record_job_state();
        UPDATE app.investigation SET event_number=1;
        INSERT INTO app.investigation_event SELECT id,1,state FROM app.investigation;
    """)


def downgrade():
    op.execute("""
        DROP TRIGGER record_job_state ON app.investigation;
        DROP FUNCTION app.record_job_state();
        DROP TABLE app.investigation_event, app.provider_budget;
        DROP INDEX app.investigation_recent, app.investigation_deadline;
        ALTER TABLE app.investigation DROP CONSTRAINT investigation_state_check;
        UPDATE app.investigation SET state=CASE
            WHEN state IN ('awaiting_clarification','succeeded') THEN 'completed'
            WHEN state IN ('expired','cancelled') THEN 'failed' ELSE state END;
        ALTER TABLE app.investigation ADD CHECK (state IN ('queued','running','completed','failed')),
            DROP COLUMN deadline, DROP COLUMN available_at, DROP COLUMN checkpoint,
            DROP COLUMN clarifications, DROP COLUMN event_number;
    """)
