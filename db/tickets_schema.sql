-- Meeting-to-tickets: uploaded meetings, draft tickets, and the mock Jira (schema "tix").
-- Applied by `python -m statusquo db load` after app_schema.sql. Unlike schema sq it is
-- NOT dropped on reload: approved tickets and decisions survive `db load`. Everything is
-- CREATE ... IF NOT EXISTS, so it is safe to apply again.
--
-- Same access rule as sq: every row carries `scope`, the features its text is about, and a
-- viewer may read or write a row only if scope is non-empty and inside their features.
-- Row-level security enforces it for the app role, on reads (USING) and writes (WITH CHECK),
-- so the API can't insert a draft or issue the signed-in person couldn't see.
CREATE SCHEMA IF NOT EXISTS tix;

-- The viewer's features. Its own copy (not sq.viewer_features()) because `db load` drops
-- schema sq with CASCADE, which would take these policies with it. The body is resolved at
-- call time, so it keeps working after sq is recreated.
CREATE OR REPLACE FUNCTION tix.viewer_features() RETURNS text[] LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = sq, pg_temp AS $$
  SELECT coalesce(array_agg(feature), '{}') FROM sq.feature_access
  WHERE person = nullif(current_setting('sq.viewer', true), '')
$$;
CREATE OR REPLACE FUNCTION tix.viewer() RETURNS text LANGUAGE sql STABLE AS $$
  SELECT nullif(current_setting('sq.viewer', true), '')
$$;

-- Meetings uploaded through the web form. Synthetic meetings live in sq.evidence.
CREATE TABLE IF NOT EXISTS tix.meetings (
  id           text PRIMARY KEY,                 -- U-<hex>
  title        text NOT NULL,
  started_at   timestamptz NOT NULL,
  context      text,                             -- feature or team the uploader chose
  scope        text[] NOT NULL CHECK (cardinality(scope) > 0),   -- union of its saved segments
  uploaded_by  text NOT NULL,
  uploaded_at  timestamptz NOT NULL DEFAULT now(),
  lines        int NOT NULL,
  dropped_segments int NOT NULL DEFAULT 0        -- parts about features outside the uploader's access: not saved
);
CREATE TABLE IF NOT EXISTS tix.segments (
  id          text PRIMARY KEY,                  -- upload:U-<hex>#L3-L7
  meeting_id  text NOT NULL REFERENCES tix.meetings(id) ON DELETE CASCADE,
  seq         int NOT NULL,
  scope       text[] NOT NULL CHECK (cardinality(scope) > 0),
  speakers    text[] NOT NULL DEFAULT '{}',
  title       text NOT NULL,
  text        text NOT NULL
);

-- One row per run of the flow (who ran it, on what, with which extractor, what it cost).
CREATE TABLE IF NOT EXISTS tix.runs (
  id          text PRIMARY KEY,
  meeting_id  text NOT NULL,
  run_by      text NOT NULL,
  scope       text[] NOT NULL CHECK (cardinality(scope) > 0),   -- segments it was allowed to read
  extractor   text NOT NULL,
  segments    int NOT NULL,
  drafts      int NOT NULL,
  dropped     jsonb NOT NULL DEFAULT '[]',       -- drafts the verify step removed, and why
  cost        jsonb,                             -- tokens and USD, when a model ran
  ms          int,
  at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS tix.drafts (
  id              text PRIMARY KEY,              -- <run id>-<n>
  run_id          text NOT NULL REFERENCES tix.runs(id) ON DELETE CASCADE,
  meeting_id      text NOT NULL,
  scope           text[] NOT NULL CHECK (cardinality(scope) > 0),
  feature         text NOT NULL,
  kind            text NOT NULL,                 -- action_item | blocker
  issuetype       text NOT NULL,                 -- Task | Bug | Story
  summary         text NOT NULL,
  description     text NOT NULL DEFAULT '',
  assignee        text,
  estimate_days   numeric,
  due_date        date,
  blocks          text[] NOT NULL DEFAULT '{}',
  existing_ticket text,                          -- already tracked as this key
  duplicate_hint  text,                          -- deterministic look-alike, if the model named none
  quote           text NOT NULL DEFAULT '',
  citations       text[] NOT NULL,
  confidence      text,
  status          text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'rejected')),
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  decided_by      text,
  decided_at      timestamptz,
  decision_note   text,
  edits           jsonb,                         -- {field: [model value, approved value]}
  issue_key       text
);
CREATE INDEX IF NOT EXISTS drafts_meeting ON tix.drafts (meeting_id, status);

