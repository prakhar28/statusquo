"""Meeting-to-tickets: a LangGraph flow that turns a meeting transcript into draft Jira
tickets, which a person approves, edits or rejects before anything reaches the mock Jira.

    upload.py   parse an uploaded transcript and split it into access-tagged segments
    repo.py     every database read and write, as the app role under row-level security
    extract.py  the extractors: Gemini (the product) and a rules baseline (free, tests)
    graph.py    the flow: access -> read -> extract -> verify -> save
    evals.py    scores the flow against data/evals/extraction.json
"""
