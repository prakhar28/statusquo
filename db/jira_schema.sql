-- The real Jira connection (schema "jira"). Applied by `db load` and by the jira worker. Safe to
-- apply again, and not dropped by `db load`. Same access rule as everywhere: a row is visible
-- only to someone who may see every feature in its scope, and row-level security enforces it.
CREATE SCHEMA IF NOT EXISTS jira;

-- One row: how the last reads of Jira went. Names no ticket, so everyone signed in may see it.
CREATE TABLE IF NOT EXISTS jira.sync (
  one         boolean PRIMARY KEY DEFAULT true CHECK (one),
  site        text,
  synced_at   timestamptz,          -- last successful read; NULL: none yet
  full_at     timestamptz,          -- last complete read, which also notices deleted tickets
  error       text,                 -- why the latest attempt failed; NULL: it didn't
  error_at    timestamptz
);
INSERT INTO jira.sync DEFAULT VALUES ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS jira.issues (
  issue_id       text PRIMARY KEY,          -- Jira's id: a key changes when a ticket moves project
  key            text NOT NULL UNIQUE,
  project        text NOT NULL,
  scope          text[] NOT NULL CHECK (cardinality(scope) > 0),
  people         text[] NOT NULL DEFAULT '{}',
  issuetype      text NOT NULL,
  summary        text NOT NULL,
  description    text NOT NULL DEFAULT '',
  status         text NOT NULL,             -- To Do | In Progress | In Review | Done
  assignee       text,
  reporter       text,
  labels         text[] NOT NULL DEFAULT '{}',
  duedate        date,
  estimate_days  numeric,
  epic           text,
  created        timestamptz NOT NULL,
  updated        timestamptz NOT NULL,
  activity       jsonb NOT NULL DEFAULT '[]',
  blocks         text[] NOT NULL DEFAULT '{}',
  draft_id       text,                      -- the approved draft it was created from
  url            text NOT NULL,
  text           text NOT NULL,             -- the evidence a citation shows
  read_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS jira_issues_scope ON jira.issues USING gin (scope);
CREATE INDEX IF NOT EXISTS jira_issues_draft ON jira.issues (draft_id) WHERE draft_id IS NOT NULL;

-- Approved drafts on their way to Jira. The approval and this row are one transaction, so an
-- approval is never lost and nothing is created without one. Only the worker talks to Jira.
CREATE TABLE IF NOT EXISTS jira.outbox (
  draft_id    text PRIMARY KEY,
  scope       text[] NOT NULL CHECK (cardinality(scope) > 0),
  payload     jsonb NOT NULL,               -- the ticket as approved
  approved_by text NOT NULL,
  approved_at timestamptz NOT NULL DEFAULT now(),
  state       text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'sending', 'created', 'failed')),
  attempts    int NOT NULL DEFAULT 0,
  next_at     timestamptz NOT NULL DEFAULT now(),
  sending_at  timestamptz,
  issue_key   text,
  warning     text,                         -- created, but a link couldn't be added
  error       text                          -- failed: what a person has to fix. pending: why it's waiting
);
CREATE INDEX IF NOT EXISTS jira_outbox_due ON jira.outbox (next_at) WHERE state IN ('pending', 'sending');

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['sync', 'issues', 'outbox'] LOOP
    EXECUTE format('ALTER TABLE jira.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE jira.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS owner_all ON jira.%I', t);
    EXECUTE format('CREATE POLICY owner_all ON jira.%I FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true)', t);
    EXECUTE format('DROP POLICY IF EXISTS viewer_scope ON jira.%I', t);
  END LOOP;
END $$;
CREATE POLICY viewer_scope ON jira.sync   FOR SELECT TO statusquo_app USING (tix.viewer() IS NOT NULL);
CREATE POLICY viewer_scope ON jira.issues FOR SELECT TO statusquo_app USING (scope <@ tix.viewer_features());
CREATE POLICY viewer_scope ON jira.outbox FOR ALL TO statusquo_app
  USING (scope <@ tix.viewer_features()) WITH CHECK (scope <@ tix.viewer_features());
-- An approval enters the outbox as the person who made it.
DROP POLICY IF EXISTS own_approval ON jira.outbox;
CREATE POLICY own_approval ON jira.outbox AS RESTRICTIVE FOR INSERT TO statusquo_app
  WITH CHECK (approved_by = tix.viewer() AND state = 'pending' AND issue_key IS NULL);
-- The app may ask for another attempt at a failed one, and change nothing else.
DROP POLICY IF EXISTS retry_failed ON jira.outbox;
CREATE POLICY retry_failed ON jira.outbox AS RESTRICTIVE FOR UPDATE TO statusquo_app
  USING (state = 'failed') WITH CHECK (state = 'pending');

GRANT USAGE ON SCHEMA jira TO statusquo_app;
GRANT SELECT ON jira.sync, jira.issues, jira.outbox TO statusquo_app;
GRANT INSERT (draft_id, scope, payload, approved_by) ON jira.outbox TO statusquo_app;
GRANT UPDATE (state, next_at, error) ON jira.outbox TO statusquo_app;