-- The mock Jira. Seeded with the synthetic Jira issues; approvals add to it.
CREATE TABLE IF NOT EXISTS tix.issues (
  key            text PRIMARY KEY,
  project        text NOT NULL,
  scope          text[] NOT NULL CHECK (cardinality(scope) > 0),
  issuetype      text NOT NULL,
  summary        text NOT NULL,
  description    text NOT NULL DEFAULT '',
  status         text NOT NULL DEFAULT 'To Do',
  assignee       text,
  reporter       text,
  labels         text[] NOT NULL DEFAULT '{}',
  estimate_days  numeric,
  duedate        date,
  links          jsonb NOT NULL DEFAULT '[]',    -- [{type: "blocks", key}]
  created        timestamptz NOT NULL DEFAULT now(),
  origin         text NOT NULL DEFAULT 'seed',   -- seed | statusquo
  draft_id       text,
  source         jsonb                          -- {meeting_id, citations, approved_by}
);
-- Next issue number per project. Not secret (a key says nothing about content).
CREATE TABLE IF NOT EXISTS tix.counters (project text PRIMARY KEY, next int NOT NULL);

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['meetings', 'segments', 'runs', 'drafts', 'issues'] LOOP
    EXECUTE format('ALTER TABLE tix.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE tix.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS viewer_scope ON tix.%I', t);
    EXECUTE format('CREATE POLICY viewer_scope ON tix.%I FOR ALL TO statusquo_app '
                   'USING (scope <@ tix.viewer_features()) WITH CHECK (scope <@ tix.viewer_features())', t);
    EXECUTE format('DROP POLICY IF EXISTS owner_all ON tix.%I', t);
    EXECUTE format('CREATE POLICY owner_all ON tix.%I FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true)', t);
  END LOOP;
END $$;

-- A draft or run is written by the person in the session, never on someone else's behalf.
DROP POLICY IF EXISTS own_rows ON tix.drafts;
CREATE POLICY own_rows ON tix.drafts AS RESTRICTIVE FOR INSERT TO statusquo_app WITH CHECK (created_by = tix.viewer());
DROP POLICY IF EXISTS own_rows ON tix.runs;
CREATE POLICY own_rows ON tix.runs AS RESTRICTIVE FOR INSERT TO statusquo_app WITH CHECK (run_by = tix.viewer());
DROP POLICY IF EXISTS own_rows ON tix.meetings;
CREATE POLICY own_rows ON tix.meetings AS RESTRICTIVE FOR INSERT TO statusquo_app WITH CHECK (uploaded_by = tix.viewer());
-- A decision is recorded as the person deciding.
DROP POLICY IF EXISTS own_decision ON tix.drafts;
CREATE POLICY own_decision ON tix.drafts AS RESTRICTIVE FOR UPDATE TO statusquo_app
  USING (true) WITH CHECK (decided_by IS NULL OR decided_by = tix.viewer());

GRANT USAGE ON SCHEMA tix TO statusquo_app;
GRANT SELECT, INSERT ON tix.meetings, tix.segments, tix.runs, tix.issues TO statusquo_app;
GRANT SELECT, INSERT, UPDATE ON tix.drafts TO statusquo_app;
GRANT SELECT, UPDATE ON tix.counters TO statusquo_app;
GRANT EXECUTE ON FUNCTION tix.viewer_features(), tix.viewer() TO statusquo_app;
