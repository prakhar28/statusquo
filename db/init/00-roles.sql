-- Runs once, when the Docker volume is first created.
-- statusquo      owner, loads data, never used to answer questions
-- statusquo_app  what the agent and API connect as: not a superuser, doesn't own the
--                tables, so row-level security applies to every query it runs
CREATE EXTENSION IF NOT EXISTS vector;
DO $$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'statusquo_app') THEN
    CREATE ROLE statusquo_app LOGIN PASSWORD 'statusquo_app' NOSUPERUSER NOBYPASSRLS;
  END IF;
END $$;
