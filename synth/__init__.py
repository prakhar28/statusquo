"""StatusQuo synthetic data generator.

Layer 1  world.py       people, teams, features, permissions (plain Python)
Layer 2  timeline.py    day-by-day truth timeline with planted traps (plain Python)
Layer 3  artifacts/     Jira, GitHub, calendar (Python) + briefs and Gemini text
Layer 4  validate.py    Gemini checks Gemini, Python compares against the brief
         evals.py       eval questions with gold answers, from the truth
"""
