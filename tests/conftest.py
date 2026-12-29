"""The committed numbers are measured without connected repositories, whatever config/.env says.
Tests of the GitHub connector turn it on themselves."""
import os

os.environ["STATUSQUO_GITHUB"] = "0"
os.environ["STATUSQUO_JIRA"] = "0"
os.environ["STATUSQUO_SLACK"] = "0"
