-- Everything read from real tools (schema "conn"). Applied by `db load` and by each worker. Safe to
-- apply again, and not dropped by `db load`.
--
-- Same access rule as everywhere: every row with text, or a vector made from it, carries `scope`,
-- the features its text is about. A viewer may read it only if they may see every one of them, and
-- row-level security enforces that for every connector at once. The app role can't write here.
CREATE SCHEMA IF NOT EXISTS conn;

-- One row per connected account: how its last reads went.
CREATE TABLE IF NOT EXISTS conn.sync (
  connector  text NOT NULL,
  account    text NOT NULL,                 -- a repository, a site, a workspace
  scope      text[] NOT NULL DEFAULT '{}',  -- who may know it is connected; {}: everyone signed in
  rules      text NOT NULL DEFAULT '',      -- a hash of what decided the tags at the last complete read
  synced_at  timestamptz,                   -- last successful read; NULL: none yet
  full_at    timestamptz,                   -- last complete read
  counts     jsonb NOT NULL DEFAULT '{}',
  notes      text[] NOT NULL DEFAULT '{}',
  error      text,                          -- why the latest attempt failed; NULL: it didn't
  error_at   timestamptz,
  PRIMARY KEY (connector, account)
);

-- Same columns as sq.evidence, plus where it came from.
CREATE TABLE IF NOT EXISTS conn.items (
  id         text PRIMARY KEY,              -- citation id: slack:C012AB3CD:1767000000.000100
  connector  text NOT NULL,
  account    text NOT NULL,
  source     text NOT NULL,
  kind       text NOT NULL,
  at_raw     text NOT NULL,
  day        date NOT NULL,
  scope      text[] NOT NULL CHECK (cardinality(scope) > 0),
  people     text[] NOT NULL DEFAULT '{}',
  title      text NOT NULL,
  text       text NOT NULL,
  url        text,
  facts      jsonb NOT NULL DEFAULT '{}',
  updated    timestamptz NOT NULL,          -- an older copy never replaces a newer one
  read_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conn_items_scope ON conn.items USING gin (scope);
CREATE INDEX IF NOT EXISTS conn_items_account ON conn.items (connector, account);

-- Pieces of an item with their vectors. A piece waits with no vector until the embedding model answers.
CREATE TABLE IF NOT EXISTS conn.chunks (
  id         text PRIMARY KEY,
  item_id    text NOT NULL REFERENCES conn.items(id) ON DELETE CASCADE,
  connector  text NOT NULL,
  seq        int NOT NULL,
  day        date NOT NULL,
  scope      text[] NOT NULL CHECK (cardinality(scope) > 0),
  text       text NOT NULL,
  sha        text NOT NULL,
  embedder   text,                          -- the model that made the vector: only its own questions match it
  embedding  vector(768)
);
CREATE INDEX IF NOT EXISTS conn_chunks_scope ON conn.chunks USING gin (scope);
CREATE INDEX IF NOT EXISTS conn_chunks_item ON conn.chunks (item_id);

DO $$ DECLARE t text; BEGIN
  FOREACH t IN ARRAY ARRAY['sync', 'items', 'chunks'] LOOP
    EXECUTE format('ALTER TABLE conn.%I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format('ALTER TABLE conn.%I FORCE ROW LEVEL SECURITY', t);
    EXECUTE format('DROP POLICY IF EXISTS owner_all ON conn.%I', t);
    EXECUTE format('CREATE POLICY owner_all ON conn.%I FOR ALL TO CURRENT_USER USING (true) WITH CHECK (true)', t);
    EXECUTE format('DROP POLICY IF EXISTS viewer_scope ON conn.%I', t);
    EXECUTE format('CREATE POLICY viewer_scope ON conn.%I FOR SELECT TO statusquo_app '
                   'USING (tix.viewer() IS NOT NULL AND scope <@ tix.viewer_features())', t);
  END LOOP;
END $$;
GRANT USAGE ON SCHEMA conn TO statusquo_app;
GRANT SELECT ON conn.sync, conn.items, conn.chunks TO statusquo_app;

-- Moving over from the tables GitHub and Jira had of their own. The next read fills conn.
DO $$ BEGIN
  IF to_regclass('sq.github_items') IS NOT NULL THEN
    DELETE FROM sq.evidence WHERE id IN (SELECT id FROM sq.github_items);
    DROP TABLE sq.github_items;
    DROP TABLE IF EXISTS sq.github_sync;
  END IF;
END $$;
