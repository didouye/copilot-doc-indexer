"""Copilot Doc Indexer."""
import os

# set at image build time (CI: <date>-<commit>); "dev" when run from source
__version__ = os.environ.get("APP_VERSION", "dev")
