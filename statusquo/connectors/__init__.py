"""What every connection to a real tool shares.

  spec.py     what a connector says about itself, and the list of connectors
  http.py     the only way out: a fixed host, an allowlist of requests, retries, rate limits
  base.py     Source (what a connector writes) and Item (what it returns)
  sync.py     the background job: read, store in one transaction, record what went wrong
  vectors.py  puts new text into the search by meaning
  cli.py      sync | run | forget, for every connector

The shared part owns everything that has to be right for all of them: access tags and row-level
security (db/connectors_schema.sql), keeping the last good copy, noticing deletions, never letting
an older copy replace a newer one, and telling the reader when a copy is old.

To connect another tool:
  1. a folder statusquo/<name>/ with a client (http.Client), a Source and a connector.py holding SPEC
  2. its name in spec.MODULES
  3. its settings in config/connectors.json, and a docker-compose.<name>.yml if it has a credential
Retrieval, permissions, citations, the "last read" notice and the Connections list need no change.
A tool with facts of its own to check (as Jira has tickets) adds that check to statusquo/agent/.
"""
