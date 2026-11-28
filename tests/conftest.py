"""Runs before any test file is imported.

The old tests call the shared `app` many times as one client. Without this they
would hit the rate limit, and a real API_KEYS value in your .env would lock them
out with 401. Environment variables beat the .env file, so setting them here
gives every test a known, open, high-limit app. Security tests build their own
app with explicit settings (see tests/test_security.py).
"""
import os

os.environ["API_KEYS"] = ""
os.environ["ENVIRONMENT"] = "dev"
os.environ["RATE_LIMIT_PER_MINUTE"] = "100000"
os.environ["DAILY_TOKEN_BUDGET"] = "100000000"