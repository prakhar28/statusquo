-- The real GitHub connector's tables, in schema sq. Applied by `python -m statusquo github sync`.
-- Safe to apply again. The items' text lives in sq.evidence with everything else, so retrieval
-- and its row-level security need nothing new. `db load` drops schema sq: sync again after it.
CREATE TABLE IF NOT EXISTS sq.github_sync (
  repo       text PRIMARY KEY,
  feature    text NOT NULL,
  synced_at  timestamptz,                    -- last successful sync; NULL: none yet
  counts     jsonb,
  cut_short  text[] NOT NULL DEFAULT '{}',   -- lists that hit the size cap
  error      text,                           -- why the latest attempt failed; NULL: it didn't
  error_at   timestamptz
);
-- Facts the checks use, one row per item in sq.evidence. Same scope as its evidence.
CREATE TABLE IF NOT EXISTS sq.github_items (
  id        text PRIMARY KEY REFERENCES sq.evidence(id) ON DELETE CASCADE,
  repo      text NOT NULL,
  feature   text NOT NULL,
  kind      text NOT NULL,                   -- commit | pull_request | issue
  number    int,                             -- commits: the open pull request it's in, NULL once on the default branch
  author    text NOT NULL,
  draft     boolean NOT NULL DEFAULT false,
  url       text NOT NULL,
  scope     text[] NOT NULL CHECK (cardinality(scope) > 0),
  activity  jsonb NOT NULL                   -- [{at, what, by}], oldest first
);
CREATE INDEX IF NOT EXISTS github_items_repo ON sq.github_items (repo);

ALTER TABLE sq.github_sync  ENABLE ROW LEVEL SECURITY;
ALTER TABLE sq.github_sync  FORCE  ROW LEVEL SECURITY;
ALTER TABLE sq.github_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE sq.github_items FORCE  ROW LEVEL SECURITY;
DROP POLICY IF EXISTS viewer_scope ON sq.github_sync;
DROP POLICY IF EXISTS viewer_scope ON sq.github_items;
DROP POLICY IF EXISTS owner_all ON sq.github_sync;
DROP POLICY IF EXISTS owner_all ON sq.github_items;
CREATE POLICY viewer_scope ON sq.github_sync  FOR SELECT USING (feature = ANY (sq.viewer_features()));
CREATE POLICY viewer_scope ON sq.github_items FOR SELECT USING (scope <@ sq.viewer_features());
CREATE POLICY owner_all ON sq.github_sync  FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true);
CREATE POLICY owner_all ON sq.github_items FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true);
GRANT SELECT ON sq.github_sync, sq.github_items TO statusquo_app;
