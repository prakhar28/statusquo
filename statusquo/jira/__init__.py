"""The real Jira Cloud connector.

  config.py   which projects are connected and whose they are; site and credential from the environment
  client.py   the only code that talks to Jira: fixed host, allowed paths, retries that can't duplicate
  adf.py      Jira's rich text to plain text and back
  items.py    Jira JSON -> access-tagged tickets
  sync.py     background: Jira -> Postgres, through the shared part (statusquo/connectors/)
  deliver.py  background: approved drafts -> Jira tickets
  fill.py     one-off: put the fictional company's work into an empty site

Jira is never called while someone waits for an answer or a page. The web API holds no Jira
credential: approving a draft writes a row to jira.outbox, and the background worker delivers it.
"""
