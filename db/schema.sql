-- StatusQuo synthetic dataset schema (Postgres 15+).
-- Load: psql "$DATABASE_URL" -f db/schema.sql -f data/seed.sql
DROP SCHEMA IF EXISTS synth CASCADE;
CREATE SCHEMA synth;
SET search_path = synth;

CREATE TABLE teams (id text PRIMARY KEY, name text NOT NULL, em text, pm text, jira_key text, repo text, slack text);
CREATE TABLE people (id text PRIMARY KEY, name text NOT NULL, role text NOT NULL, team text, email text, personality text);
CREATE TABLE features (id text PRIMARY KEY, name text NOT NULL, team text REFERENCES teams(id), pm text, designer text,
                       target_date date, epic_key text, summary text, slack_channel text, figma_file text);
-- Who may see which feature. Retrieval MUST filter on this before anything reaches the model.
CREATE TABLE feature_access (person text REFERENCES people(id), feature text REFERENCES features(id),
                             PRIMARY KEY (person, feature));

CREATE TABLE jira_issues (key text PRIMARY KEY, issuetype text, summary text, description text, status text,
                          assignee text, reporter text, project text, feature text, epic text, duedate date,
                          story_points numeric, created timestamptz, updated timestamptz);
CREATE TABLE jira_changelog (id serial PRIMARY KEY, issue text REFERENCES jira_issues(key), at timestamptz,
                             author text, field text, from_value text, to_value text);
CREATE TABLE jira_comments (id serial PRIMARY KEY, issue text REFERENCES jira_issues(key), at timestamptz,
                            author text, body text);

CREATE TABLE commits (sha text PRIMARY KEY, repo text, author text, at timestamptz, message text, branch text,
                      ticket text, feature text);
CREATE TABLE pull_requests (repo text, number int, title text, author text, branch text, state text,
                            created_at timestamptz, merged_at timestamptz, ticket text, feature text,
                            PRIMARY KEY (repo, number));
CREATE TABLE pr_reviews (id serial PRIMARY KEY, repo text, number int, at timestamptz, reviewer text, state text);

CREATE TABLE meetings (id text PRIMARY KEY, kind text, title text, start_at timestamptz, minutes int,
                       organizer text, feature text, team text);
CREATE TABLE meeting_attendees (meeting text REFERENCES meetings(id), person text, PRIMARY KEY (meeting, person));
CREATE TABLE transcript_lines (meeting text REFERENCES meetings(id), seq int, t text, speaker text, text text,
                               PRIMARY KEY (meeting, seq));

CREATE TABLE slack_threads (id text PRIMARY KEY, channel text, start_at timestamptz, feature text);
CREATE TABLE slack_messages (thread text REFERENCES slack_threads(id), seq int, ts timestamptz, author text, text text,
                             PRIMARY KEY (thread, seq));

CREATE TABLE figma_comments (file_id text, feature text, thread int, seq int, day date, author text, text text,
                             PRIMARY KEY (file_id, thread, seq));
