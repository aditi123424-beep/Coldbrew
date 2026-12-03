"""Load config.yaml, the file that holds every preference you might want to tweak."""

from functools import lru_cache
from pathlib import Path

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[1] / "config.yaml"


# lru_cache: read the file once per run instead of on every job.
@lru_cache
def load_config(path: Path = CONFIG_PATH) -> dict:
    # safe_load only builds plain data (dicts, lists, strings, numbers). Plain
    # yaml.load can construct arbitrary Python objects, which is unsafe.
    with open(path) as f:
        return yaml.safe_load(f)
