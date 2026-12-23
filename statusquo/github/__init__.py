"""The real, read-only GitHub connector.

  config.py   which repositories are connected, as which feature, and who may see them
  client.py   GET-only access to those repositories, nothing else
  items.py    GitHub JSON -> tagged evidence items (the same Evidence the synthetic data uses)
  sync.py     the indexing step: fetch, tag, replace that repository's rows in Postgres

GitHub is never called while someone waits for an answer. A question reads only what the
last sync stored, through the same access check and row-level security as everything else.
"""
