-- StatusQuo retrieval schema (schema "sq"). Applied by `python -m statusquo db load`.
--
-- Every row that holds evidence text, or a vector made from it, carries `scope`: the
-- features its text is about (statusquo/corpus.py decides this). A viewer may read a
-- row only if scope is non-empty and every feature in it is one they may see.
--
-- That rule is enforced twice:
--   1. In the query: retrieval puts `scope <@ viewer_features` in a MATERIALIZED CTE,
--      so the permitted set is fixed before any similarity ordering happens.
--   2. In the database: row-level security on every evidence table, keyed on the
--      session setting sq.viewer. The app role can't see a row the policy rejects,
--      even if a query forgets the WHERE clause.
CREATE EXTENSION IF NOT EXISTS vector;
DROP SCHEMA IF EXISTS sq CASCADE;
CREATE SCHEMA sq;

CREATE TABLE sq.people   (id text PRIMARY KEY, name text NOT NULL, role text NOT NULL, team text);
CREATE TABLE sq.features (id text PRIMARY KEY, name text NOT NULL, team text NOT NULL, target_date date);
CREATE TABLE sq.feature_access (person text REFERENCES sq.people(id), feature text REFERENCES sq.features(id),
                                PRIMARY KEY (person, feature));

-- One row per evidence item (Jira issue, commit, PR, Slack thread, Figma thread,
-- meeting segment, calendar event), already tagged.
CREATE TABLE sq.evidence (
  id      text PRIMARY KEY,                 -- citation id, e.g. jira:PLAT-105
  source  text NOT NULL,
  kind    text NOT NULL,
  at      timestamptz,
  at_raw  text NOT NULL,                    -- as written in the source, for citations
  day     date NOT NULL,                    -- for as_of filtering
  scope   text[] NOT NULL CHECK (cardinality(scope) > 0),
  people  text[] NOT NULL DEFAULT '{}',
  title   text NOT NULL,
  text    text NOT NULL
);
CREATE INDEX evidence_scope ON sq.evidence USING gin (scope);

-- Embedded chunks. Same scope as the evidence they came from.
CREATE TABLE sq.chunks (
  id          text PRIMARY KEY,             -- <evidence id>~<n>
  evidence_id text NOT NULL REFERENCES sq.evidence(id) ON DELETE CASCADE,
  seq         int NOT NULL,
  day         date NOT NULL,
  scope       text[] NOT NULL CHECK (cardinality(scope) > 0),
  text        text NOT NULL,
  sha         text NOT NULL,                -- content hash, keys the embedding cache
  embedding   vector(768)
);
CREATE INDEX chunks_scope ON sq.chunks USING gin (scope);

-- Structured ticket facts for cross-checking (computed by the loader from Jira +
-- GitHub): status, due date, and the last time anything happened on the ticket.
CREATE TABLE sq.tickets (
  key            text PRIMARY KEY,
  scope          text[] NOT NULL CHECK (cardinality(scope) > 0),
  issuetype      text, summary text, status text, assignee text, duedate date, estimate_days numeric,
  epic           text,
  created        timestamptz,
  activity       jsonb NOT NULL DEFAULT '[]',   -- [{at, what, by, evidence_id}], oldest first
  last_activity  timestamptz
);

CREATE TABLE sq.meta (key text PRIMARY KEY, value jsonb);

-- ---------------------------------------------------------------- access
CREATE FUNCTION sq.viewer_features() RETURNS text[] LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = sq, pg_temp AS $$
  SELECT coalesce(array_agg(feature), '{}') FROM sq.feature_access
  WHERE person = nullif(current_setting('sq.viewer', true), '')
$$;

ALTER TABLE sq.evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE sq.evidence FORCE  ROW LEVEL SECURITY;
ALTER TABLE sq.chunks   ENABLE ROW LEVEL SECURITY;
ALTER TABLE sq.chunks   FORCE  ROW LEVEL SECURITY;
ALTER TABLE sq.tickets  ENABLE ROW LEVEL SECURITY;
ALTER TABLE sq.tickets  FORCE  ROW LEVEL SECURITY;
CREATE POLICY viewer_scope ON sq.evidence FOR SELECT USING (scope <@ sq.viewer_features());
CREATE POLICY viewer_scope ON sq.chunks   FOR SELECT USING (scope <@ sq.viewer_features());
CREATE POLICY viewer_scope ON sq.tickets  FOR SELECT USING (scope <@ sq.viewer_features());
-- The loader (table owner) writes; FORCE means it needs an explicit policy to do so.
CREATE POLICY owner_all ON sq.evidence FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true);
CREATE POLICY owner_all ON sq.chunks   FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true);
CREATE POLICY owner_all ON sq.tickets  FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true);

GRANT USAGE ON SCHEMA sq TO statusquo_app;
GRANT SELECT ON ALL TABLES IN SCHEMA sq TO statusquo_app;
GRANT EXECUTE ON FUNCTION sq.viewer_features() TO statusquo_app;
