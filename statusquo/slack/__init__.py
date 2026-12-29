"""The real, read-only Slack connector.

  config.py     which channels are connected and what each is about; the credential's file
  client.py     the only code that talks to Slack: fixed host, allowed methods, rate limits
  items.py      Slack JSON -> access-tagged threads
  sync.py       background: the threads of those channels, through the shared part (statusquo/connectors/)
  cli.py        login, check
  fill.py       one-off: put the fictional company's Slack into an empty workspace
  connector.py  how the shared part sees it

Only public channels listed in the config, and only once someone has added the app to them. Private
channels and direct messages are never read: the app doesn't ask Slack for permission to.
"""
